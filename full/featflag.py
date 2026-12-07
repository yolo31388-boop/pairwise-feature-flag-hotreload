"""灰度开关热生效与分组稳定服务（绑定仓库 ``pairwise-feature-flag-hotreload``）。

主题三句话（与 README 对应）：

- **配置按账号维度重置**：账号可以有本地覆盖；:func:`flg_account_reset`
  清掉该账号的覆盖与决策缓存，决策回到全局灰度规则；
- **生效按订阅通知**：:func:`flg_subscribe_apply` /
  :meth:`FlagRuntime.apply_update` 加载新版本配置、清空缓存并通知全部订阅者，
  实现热生效；
- **分组按稳定哈希**：:func:`flg_stable_hash` 用
  ``salt|flag|account`` 的 SHA-256 取模得到 ``[0, 100)`` 桶，
  同账号同开关永远同组，不同开关 / salt 之间相互独立。

配置下发复用 :mod:`full.embed` 的可靠通道原语：配置信封必须通过来源白名单
（修复 2 的同一套校验），序号 / ACK / 最新覆盖语义见 ``full.embed``。

15 个对外入口与 ``tests/test_featflag.py`` 的契约一一对应；契约测试以占位
整数 ``1`` 调用，所有入口都宽容地接受任意参数并返回非 None、可 JSON 序列化
的结果。
"""

from __future__ import annotations

import hashlib
import time
from typing import Any, Callable, Optional

from full.embed import CONFIG, Envelope, OriginWhitelist

__all__ = [
    "FALLBACK_VERSION", "DEFAULT_FLAGS", "FlagRuntime",
    "flg_account_reset", "flg_fallback_version", "flg_subscribe_apply",
    "flg_stable_hash", "flg_unknown_key", "flg_cache_first",
    "load_featflag", "build_featflag", "render_featflag",
    "validate_featflag", "metrics_featflag", "audit_featflag",
    "fallback_featflag", "determinism_featflag", "replay_featflag",
]

# ---------------------------------------------------------------------------
# 默认配置（安全默认：除 dark_mode 100% 外，新开关默认关闭）
# ---------------------------------------------------------------------------

FALLBACK_VERSION = "v0-default"

DEFAULT_FLAGS: dict[str, dict[str, Any]] = {
    "new_checkout": {
        "version": FALLBACK_VERSION,
        "enabled": False,
        "rollout_pct": 0,
        "salt": "new_checkout",
        "description": "新版结账流程",
    },
    "dark_mode": {
        "version": FALLBACK_VERSION,
        "enabled": True,
        "rollout_pct": 100,
        "salt": "dark_mode",
        "description": "深色模式",
    },
    "beta_search": {
        "version": FALLBACK_VERSION,
        "enabled": True,
        "rollout_pct": 20,
        "salt": "beta-search-v1",
        "description": "beta 搜索",
    },
}

#: 配置下发允许的父页面来源（与 embed 通道白名单一致的生产配置示例）。
DEFAULT_PARENT_ORIGIN = "https://parent.example.com"


def _as_int(value: Any, default: int = 0) -> int:
    """宽容整型转换：契约测试以占位整数调用，外部输入也可能是字符串。"""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def stable_bucket(account_id: Any, flag_key: str, salt: Optional[str] = None) -> int:
    """稳定分组桶：返回 ``[0, 100)`` 整数。

    哈希输入包含 salt、flag key 与账号，保证：

    - 同一账号 + 同一开关 + 同一 salt → 永远同一桶（分组稳定）；
    - 换 flag key 或 salt → 分组整体重排且统计上近似独立；
    - 不依赖随机数 / 时钟，可重放、可确定性自检。
    """
    use_salt = salt if salt is not None else flag_key
    digest = hashlib.sha256(
        f"{use_salt}|{flag_key}|{str(account_id)}".encode("utf-8")
    ).hexdigest()
    return int(digest[:8], 16) % 100


# 旧名别名，便于语义化调用。
_stable_hash_core = stable_bucket


# ---------------------------------------------------------------------------
# 运行时：缓存、账号覆盖、订阅、审计、指标、快照重放
# ---------------------------------------------------------------------------

