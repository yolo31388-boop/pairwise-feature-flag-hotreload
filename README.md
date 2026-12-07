# pairwise-feature-flag-hotreload · 父子嵌入通信六修复 + 灰度开关热生效

本仓库包含两条相互衔接的交付线：

1. **题面主线：父页面 ↔ 嵌入 iframe 的 postMessage 可靠通道（六项缺陷修复）**
   —— `full/embed.py`（零依赖、确定性的 Python 协议模型 + 39 个行为测试）
   与 `web/embed-channel.js`（零依赖真实浏览器运行时 + 演示页 + Headless Chrome
   22 项真链路测试）。
2. **仓库绑定线：灰度开关热生效与分组稳定** —— `full/featflag.py` 实现了
   基线中 15 个 `NotImplementedError` 入口，并补充 `tests/test_featflag_behavior.py`
   语义测试；配置下发的来源校验直接复用 `full/embed.py` 的白名单原语。

## 六条修复方针与落地位置

| # | 题面故障 | 修复方针 | Python 模型 (`full/embed.py`) | 浏览器运行时 (`web/embed-channel.js`) |
|---|---------|---------|------------------------------|--------------------------------------|
| 1 | 内页没加载完就发配置，消息丢失，内页用默认配置 | **握手按就绪确认** | `READY`/`CONFIG_ACK` 握手；`ParentFrame.send_config` 在 READY 前只缓存 `pending_config`；READY 后按单调 `config_seq` 补发；ACK 丢失按 `RETRANSMIT_TICKS` 重发；内页按序号幂等 | `ParentChannel`/`ChildChannel` 同样状态机；子页监听器就绪后 `emitReady()`；父页先挂监听再设 `iframe.src` 消除竞态；setInterval 超时重发 |
| 2 | 无来源校验，任意页面可注入指令 | **来源按白名单校验** | `normalize_origin`（去默认端口/路径、拒绝畸形）、`OriginWhitelist`（精确 + `scheme://*`，不跨 scheme）；`Frame.receive` 双向校验，拒收进 `rejected` 审计 | 同一套归一化/白名单；除 `event.origin` 外再校验 `event.source === iframe.contentWindow / window.parent`；发送 `targetOrigin` 永远用显式白名单来源，不用 `*` |
| 3 | 高频尺寸消息积压，按到达顺序处理，最终尺寸落后 | **消息按最新覆盖** | `Mailbox` 同类型槽位合并（控制消息 FIFO）；`LatestApplier` 只执行最新值并计数被覆盖项；旧 `config_seq` 防护 | `LatestSlot` + `requestAnimationFrame` 帧合并；子页发送侧与父页应用侧各一层最新覆盖 |
| 4 | 路由变化后父页高度不更新，双滚动条 | **高度按变更上报** | `HeightTracker` 阈值去抖（ε=1px）；`ParentFrame` 据 `HEIGHT_UPDATE` 同步 `iframe_height`/`IframeLayout`；`double_scrollbar` 不变量 | `ResizeObserver` + 变更阈值上报整页 `body` 高度；父页设置 `iframe.style.height` 与 `scrolling="no"`，实测 iframe 高度 == 内页 `scrollHeight` |
| 5 | 跨域 Cookie 被拦截，内页登录态丢失，父页仍显示已登录 | **登录态按独立会话** | `CookieGate` 建模第三方 Cookie 拦截；`PartitionedSession` 按来源分区隔离；`AUTH_STATE` 显式同步，父页 `child_authenticated` 只信该消息 | `CookieGate` + localStorage 支撑的 `PartitionedSession`（按分区键隔离）；`login/logout` 后发 `AUTH_STATE`，父页状态面板据此翻转 |
| 6 | 内页路由变化父页不知道，高度陈旧 | **路由按变化通知** | `Router.navigate` 仅在 path 真正变化时通知；`ROUTE_CHANGE` 到达后父页置 `remeasure_requested`，内页 `remeasure` 重测高度 | `Router` change-only；路由切换渲染新内容后经 RO/下一帧重测并上报高度 |

消息类型常量两端一致：`EMBED:READY`、`EMBED:CONFIG`、`EMBED:CONFIG_ACK`、
`EMBED:HEIGHT_UPDATE`、`EMBED:ROUTE_CHANGE`、`EMBED:AUTH_STATE`。

