"""``full.embed`` 六项修复的行为测试。

测试分组与题面六条修复方针一一对应：

1. TestHandshake        握手按就绪确认（READY / ACK / 缓存补发 / 超时重发 / 幂等）
2. TestOriginWhitelist  来源按白名单校验（归一化 / 通配 / 双向拒收 / source 语义）
3. TestCoalescing       消息按最新覆盖（邮箱合并 / FIFO 控制消息 / LatestApplier / 旧序号防护）
4. TestHeightReport     高度按变更上报（阈值去抖 / 布局无双滚动条）
5. TestSession          登录态按独立会话（Cookie 拦截 / 分区隔离 / AUTH_STATE 同步）
6. TestRouteChange      路由按变化通知（change-only / 驱动高度重测）
7. TestEndToEnd         六修复协同的完整生命周期
"""

from __future__ import annotations

import pytest

from full.embed import (
    AUTH_STATE,
    CONFIG,
    CONFIG_ACK,
    HEIGHT_UPDATE,
    ROUTE_CHANGE,
    READY,
    Connection,
    CookieGate,
    EmbedBus,
    EmbedFrame,
    Envelope,
    HeightTracker,
    IframeLayout,
    LatestApplier,
    OriginWhitelist,
    ParentFrame,
    PartitionedSession,
    Router,
    connect,
    normalize_origin,
)

PARENT = "https://parent.example.com"
CHILD = "https://embed.example.com"
EVIL = "https://evil.example.net"
OTHER = "https://other.example.org"


def ready_conn(**kwargs) -> Connection:
    """建立连接并完成 mount + READY 握手，泵一拍让 READY 被父页处理。"""
    conn = connect(PARENT, CHILD, **kwargs)
    conn.child.mount()
    conn.child.emit_ready()
    conn.pump(1)
    return conn


# ---------------------------------------------------------------------------
# 修复 1：握手按就绪确认
# ---------------------------------------------------------------------------

