/* embed.js —— 嵌入内页侧：配置应用、尺寸最新覆盖、高度观测、路由、独立会话。 */
(function () {
  "use strict";

  var EC = window.EmbedChannel;
  if (!EC) return;

  var logEl = document.getElementById("log");
  var content = document.getElementById("content");
  var themeLabel = document.getElementById("cfg-theme-label");
  var seqLabel = document.getElementById("cfg-seq");
  var authLabel = document.getElementById("auth-label");
  var sessionInfo = document.getElementById("session-info");

  function log(dir, text) {
    if (!logEl) return;
    var li = document.createElement("li");
    li.className = dir === "in" ? "dir-in" : "dir-out";
    var time = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    li.textContent = "[" + time + "] " + (dir === "in" ? "←" : "→") + " " + text;
    logEl.appendChild(li);
    while (logEl.children.length > 100) logEl.removeChild(logEl.firstChild);
    logEl.scrollTop = logEl.scrollHeight;
  }

  // 不同路由的内容长度不同，用于验证“路由变化 -> 高度重测 -> 父页更新 -> 无双滚动条”。
  var ROUTES = {
    "/": {
      title: "首页",
      cards: [
        { h: 0, text: "欢迎使用嵌入内页。此页内容较短。" },
        { h: 1, blocks: 3 }
      ]
    },
    "/detail": {
      title: "详情页",
      cards: [
        { h: 0, text: "详情页：内容中等，包含若干卡片与占位块。" },
        { h: 1, blocks: 8 }
      ]
    },
    "/feed": {
      title: "动态流（长页面）",
      cards: [
        { h: 0, text: "动态流：内容很长，用于把 iframe 撑高，验证父页高度跟随。" },
        { h: 1, blocks: 26 }
      ]
    }
  };

  function renderRoute(path) {
    var spec = ROUTES[path] || ROUTES["/"];
    content.innerHTML = "";
    var card = document.createElement("section");
    card.className = "content-card";
    var h3 = document.createElement("h3");
    h3.textContent = spec.title + "  " + path;
    card.appendChild(h3);
    var p = document.createElement("p");
    p.textContent = spec.cards[0].text;
    card.appendChild(p);
    for (var i = 0; i < spec.cards[1].blocks; i++) {
      var b = document.createElement("div");
      b.className = "block" + (i % 3 === 0 ? " short" : "");
      b.textContent = "内容块 #" + (i + 1);
      card.appendChild(b);
    }
    content.appendChild(card);
    // 标签高亮。
    var buttons = document.querySelectorAll("#route-tabs button[data-route]");
    Array.prototype.forEach.call(buttons, function (btn) {
      btn.classList.toggle("active", btn.getAttribute("data-route") === path);
    });
  }

  function applyConfig(cfg) {
    var theme = cfg.theme || "default";
    document.documentElement.setAttribute("data-theme", theme);
    if (cfg.accent) document.documentElement.style.setProperty("--brand", cfg.accent);
    themeLabel.textContent = theme + " / accent=" + (cfg.accent || "#2563eb") +
      " / pageSize=" + (cfg.pageSize || 7);
    seqLabel.textContent = String(channel.configSeq);
    // pageSize 影响首页占位块数量（演示配置真实作用到 DOM）。
    if (channel.route === "/") renderRoute(channel.route);
  }

  // 同源演示白名单放本站；跨域部署由父页面来源决定。
  var channel = new EC.ChildChannel({
    allowedParentOrigins: [window.location.origin],
    defaultConfig: { theme: "default", accent: "#2563eb", pageSize: 7 },
    onConfig: function (cfg) {
      applyConfig(cfg);
      log("in", "CONFIG 已应用 configSeq=" + channel.configSeq +
        " theme=" + (cfg.theme || "default"));
    }
  });

  // 路由切换：先渲染新内容，通道内部的 router 监听会发 ROUTE_CHANGE，
  // 并在下一帧测量 measureElement；ResizeObserver 也会兜底触发高度上报。
  channel.router.subscribe(function (path) {
    renderRoute(path);
    log("out", "ROUTE_CHANGE " + path);
  });

  document.getElementById("route-tabs").addEventListener("click", function (ev) {
    var btn = ev.target.closest("button[data-route]");
    if (!btn) return;
    var path = btn.getAttribute("data-route");
    var changed = channel.navigate(path);
    if (!changed) log("in", "同一路由，不重复通知：" + path);
  });

  document.getElementById("btn-login").addEventListener("click", function () {
    var info = channel.login("demo-token-" + Date.now());
    authLabel.textContent = "已登录（分区会话）";
    authLabel.style.color = "var(--ok)";
    sessionInfo.textContent = "第三方 Cookie 写入被拦截=" + (!info.cookieWritten) +
      "；分区会话保活=" + info.partitionedSession;
    log("out", "AUTH_STATE true（cookieWritten=" + info.cookieWritten + "）");
  });
  document.getElementById("btn-logout").addEventListener("click", function () {
    channel.logout();
    authLabel.textContent = "未登录";
    authLabel.style.color = "var(--bad)";
    log("out", "AUTH_STATE false");
  });

  // 初始渲染 + 高度观测（观测整个 body：路由内容 / 顶栏 / 会话卡 / 日志
  // 都计入高度；容器尺寸变化 -> 阈值去抖 -> rAF 最新覆盖 -> HEIGHT_UPDATE）。
  renderRoute(channel.route);
  applyConfig(channel.config);
  channel.attachResizeObserver(document.body);

  // 监听器与观测都就绪后，发出就绪握手（修复 1 的起点）。
  channel.emitReady();
  log("out", "READY 已发出，route=" + channel.route);

  // 供父页面按钮与 Headless 测试调用的钩子。
  window.__embedDemo = {
    channel: channel,
    navigate: function (path) { return channel.navigate(path); },
    login: function (token) { return channel.login(token || "test-token"); },
    logout: function () { return channel.logout(); },
    renderRoute: renderRoute
  };
  if (window.location.search.indexOf("test=1") !== -1) {
    window.__EMBED_TEST__ = window.__embedDemo;
  }
})();