## 目录

```
full/
  embed.py               # 六项修复的可执行协议模型（白名单/握手/合并/高度/会话/路由 + 总线模拟）
  featflag.py            # 灰度开关服务：稳定哈希分桶、账号重置、订阅热生效、缓存/审计/重放
tests/
  test_featflag.py       # 仓库自带 15 个契约用例（fn(1) 非 None）
  test_embed.py          # 六修复行为测试 39 个（含重发/幂等/拒收/合并/双滚动条/会话隔离/E2E）
  test_featflag_behavior.py  # featflag 主题语义测试 32 个
  test_web_assets.py     # web/ 资产完整性 + 六机制标记 + node --check（有 Node 时）
web/
  embed-channel.js       # 零依赖浏览器通道（生产运行时等价实现，挂 window.EmbedChannel）
  parent.html / parent.js    # 父页面演示：配置表单、状态面板、消息日志、iframe 容器
  embed.html / embed.js      # 嵌入内页演示：主题配置生效、三条不同高度路由、登录/登出
  styles.css
  tests/
    browser-test.html / browser-test.js  # 真实 Headless Chrome 22 项断言
    run_browser_test.sh                  # 起静态服务器 + Windows Chrome --dump-dom 并解析结果
conftest.py              # 把仓库根目录加入 sys.path
```

## 运行

### 1. 全部 Python 测试（98 个）

```bash
python3 -m pytest -q
# 98 passed
```

只跑六修复协议模型：

```bash
python3 -m pytest tests/test_embed.py -v
```

直接看六条修复的端到端演示（确定性输出 PASS/FAIL）：

```bash
python3 -m full.embed
```

### 2. 真实浏览器验证（Headless Chrome）

需要 WSL 可互操作的 Windows Chrome/Edge（本机已验证
`/mnt/c/Program Files/Google/Chrome/Application/chrome.exe`）：

```bash
bash web/tests/run_browser_test.sh 8141
# 结尾输出 BROWSER TESTS PASS (22 checks)，退出码 0
```

脚本会在 `web/` 起 `python3 -m http.server`，用 Windows 版 Chrome
`--headless=new --dump-dom --virtual-time-budget` 运行
`web/tests/browser-test.html`，从导出的 DOM 解析 `EMBED_TEST_DONE_PASS`
标记与逐条 PASS/FAIL。

### 3. 手动体验演示

```bash
cd web && python3 -m http.server 8080
# 浏览器打开 http://127.0.0.1:8080/parent.html
```

父页面可下发主题/强调色/列表条数配置（观察 ACK 序号与内页 DOM 生效）、
切换内页路由（观察 `ROUTE_CHANGE` 与 iframe 高度跟随、无双滚动条）、
模拟登录/登出（观察 `AUTH_STATE` 与父页登录指示同步），
消息日志同时记录两个方向的信封。跨域部署时把 `parent.js` / `embed.js`
中的白名单换成双方真实 https 来源即可。

## 设计要点

- **丢失与竞态的根源被显式建模**：`EmbedBus` 对未 mount 的目标帧丢弃消息并计入
  `lost`，对应“iframe 还没加载完就 post”的物理丢失；修复不是靠重试裸消息，
  而是握手确认 + 父页缓存 + 序号 ACK/重发。
- **安全默认拒绝**：白名单为空/来源非法一律拒收；通配 `scheme://*` 是显式放宽，
  生产配置应使用精确来源；浏览器侧额外校验 `event.source`。
- **最新覆盖是分层的**：邮箱槽位合并（协议层）+ `LatestApplier`/`LatestSlot`
  （处理层）+ rAF 帧节流（运行时层），保证高频流的最终状态等于最新值。
- **高度闭环**：内页阈值去抖上报 → 父页精确撑高 iframe 并关闭 iframe 内滚 →
  路由变化触发重测，从机制上消除双滚动条，而不是靠 CSS 掩盖。
- **登录态不依赖跨域 Cookie**：分区会话自持 + 显式状态消息，父页不再把
  “自己这边有 Cookie”误判为内页已登录。
- **featflag 线与通道线同构**：灰度配置正是父页经通道下发的那类消息，
  `validate_featflag` 直接消费 `full.embed.Envelope` 并复用 `OriginWhitelist`。
