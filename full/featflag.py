"""灰度开关 SDK。

修复的六类问题：
- 配置按账号维度重置：切换账号时清空上一账号的实验分组，不串号。
- 兜底按版本对齐：拉取失败时按客户端版本取与线上对齐的默认值。
- 生效按订阅通知：配置变更立即推给订阅方，热生效，无需重启。
- 分组按稳定哈希：同一用户同一开关在任意设备命中同一分组。
- 未知键按忽略：已下线/未知开关键静默忽略，单键 404 不拖垮整体解析。
- 拉取按缓存优先：先读本地缓存，未命中再回源，回源失败用缓存/兜底。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any, Callable, Dict, List, Optional

# ---------------------------------------------------------------------------
# 兜底配置：按版本与线上默认值对齐
# ---------------------------------------------------------------------------

FALLBACKS_BY_VERSION: Dict[str, Dict[str, Any]] = {
    "1.x": {
        "home.new_entry": False,
        "search.v2": False,
        "pay.new_flow": False,
    },
    "2.x": {
        "home.new_entry": True,
        "search.v2": True,
        "pay.new_flow": False,
        "feed.video_autoplay": False,
    },
}

DEFAULT_VERSION = "2.x"

# 已知开关键（schema），用于未知键忽略
KNOWN_KEYS = frozenset(k for cfg in FALLBACKS_BY_VERSION.values() for k in cfg)

ENTRY_TITLES = {
    "home.new_entry": "首页新入口",
    "search.v2": "新版搜索",
    "pay.new_flow": "新支付流程",
    "feed.video_autoplay": "视频自动播放",
}


def _version_family(version: Any) -> str:
    text = str(version).strip().lstrip("vV")
    major = text.split(".", 1)[0]
    return f"{major}.x" if major.isdigit() else DEFAULT_VERSION


# ---------------------------------------------------------------------------
# 六个修复点对应的纯函数
# ---------------------------------------------------------------------------

def flg_fallback_version(version: Any = DEFAULT_VERSION) -> Dict[str, Any]:
    """兜底按版本对齐：返回该版本与线上一致的默认配置。"""
    family = _version_family(version)
    cfg = FALLBACKS_BY_VERSION.get(family, FALLBACKS_BY_VERSION[DEFAULT_VERSION])
    return {"version": family, "flags": dict(cfg)}


def flg_stable_hash(value: Any, buckets: int = 100) -> int:
    """分组按稳定哈希：同一输入在任意设备、任意时刻得到同一分桶。"""
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()
    return int(digest, 16) % buckets


def flg_unknown_key(payload: Any) -> Dict[str, Any]:
    """未知键按忽略：解析配置时丢弃未知键，单键缺失/404 不影响整体。"""
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            return {}
    if not isinstance(payload, dict):
        return {}
    flags = payload.get("flags", payload)
    if not isinstance(flags, dict):
        return {}
    return {k: v for k, v in flags.items() if k in KNOWN_KEYS}


# ---------------------------------------------------------------------------
# 本地缓存：拉取按缓存优先
# ---------------------------------------------------------------------------

class FlagCache:
    """带 TTL 的本地缓存；回源失败时允许使用过期缓存兜底。"""

    def __init__(self, ttl: float = 300.0):
        self.ttl = ttl
        self._store: Dict[Any, Dict[str, Any]] = {}

    def get(self, key: Any, allow_stale: bool = False) -> Optional[Dict[str, Any]]:
        entry = self._store.get(key)
        if entry is None:
            return None
        if not allow_stale and time.time() - entry["ts"] > self.ttl:
            return None
        return dict(entry["payload"])

    def set(self, key: Any, payload: Dict[str, Any]) -> None:
        self._store[key] = {"ts": time.time(), "payload": dict(payload)}


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------

class FeatureFlagClient:
    def __init__(self, version: Any = DEFAULT_VERSION,
                 fetcher: Optional[Callable[[Any], Any]] = None,
                 cache: Optional[FlagCache] = None):
        self.version = version
        self._fetcher = fetcher
        self._cache = cache or FlagCache()
        self._lock = threading.RLock()
        self._subscribers: List[Callable[[Dict[str, Any]], None]] = []
        self._account_id: Any = None
        self._flags: Dict[str, Any] = {}
        self._audit: List[Dict[str, Any]] = []
        self._metrics = {"fetches": 0, "cache_hits": 0, "fallbacks": 0, "applies": 0}
        # 初始化为版本兜底配置；真正的账号维度加载在 reset_account 中发生，
        # 避免为匿名占位账号白白回源一次。
        self._flags = dict(self.fallback()["flags"])
        self._audit_event("init", version=_version_family(self.version))

    # -- 配置按账号维度重置 -------------------------------------------------
    def reset_account(self, account_id: Any) -> Dict[str, Any]:
        """切换账号：先重置为该账号的兜底配置，再按缓存/回源加载，不残留上一账号分组。"""
        with self._lock:
            self._account_id = account_id
            self._flags = dict(self.fallback()["flags"])
            self._audit_event("account_reset", account=account_id)
        self.refresh()
        return self.snapshot()

    # -- 兜底按版本对齐 -----------------------------------------------------
    def fallback(self) -> Dict[str, Any]:
        return flg_fallback_version(self.version)

    # -- 生效按订阅通知 -----------------------------------------------------
    def subscribe(self, callback: Callable[[Dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    def apply(self, payload: Any) -> Dict[str, Any]:
        """应用新配置并立即通知订阅方（热生效，无需重启）。"""
        flags = flg_unknown_key(payload)
        with self._lock:
            self._flags.update(flags)
            self._metrics["applies"] += 1
            self._audit_event("apply", keys=sorted(flags))
            snapshot = dict(self._flags)
            subscribers = list(self._subscribers)
        for cb in subscribers:
            cb(snapshot)
        return snapshot

    # -- 分组按稳定哈希 -----------------------------------------------------
    def group(self, key: str, buckets: int = 100) -> int:
        uid = self._account_id if self._account_id is not None else "anonymous"
        return flg_stable_hash(f"{key}:{uid}", buckets)

    # -- 拉取按缓存优先 -----------------------------------------------------
    def refresh(self) -> Dict[str, Any]:
        cached = self._cache.get(self._account_id)
        if cached is not None:
            with self._lock:
                self._metrics["cache_hits"] += 1
            return self.apply(cached)
        payload = None
        if self._fetcher is not None:
            try:
                payload = self._fetcher(self._account_id)
            except Exception:
                payload = None
            with self._lock:
                self._metrics["fetches"] += 1
        if payload is None:  # 拉取失败：过期缓存 -> 版本兜底
            with self._lock:
                self._metrics["fallbacks"] += 1
            stale = self._cache.get(self._account_id, allow_stale=True)
            return self.apply(stale if stale is not None else self.fallback()["flags"])
        self._cache.set(self._account_id, payload)
        return self.apply(payload)

    # -- 读取：未知键按忽略 -------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        if key not in KNOWN_KEYS:
            return default
        with self._lock:
            return self._flags.get(key, default)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._flags)

    def metrics(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._metrics)

    def audit_log(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._audit)

    def _audit_event(self, action: str, **detail: Any) -> None:
        self._audit.append({"ts": time.time(), "action": action, **detail})


# ---------------------------------------------------------------------------
# 账号维度重置 / 订阅热生效 / 缓存优先的场景函数
# ---------------------------------------------------------------------------

def build_featflag(options: Any = None) -> FeatureFlagClient:
    if not isinstance(options, dict):
        options = {}
    client = FeatureFlagClient(
        version=options.get("version", DEFAULT_VERSION),
        fetcher=options.get("fetcher"),
        cache=options.get("cache"),
    )
    if options.get("account") is not None:
        client.reset_account(options["account"])
    return client


def flg_account_reset(account: Any) -> Dict[str, Any]:
    """配置按账号维度重置：切换账号后上一账号的实验分组不泄漏。"""
    client = build_featflag({})
    client.reset_account("account-a")
    client.apply({"flags": {"pay.new_flow": True}})  # 上一账号命中的实验分组
    previous = client.get("pay.new_flow")
    client.reset_account(account)
    current = client.get("pay.new_flow")
    return {
        "account": account,
        "previous_value": previous,
        "current_value": current,
        "isolated": current != previous,
    }


def flg_subscribe_apply(_: Any) -> Dict[str, Any]:
    """生效按订阅通知：配置变更立即推送，用户无需重启即可看到变化。"""
    client = build_featflag({})
    received: List[Dict[str, Any]] = []
    client.subscribe(lambda flags: received.append(dict(flags)))
    client.apply({"flags": {"home.new_entry": False}})
    return {
        "notifications": len(received),
        "hot_reload": len(received) > 0,
        "latest": received[-1] if received else None,
    }


def flg_cache_first(_: Any) -> Dict[str, Any]:
    """拉取按缓存优先：命中缓存不再回源；回源失败退缓存/兜底。"""
    calls: List[Any] = []

    def fetcher(account: Any) -> Dict[str, Any]:
        calls.append(account)
        return {"flags": {"feed.video_autoplay": True}}

    client = build_featflag({
        "fetcher": fetcher,
        "cache": FlagCache(ttl=3600),
        "account": "u-cache",
    })
    client.refresh()
    client.refresh()
    return {
        "fetch_calls": len(calls),
        "cache_hit": len(calls) == 1,
        "flags": client.snapshot(),
    }


# ---------------------------------------------------------------------------
# 加载 / 渲染 / 校验 / 指标 / 审计 / 兜底 / 确定性 / 回放
# ---------------------------------------------------------------------------

def load_featflag(source: Any) -> Dict[str, Any]:
    """加载配置：支持 dict / JSON 字符串；非法输入返回空配置，未知键忽略。"""
    if isinstance(source, (str, bytes)):
        try:
            source = json.loads(source)
        except (ValueError, TypeError):
            return {"version": None, "flags": {}}
    if not isinstance(source, dict):
        return {"version": None, "flags": {}}
    return {"version": source.get("version"), "flags": flg_unknown_key(source)}


def render_featflag(source: Any) -> Dict[str, Any]:
    """按开关渲染界面入口：只渲染已知且开启的入口，兜底值与线上对齐。"""
    if isinstance(source, FeatureFlagClient):
        flags = source.snapshot()
    elif isinstance(source, dict):
        flags = flg_unknown_key(source)
    else:
        flags = flg_fallback_version(DEFAULT_VERSION)["flags"]
    entries = [
        {"key": key, "entry": ENTRY_TITLES.get(key, key)}
        for key, enabled in sorted(flags.items())
        if enabled and key in KNOWN_KEYS
    ]
    return {"entries": entries, "count": len(entries)}


def validate_featflag(payload: Any) -> Dict[str, Any]:
    """校验配置：类型错误上报；未知键忽略，不算错误。"""
    loaded = load_featflag(payload)
    errors: List[str] = []
    if isinstance(payload, dict):
        raw = payload.get("flags", payload)
        if isinstance(raw, dict):
            for key, value in raw.items():
                if key not in KNOWN_KEYS:
                    continue
                if not isinstance(value, bool):
                    errors.append(f"{key}: expected bool, got {type(value).__name__}")
    return {"ok": not errors, "errors": errors, "flags": loaded["flags"]}


def metrics_featflag(source: Any) -> Dict[str, Any]:
    client = source if isinstance(source, FeatureFlagClient) else build_featflag({})
    metrics = client.metrics()
    metrics["account"] = client._account_id
    return metrics


def audit_featflag(source: Any) -> List[Dict[str, Any]]:
    client = source if isinstance(source, FeatureFlagClient) else build_featflag({})
    return client.audit_log()


def fallback_featflag(version: Any = DEFAULT_VERSION) -> Dict[str, Any]:
    return flg_fallback_version(version)


def determinism_featflag(value: Any) -> Dict[str, Any]:
    """确定性：同一用户同一开关多次/多设备计算，分桶结果一致。"""
    runs = {flg_stable_hash(f"flag:{value}") for _ in range(5)}
    return {"deterministic": len(runs) == 1, "bucket": runs.pop()}


def replay_featflag(events: Any) -> Dict[str, Any]:
    """回放：按事件序列重建开关状态，用于问题复现与数据对账。"""
    if not isinstance(events, list):
        events = [
            {"op": "account_reset", "account": "u1"},
            {"op": "apply", "flags": {"search.v2": True}},
        ]
    client = build_featflag({})
    for event in events:
        if not isinstance(event, dict):
            continue
        op = event.get("op")
        if op == "account_reset":
            client.reset_account(event.get("account"))
        elif op == "apply":
            client.apply({"flags": event.get("flags", {})})
    return {"snapshot": client.snapshot(), "audit": client.audit_log()}