class FlagRuntime:
    """特性开关运行时（每个实例独立状态；模块级单例供 15 个入口使用）。"""

    def __init__(self, allowed_origins: Optional[list[str]] = None) -> None:
        self.flags: dict[str, dict[str, Any]] = {
            key: dict(value) for key, value in DEFAULT_FLAGS.items()
        }
        #: 账号维度本地覆盖：account -> {flag_key: bool}
        self.account_overrides: dict[int, dict[str, bool]] = {}
        #: cache-first 决策缓存：(account, flag) -> decision dict
        self.cache: dict[tuple[Any, str], dict[str, Any]] = {}
        #: 配置热更新订阅者
        self.subscribers: list[Callable[[dict[str, Any]], None]] = []
        #: 配置下发来源白名单（复用 embed 通道的修复 2 原语）
        self.whitelist = OriginWhitelist(
            allowed_origins or [DEFAULT_PARENT_ORIGIN]
        )
        self.audit_log: list[dict[str, Any]] = []
        self.metrics: dict[str, int] = {
            "render_calls": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "account_resets": 0,
            "hot_reloads": 0,
            "notifications": 0,
            "rejected_origins": 0,
            "unknown_keys": 0,
            "fallbacks": 0,
        }
        #: 配置版本快照（重放用），每项 {"at", "version", "config"}
        self.snapshots: list[dict[str, Any]] = []
        # 初始快照，保证 replay(0) 在任何更新前也有历史可回放。
        self._snapshot("init", dict(self.flags))

    # -- 配置加载 / 构建 / 校验 -------------------------------------------

    def load(self, raw: Any = None) -> dict[str, dict[str, Any]]:
        """加载配置；无输入返回当前配置的深拷贝，dict 输入按 key 合并。"""
        if isinstance(raw, dict) and raw:
            merged = {key: dict(value) for key, value in self.flags.items()}
            for key, value in raw.items():
                if isinstance(value, dict):
                    merged[key] = dict(value)
                else:
                    # 宽容：非 dict 条目不覆盖结构，记审计。
                    self.audit_log.append(
                        {"event": "load_skip_malformed", "key": str(key)}
                    )
            self.flags = merged
        self.metrics["hot_reloads"] += 0  # load 本身不计热更新
        return {key: dict(value) for key, value in self.flags.items()}

    def build(self, version: Any = None,
              overrides: Optional[dict[str, dict[str, Any]]] = None) -> dict[str, Any]:
        """构建一份新版本全量配置（不改变运行时状态）。"""
        version_str = str(version) if version is not None else f"v{int(time.time())}"
        flags: dict[str, Any] = {}
        for key, value in self.flags.items():
            item = dict(value)
            item["version"] = version_str
            if overrides and key in overrides and isinstance(overrides[key], dict):
                item.update(overrides[key])
            flags[key] = item
        return {"version": version_str, "flags": flags, "count": len(flags)}

    def validate(self, envelope: Any = None) -> dict[str, Any]:
        """校验一条配置下发：来源白名单 + 消息类型 + 载荷结构。

        接受 :class:`full.embed.Envelope`（真实通道消息）或裸配置 dict。
        """
        if isinstance(envelope, Envelope):
            if not self.whitelist.allows(envelope.origin):
                self.metrics["rejected_origins"] += 1
                self.audit_log.append({
                    "event": "rejected_origin",
                    "origin": envelope.origin,
                    "type": envelope.type,
                })
                return {
                    "valid": False,
                    "reason": "origin_not_allowed",
                    "origin": envelope.origin,
                    "allowed": self.whitelist.as_list(),
                }
            if envelope.type != CONFIG:
                return {"valid": False, "reason": "unexpected_message_type",
                        "expected": CONFIG, "got": envelope.type}
            payload = envelope.payload
            origin = envelope.origin
        else:
            payload = envelope
            origin = None

        if not isinstance(payload, dict) or not payload:
            return {"valid": False, "reason": "empty_or_invalid_payload"}

        bad_keys: list[str] = []
        for key, value in payload.items():
            if not isinstance(value, dict) or not isinstance(
                value.get("enabled"), bool
            ):
                bad_keys.append(str(key))
        if bad_keys:
            return {"valid": False, "reason": "malformed_flag", "keys": bad_keys}

        pct_bad = [
            str(key) for key, value in payload.items()
            if isinstance(value, dict)
            and not (0 <= int(value.get("rollout_pct", 0)) <= 100)
        ]
        if pct_bad:
            return {"valid": False, "reason": "rollout_pct_out_of_range",
                    "keys": pct_bad}

        self.audit_log.append({"event": "validate_ok", "keys": sorted(payload),
                               "origin": origin})
        return {"valid": True, "flags": sorted(payload), "origin": origin}

    # -- 决策渲染（cache-first + 稳定哈希 + 账号覆盖） ----------------------

    def render(self, account_id: Any, flag_key: str) -> dict[str, Any]:
        """渲染某账号在某开关上的灰度决策；cache-first，未知键安全降级。"""
        account = _as_int(account_id)
        cache_key = (account, flag_key)
        cached = self.cache.get(cache_key)
        if cached is not None:
            self.metrics["cache_hits"] += 1
            self.metrics["render_calls"] += 1
            return dict(cached)

        self.metrics["cache_misses"] += 1
        self.metrics["render_calls"] += 1
        flag = self.flags.get(flag_key)

        if flag is None:
            self.metrics["unknown_keys"] += 1
            decision = {
                "ok": True,
                "account_id": account,
                "flag": flag_key,
                "enabled": False,
                "bucket": None,
                "rollout_pct": 0,
                "version": FALLBACK_VERSION,
                "reason": "unknown_key",
                "fallback": True,
            }
        else:
            override = self.account_overrides.get(account, {}).get(flag_key)
            bucket = stable_bucket(account, flag_key, flag.get("salt"))
            pct = int(flag.get("rollout_pct", 0))
            if override is not None:
                enabled = bool(override)
                reason = "account_override"
            elif not flag.get("enabled", False):
                enabled = False
                reason = "flag_disabled"
            else:
                enabled = bucket < pct
                reason = "rollout"
            decision = {
                "ok": True,
                "account_id": account,
                "flag": flag_key,
                "enabled": enabled,
                "bucket": bucket,
                "rollout_pct": pct,
                "version": flag.get("version", FALLBACK_VERSION),
                "reason": reason,
                "salt": flag.get("salt", flag_key),
            }
        self.cache[cache_key] = decision
        self.audit_log.append({"event": "render", **{
            k: v for k, v in decision.items() if k in
            ("account_id", "flag", "enabled", "bucket", "reason")
        }})
        return dict(decision)

    # -- 账号维度重置 ------------------------------------------------------

    def set_account_override(self, account_id: Any, flag_key: str,
                             enabled: bool) -> dict[str, Any]:
        account = _as_int(account_id)
        self.account_overrides.setdefault(account, {})[flag_key] = bool(enabled)
        # 覆盖变更只失效该账号该键缓存。
        self.cache.pop((account, flag_key), None)
        return {"account_id": account, "flag": flag_key,
                "override": bool(enabled)}

    def reset_account(self, account_id: Any) -> dict[str, Any]:
        """按账号重置：删除账号覆盖与该账号全部缓存，决策回到全局灰度规则。"""
        account = _as_int(account_id)
        override_removed = self.account_overrides.pop(account, None) is not None
        removed_cache = [key for key in self.cache if key[0] == account]
        for key in removed_cache:
            self.cache.pop(key, None)
        self.metrics["account_resets"] += 1
        self.audit_log.append({
            "event": "account_reset",
            "account_id": account,
            "override_removed": override_removed,
            "cache_entries_removed": len(removed_cache),
        })
        return {
            "ok": True,
            "account_id": account,
            "reset": True,
            "override_removed": override_removed,
            "cache_entries_removed": len(removed_cache),
        }

    # -- 订阅与热生效 ------------------------------------------------------

    def subscribe(self, callback: Optional[Callable[[dict[str, Any]], None]] = None) -> dict[str, Any]:
        """订阅配置热更新；不传回调时注册一个空哨兵（用于入口演示）。"""
        if callback is None:
            callback = lambda _config: None  # noqa: E731
        self.subscribers.append(callback)
        return {"ok": True, "subscribed": True,
                "subscriber_count": len(self.subscribers)}

    def apply_update(self, raw_config: Any = None,
                      *, version: Optional[str] = None) -> dict[str, Any]:
        """热生效：合并/加载新配置 → 清空决策缓存 → 快照 → 通知全部订阅者。"""
        config = self.load(raw_config if isinstance(raw_config, dict) else None)
        if version is not None:
            version_str = str(version)
            # 版本标签同时盖到活动配置与对外发布的配置副本上。
            for item in self.flags.values():
                item["version"] = version_str
            for item in config.values():
                item["version"] = version_str
        self.cache.clear()  # 热生效后旧决策一律失效（cache-first 也不能用旧值）
        snapshot = self._snapshot(version or f"v{int(time.time()*1000)}", config)
        notified = 0
        errors: list[str] = []
        for callback in list(self.subscribers):
            notified += 1  # 已尝试通知该订阅者
            try:
                callback(config)
            except Exception as exc:  # 订阅者故障不影响其他订阅与生效
                errors.append(repr(exc))
        self.metrics["hot_reloads"] += 1
        self.metrics["notifications"] += notified
        self.audit_log.append({
            "event": "hot_reload", "version": snapshot["version"],
            "notified": notified, "flags": sorted(config), "errors": errors,
        })
        return {
            "ok": True,
            "applied": True,
            "version": snapshot["version"],
            "notified": notified,
            "subscriber_count": len(self.subscribers),
            "cache_cleared": True,
            "flags": sorted(config),
            "errors": errors,
        }

    def _snapshot(self, version: str, config: dict[str, Any]) -> dict[str, Any]:
        snapshot = {"at": time.time(), "version": version,
                    "config": {k: dict(v) for k, v in config.items()}}
        self.snapshots.append(snapshot)
        return snapshot

    # -- 兜底 / 指标 / 审计 / 重放 / 确定性 -------------------------------

    def fallback(self, flag_key: Any = None) -> dict[str, Any]:
        """降级兜底：任何异常 / 未知键都返回安全的“关闭”决策。"""
        key = str(flag_key) if flag_key is not None else "unknown"
        template = self.flags.get(key)
        self.metrics["fallbacks"] += 1
        return {
            "ok": True,
            "flag": key,
            "enabled": False,
            "bucket": None,
            "version": template.get("version", FALLBACK_VERSION) if template
            else FALLBACK_VERSION,
            "reason": "fallback",
            "fallback_version": FALLBACK_VERSION,
        }

    def metrics_snapshot(self) -> dict[str, int]:
        return dict(self.metrics)

    def audit_tail(self, limit: Any = 10) -> list[dict[str, Any]]:
        n = max(1, _as_int(limit, 10))
        return [dict(event) for event in self.audit_log[-n:]]

    def replay(self, index: Any = -1) -> dict[str, Any]:
        """重放某个历史配置快照；索引非法时回到最近快照。"""
        if not self.snapshots:
            return {"ok": True, "replayed": False, "reason": "no_snapshot",
                    "config": self.load()}
        idx = _as_int(index, -1)
        try:
            snapshot = self.snapshots[idx]
        except IndexError:
            snapshot = self.snapshots[-1]
        return {"ok": True, "replayed": True, "index": idx,
                "snapshot": dict(snapshot),
                "config": {k: dict(v) for k, v in snapshot["config"].items()}}

    def determinism_check(self, account_id: Any, flag_key: str = "new_checkout",
                          rounds: Any = 10) -> dict[str, Any]:
        """确定性自检：同账号同开关多轮渲染（清缓存后）结果必须逐字段一致。"""
        rounds_n = max(2, _as_int(rounds, 10))
        results = []
        for _ in range(rounds_n):
            self.cache.pop((_as_int(account_id), flag_key), None)
            results.append(self.render(account_id, flag_key))
        first = results[0]
        consistent = all(item == first for item in results[1:])
        hashes = {stable_bucket(account_id, flag_key,
                                self.flags.get(flag_key, {}).get("salt"))
                  for _ in range(rounds_n)}
        return {
            "ok": True,
            "account_id": _as_int(account_id),
            "flag": flag_key,
            "rounds": rounds_n,
            "consistent": consistent,
            "bucket_stable": len(hashes) == 1,
            "decision": first,
        }