class TestHandshake:
    def test_physical_message_before_mount_is_lost(self):
        conn = connect(PARENT, CHILD, default_config={"theme": "default"})
        parent, child, bus = conn.parent, conn.child, conn.bus

        # 未挂载时直接 post 的物理消息会被总线丢弃（缺陷环境的丢失来源）。
        env = parent.post(child, CONFIG, {"theme": "premature"})
        assert len(bus.lost) == 1
        assert bus.lost[0] is env
        assert child.config == {"theme": "default"}

    def test_send_config_caches_until_ready_then_flushes_with_ack(self):
        conn = connect(PARENT, CHILD, default_config={"theme": "default"})
        parent, child = conn.parent, conn.child

        seq = parent.send_config({"theme": "dark"})
        assert parent.child_ready is False
        assert parent.pending_config == {"theme": "dark"}
        assert parent.pending_config_seq == seq
        assert child.config == {"theme": "default"}  # 内页仍是默认配置

        child.mount()
        child.emit_ready()
        conn.pump(2)

        assert parent.child_ready is True
        assert child.config == {"theme": "dark"}
        assert child.config_seq == seq
        assert parent.applied_config_seq == seq
        assert parent.pending_config is None  # ACK 后缓存清理

    def test_config_before_ready_keeps_only_latest(self):
        conn = connect(PARENT, CHILD)
        parent = conn.parent
        parent.send_config({"theme": "a"})
        seq_b = parent.send_config({"theme": "b"})
        assert parent.pending_config == {"theme": "b"}
        assert parent.pending_config_seq == seq_b
        # 就绪补发的是最后一次配置。
        conn.child.mount()
        conn.child.emit_ready()
        conn.pump(2)
        assert conn.child.config == {"theme": "b"}
        assert conn.child.config_seq == seq_b

    def test_retransmit_until_ack_with_dropped_first_ack(self):
        # 用总线丢弃第一条 CONFIG_ACK，模拟 ACK 丢失。
        ack_drops = {"n": 0}

        def drop(env: Envelope) -> bool:
            if env.type == CONFIG_ACK and ack_drops["n"] == 0:
                ack_drops["n"] += 1
                return True
            return False

        conn = ready_conn(drop_predicate=drop)
        parent, child = conn.parent, conn.child

        seq = parent.send_config({"theme": "dark"})
        # 第 1 拍：子页应用配置并回 ACK（被丢弃）；父页重发计时 +1。
        conn.pump(1)
        assert child.config == {"theme": "dark"}
        assert len(conn.bus.dropped) == 1

        # 再推进两拍：父页在第 3 拍达到 RETRANSMIT_TICKS 重发同一序号。
        conn.pump(2)
        config_sends = [e for e in parent.sent if e.type == CONFIG]
        assert len(config_sends) == 2
        assert all(e.config_seq == seq for e in config_sends)

        # 重发触发的第二次 ACK 正常到达，父页清理待确认状态。
        conn.pump(1)
        assert parent.pending_config is None
        assert parent.applied_config_seq == seq
        acks = [e for e in child.sent if e.type == CONFIG_ACK]
        assert all(e.config_seq == seq for e in acks)
        assert len(acks) == 2  # 首次 + 重发各一次 ACK

    def test_duplicate_config_is_idempotent_but_reacks(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child
        seq = parent.send_config({"theme": "dark"})
        conn.pump(2)
        assert child.config_seq == seq

        # 父页重发同一序号配置：内页不重复应用，但必须再次 ACK。
        parent.post(child, CONFIG, {"theme": "dark"}, config_seq=seq)
        conn.pump(2)

        acks = [e for e in child.sent if e.type == CONFIG_ACK]
        assert all(e.config_seq == seq for e in acks)
        assert len(acks) == 2
        assert child.config == {"theme": "dark"}
        assert child.config_seq == seq

    def test_ready_is_idempotent_handshake_state(self):
        conn = connect(PARENT, CHILD)
        conn.child.mount()
        conn.child.emit_ready()
        conn.child.emit_ready()  # 重复 READY 不报错
        conn.pump(2)
        assert conn.parent.child_ready is True


# ---------------------------------------------------------------------------
# 修复 2：来源按白名单校验
# ---------------------------------------------------------------------------

class TestOriginWhitelist:
    def test_normalize_strips_default_ports_and_path(self):
        assert normalize_origin("https://embed.example.com:443/path") == CHILD
        assert normalize_origin("http://embed.example.com:80") == \
            "http://embed.example.com"
        assert normalize_origin("embed.example.com") == CHILD
        assert normalize_origin("HTTPS://Embed.Example.COM:443/") == CHILD

    @pytest.mark.parametrize("bad", ["", None, "not a url???", "://no-host"])
    def test_normalize_rejects_garbage(self, bad):
        assert normalize_origin(bad) == ""

    def test_exact_and_scheme_wildcard(self):
        wl = OriginWhitelist([CHILD, "https://*"])
        assert wl.allows(CHILD)
        assert wl.allows("https://other.example.org")
        assert wl.allows("https://any.host:8443")
        assert not wl.allows("http://other.example.org")  # 不跨 scheme
        assert not wl.allows("")
        assert "https://*" in wl.as_list()
        # scheme 通配是显式放宽：同一 scheme 的 EVIL 也会被通配覆盖；
        # 严格白名单（生产默认）只放行列明的精确来源。
        strict = OriginWhitelist([CHILD])
        assert strict.allows(CHILD)
        assert not strict.allows(EVIL)
        assert not strict.allows("https://other.example.org")

    def test_exact_port_is_significant(self):
        wl = OriginWhitelist(["https://embed.example.com:8443"])
        assert wl.allows("https://embed.example.com:8443")
        assert not wl.allows("https://embed.example.com")  # 443 != 8443

    def test_child_rejects_injection_from_non_whitelisted_origin(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child

        evil_env = Envelope(
            type=CONFIG, payload={"theme": "evil"}, origin=EVIL,
            source="evil", target="embed", seq=1,
        )
        assert child.receive(evil_env) is False
        assert child.rejected == [evil_env]
        child.deliver()  # 邮箱里没有这条消息
        assert child.config == child.default_config  # 指令未被注入

    def test_parent_rejects_untrusted_child_messages(self):
        conn = ready_conn()
        parent = conn.parent
        evil_env = Envelope(
            type=HEIGHT_UPDATE, payload=9999, origin=EVIL,
            source="evil", target="parent", seq=1,
        )
        assert parent.receive(evil_env) is False
        parent.deliver()
        assert parent.iframe_height is None
        assert parent.rejected == [evil_env]

    def test_bus_delivery_still_runs_whitelist(self):
        # 经由总线投递的恶意消息同样在 Frame.receive 被拦。
        conn = ready_conn()
        evil = Envelope(CONFIG, {"x": 1}, origin=EVIL, source="evil",
                        target="embed", seq=1)
        conn.bus.deliver(evil, conn.child)
        assert conn.child.rejected and conn.child.config == conn.child.default_config


# ---------------------------------------------------------------------------
# 修复 3：消息按最新覆盖
# ---------------------------------------------------------------------------

class TestCoalescing:
    def test_burst_of_height_messages_keeps_only_latest_in_mailbox(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child

        for height in (100, 140, 180, 220):
            child.post(parent, HEIGHT_UPDATE, height)
        assert len(parent.mailbox) == 1  # 同类型在邮箱槽位中被覆盖
        parent.deliver()
        assert parent.iframe_height == 220  # 最终尺寸等于实际，不落后

    def test_mixed_burst_each_type_keeps_latest(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child
        for h in (10, 20, 30):
            child.post(parent, HEIGHT_UPDATE, h)
        for route in ("/a", "/b", "/c"):
            child.post(parent, ROUTE_CHANGE, route)
        assert len(parent.mailbox) == 2
        parent.deliver()
        assert parent.iframe_height == 30
        assert parent.child_route == "/c"

    def test_control_messages_remain_fifo(self):
        conn = ready_conn()
        parent = conn.parent
        seq1 = parent.send_config({"theme": "a"})
        seq2 = parent.send_config({"theme": "b"})
        # 两个 ACK 都是 FIFO 控制消息，不得合并。
        child = conn.child
        child.post(parent, CONFIG_ACK, None, config_seq=seq1)
        child.post(parent, CONFIG_ACK, None, config_seq=seq2)
        drained = parent.mailbox.drain()
        ack_seqs = [e.config_seq for e in drained if e.type == CONFIG_ACK]
        assert ack_seqs == [seq1, seq2]

    def test_stale_config_sequence_does_not_roll_back(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child
        parent.send_config({"theme": "new"})
        conn.pump(2)
        applied_seq = child.config_seq
        assert child.config == {"theme": "new"}

        stale = Envelope(
            type=CONFIG, payload={"theme": "old"}, origin=PARENT,
            source="parent", target="embed", seq=applied_seq - 1,
            config_seq=applied_seq - 1,
        )
        assert child.receive(stale) is True  # 来源合法，入箱
        child.deliver()  # 序号防护：旧版本忽略
        assert child.config == {"theme": "new"}
        assert child.config_seq == applied_seq

    def test_latest_applier_never_executes_stale_values(self):
        applied: list[int] = []
        applier = LatestApplier(applied.append)
        # 模拟一帧内积压的 23 次尺寸更新（旧实现会逐个执行）。
        for size in range(100, 123):
            applier.put(size)
        assert applier.overwritten == 22
        assert applier.flush() == 122
        assert applied == [122]
        assert applier.flush() is None  # 无待处理时不空跑

    def test_latest_applier_tick_semantics(self):
        """每个事件循环节拍 flush 一次：节拍内爆发合并，节拍间顺序推进。"""
        seen: list[int] = []
        applier = LatestApplier(seen.append)
        applier.put(1); applier.put(2); applier.flush_all()
        applier.put(3); applier.flush_all()
        assert seen == [2, 3]


# ---------------------------------------------------------------------------
# 修复 4：高度按变更上报 + 双滚动条
# ---------------------------------------------------------------------------

class TestHeightReport:
    def test_tracker_reports_first_and_significant_changes_only(self):
        tracker = HeightTracker(epsilon=1)
        assert tracker.observe(600) == 600   # 首次必报
        assert tracker.observe(600) is None  # 相同
        assert tracker.observe(601) is None  # 抖动阈值内（差值 1，不 > epsilon）
        assert tracker.observe(602) == 602  # 超过阈值
        assert tracker.reports == [600, 602]

    def test_report_only_on_change_end_to_end(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child
        child.observe_height(600)
        child.observe_height(600)
        child.observe_height(601)
        child.observe_height(720)
        conn.pump(2)

        heights = [e.payload for e in child.sent if e.type == HEIGHT_UPDATE]
        assert heights == [600, 720]
        assert parent.iframe_height == 720

    def test_layout_model_single_scroll_surface_after_sync(self):
        layout = IframeLayout(parent_viewport_height=800)
        layout.content_height = 900
        # 修复前：iframe 高度停在 500 且允许滚动 -> 双滚动条风险。
        layout.sync_height(500)
        assert layout.double_scrollbar is True
        assert layout.scroll_surfaces() == 2
        # 修复后：高度同步为内容高度，iframe 不自行滚动。
        layout.iframe_scrolling = "no"
        layout.sync_height(900)
        assert layout.inner_overflow is False
        assert layout.double_scrollbar is False
        assert layout.scroll_surfaces() == 1

    def test_no_double_scrollbar_after_route_change(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child
        child.observe_height(500)
        conn.pump(2)
        assert parent.iframe_height == 500

        child.navigate("/detail")
        child.remeasure(900)
        conn.pump(2)
        assert parent.iframe_height == 900
        assert parent.layout.double_scrollbar is False
        assert parent.remeasure_requested == 1


# ---------------------------------------------------------------------------
# 修复 5：登录态按独立会话
# ---------------------------------------------------------------------------

class TestPartitionedSession:
    def test_cookie_gate_blocks_third_party_cookie(self):
        gate = CookieGate(third_party_blocked=True)
        assert gate.set_cookie(CHILD, "session", "t", third_party=True) is False
        assert gate.get_cookie(CHILD, "session") is None
        assert len(gate.blocked_writes) == 1
        # 第一方上下文 / 策略放开时可写。
        assert gate.set_cookie(CHILD, "session", "t", third_party=False) is True

    def test_partitioned_session_isolates_partitions(self):
        session = PartitionedSession()
        session.login(PARENT, "t-parent")
        session.login(CHILD, "t-child")
        session.login("https://other.example.org", "t-other")
        assert session.token(PARENT) == "t-parent"
        assert session.token(CHILD) == "t-child"
        assert session.is_authenticated("https://unknown.example.net") is False
        assert set(session.partitions()) == {PARENT, CHILD, "https://other.example.org"}
        session.logout(CHILD)
        assert session.is_authenticated(CHILD) is False
        assert session.is_authenticated(PARENT) is True

    def test_cookie_blocked_login_uses_partitioned_session_and_syncs(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child
        assert child.session.cookie_gate.third_party_blocked is True

        info = child.login("token-abc")
        assert info["cookie_written"] is False       # 跨域 Cookie 被拦截
        assert info["partitioned_session"] is True    # 独立分区会话保住登录态
        conn.pump(2)

        assert child.authenticated is True
        assert child.session.token(child.partition) == "token-abc"
        assert parent.child_authenticated is True
        assert parent.auth_events == [True]

        child.logout()
        conn.pump(2)
        assert child.authenticated is False
        assert parent.child_authenticated is False
        assert parent.auth_events == [True, False]

    def test_parent_does_not_trust_residual_cookie_before_auth_state(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child
        # 没有任何 AUTH_STATE 前，父页登录指示保持未知，
        # 不会因自身 Cookie 残留而误显示“已登录”。
        assert parent.child_authenticated is None

        child.login("token-x")
        conn.pump(2)
        assert parent.child_authenticated is True

        # 内页分区会话被清空后显式同步登出：父页必须翻转为未登录。
        child.session.logout(child.partition)
        child._sync_auth_state(False)
        conn.pump(2)
        assert parent.child_authenticated is False


# ---------------------------------------------------------------------------
# 修复 6：路由按变化通知
# ---------------------------------------------------------------------------

class TestRouteChange:
    def test_router_notifies_only_on_real_change(self):
        events: list[tuple[str, str]] = []
        router = Router("/")
        router.subscribe(lambda new, old: events.append((new, old)))
        assert router.navigate("/detail") is True
        assert router.navigate("/detail") is False
        assert router.navigate("/detail") is False
        assert router.navigate("/detail/sub") is True
        assert events == [("/detail", "/"), ("/detail/sub", "/detail")]
        assert router.history == ["/", "/detail", "/detail/sub"]

    def test_notify_only_when_route_actually_changes_over_wire(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child
        assert child.navigate("/detail") is True
        assert child.navigate("/detail") is False
        assert child.navigate("/detail/sub") is True
        conn.pump(2)

        routes = [e.payload for e in child.sent if e.type == ROUTE_CHANGE]
        assert routes == ["/detail", "/detail/sub"]
        assert parent.child_route == "/detail/sub"

    def test_route_change_drives_height_recheck_without_redundant_report(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child
        child.observe_height(400)
        conn.pump(2)

        child.navigate("/long-page")
        conn.pump(1)
        assert parent.remeasure_requested == 1
        # 新路由页面高度与旧页面相同：不产生冗余高度消息。
        child.remeasure(400)
        conn.pump(2)
        heights = [e.payload for e in child.sent if e.type == HEIGHT_UPDATE]
        assert heights == [400]
        assert parent.iframe_height == 400

    def test_route_change_with_grown_content_updates_parent_height(self):
        conn = ready_conn()
        parent, child = conn.parent, conn.child
        child.navigate("/feed")
        child.remeasure(1200)
        conn.pump(2)
        assert parent.child_route == "/feed"
        assert parent.iframe_height == 1200
        assert not parent.layout.double_scrollbar


# ---------------------------------------------------------------------------
# 端到端：六修复协同
# ---------------------------------------------------------------------------

class TestEndToEnd:
    def test_full_lifecycle(self):
        conn = connect(PARENT, CHILD, default_config={"theme": "default"})
        parent, child, bus = conn.parent, conn.child, conn.bus

        # 修复 1：挂载前的裸消息丢失；走 send_config 则缓存等待握手。
        parent.post(child, CONFIG, {"theme": "premature"})
        assert len(bus.lost) == 1
        seq = parent.send_config({"theme": "dark", "flags": {"beta": True}})

        child.mount()
        child.emit_ready()
        conn.pump(3)
        assert child.config["theme"] == "dark"
        assert child.config["flags"] == {"beta": True}
        assert parent.applied_config_seq == seq

        # 修复 3 + 4：高频尺寸爆发（最新覆盖）+ 变更上报。
        for h in (300, 320, 340, 560):
            child.observe_height(h)
        # 修复 6：路由变化并触发新高度。
        child.navigate("/feed")
        child.remeasure(800)
        # 修复 5：独立会话登录同步。
        child.login("session-token")
        conn.pump(3)

        assert parent.iframe_height == 800
        assert parent.child_route == "/feed"
        assert parent.child_authenticated is True
        assert not parent.layout.double_scrollbar

        # 修复 2：非白名单来源的三类注入全部拒收，状态不被污染。
        for msg_type, payload in (
            (CONFIG, {"theme": "evil"}),
            (AUTH_STATE, True),
            (HEIGHT_UPDATE, 1),
            (ROUTE_CHANGE, "/evil"),
        ):
            env = Envelope(type=msg_type, payload=payload, origin=EVIL,
                           source="evil", target="parent", seq=99)
            assert parent.receive(env) is False
        assert len(parent.rejected) == 4
        assert child.config["theme"] == "dark"
        assert parent.iframe_height == 800
        assert parent.child_route == "/feed"
        assert parent.child_authenticated is True

    def test_demo_runs_and_passes(self, capsys):
        from full.embed import demo

        assert demo() is True
        out = capsys.readouterr().out
        assert "全部六条修复演示通过" in out


# ---------------------------------------------------------------------------
# 装配与类型契约
# ---------------------------------------------------------------------------

class TestWiring:
    def test_connect_bidirectional_whitelist(self):
        conn = connect()
        assert conn.parent.origin == PARENT
        assert conn.child.origin == CHILD
        assert conn.parent.whitelist.allows(CHILD)
        assert conn.child.whitelist.allows(PARENT)
        assert not conn.parent.whitelist.allows(EVIL)
        assert not conn.child.whitelist.allows(EVIL)
        assert conn.bus.parent is conn.parent
        assert conn.bus.child is conn.child

    def test_envelope_dict_roundtrip(self):
        env = Envelope(READY, {"route": "/"}, origin=PARENT, seq=7)
        data = env.to_dict()
        assert data["type"] == READY and data["seq"] == 7
        assert Envelope(**data).to_dict() == data

    def test_pump_until_settled_returns_quickly(self):
        conn = ready_conn()
        seq = conn.parent.send_config({"theme": "x"})
        ticks = conn.pump_until_settled()
        assert ticks <= 4
        assert conn.parent.pending_config is None
        assert conn.child.config_seq == seq
