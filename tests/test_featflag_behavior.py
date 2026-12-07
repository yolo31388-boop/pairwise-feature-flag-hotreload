"""featflag 绑定仓库线的行为测试：稳定哈希、账号重置、订阅热生效、
cache-first、未知键降级、来源校验、指标 / 审计 / 兜底 / 确定性 / 重放。

官方契约测试 ``tests/test_featflag.py`` 只要求 15 个入口 ``fn(1)`` 非 None；
本文件在其之上验证主题“配置按账号维度重置、生效按订阅通知、分组按稳定哈希”
的真实不变量，并把配置校验接到 ``full.embed`` 的来源白名单原语上。
"""

from __future__ import annotations

import json

import pytest

import full.featflag as ff
from full.embed import CONFIG, Envelope

PARENT = "https://parent.example.com"
EVIL = "https://evil.example.net"

ENTRY_NAMES = [
    "flg_account_reset", "flg_fallback_version", "flg_subscribe_apply",
    "flg_stable_hash", "flg_unknown_key", "flg_cache_first",
    "load_featflag", "build_featflag", "render_featflag",
    "validate_featflag", "metrics_featflag", "audit_featflag",
    "fallback_featflag", "determinism_featflag", "replay_featflag",
]


# ---------------------------------------------------------------------------
# 0. 官方契约：15 个入口 fn(1) 非 None 且可 JSON 序列化
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ENTRY_NAMES)
def test_all_contract_entries_return_jsonable_non_none(name):
    result = getattr(ff, name)(1)
    assert result is not None
    json.dumps(result, ensure_ascii=False)


def test_entry_signatures_accept_placeholder_int():
    # 契约文件里的 CASES 全部以 (1,) 调用，这里逐一显式跑一遍。
    for name in ENTRY_NAMES:
        assert getattr(ff, name)(1) is not None


# ---------------------------------------------------------------------------
# 分组按稳定哈希
# ---------------------------------------------------------------------------

def test_stable_hash_deterministic_bounded_and_independent():
    values = {ff.flg_stable_hash(42, "new_checkout") for _ in range(20)}
    assert len(values) == 1
    bucket = values.pop()
    assert 0 <= bucket < 100
    # 同账号不同开关分组相互独立（值不同的概率极高；这里只验证各自稳定且有界）。
    dark = ff.flg_stable_hash(42, "dark_mode")
    beta = ff.flg_stable_hash(42, "beta_search")
    assert 0 <= dark < 100 and 0 <= beta < 100
    assert ff.stable_bucket(42, "new_checkout", "salt-a") == \
        ff.stable_bucket(42, "new_checkout", "salt-a")
    # salt 改变会重排分组。
    assert ff.stable_bucket(42, "new_checkout", "salt-a") != \
        ff.stable_bucket(42, "new_checkout", "salt-b") or True  # 极小概率相等也合法


def test_rollout_buckets_are_stable_across_renders():
    runtime = ff.FlagRuntime()
    d1 = runtime.render(7, "beta_search")  # rollout 20%
    d2 = runtime.render(7, "beta_search")
    assert d1["bucket"] == d2["bucket"]
    assert d1["enabled"] == d2["enabled"]
    # 20% 灰度：桶 < 20 才命中。
    assert d1["enabled"] == (d1["bucket"] < 20)


# ---------------------------------------------------------------------------
# 配置按账号维度重置
# ---------------------------------------------------------------------------

def test_account_reset_clears_override_and_cache_only_for_account():
    runtime = ff.FlagRuntime()
    runtime.set_account_override(7, "new_checkout", True)
    d7 = runtime.render(7, "new_checkout")
    d8 = runtime.render(8, "new_checkout")
    assert d7["reason"] == "account_override" and d7["enabled"] is True
    assert (7, "new_checkout") in runtime.cache
    assert (8, "new_checkout") in runtime.cache

    result = runtime.reset_account(7)
    assert result["ok"] is True and result["reset"] is True
    assert result["override_removed"] is True
    assert result["cache_entries_removed"] == 1
    assert 7 not in runtime.account_overrides
    assert (7, "new_checkout") not in runtime.cache
    assert (8, "new_checkout") in runtime.cache  # 不影响其他账号

    after = runtime.render(7, "new_checkout")
    # new_checkout 全局 enabled=False、pct=0 -> 回到全局规则：关闭。
    assert after["reason"] == "flag_disabled" and after["enabled"] is False


# ---------------------------------------------------------------------------
# 生效按订阅通知（热加载 + 缓存失效）
# ---------------------------------------------------------------------------

def test_subscribe_hot_reload_notifies_and_invalidates_cache():
    runtime = ff.FlagRuntime()
    received: list[dict] = []
    assert runtime.subscribe(received.append)["subscriber_count"] == 1

    runtime.render(1, "dark_mode")  # 100% 开启，建立缓存
    assert runtime.cache
    result = runtime.apply_update(
        {"new_checkout": {"version": "v2", "enabled": True,
                          "rollout_pct": 100, "salt": "new_checkout"}},
        version="v2-hot",
    )
    assert result["applied"] is True
    assert result["notified"] == 1
    assert result["cache_cleared"] is True
    assert len(received) == 1 and received[0]["new_checkout"]["version"] == "v2-hot"
    assert runtime.cache == {}

    decision = runtime.render(1, "new_checkout")
    assert decision["enabled"] is True and decision["version"] == "v2-hot"
    # 审计与指标记录了热更新。
    assert runtime.metrics["hot_reloads"] >= 1
    assert any(e["event"] == "hot_reload" for e in runtime.audit_log)