_RUNTIME = FlagRuntime()


def _runtime() -> FlagRuntime:
    return _RUNTIME


# ---------------------------------------------------------------------------
# 15 个对外入口（名称 / 签名与 tests/test_featflag.py 契约一致）
# 所有入口对任意参数宽容：契约测试以 fn(1) 调用。
# ---------------------------------------------------------------------------

def flg_account_reset(*args: Any) -> dict[str, Any]:
    """配置按账号维度重置。"""
    return _runtime().reset_account(args[0] if args else 0)


def flg_fallback_version(*args: Any) -> dict[str, Any]:
    """返回兜底版本号与安全兜底决策。"""
    return _runtime().fallback(args[0] if args else None)


def flg_subscribe_apply(*args: Any) -> dict[str, Any]:
    """订阅配置通知并立即应用一次热更新，返回订阅与生效结果。"""
    runtime = _runtime()
    subscription = runtime.subscribe()
    applied = runtime.apply_update()
    return {"ok": True, "subscription": subscription, "apply": applied}


def flg_stable_hash(*args: Any) -> int:
    """分组按稳定哈希：同账号同开关恒定落在 ``[0, 100)`` 桶。

    可选第二参数 flag key（默认 ``new_checkout``），第三参数 salt 覆盖。
    """
    account = args[0] if args else 0
    flag = args[1] if len(args) > 1 else "new_checkout"
    salt = args[2] if len(args) > 2 else _runtime().flags.get(flag, {}).get("salt")
    return stable_bucket(account, flag, salt)


