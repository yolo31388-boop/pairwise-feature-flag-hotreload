"""父子页面 postMessage 可靠通信通道 —— 六项缺陷修复的可执行协议模型。

题面描述的六个故障与本模块的修复方针一一对应：

1. **握手按就绪确认**
   嵌入页脚本加载、监听器注册完成后主动发 ``READY``；父页在收到 READY 前
   只把配置缓存在 ``pending_config``，绝不向尚未就绪的 iframe 裸发（裸发会
   被总线丢弃并计入 ``bus.lost``，复现“消息丢失、内页用默认配置”）。
   就绪后父页补发带单调序号的配置，内页应用后回 ``CONFIG_ACK``；
   ACK 丢失时父页按 tick 超时重发同一序号，内页按序号幂等处理。

2. **来源按白名单校验**
   :class:`OriginWhitelist` 支持精确来源与 ``scheme://*`` 通配，
   :func:`normalize_origin` 归一化默认端口与路径。收发双方在入箱前校验
   ``event.origin``（真实浏览器实现里还校验 ``event.source``），
   非白名单消息进入 ``rejected`` 审计，绝不触发任何指令。

3. **消息按最新覆盖**
   高频同类消息（尺寸等）在 :class:`Mailbox` 中按类型合并，只保留最新一帧；
   处理器侧另有 :class:`LatestApplier`，积压的旧值永远不会被执行，
   最终尺寸等于实际最新尺寸而不是落后于流。控制消息（READY/ACK）保持 FIFO。

4. **高度按变更上报**
   :class:`HeightTracker` 对观测高度做阈值去抖，只有实质变化才发
   ``HEIGHT_UPDATE``；父页据此把 iframe 高度同步为内容高度，
   配合 iframe 自身不滚动，消除内外双滚动条。

5. **登录态按独立会话**
   :class:`CookieGate` 显式建模跨域（第三方）Cookie 被浏览器拦截；
   登录态改存按 ``(顶层来源, 嵌入来源)`` 分区隔离的 :class:`PartitionedSession`，
   并通过 ``AUTH_STATE`` 把内页真实登录态显式同步给父页——
   父页登录指示只信该消息，不信自己这边残留的 Cookie。

6. **路由按变化通知**
   :class:`Router` 只在 path 真正变化时触发 ``ROUTE_CHANGE``；
   父页收到后标记 ``remeasure_requested``，内页在新路由内容渲染后重测高度，
   高度跟随路由更新，避免路由切换后高度陈旧导致双滚动条。

本模块是零第三方依赖的同步对象模型，用于在 pytest 中确定性验证协议不变量；
生产浏览器运行时的等价实现位于 ``web/embed-channel.js``，消息类型字符串与
语义保持一致。直接运行 ``python -m full.embed`` 可看到六条修复的端到端演示。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import urlparse
import re

_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:*]+$")

__all__ = [
    "READY", "CONFIG", "CONFIG_ACK", "HEIGHT_UPDATE", "ROUTE_CHANGE",
    "AUTH_STATE", "COALESCED_TYPES", "FIFO_TYPES", "RETRANSMIT_TICKS",
    "HEIGHT_EPSILON", "normalize_origin", "OriginWhitelist", "Envelope",
    "Mailbox", "LatestApplier", "CookieGate", "PartitionedSession",
    "Router", "HeightTracker", "IframeLayout", "EmbedBus", "Frame",
    "ParentFrame", "EmbedFrame", "Connection", "connect", "demo",
]

# ---------------------------------------------------------------------------
# 协议消息类型（字符串值与 web/embed-channel.js 完全一致）
# ---------------------------------------------------------------------------

READY = "EMBED:READY"
"""子页 -> 父页：加载完成、消息监听器已注册（就绪握手）。"""

CONFIG = "EMBED:CONFIG"
"""父页 -> 子页：下发 / 热更新配置，携带单调递增的 config_seq。"""

CONFIG_ACK = "EMBED:CONFIG_ACK"
"""子页 -> 父页：确认已应用某个 config_seq 的配置（重发时重复 ACK）。"""

HEIGHT_UPDATE = "EMBED:HEIGHT_UPDATE"
"""子页 -> 父页：内容高度发生实质变化。"""

ROUTE_CHANGE = "EMBED:ROUTE_CHANGE"
"""子页 -> 父页：内部路由路径发生变化。"""

AUTH_STATE = "EMBED:AUTH_STATE"
"""子页 -> 父页：独立分区会话的登录态显式同步。"""

#: 高频/状态类消息：同类型在邮箱中只保留最新一帧（最新覆盖）。
COALESCED_TYPES = frozenset({CONFIG, HEIGHT_UPDATE, AUTH_STATE, ROUTE_CHANGE})

#: 控制类消息：严格 FIFO，不合并（握手与确认不能丢、不能乱序覆盖）。
FIFO_TYPES = frozenset({READY, CONFIG_ACK})

#: 父页发出配置后，若一直没收到 ACK，每隔多少个 tick 重发一次。
RETRANSMIT_TICKS = 3

#: 高度变化不超过该像素数视为测量抖动，不上报。
HEIGHT_EPSILON = 1


# ---------------------------------------------------------------------------
# 修复 2：来源归一化与白名单
# ---------------------------------------------------------------------------

def normalize_origin(origin: Any) -> str:
    """把 origin 或任意 URL 归一化为 ``scheme://host[:port]``。

    - 去掉路径、查询、fragment；
    - 省略默认端口（http 80 / https 443），使 ``https://a.com`` 与
      ``https://a.com:443`` 归一结果相同；
    - 缺少 scheme 的裸域名按 ``https://`` 处理（与浏览器 origin 习惯一致）；
    - 无法解析时返回空串（白名单一律拒绝空来源）。
    """
    if not isinstance(origin, str) or not origin.strip():
        return ""
    text = origin.strip()
    if "://" not in text:
        text = f"https://{text}"
    try:
        parsed = urlparse(text)
    except ValueError:
        return ""
    if not parsed.scheme or not parsed.hostname:
        return ""
    host = parsed.hostname
    port = parsed.port
    # 拒绝含空白 / 非法字符的“主机名”（如 "https://not a url"），
    # 安全校验宁可误判也不能放行畸形来源。
    if not _HOST_RE.match(host):
        return ""
    if port is not None and not (
        (parsed.scheme == "https" and port == 443)
        or (parsed.scheme == "http" and port == 80)
    ):
        host = f"{host}:{port}"
    return f"{parsed.scheme}://{host}"


class OriginWhitelist:
    """来源白名单。

    条目形式：

    - 精确来源：``"https://embed.example.com"``（端口会被归一化）；
    - scheme 通配：``"https://*"`` 表示允许该 scheme 下任意主机/端口，
      但不会跨 scheme（``https://*`` 不匹配 ``http://...``）。
    """

    def __init__(self, allowed: Optional[list[str | tuple[str, ...]]] = None) -> None:
        self._exact: set[str] = set()
        self._schemes: set[str] = set()
        for item in allowed or []:
            # 容忍传入 ("https://*",) 之类的元组（测试/装配便利）。
            if isinstance(item, (tuple, list)):
                item = "".join(str(part) for part in item)
            norm = normalize_origin(item)
            if not norm:
                continue
            if norm.endswith("://*"):
                self._schemes.add(norm[: -len("://*")])
            else:
                self._exact.add(norm)

    def allows(self, origin: Any) -> bool:
        """判断给定 origin 是否在白名单内；空/非法来源一律拒绝。"""
        norm = normalize_origin(origin)
        if not norm:
            return False
        if norm in self._exact:
            return True
        scheme = norm.split("://", 1)[0]
        return scheme in self._schemes

    def as_list(self) -> list[str]:
        """返回规范化后的白名单条目（便于审计/展示）。"""
        return sorted(self._exact | {f"{scheme}://*" for scheme in self._schemes})

    def __contains__(self, origin: Any) -> bool:
        return self.allows(origin)


# ---------------------------------------------------------------------------
# 消息信封
# ---------------------------------------------------------------------------

@dataclass
class Envelope:
    """一条 postMessage 信封。

    ``seq`` 是发送方自己的单调递增序号（每条物理消息唯一）；
    ``config_seq`` 是配置版本号，CONFIG 与其 CONFIG_ACK/重发共用，
    用于幂等与陈旧序号防护。
    """

    type: str
    payload: Any = None
    origin: str = ""
    source: str = ""
    target: str = ""
    seq: int = 0
    config_seq: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "payload": self.payload,
            "origin": self.origin,
            "source": self.source,
            "target": self.target,
            "seq": self.seq,
            "config_seq": self.config_seq,
        }


# ---------------------------------------------------------------------------
# 修复 3：邮箱合并与“最新覆盖”执行器
# ---------------------------------------------------------------------------

class Mailbox:
    """目标帧的收件邮箱（模拟浏览器事件队列在对象模型里的对应物）。

    - FIFO_TYPES（READY/ACK）严格按到达顺序排队；
    - 其余类型按类型名槽位合并：同类型新消息覆盖尚未 drain 的旧消息，
      高频尺寸爆发不会在队列里积压一串过期值；
    - :meth:`drain` 先取控制消息，再按类型名稳定排序取状态消息。
    """

    def __init__(self) -> None:
        self._fifo: list[Envelope] = []
        self._latest: dict[str, Envelope] = {}

    def push(self, env: Envelope) -> None:
        if env.type in FIFO_TYPES:
            self._fifo.append(env)
        else:
            self._latest[env.type] = env

    def drain(self) -> list[Envelope]:
        messages = self._fifo
        self._fifo = []
        latest = self._latest
        self._latest = {}
        messages.extend(latest[t] for t in sorted(latest))
        return messages

    def pending_types(self) -> set[str]:
        return {env.type for env in self._fifo} | set(self._latest)

    def __len__(self) -> int:
        return len(self._fifo) + len(self._latest)


class _Unset:
    __slots__ = ()

    def __repr__(self) -> str:
        return "<UNSET>"


_UNSET = _Unset()


class LatestApplier:
    """处理器侧的最新值覆盖执行器（对应浏览器里 rAF 节流 + 只应用最后一帧）。

    典型故障：resize 事件高频到达，每个事件都排队执行一次昂贵的布局更新，
    队列越积越长，处理完时尺寸早已不是当前值。这里 :meth:`put` 只保留
    最新值并计数被覆盖的旧值，:meth:`flush` 只把最新值交给 ``apply``，
    因而无论爆发多少帧，一次 flush 后状态必然等于最新输入。
    """

    def __init__(self, apply: Callable[[Any], None]) -> None:
        self._apply = apply
        self._pending: Any = _UNSET
        self.applied: list[Any] = []
        self.overwritten = 0

    def put(self, value: Any) -> None:
        if self._pending is not _UNSET:
            self.overwritten += 1
        self._pending = value

    def has_pending(self) -> bool:
        return self._pending is not _UNSET

    def flush(self) -> Optional[Any]:
        if self._pending is _UNSET:
            return None
        value = self._pending
        self._pending = _UNSET
        self._apply(value)
        self.applied.append(value)
        return value

    def flush_all(self) -> list[Any]:
        """模拟每个事件循环节拍 flush 一次；返回本次实际应用的值。"""
        result = self.flush()
        return [] if result is None else [result]


# ---------------------------------------------------------------------------
# 修复 5：跨域 Cookie 拦截建模 + 分区独立会话
# ---------------------------------------------------------------------------

@dataclass
class CookieGate:
    """浏览器 Cookie 策略的极简模型。

    ``third_party_blocked=True`` 时，嵌入页向其自身域名写第三方上下文
    （父页面域名下的 iframe 属于第三方）Cookie 会被浏览器拒绝，
    返回 ``False`` 且不存储——这正是“跨域 Cookie 被拦截、内页登录态丢失”
    的物理来源。
    """

    third_party_blocked: bool = True
    jar: dict[tuple[str, str], str] = field(default_factory=dict)
    blocked_writes: list[dict[str, Any]] = field(default_factory=list)

    def set_cookie(self, domain: str, name: str, value: str,
                   third_party: bool = False) -> bool:
        if third_party and self.third_party_blocked:
            self.blocked_writes.append(
                {"domain": domain, "name": name, "value": value}
            )
            return False
        self.jar[(domain, name)] = value
        return True

    def get_cookie(self, domain: str, name: str) -> Optional[str]:
        return self.jar.get((domain, name))


class PartitionedSession:
    """按分区键隔离的独立会话存储（CHIPS / 分区 Cookie 的对象模型）。

    分区键通常是 ``(顶层页面来源, 嵌入页来源)``；本模型以嵌入来源作为
    分区键已足够表达“不同嵌入来源会话互不可见、同一嵌入来源登录态自持”。
    登录态不再依赖会被拦截的跨域 Cookie，而由内页自己的分区存储持有，
    并通过 AUTH_STATE 显式同步给父页。
    """

    def __init__(self) -> None:
        self._tokens: dict[str, str] = {}
        self.cookie_gate = CookieGate()

    def login(self, partition: str, token: str) -> str:
        self._tokens[partition] = token
        return token

    def logout(self, partition: str) -> None:
        self._tokens.pop(partition, None)

    def token(self, partition: str) -> Optional[str]:
        return self._tokens.get(partition)

    def is_authenticated(self, partition: str) -> bool:
        return self._tokens.get(partition) is not None

    def partitions(self) -> list[str]:
        return sorted(self._tokens)


# ---------------------------------------------------------------------------
# 修复 6：路由
# ---------------------------------------------------------------------------

class Router:
    """极简内部路由：只在路径真正变化时通知订阅者。"""

    def __init__(self, initial: str = "/") -> None:
        self.route = initial
        self.history: list[str] = [initial]
        self.listeners: list[Callable[[str, str], None]] = []

    def subscribe(self, listener: Callable[[str, str], None]) -> None:
        """订阅变化；回调签名 ``listener(new_path, old_path)``。"""
        self.listeners.append(listener)

    def navigate(self, path: str) -> bool:
        """切换路由；相同路径返回 ``False`` 且不触发任何通知。"""
        if path == self.route:
            return False
        old = self.route
        self.route = path
        self.history.append(path)
        for listener in list(self.listeners):
            listener(path, old)
        return True


# ---------------------------------------------------------------------------
# 修复 4：高度观测去重 + 布局（双滚动条）模型
# ---------------------------------------------------------------------------

class HeightTracker:
    """高度变化检测器：首次观测必报，之后只有超过 epsilon 的变化才上报。"""

    def __init__(self, epsilon: float = HEIGHT_EPSILON) -> None:
        self.epsilon = epsilon
        self.last_reported: Optional[int] = None
        self.observations: list[int] = []
        self.reports: list[int] = []

    def observe(self, height: int) -> Optional[int]:
        """记录一次测量；返回需要上报的新高度，无需上报时返回 ``None``。"""
        height = int(height)
        self.observations.append(height)
        if self.last_reported is None or abs(height - self.last_reported) > self.epsilon:
            self.last_reported = height
            self.reports.append(height)
            return height
        return None


@dataclass
class IframeLayout:
    """iframe 布局不变量模型。

    修复前父页 iframe 高度停留在旧值、小于内页内容高度，于是 iframe 内部
    出现滚动条、父页同时也在滚动 → 双滚动条。修复后父页把 iframe 高度
    同步为内容高度（并令 iframe 内容不自行滚动），滚动面只剩一个。
    """

    parent_viewport_height: int = 800
    content_height: int = 0
    iframe_height: Optional[int] = None
    # 原生 iframe 默认允许内部滚动；修复后父页自动撑高并置 scrolling="no"。
    iframe_scrolling: str = "yes"  # 等价于 <iframe scrolling="yes|auto|no">

    def sync_height(self, height: int) -> None:
        self.iframe_height = int(height)

    @property
    def inner_overflow(self) -> bool:
        """iframe 内部内容是否溢出（会产生内滚动条）。"""
        return self.iframe_height is not None and self.content_height > self.iframe_height

    @property
    def double_scrollbar(self) -> bool:
        """是否存在双滚动条风险：iframe 内部溢出且 iframe 允许滚动。"""
        return self.inner_overflow and self.iframe_scrolling == "yes"

    def scroll_surfaces(self) -> int:
        """修复后期望只有父页面一个滚动面（iframe 高度贴合内容）。"""
        surfaces = 1  # 父页面始终可能滚动
        if self.inner_overflow and self.iframe_scrolling == "yes":
            surfaces += 1
        return surfaces


# ---------------------------------------------------------------------------
# 总线与帧
# ---------------------------------------------------------------------------

class EmbedBus:
    """模拟浏览器 event loop 的消息总线。

    ``Frame.post`` 把信封交给总线，总线在投递瞬间做“物理可达性”判断：
    目标是尚未 ``mount`` 的内页时消息直接丢弃并计入 :attr:`lost`
    （复现修复前“内页没加载完消息就丢了”）。正常消息进入目标帧邮箱，
    由目标帧在自己的 tick 里 drain/处理。

    ``drop_predicate`` 供测试模拟 ACK 丢失等链路抖动。
    """

    def __init__(self, drop_predicate: Optional[Callable[[Envelope], bool]] = None) -> None:
        self.lost: list[Envelope] = []
        self.dropped: list[Envelope] = []
        self.drop_predicate = drop_predicate
        self.parent: Optional["ParentFrame"] = None
        self.child: Optional["EmbedFrame"] = None

    def deliver(self, env: Envelope, target: "Frame") -> None:
        if isinstance(target, EmbedFrame) and not target.mounted:
            self.lost.append(env)
            return
        if self.drop_predicate is not None and self.drop_predicate(env):
            self.dropped.append(env)
            return
        target.receive(env)

    def child_of(self, parent: "ParentFrame") -> Optional["EmbedFrame"]:
        return self.child if self.parent is parent else None

    def parent_of(self, child: "EmbedFrame") -> Optional["ParentFrame"]:
        return self.parent if self.child is child else None


class Frame:
    """父页 / 内页公共能力：来源白名单、邮箱、序号、发送与审计。"""

    def __init__(self, name: str, origin: str, whitelist: OriginWhitelist) -> None:
        self.name = name
        self.origin = normalize_origin(origin)
        self.whitelist = whitelist
        self.mailbox = Mailbox()
        self.sent: list[Envelope] = []
        self.rejected: list[Envelope] = []
        self.handlers: dict[str, Callable[[Envelope], None]] = {}
        self.bus: Optional[EmbedBus] = None
        self._seq = 0

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def on(self, msg_type: str, handler: Callable[[Envelope], None]) -> None:
        self.handlers[msg_type] = handler

    def receive(self, env: Envelope) -> bool:
        """入站第一关：来源白名单（修复 2）。拒收只审计、不入箱、不处理。"""
        if not self.whitelist.allows(env.origin):
            self.rejected.append(env)
            return False
        self.mailbox.push(env)
        return True

    def deliver(self) -> list[Envelope]:
        """处理邮箱中当前所有消息（邮箱层已完成最新合并）。"""
        processed: list[Envelope] = []
        for env in self.mailbox.drain():
            handler = self.handlers.get(env.type)
            if handler is not None:
                handler(env)
            processed.append(env)
        return processed

    def tick(self) -> None:
        """推进一拍：默认只投递邮箱；子类可追加超时/节拍逻辑。"""
        self.deliver()

    def post(self, target: "Frame", msg_type: str, payload: Any = None,
             config_seq: Optional[int] = None) -> Envelope:
        """构造并发送一条消息；物理投递由总线完成。"""
        env = Envelope(
            type=msg_type,
            payload=payload,
            origin=self.origin,
            source=self.name,
            target=target.name,
            seq=self.next_seq(),
            config_seq=config_seq,
        )
        self.sent.append(env)
        if self.bus is not None:
            self.bus.deliver(env, target)
        return env


# ---------------------------------------------------------------------------
# 父页面
# ---------------------------------------------------------------------------

class ParentFrame(Frame):
    """嵌入容器（父页面）侧通道状态机。"""

    def __init__(self, origin: str, allowed_child_origins: list[str]) -> None:
        super().__init__("parent", origin, OriginWhitelist(allowed_child_origins))
        # 修复 1：握手与配置缓存 / 重发。
        self.child_ready = False
        self.pending_config: Any = None
        self.pending_config_seq = 0
        self.applied_config_seq = 0
        self._ticks_since_send = 0
        self.config_send_count = 0
        # 修复 4：父页按高度上报设置 iframe 高度（自动撑高、禁止 iframe 内滚）。
        self.iframe_height: Optional[int] = None
        self.layout = IframeLayout(iframe_scrolling="no")
        # 修复 6：子页路由跟踪。
        self.child_route: Optional[str] = None
        self.remeasure_requested = 0
        # 修复 5：父页登录指示只接受子页 AUTH_STATE。
        self.child_authenticated: Optional[bool] = None
        self.auth_events: list[bool] = []
        self._wire_handlers()

    def _wire_handlers(self) -> None:
        self.on(READY, self._handle_ready)
        self.on(CONFIG_ACK, self._handle_config_ack)
        self.on(HEIGHT_UPDATE, self._handle_height)
        self.on(ROUTE_CHANGE, self._handle_route_change)
        self.on(AUTH_STATE, self._handle_auth_state)

    # -- 修复 1：握手按就绪确认 -------------------------------------------

    def send_config(self, config: dict[str, Any]) -> int:
        """下发或热更新配置，返回配置序号 ``config_seq``。

        子页未就绪：只缓存最新配置（连续调用以最后一次为准），不发送；
        子页已就绪：立即发送并等待 ACK，超时由 :meth:`tick` 重发。
        """
        seq = self.next_seq()
        self.pending_config = config
        self.pending_config_seq = seq
        self._ticks_since_send = 0
        if self.child_ready and self.bus is not None:
            child = self.bus.child_of(self)
            if child is not None:
                self._emit_config(child, config, seq)
        return seq

    def _emit_config(self, child: "EmbedFrame", config: Any, seq: int) -> None:
        self.post(child, CONFIG, config, config_seq=seq)
        self.config_send_count += 1

    def _handle_ready(self, env: Envelope) -> None:
        first_contact = not self.child_ready
        self.child_ready = True
        if isinstance(env.payload, dict) and "route" in env.payload:
            self.child_route = env.payload.get("route")
        # 就绪确认到达后补发缓存配置——此前发送不会丢失（因为根本没裸发）。
        if first_contact and self.pending_config is not None and self.bus is not None:
            child = self.bus.child_of(self)
            if child is not None:
                self._emit_config(child, self.pending_config, self.pending_config_seq)
                self._ticks_since_send = 0

    def _handle_config_ack(self, env: Envelope) -> None:
        seq = env.config_seq
        if seq is None:
            return
        # 只接受不旧于当前待确认版本的 ACK；重复 ACK 幂等。
        if seq >= self.pending_config_seq and self.pending_config is not None:
            self.applied_config_seq = seq
            self.pending_config = None
            self.pending_config_seq = 0
            self._ticks_since_send = 0
        elif seq > self.applied_config_seq:
            self.applied_config_seq = seq

    def tick(self) -> None:
        """event loop 一拍：先投递入站消息，再做未确认配置的超时重发。"""
        self.deliver()
        if self.child_ready and self.pending_config is not None and self.bus is not None:
            self._ticks_since_send += 1
            if self._ticks_since_send >= RETRANSMIT_TICKS:
                child = self.bus.child_of(self)
                if child is not None:
                    self._emit_config(child, self.pending_config,
                                      self.pending_config_seq)
                    self._ticks_since_send = 0

    # -- 修复 4 / 6 / 5 的入站处理 -----------------------------------------

    def _handle_height(self, env: Envelope) -> None:
        height = env.payload
        if isinstance(height, int) and not isinstance(height, bool) and height >= 0:
            self.iframe_height = height
            self.layout.content_height = height
            self.layout.sync_height(height)

    def _handle_route_change(self, env: Envelope) -> None:
        route = env.payload
        if route != self.child_route:
            self.child_route = route
            # 路由切换后内容高度可能变化：请求子页重测（计数便于断言）。
            self.remeasure_requested += 1

    def _handle_auth_state(self, env: Envelope) -> None:
        authenticated = bool(env.payload)
        self.child_authenticated = authenticated
        self.auth_events.append(authenticated)


# ---------------------------------------------------------------------------
# 嵌入页面（iframe 内页）
# ---------------------------------------------------------------------------

class EmbedFrame(Frame):
    """被嵌入的内页侧通道状态机。"""

    def __init__(self, origin: str, allowed_parent_origins: list[str],
                 default_config: Optional[dict[str, Any]] = None) -> None:
        super().__init__("embed", origin, OriginWhitelist(allowed_parent_origins))
        self.mounted = False
        self.ready_sent = False
        # 收到父页配置前始终使用默认配置（修复前会永久停留于此）。
        self.default_config = dict(default_config or {"theme": "default"})
        self.config: dict[str, Any] = dict(self.default_config)
        self.config_seq = 0
        # 修复 6：路由。
        self.router = Router("/")
        self.route = "/"
        self.router.subscribe(self._on_router_change)
        # 修复 4：高度观测 / 上报去重 / 布局。
        self.height_tracker = HeightTracker()
        self.layout = IframeLayout()
        # 修复 5：独立分区会话。
        self.session = PartitionedSession()
        self._wire_handlers()

    @property
    def partition(self) -> str:
        """分区键：以嵌入页自身来源标识该嵌入会话。"""
        return self.origin

    # -- 生命周期与握手（修复 1） -----------------------------------------

    def mount(self) -> None:
        """模拟 iframe 文档加载、脚本与监听器就绪（此时物理上可收消息）。"""
        self.mounted = True

    def emit_ready(self) -> Envelope:
        """内页加载完成且监听器注册完毕后发出 READY 就绪确认。"""
        if not self.mounted:
            raise RuntimeError("embed frame 尚未 mount，不能发出 READY")
        self.ready_sent = True
        if self.bus is not None:
            parent = self.bus.parent_of(self)
            if parent is not None:
                return self.post(parent, READY, {"route": self.route})
        return Envelope(type=READY, origin=self.origin)

    def _wire_handlers(self) -> None:
        self.on(CONFIG, self._handle_config)

    def _handle_config(self, env: Envelope) -> None:
        seq = env.config_seq or 0
        if seq and seq == self.config_seq:
            # 重发的同一版本：幂等，不重复应用，但必须再次 ACK 以止住父页重发。
            pass
        elif seq and seq < self.config_seq:
            # 迟到的旧序号配置：直接忽略，不回滚状态，也不必 ACK。
            return
        elif seq > self.config_seq:
            self.config = dict(env.payload if isinstance(env.payload, dict) else {})
            self.config_seq = seq
        else:
            # 序号缺失（0）的配置：首次仍可应用（兼容裸协议），但不推进序号。
            if self.config_seq == 0 and isinstance(env.payload, dict):
                self.config = dict(env.payload)
        if self.bus is not None:
            parent = self.bus.parent_of(self)
            if parent is not None:
                self.post(parent, CONFIG_ACK, None, config_seq=seq or self.config_seq)

    # -- 修复 4：高度按变更上报 --------------------------------------------

    def observe_height(self, height: int) -> Optional[int]:
        """观测内容高度；仅实质变化时产生 HEIGHT_UPDATE（经总线发往父页）。"""
        reported = self.height_tracker.observe(height)
        self.layout.content_height = int(height)
        if reported is not None:
            self._report_height(reported)
        return reported

    def _report_height(self, height: int) -> None:
        self.layout.sync_height(height)
        if self.bus is not None:
            parent = self.bus.parent_of(self)
            if parent is not None:
                self.post(parent, HEIGHT_UPDATE, height)

    def remeasure(self, height: int) -> Optional[int]:
        """路由切换 / 内容变更后重新测量高度（变化才上报）。"""
        return self.observe_height(height)

    # -- 修复 6：路由按变化通知 --------------------------------------------

    def navigate(self, path: str) -> bool:
        """切换内部路由；仅真正变化时由 Router 监听器发出 ROUTE_CHANGE。"""
        changed = self.router.navigate(path)
        if changed:
            self.route = path
        return changed

    def _on_router_change(self, new_path: str, old_path: str) -> None:
        if self.bus is not None:
            parent = self.bus.parent_of(self)
            if parent is not None:
                self.post(parent, ROUTE_CHANGE, new_path)

    # -- 修复 5：登录态按独立会话 ------------------------------------------

    def login(self, token: str, *, use_partitioned_session: bool = True) -> dict[str, Any]:
        """登录。

        跨域 Cookie 通道被拦截时（:attr:`CookieGate.third_party_blocked`），
        登录态写入按来源隔离的分区会话，并显式同步 AUTH_STATE 给父页。
        """
        cookie_ok = self.session.cookie_gate.set_cookie(
            self.partition, "session", token, third_party=True
        )
        if use_partitioned_session or not cookie_ok:
            self.session.login(self.partition, token)
        self._sync_auth_state(True)
        return {
            "cookie_written": cookie_ok,
            "partitioned_session": self.session.is_authenticated(self.partition),
            "partition": self.partition,
        }

    def logout(self) -> None:
        self.session.logout(self.partition)
        self.session.cookie_gate.jar.pop((self.partition, "session"), None)
        self._sync_auth_state(False)

    def _sync_auth_state(self, authenticated: bool) -> None:
        if self.bus is not None:
            parent = self.bus.parent_of(self)
            if parent is not None:
                self.post(parent, AUTH_STATE, authenticated)

    @property
    def authenticated(self) -> bool:
        return self.session.is_authenticated(self.partition)


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------

@dataclass
class Connection:
    """一对已配置双向白名单互信的父子连接。"""

    parent: ParentFrame
    child: EmbedFrame
    bus: EmbedBus

    def pump(self, ticks: int = 1) -> None:
        """推进 event loop 若干拍：每拍先父后子各投递一次并执行超时逻辑。"""
        for _ in range(max(1, int(ticks))):
            self.parent.tick()
            self.child.tick()

    def pump_until_settled(self, max_ticks: int = 12) -> int:
        """持续推进直到双方邮箱为空且无待确认配置，返回实际拍数。"""
        for tick in range(1, max_ticks + 1):
            self.pump(1)
            if (
                len(self.parent.mailbox) == 0
                and len(self.child.mailbox) == 0
                and self.parent.pending_config is None
            ):
                return tick
        return max_ticks


def connect(parent_origin: str = "https://parent.example.com",
            child_origin: str = "https://embed.example.com",
            default_config: Optional[dict[str, Any]] = None,
            drop_predicate: Optional[Callable[[Envelope], bool]] = None) -> Connection:
    """建立父子连接：双方各自把对方来源加入白名单（双向校验）。"""
    bus = EmbedBus(drop_predicate=drop_predicate)
    parent = ParentFrame(parent_origin, [child_origin])
    child = EmbedFrame(child_origin, [parent_origin], default_config=default_config)
    parent.bus = bus
    child.bus = bus
    bus.parent = parent
    bus.child = child
    return Connection(parent=parent, child=child, bus=bus)


# ---------------------------------------------------------------------------
# 端到端演示：python -m full.embed
# ---------------------------------------------------------------------------

def demo() -> bool:
    """按题面顺序走一遍六条修复，打印关键不变量；全部满足返回 True。"""
    pa = "https://parent.example.com"
    ch = "https://embed.example.com"
    evil = "https://evil.example.net"
    conn = connect(pa, ch, default_config={"theme": "default"})
    p, c, bus = conn.parent, conn.child, conn.bus
    ok = True

    def show(title: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and cond
        print(f"[{'PASS' if cond else 'FAIL'}] {title} {detail}")

    # 1. 握手：裸发在 mount 前丢失；send_config 缓存，READY 后补发并 ACK。
    p.post(c, CONFIG, {"theme": "premature"})
    seq = p.send_config({"theme": "dark"})
    show("1a 未就绪裸发被总线丢弃", len(bus.lost) == 1)
    show("1b READY 前配置仅缓存", p.pending_config == {"theme": "dark"}
         and c.config == {"theme": "default"})
    c.mount()
    c.emit_ready()
    conn.pump(2)
    show("1c READY 后补发并应用/ACK", c.config == {"theme": "dark"}
         and c.config_seq == seq and p.applied_config_seq == seq
         and p.pending_config is None)

    # 2. 白名单：恶意来源双向拒收。
    evil_env = Envelope(CONFIG, {"theme": "evil"}, origin=evil,
                        source="evil", target="embed", seq=99)
    show("2a 内页拒收非白名单配置", c.receive(evil_env) is False
         and c.config == {"theme": "dark"})
    show("2b 白名单归一化通配",
         OriginWhitelist([ch, "https://*"]).allows("https://other.org")
         and not OriginWhitelist([ch, "https://*"]).allows("http://other.org"))

    # 3. 最新覆盖：尺寸爆发只留最新。
    for h in (100, 140, 180, 220):
        c.post(p, HEIGHT_UPDATE, h)
    show("3a 邮箱同类型合并为 1 条", len(p.mailbox) == 1)
    p.deliver()
    show("3b 最终高度等于最新值", p.iframe_height == 220)
    applier_value: list[int] = []
    latest = LatestApplier(applier_value.append)
    for h in (1, 2, 3, 4, 5):
        latest.put(h)
    latest.flush()
    show("3c LatestApplier 只执行最新值", applier_value == [5]
         and latest.overwritten == 4)

    # 4. 高度变更上报 + 双滚动条消除（换新的检测器，确定性演示去抖序列）。
    c.height_tracker = HeightTracker()
    c.observe_height(600)
    c.observe_height(600)
    c.observe_height(601)
    c.observe_height(720)
    conn.pump(2)
    heights = [e.payload for e in c.sent if e.type == HEIGHT_UPDATE]
    layout_ok = (p.layout.iframe_height == p.layout.content_height == 720
                 and not p.layout.double_scrollbar
                 and p.layout.scroll_surfaces() == 1)
    show("4 高度仅实质变化上报且无双滚动条", heights[-2:] == [600, 720] and layout_ok,
         f"reports={heights}")

    # 6. 路由变化通知 -> 重测高度。
    changed1 = c.navigate("/detail")
    changed2 = c.navigate("/detail")
    c.remeasure(900)
    conn.pump(2)
    routes = [e.payload for e in c.sent if e.type == ROUTE_CHANGE]
    show("6 路由仅变化时通知并驱动高度更新",
         changed1 is True and changed2 is False and routes == ["/detail"]
         and p.child_route == "/detail" and p.iframe_height == 900
         and p.remeasure_requested >= 1)

    # 5. 独立会话 + AUTH_STATE 同步。
    login_info = c.login("token-abc")
    conn.pump(2)
    show("5 跨域 Cookie 被拦截但分区会话保活并同步",
         login_info["cookie_written"] is False
         and c.authenticated is True and p.child_authenticated is True)
    c.logout()
    conn.pump(2)
    show("5b 登出同步翻转父页指示", c.authenticated is False
         and p.child_authenticated is False)

    print()
    print("全部六条修复演示通过 ✅" if ok else "存在未通过的演示项 ❌")
    return ok


if __name__ == "__main__":
    import sys

    raise SystemExit(0 if demo() else 1)
