/* parent.js —— 父页面侧：创建并驱动 EmbedChannel 父通道，绑定演示 UI。 */
(function () {
  "use strict";

  var EC = window.EmbedChannel;
  if (!EC) {
    document.body.insertAdjacentHTML("beforeend",
      '<p style="color:#b91c1c">embed-channel.js 未加载</p>');
    return;
  }

  var iframe = document.getElementById("embed-frame");
  var logEl = document.getElementById("log");
  var readyBadge = document.getElementById("ready-badge");

  var els = {
    ready: document.getElementById("st-ready"),
    seq: document.getElementById("st-seq"),
    height: document.getElementById("st-height"),
    route: document.getElementById("st-route"),
    auth: document.getElementById("st-auth"),
    rejected: document.getElementById("st-rejected"),
    heightLabel: document.getElementById("frame-height-label"),
    srcLabel: document.getElementById("frame-src-label")
  };

  function log(dir, text, kind) {
    var li = document.createElement("li");
    li.className = dir === "in" ? "dir-in" : (dir === "err" ? "dir-err" : "dir-out");
    var time = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    li.textContent = "[" + time + "] " + (dir === "in" ? "←" : "→") + " " + text;
    if (kind) li.dataset.kind = kind;
    logEl.appendChild(li);
    while (logEl.children.length > 120) logEl.removeChild(logEl.firstChild);
    logEl.scrollTop = logEl.scrollHeight;
  }

  function badge(el, text, cls) {
    el.textContent = text;
    el.className = "badge " + (cls || "muted");
  }

  function refresh() {
    var s = channel.getState();
    els.ready.textContent = String(s.childReady);
    els.seq.textContent = String(s.appliedSeq);
    els.height.textContent = s.iframeHeight == null ? "—" : String(s.iframeHeight);
    els.route.textContent = s.childRoute == null ? "—" : s.childRoute;
    els.auth.textContent = s.childAuthenticated === null
      ? "未知（等待 AUTH_STATE）" : (s.childAuthenticated ? "已登录" : "未登录");
    els.auth.className = "v";
    els.rejected.textContent = String(s.rejectedCount);
    els.heightLabel.textContent = s.iframeHeight == null
      ? "高度由 HEIGHT_UPDATE 驱动" : ("iframe 高度已同步为 " + s.iframeHeight + "px");
    if (s.childReady) badge(readyBadge, "内页已就绪（READY）", "ok");
    else badge(readyBadge, "等待内页 READY…", "");
  }

  // 同源演示：白名单只放本站来源。跨域时替换为内页 https 来源。
  var sameOrigin = window.location.origin;
  var channel = new EC.ParentChannel(iframe, {
    allowedOrigins: [sameOrigin],
    childOrigin: sameOrigin, // iframe 以相对路径加载，推导结果即同源
    retransmitMs: 300,
    onReady: function (env) {
      log("in", "READY route=" + ((env.payload && env.payload.route) || "/"));
      refresh();
      // 就绪后自动下发当前表单配置，演示“握手后补发”。
      sendFormConfig(true);
    },
    onConfigAck: function (env) {
      log("in", "CONFIG_ACK configSeq=" + env.configSeq);
      refresh();
    },
    onHeight: function (h) {
      log("in", "HEIGHT_UPDATE " + h + "px（父页已设置 iframe.style.height）");
      refresh();
    },
    onRoute: function (route) {
      log("in", "ROUTE_CHANGE " + route + "（等待内页重测高度）");
      refresh();
    },
    onAuth: function (ok) {
      log("in", "AUTH_STATE " + (ok ? "已登录" : "未登录") + "（父页登录指示只信此消息）");
      refresh();
    },
    onReject: function (rec) {
      log("err", "拒收消息：" + rec.reason + " origin=" + rec.origin + " type=" + rec.type);
      refresh();
    }
  });

  function readFormConfig() {
    return {
      theme: document.getElementById("cfg-theme").value,
      accent: document.getElementById("cfg-accent").value || "#2563eb",
      pageSize: Math.max(1, Math.min(50, Number(document.getElementById("cfg-pagesize").value) || 7))
    };
  }

  function sendFormConfig(silent) {
    var cfg = readFormConfig();
    var seq = channel.sendConfig(cfg);
    if (!silent) log("out", "CONFIG seq=" + seq + " " + JSON.stringify(cfg) +
      (channel.childReady ? "" : "（子页未就绪，已缓存）"));
    else log("out", "CONFIG(就绪补发) seq=" + seq + " " + JSON.stringify(cfg));
    refresh();
    return seq;
  }

  document.getElementById("btn-send").addEventListener("click", function () {
    sendFormConfig(false);
  });

  // 演示用：向 iframe 注入一条伪造的高频高度爆发不会发生在真实通道；
  // 这里按钮触发内页路由切换到最长页面，由真实 ResizeObserver 产生高频/变更上报。
  document.getElementById("btn-burst").addEventListener("click", function () {
    var win = iframe.contentWindow;
    if (win && win.__embedDemo && win.__embedDemo.navigate) {
      win.__embedDemo.navigate("/feed");
      log("out", "请求内页切换到 /feed（长内容）");
    } else {
      log("err", "内页测试钩子尚未就绪");
    }
  });

  // 关键顺序：先创建通道（监听器已挂载），再设置 iframe.src。
  iframe.src = "embed.html";
  els.srcLabel.textContent = "embed.html";

  // 周期性刷新状态面板（ACK / 高度等异步更新也能反映）。
  setInterval(refresh, 400);
  refresh();

  window.__parentDemo = { channel: channel, sendConfig: sendFormConfig };
})();