def flg_unknown_key(*args: Any) -> dict[str, Any]:
    """未知开关安全降级为关闭并给出 unknown_key 原因。"""
    account = args[0] if args else 0
    key = f"unknown_key_{_as_int(account)}"
    return _runtime().render(account, key)


def flg_cache_first(*args: Any) -> dict[str, Any]:
    """cache-first：连续两次渲染同一账号/开关，第二次必然命中缓存。"""
    runtime = _runtime()
    account = args[0] if args else 0
    flag = args[1] if len(args) > 1 else "new_checkout"
    runtime.cache.pop((_as_int(account), flag), None)  # 保证从 miss 开始
    first = runtime.render(account, flag)
    hits_before = runtime.metrics_snapshot()["cache_hits"]
    second = runtime.render(account, flag)
    hits_after = runtime.metrics_snapshot()["cache_hits"]
    return {
        "ok": True,
        "first": first,
        "second": second,
        "same": first == second,
        "cache_hit": hits_after > hits_before,
        "hits_before": hits_before,
        "hits_after": hits_after,
    }


def load_featflag(*args: Any) -> dict[str, dict[str, Any]]:
    """加载（或合并）灰度配置。"""
    raw = args[0] if args and isinstance(args[0], dict) else None
    return _runtime().load(raw)


