/* browser-test.js —— 在真实 Headless Chrome 中验证 embed-channel 六项修复。
 *
 * 运行方式见 run_browser_test.sh（启动静态服务器 + Windows Chrome --dump-dom）。
 * 结果写入 <pre id="results">，并在 <html> 与 <title> 上打 EMBED_TEST_DONE_* 标记，
 * 供 shell 脚本 / 平台自检解析。
 *
 * 说明：纯协议语义由 Python 套件 tests/test_embed.py  exhaustive 覆盖；
 * 本文件聚焦“真实浏览器运行时”——真实 iframe、真实 postMessage、真实 DOM、
 * 真实 localStorage / MessageEvent。虚拟时间下 rAF/RO 调度可能被加速或合并，
 * 因此高度链路在关键断言处使用通道暴露的 flush 钩子做确定性驱动，
 * 同时保留初始高度走完整 rAF/RO 生产路径的断言。
 */
(function () {
  "use strict";

  var EC = window.EmbedChannel;
  var resultsEl = document.getElementById("results");
  var stage = document.getElementById("stage");
  var checks = [];
  var failCount = 0;

  function check(name, cond, detail) {
    var ok = !!cond;
    if (!ok) failCount += 1;
    checks.push({ name: name, ok: ok, detail: detail == null ? "" : String(detail) });
  }

  function wait(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  /** 轮询直到 predicate 为真；超时返回 false（不抛异常，便于一次跑完全部断言）。 */
  async function poll(predicate, timeoutMs, intervalMs) {
    var deadline = Date.now() + (timeoutMs || 6000);
    while (Date.now() < deadline) {
      var value;
      try { value = predicate(); } catch (e) { return { error: e }; }
      if (value) return { ok: true, value: value };
      await wait(intervalMs || 40);
    }
    return { ok: false };
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"]/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[ch];
    });
  }

  function renderResults(fatal) {
    var html = checks.map(function (c) {
      return '<span class="' + (c.ok ? "pass" : "fail") + '">' +
        (c.ok ? "PASS" : "FAIL") + " | " + escapeHtml(c.name) +
        (c.detail ? "  " + escapeHtml(c.detail) : "") + "</span>";
    }).join("\n");
    if (fatal) {
      html += '\n<span class="fail">FAIL | 测试套件异常 | ' +
        escapeHtml((fatal.stack || fatal.message || String(fatal)).split("\n").slice(0, 4).join(" | ")) +
        "</span>";
      failCount += 1;
    }
    resultsEl.innerHTML = html;
    resultsEl.setAttribute("data-done", "1");
    var result = failCount === 0 ? "pass" : "fail";
    document.documentElement.setAttribute("data-embed-result", result);
    document.documentElement.setAttribute("data-embed-failures", String(failCount));
    document.title = failCount === 0 ? "EMBED_TEST_DONE_PASS" : "EMBED_TEST_DONE_FAIL";
    window.__BROWSER_TEST_RESULT__ = { result: result, failures: failCount, checks: checks };
  }

  // -------------------------------------------------------------------------
  // 1) 纯逻辑单元断言（不依赖 iframe）
  // -------------------------------------------------------------------------
  function unitTests() {
    check("normalizeOrigin 去默认端口/路径",
      EC.normalizeOrigin("https://embed.example.com:443/path") === "https://embed.example.com" &&
      EC.normalizeOrigin("http://embed.example.com:80") === "http://embed.example.com" &&
      EC.normalizeOrigin("embed.example.com") === "https://embed.example.com");

    var wl = new EC.OriginWhitelist(["https://embed.example.com", "https://*"]);
    check("白名单精确+scheme通配+scheme严格+空来源拒绝",
      wl.allows("https://embed.example.com") &&
      wl.allows("https://other.example.org") &&
      wl.allows("https://any.host:8443") &&
      !wl.allows("http://other.example.org") &&
      !wl.allows("") &&
      !new EC.OriginWhitelist(["https://embed.example.com"]).allows("https://evil.example.net"));

    var slot = new EC.LatestSlot();
    var applied = [];
    for (var i = 100; i < 123; i++) slot.put(i);
    var latest = slot.flush(function (v) { applied.push(v); });
    check("LatestSlot 突发覆盖只留最新",
      slot.overwritten === 22 && latest === 122 && applied.length === 1 && applied[0] === 122,
      "overwritten=" + slot.overwritten + " applied=" + JSON.stringify(applied));

    var tracker = new EC.HeightTracker(1);
    var reports = [600, 600, 601, 720].map(function (h) { return tracker.observe(h); });
    check("HeightTracker 阈值去抖只报实质变化",
      reports[0] === 600 && reports[1] === null && reports[2] === null && reports[3] === 720 &&
      tracker.reports.join(",") === "600,720", JSON.stringify(reports));

    var events = [];
    var router = new EC.Router("/");
    router.subscribe(function (n, o) { events.push(n + "←" + o); });
    router.navigate("/detail"); router.navigate("/detail"); router.navigate("/feed");
    check("Router 仅变化时通知", events.join("|") === "/detail←/|/feed←/detail", events.join("|"));

    var gate = new EC.CookieGate(true);
    var blocked = gate.setCookie("https://embed.example.com", "sid", "t", true);
    var mem = EC.memoryStorage();
    var session = new EC.PartitionedSession(mem);
    session.login("https://embed.example.com", "t-child");
    session.login("https://other.example.org", "t-other");
    check("CookieGate 拦截第三方 Cookie + 分区会话隔离",
      blocked === false && gate.blockedWrites.length === 1 &&
      session.token("https://embed.example.com") === "t-child" &&
      session.token("https://other.example.org") === "t-other" &&
      !session.isAuthenticated("https://evil.example.net"));

    check("协议包含六修复全部消息类型",
      EC.TYPES.READY === "EMBED:READY" && EC.TYPES.CONFIG === "EMBED:CONFIG" &&
      EC.TYPES.CONFIG_ACK === "EMBED:CONFIG_ACK" &&
      EC.TYPES.HEIGHT_UPDATE === "EMBED:HEIGHT_UPDATE" &&
      EC.TYPES.ROUTE_CHANGE === "EMBED:ROUTE_CHANGE" &&
      EC.TYPES.AUTH_STATE === "EMBED:AUTH_STATE");
  }

  // -------------------------------------------------------------------------
  // 2) 真实 iframe 集成（真实 postMessage + 真实 DOM + localStorage）
  // -------------------------------------------------------------------------
  async function integrationTests() {
    var iframe = document.createElement("iframe");
    iframe.id = "test-iframe";
    iframe.setAttribute("scrolling", "no");
    iframe.style.width = "960px";
    iframe.style.height = "420px";
    iframe.style.border = "0";
    stage.appendChild(iframe);

    var parent = new EC.ParentChannel(iframe, {
      allowedOrigins: [window.location.origin],
      childOrigin: window.location.origin, // 测试页与 ../embed.html 同源
      retransmitMs: 200
    });
    window.__testParent = parent;

    // 关键顺序：监听器已挂载后才设置 src，消除 READY 竞态。
    iframe.src = "../embed.html?test=1";

    var hook = await poll(function () {
      return iframe.contentWindow && iframe.contentWindow.__EMBED_TEST__;
    }, 8000);
    check("内页测试钩子已暴露", hook.ok, hook.error ? String(hook.error) : "");
    if (!hook.ok) throw new Error("embed 测试钩子未出现");

    var childWin = iframe.contentWindow;
    var child = childWin.__EMBED_TEST__.channel;

    var ready = await poll(function () { return parent.childReady === true; }, 8000);
    check("真实 iframe READY 握手到达父通道（修复1）", ready.ok,
      JSON.stringify(parent.getState()));
    check("内页通道来源归一为测试源", child.origin === window.location.origin, child.origin);
    if (!ready.ok) throw new Error("READY 未到达，后续集成断言无法进行");

    // --- 修复 2：合成恶意 origin 事件（source 伪装成 iframe 窗口） ----------
    var evilEvent = new MessageEvent("message", {
      origin: "https://evil.example.net",
      source: iframe.contentWindow,
      data: { type: EC.TYPES.CONFIG, payload: { theme: "evil" }, configSeq: 1 }
    });
    window.dispatchEvent(evilEvent);
    await wait(30);
    check("合成恶意 origin 事件被父通道拒收",
      parent.rejected.some(function (r) { return r.reason === "origin_not_allowed"; }),
      "rejected=" + JSON.stringify(parent.rejected));
    check("恶意配置未注入内页（此时尚未下发合法配置）",
      child.config.theme === "default", "theme=" + child.config.theme);

    // source 不匹配但 origin 合法 -> 拒收（source 必须是合法 EventTarget）。
    var sourceEvil = new MessageEvent("message", {
      origin: window.location.origin,
      source: window,
      data: { type: EC.TYPES.HEIGHT_UPDATE, payload: 1234 }
    });
    window.dispatchEvent(sourceEvil);
    await wait(30);
    check("event.source 不匹配时拒收",
      parent.rejected.some(function (r) { return r.reason === "source_mismatch"; }));

    // --- 修复 1：配置可靠下发 + ACK + 真实 DOM 生效 -------------------------
    var cfg = { theme: "dark", accent: "#123456", pageSize: 7 };
    var seq = parent.sendConfig(cfg);
    var acked = await poll(function () { return parent.appliedConfigSeq === seq; }, 6000);
    check("配置经握手可靠下发并 ACK（修复1）", acked.ok &&
      child.configSeq === seq && child.config.theme === "dark" &&
      child.config.accent === "#123456",
      "seq=" + seq + " childConfig=" + JSON.stringify(child.config) +
      " parent=" + JSON.stringify(parent.getState()));
    check("配置已作用到真实 DOM（data-theme=dark + 品牌色）",
      childWin.document.documentElement.getAttribute("data-theme") === "dark" &&
      (childWin.document.documentElement.style.getPropertyValue("--brand") || "").indexOf("#123456") >= 0);

    // --- 修复 1：重复配置幂等 + 再次 ACK ----------------------------------
    var acksBefore = child.sent.filter(function (e) {
      return e.type === EC.TYPES.CONFIG_ACK && e.configSeq === seq;
    }).length;
    parent.post(iframe.contentWindow, parent.childOrigin, EC.TYPES.CONFIG, cfg,
      { configSeq: seq });
    await wait(180);
    var acksAfter = child.sent.filter(function (e) {
      return e.type === EC.TYPES.CONFIG_ACK && e.configSeq === seq;
    }).length;
    check("重复配置幂等：不重复应用但再次 ACK（修复1）",
      child.configSeq === seq && acksAfter === acksBefore + 1 && acksAfter === 2,
      "applied=" + child.configSeq + " acks=" + acksAfter);

    // --- 修复 4：初始高度走完整 rAF/RO 生产路径并应用到 iframe --------------
    var initialH = await poll(function () { return typeof parent.iframeHeight === "number"; }, 6000);
    check("初始 HEIGHT_UPDATE 驱动父页设置 iframe 高度（修复4）",
      initialH.ok && parent.iframeHeight > 100, "iframeHeight=" + parent.iframeHeight);

    // --- 修复 6 + 4：路由变化 -> ROUTE_CHANGE -> 长内容高度跟随 ------------
    child.navigate("/feed");
    // 让 ROUTE_CHANGE 消息完成投递；高度在虚拟时间下用 flush 钩子确定性驱动。
    await wait(120);
    var feedEl = child.measureElement || childWin.document.body;
    var feedH = EC.measureHeight(feedEl);
    child.observeHeight(feedH);
    child.flushHeightNow();
    await wait(120);
    parent.flushHeightNow();

    var routeState = await poll(function () {
      parent.flushHeightNow();
      return parent.childRoute === "/feed" &&
        typeof parent.iframeHeight === "number" && parent.iframeHeight >= 1400;
    }, 5000);

    var innerDoc = iframe.contentDocument;
    var innerH = Math.max(innerDoc.documentElement.scrollHeight,
      innerDoc.body ? innerDoc.body.scrollHeight : 0);
    check("路由变化通知父页且长页面高度跟随（修复6+4）",
      routeState.ok && parent.childRoute === "/feed" &&
      parent.remeasureRequests >= 1 && parent.iframeHeight >= 1400,
      "pollOk=" + routeState.ok + " route=" + parent.childRoute +
      " parentH=" + parent.iframeHeight + " measuredFeedH=" + feedH +
      " innerScrollH=" + innerH + " remeasure=" + parent.remeasureRequests +
      " childState=" + JSON.stringify(child.getState()));
    check("iframe 高度贴合内页内容：内部无溢出、无双滚动条",
      parent.iframeHeight + 3 >= innerH,
      "parentH=" + parent.iframeHeight + " innerScrollH=" + innerH);

    // --- 修复 3：同步爆发多帧尺寸，LatestSlot 只把最新值送上线 -------------
    child.observeHeight(1800);
    child.observeHeight(1850);
    child.observeHeight(1900);
    var slotOverwritten = child._heightSlot.overwritten;
    child.flushHeightNow(); // 确定性把槽内最新值送出
    await wait(150);
    parent.flushHeightNow();
    check("高频尺寸爆发按最新覆盖（修复3）",
      slotOverwritten >= 2 && parent.iframeHeight === 1900,
      "slotOverwritten=" + slotOverwritten + " parentH=" + parent.iframeHeight);

    // --- 修复 5：独立分区会话 + AUTH_STATE 同步 ----------------------------
    var loginInfo = child.login("browser-token-xyz");
    var authed = await poll(function () { return parent.childAuthenticated === true; }, 5000);
    var storedToken = childWin.localStorage.getItem(
      "embed-channel:session:" + child.origin);
    check("跨域 Cookie 拦截下分区会话保活并同步登录态（修复5）",
      authed.ok && loginInfo.cookieWritten === false &&
      loginInfo.partitionedSession === true &&
      child.authenticated === true && parent.childAuthenticated === true &&
      storedToken === "browser-token-xyz",
      "pollOk=" + authed.ok + " " + JSON.stringify(loginInfo) + " stored=" + storedToken);

    child.logout();
    var loggedOut = await poll(function () { return parent.childAuthenticated === false; }, 5000);
    check("登出经 AUTH_STATE 同步翻转父页指示（修复5）",
      loggedOut.ok && child.authenticated === false && parent.childAuthenticated === false,
      "pollOk=" + loggedOut.ok + " parentAuth=" + parent.childAuthenticated);

    parent.destroy();
  }

  async function main() {
    try {
      unitTests();
      await integrationTests();
    } catch (err) {
      renderResults(err);
      return;
    }
    renderResults(null);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", main);
  } else {
    main();
  }
})();