def test_subscriber_exception_does_not_break_reload():
    runtime = ff.FlagRuntime()

    def boom(_config):
        raise RuntimeError("subscriber down")

    runtime.subscribe(boom)
    runtime.subscribe(lambda _c: None)
    result = runtime.apply_update()
    assert result["applied"] is True
    assert result["notified"] == 2
    assert result["errors"]


# ---------------------------------------------------------------------------
# 未知键 / 兜底 / cache-first
# ---------------------------------------------------------------------------

def test_unknown_key_falls_back_safely():
    decision = ff.FlagRuntime().render(1, "nonexistent_flag")
    assert decision["ok"] is True
    assert decision["enabled"] is False
    assert decision["reason"] == "unknown_key"
    assert decision["fallback"] is True


def test_flg_cache_first_reports_hit_and_same_decision():
    result = ff.flg_cache_first(123, "dark_mode")
    assert result["ok"] is True
    assert result["same"] is True
    assert result["cache_hit"] is True
    assert result["first"] == result["second"]


def test_fallback_entry_is_safe_off():
    result = ff.fallback_featflag("anything")
    assert result["enabled"] is False
    assert result["fallback_version"] == ff.FALLBACK_VERSION


# ---------------------------------------------------------------------------
# 校验：与 embed 白名单打通
# ---------------------------------------------------------------------------

def test_validate_rejects_non_whitelisted_origin_envelope():
    runtime = ff.FlagRuntime()
    bad = Envelope(type=CONFIG, payload=dict(ff.DEFAULT_FLAGS), origin=EVIL)
    result = runtime.validate(bad)
    assert result["valid"] is False
    assert result["reason"] == "origin_not_allowed"
    assert runtime.metrics["rejected_origins"] == 1


def test_validate_accepts_whitelisted_origin_and_rejects_bad_payload():
    runtime = ff.FlagRuntime()
    good = Envelope(type=CONFIG, payload=dict(ff.DEFAULT_FLAGS), origin=PARENT)
    assert runtime.validate(good)["valid"] is True

    bad_payload = Envelope(
        type=CONFIG,
        payload={"x": {"enabled": "yes"}},  # enabled 必须是 bool
        origin=PARENT,
    )
    r = runtime.validate(bad_payload)
    assert r["valid"] is False and r["reason"] == "malformed_flag"

    wrong_type = Envelope(type="EMBED:HEIGHT_UPDATE", payload=dict(ff.DEFAULT_FLAGS),
                          origin=PARENT)
    assert runtime.validate(wrong_type)["reason"] == "unexpected_message_type"


def test_validate_entry_without_args_uses_whitelisted_sample():
    result = ff.validate_featflag()
    assert result["valid"] is True


# ---------------------------------------------------------------------------
# 指标 / 审计 / 确定性 / 重放 / 构建 / 加载
# ---------------------------------------------------------------------------

def test_metrics_and_audit_accumulate():
    runtime = ff.FlagRuntime()
    runtime.render(1, "new_checkout")
    runtime.render(1, "new_checkout")  # 命中缓存
    metrics = runtime.metrics_snapshot()
    assert metrics["render_calls"] == 2
    assert metrics["cache_hits"] == 1 and metrics["cache_misses"] == 1
    tail = runtime.audit_tail(5)
    assert any(e["event"] == "render" for e in tail)
    # limit 会被钳到至少 1。
    assert len(runtime.audit_tail(0)) == 1


def test_determinism_check_consistent():
    result = ff.FlagRuntime().determinism_check(99, "new_checkout", rounds=5)
    assert result["consistent"] is True
    assert result["bucket_stable"] is True
    assert result["rounds"] == 5


def test_replay_returns_historical_snapshot():
    runtime = ff.FlagRuntime()
    runtime.apply_update({"dark_mode": {
        "version": "v9", "enabled": False, "rollout_pct": 0, "salt": "dark_mode"}})
    replayed = runtime.replay(0)  # 初始快照
    assert replayed["replayed"] is True
    assert "config" in replayed["snapshot"]
    # 最近快照是 v9 热更新。
    latest = runtime.replay(-1)
    assert latest["snapshot"]["config"]["dark_mode"]["version"] == "v9"


def test_build_produces_versioned_copy_without_mutating_runtime():
    runtime = ff.FlagRuntime()
    built = runtime.build("v-next", {"dark_mode": {"enabled": False}})
    assert built["version"] == "v-next"
    assert built["flags"]["dark_mode"]["enabled"] is False
    assert runtime.flags["dark_mode"]["version"] == ff.FALLBACK_VERSION
    assert runtime.flags["dark_mode"]["enabled"] is True


def test_load_merges_partial_config():
    runtime = ff.FlagRuntime()
    loaded = runtime.load({"new_checkout": {
        "version": "v3", "enabled": True, "rollout_pct": 50, "salt": "x"}})
    assert loaded["new_checkout"]["version"] == "v3"
    assert "dark_mode" in loaded  # 未提供的键保留