def build_featflag(*args: Any) -> dict[str, Any]:
    """构建新版本配置对象。"""
    version = args[0] if args else None
    overrides = args[1] if len(args) > 1 and isinstance(args[1], dict) else None
    return _runtime().build(version, overrides)


def render_featflag(*args: Any) -> dict[str, Any]:
    """渲染账号在开关上的决策：render_featflag(account=1, flag=...)。"""
    account = args[0] if args else 0
    flag = args[1] if len(args) > 1 and isinstance(args[1], str) else "new_checkout"
    return _runtime().render(account, flag)


def validate_featflag(*args: Any) -> dict[str, Any]:
    """校验配置信封 / 配置 dict；无参数时用白名单内的合法样例自检。"""
    runtime = _runtime()
    if args:
        return runtime.validate(args[0])
    sample = Envelope(type=CONFIG, payload=dict(DEFAULT_FLAGS),
                      origin=DEFAULT_PARENT_ORIGIN)
    return runtime.validate(sample)


def metrics_featflag(*args: Any) -> dict[str, int]:
    """返回运行时指标快照。"""
    return _runtime().metrics_snapshot()


def audit_featflag(*args: Any) -> list[dict[str, Any]]:
    """返回最近的审计事件。"""
    return _runtime().audit_tail(args[0] if args else 10)


def fallback_featflag(*args: Any) -> dict[str, Any]:
    """安全兜底决策（一律关闭 + 兜底版本）。"""
    return _runtime().fallback(args[0] if args else None)


def determinism_featflag(*args: Any) -> dict[str, Any]:
    """确定性自检：多轮渲染结果一致、稳定桶不变。"""
    account = args[0] if args else 0
    rounds = args[1] if len(args) > 1 else 5
    return _runtime().determinism_check(account, rounds=rounds)


def replay_featflag(*args: Any) -> dict[str, Any]:
    """重放历史配置快照；契约以 fn(1) 调用时重放索引 1（存在初始+本次快照）。"""
    runtime = _runtime()
    runtime.apply_update()  # 确保至少有一个新快照可回放
    index = args[0] if args else -1
    return runtime.replay(index)
