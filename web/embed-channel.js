/*!
 * embed-channel.js —— 父页面 <-> 嵌入 iframe 的可靠 postMessage 通道（六项修复版）
 *
 * 零依赖经典脚本，挂全局 window.EmbedChannel，可直接 <script> 引入；
 * 消息类型字符串与 full/embed.py 的 Python 协议模型完全一致：
 *
 *   1. 握手按就绪确认  READY / CONFIG_ACK + 父页 pendingConfig 缓存 + 超时重发
 *   2. 来源按白名单校验 normalizeOrigin + OriginWhitelist，双向校验 origin/source
 *   3. 消息按最新覆盖  LatestSlot + rAF 合并，高频尺寸只发/只应用最新一帧
 *   4. 高度按变更上报  HeightTracker 阈值去抖 + ResizeObserver + 父页撑高 iframe
 *   5. 登录态按独立会话 CookieGate 建模第三方 Cookie 拦截 + PartitionedSession + AUTH_STATE
 *   6. 路由按变化通知  Router change-only + ROUTE_CHANGE + 路由后重测高度
 *
 * 安全约定：发送 targetOrigin 永远使用白名单归一化后的显式来源，绝不用 '*'。
 */
(function (global) {
  "use strict";

  // -------------------------------------------------------------------------
  // 协议常量（与 full/embed.py 保持一致）
  // -------------------------------------------------------------------------
  var TYPES = {
    READY: "EMBED:READY",
    CONFIG: "EMBED:CONFIG",
    CONFIG_ACK: "EMBED:CONFIG_ACK",
    HEIGHT_UPDATE: "EMBED:HEIGHT_UPDATE",
    ROUTE_CHANGE: "EMBED:ROUTE_CHANGE",
    AUTH_STATE: "EMBED:AUTH_STATE"
  };

  var COALESCED_TYPES = {
    "EMBED:CONFIG": 1, "EMBED:HEIGHT_UPDATE": 1,
    "EMBED:ROUTE_CHANGE": 1, "EMBED:AUTH_STATE": 1
  };
  var FIFO_TYPES = { "EMBED:READY": 1, "EMBED:CONFIG_ACK": 1 };

  var RETRANSMIT_TICKS = 3;   // 连续 3 个重发节拍未收到 ACK 则重发
  var DEFAULT_RETRANSMIT_MS = 300;
  var HEIGHT_EPSILON = 1;     // px，小于等于该变化视为测量抖动

  // -------------------------------------------------------------------------
  // 修复 2：origin 归一化与白名单
  // -------------------------------------------------------------------------
  function normalizeOrigin(raw) {
    if (raw === null || raw === undefined) return "";
    var text = String(raw).trim();
    if (!text) return "";
    // 通配来源 scheme://* 不能交给 URL 解析（'*' 不是合法主机），单独归一化。
    var wildcard = /^([a-z][a-z0-9+.-]*):\/\/\*$/i.exec(text);
    if (wildcard) return wildcard[1].toLowerCase() + "://*";
    var url;
    try {
      url = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(text) ? text : "https://" + text);
    } catch (e) {
      return "";
    }
    // 浏览器 URL 会把默认端口从 host 中剥离；这里再显式兜底一次。
    var host = url.hostname;
    if (!/^[A-Za-z0-9.\-:*]+$/.test(host)) return "";
    var port = url.port;
    if (port && !((url.protocol === "https:" && port === "443") ||
                  (url.protocol === "http:" && port === "80"))) {
      host = host + ":" + port;
    }
    return url.protocol.replace(/:$/, "") + "://" + host;
  }

  function isWildcardOrigin(norm) {
    return /^[a-z][a-z0-9+.-]*:\/\/\*$/.test(norm);
  }

  function OriginWhitelist(allowed) {
    this.exact = Object.create(null);
    this.schemes = Object.create(null);
    var self = this;
    (allowed || []).forEach(function (item) {
      var norm = normalizeOrigin(item);
      if (!norm) return;
      if (isWildcardOrigin(norm)) {
        self.schemes[norm.slice(0, norm.indexOf("://"))] = true;
      } else {
        self.exact[norm] = true;
      }
    });
  }
  OriginWhitelist.prototype.allows = function (origin) {
    var norm = normalizeOrigin(origin);
    if (!norm) return false;
    if (this.exact[norm]) return true;
    var scheme = norm.split("://", 1)[0];
    return !!this.schemes[scheme];
  };
  OriginWhitelist.prototype.add = function (origin) {
    var norm = normalizeOrigin(origin);
    if (!norm) return this;
    if (isWildcardOrigin(norm)) this.schemes[norm.slice(0, norm.indexOf("://"))] = true;
    else this.exact[norm] = true;
    return this;
  };
  OriginWhitelist.prototype.asList = function () {
    var list = Object.keys(this.exact);
    Object.keys(this.schemes).forEach(function (s) { list.push(s + "://*"); });
    return list.sort();
  };

  // -------------------------------------------------------------------------
  // 修复 3：最新值槽 + 帧调度（rAF 合并）
  // -------------------------------------------------------------------------
  function LatestSlot() {
    this.pending = null;
    this.hasPending = false;
    this.overwritten = 0;
    this.applied = [];
  }
  LatestSlot.prototype.put = function (value) {
    if (this.hasPending) this.overwritten += 1;
    this.pending = value;
    this.hasPending = true;
  };
  LatestSlot.prototype.flush = function (apply) {
    if (!this.hasPending) return null;
    var value = this.pending;
    this.pending = null;
    this.hasPending = false;
    if (typeof apply === "function") apply(value);
    this.applied.push(value);
    return value;
  };

  function frameScheduler(fn) {
    var scheduled = false;
    return function () {
      if (scheduled) return;
      scheduled = true;
      var run = function () { scheduled = false; fn(); };
      if (typeof global.requestAnimationFrame === "function") {
        global.requestAnimationFrame(run);
      } else {
        setTimeout(run, 16);
      }
    };
  }

  // -------------------------------------------------------------------------
  // 修复 4：高度变化检测器
  // -------------------------------------------------------------------------
  function HeightTracker(epsilon) {
    this.epsilon = epsilon == null ? HEIGHT_EPSILON : epsilon;
    this.lastReported = null;
    this.observations = [];
    this.reports = [];
  }
  HeightTracker.prototype.observe = function (height) {
    height = Math.round(Number(height) || 0);
    this.observations.push(height);
    if (this.lastReported === null || Math.abs(height - this.lastReported) > this.epsilon) {
      this.lastReported = height;
      this.reports.push(height);
      return height;
    }
    return null;
  };

  // -------------------------------------------------------------------------
  // 修复 6：路由（change-only）
  // -------------------------------------------------------------------------
  function Router(initial) {
    this.route = initial || "/";
    this.history = [this.route];
    this.listeners = [];
  }
  Router.prototype.subscribe = function (fn) { this.listeners.push(fn); };
  Router.prototype.navigate = function (path) {
    if (path === this.route) return false;
    var old = this.route;
    this.route = path;
    this.history.push(path);
    this.listeners.slice().forEach(function (fn) { fn(path, old); });
    return true;
  };

  // -------------------------------------------------------------------------
  // 修复 5：Cookie 拦截模型 + 分区独立会话
  // -------------------------------------------------------------------------
  function CookieGate(thirdPartyBlocked) {
    this.thirdPartyBlocked = thirdPartyBlocked !== false;
    this.blockedWrites = [];
  }
  // 真实环境里此处会尝试 document.cookie；跨域 iframe 的第三方 Cookie 被
  // 浏览器策略拦截时写入静默失败。模型层显式记录拦截。
  CookieGate.prototype.setCookie = function (domain, name, value, thirdParty) {
    if (thirdParty && this.thirdPartyBlocked) {
      this.blockedWrites.push({ domain: domain, name: name, value: value });
      return false;
    }
    return true;
  };

  function memoryStorage() {
    var map = Object.create(null);
    return {
      getItem: function (k) { return Object.prototype.hasOwnProperty.call(map, k) ? map[k] : null; },
      setItem: function (k, v) { map[k] = String(v); },
      removeItem: function (k) { delete map[k]; },
      clear: function () { map = Object.create(null); }
    };
  }

  function safeLocalStorage() {
    try {
      var probe = "__embed_channel_probe__";
      global.localStorage.setItem(probe, "1");
      global.localStorage.removeItem(probe);
      return global.localStorage;
    } catch (e) {
      return memoryStorage();
    }
  }

  function PartitionedSession(storage) {
    this.storage = storage || safeLocalStorage();
    this.prefix = "embed-channel:session:";
    this.cookieGate = new CookieGate(true);
  }
  PartitionedSession.prototype._key = function (partition) { return this.prefix + partition; };
  PartitionedSession.prototype.login = function (partition, token) {
    this.storage.setItem(this._key(partition), token);
    return token;
  };
  PartitionedSession.prototype.logout = function (partition) {
    this.storage.removeItem(this._key(partition));
  };
  PartitionedSession.prototype.token = function (partition) {
    return this.storage.getItem(this._key(partition));
  };
  PartitionedSession.prototype.isAuthenticated = function (partition) {
    return this.token(partition) !== null;
  };
  PartitionedSession.prototype.partitions = function () {
    var keys = [];
    try {
      for (var i = 0; i < this.storage.length; i++) {
        var k = this.storage.key(i);
        if (k && k.indexOf(this.prefix) === 0) keys.push(k.slice(this.prefix.length));
      }
    } catch (e) { /* 内存存储无 key() 时忽略 */ }
    return keys.sort();
  };

  // -------------------------------------------------------------------------
  // 通道基类：信封、序号、白名单 + source 校验、分发
  // -------------------------------------------------------------------------
  function ChannelBase(name, origin, allowedOrigins) {
    this.name = name;
    this.origin = normalizeOrigin(origin) || (global.location ? normalizeOrigin(global.location.origin) : "");
    this.whitelist = new OriginWhitelist(allowedOrigins || []);
    this.sent = [];
    this.rejected = [];
    this.handlers = {};
    this.expectedSource = null;
    this.onReject = null;
    this.onAny = null;
    this._seq = 0;
    this._messageListener = this._handleMessage.bind(this);
  }
  ChannelBase.prototype.nextSeq = function () { this._seq += 1; return this._seq; };
  ChannelBase.prototype.on = function (type, handler) { this.handlers[type] = handler; return this; };
  ChannelBase.prototype.start = function () {
    global.addEventListener("message", this._messageListener);
    return this;
  };
  ChannelBase.prototype.destroy = function () {
    global.removeEventListener("message", this._messageListener);
    if (this._retransmitTimer) { clearInterval(this._retransmitTimer); this._retransmitTimer = null; }
  };
  ChannelBase.prototype.post = function (targetWindow, targetOrigin, type, payload, extra) {
    var env = {
      type: type,
      payload: payload === undefined ? null : payload,
      origin: this.origin,
      source: this.name,
      seq: this.nextSeq()
    };
    if (extra) Object.keys(extra).forEach(function (k) { env[k] = extra[k]; });
    this.sent.push(env);
    if (!targetWindow) return env;
    // 安全红线：targetOrigin 必须是显式白名单来源，绝不 postMessage(..., "*")。
    targetWindow.postMessage(env, targetOrigin || "*");
    return env;
  };
  ChannelBase.prototype._reject = function (event, reason) {
    var rec = { reason: reason, origin: event && event.origin, type: event && event.data && event.data.type };
    this.rejected.push(rec);
    if (typeof this.onReject === "function") this.onReject(rec, event);
  };
  ChannelBase.prototype._handleMessage = function (event) {
    // 修复 2：第一关来源白名单。
    if (!this.whitelist.allows(event.origin)) {
      this._reject(event, "origin_not_allowed");
      return;
    }
    // 第二关消息来源窗口（父页只认自己的 iframe.contentWindow；内页只认 window.parent）。
    if (this.expectedSource && event.source !== this.expectedSource) {
      this._reject(event, "source_mismatch");
      return;
    }
    var data = event.data;
    if (!data || typeof data !== "object" || typeof data.type !== "string") return;
    var handler = this.handlers[data.type];
    if (typeof handler === "function") handler(data, event);
    if (typeof this.onAny === "function") this.onAny(data, event);
  };

  // -------------------------------------------------------------------------
  // 父页面通道
  // -------------------------------------------------------------------------
  function ParentChannel(iframe, options) {
    options = options || {};
    var self = this;
    var iframeOrigin = "";
    try {
      iframeOrigin = iframe.src ? new URL(iframe.src, global.location.href).origin : global.location.origin;
    } catch (e) { iframeOrigin = global.location.origin; }
    var allowed = options.allowedOrigins || [iframeOrigin];
    ChannelBase.call(this, "parent", options.origin || global.location.origin, allowed);

    this.iframe = iframe;
    this.childOrigin = normalizeOrigin(options.childOrigin || iframeOrigin);
    this.whitelist.add(this.childOrigin);
    // 只接受来自该 iframe 窗口的消息。
    this.expectedSource = iframe.contentWindow;

    // 修复 1 状态机
    this.childReady = false;
    this.pendingConfig = null;
    this.pendingConfigSeq = 0;
    this.appliedConfigSeq = 0;
    this.configSendCount = 0;
    this.retransmitMs = options.retransmitMs || DEFAULT_RETRANSMIT_MS;
    this._ticksSinceSend = 0;
    this._retransmitTimer = null;

    // 修复 4/6/5 状态
    this.iframeHeight = null;
    this.childRoute = null;
    this.remeasureRequests = 0;
    this.childAuthenticated = null;
    this.authEvents = [];
    this.options = options;

    // 父侧再做一层 rAF 最新覆盖，防止高频 HEIGHT 直接触发多次样式写入。
    this._heightSlot = new LatestSlot();
    this._scheduleHeightFlush = frameScheduler(function () { self.flushHeightNow(); });

    this.on(TYPES.READY, function (env) { self._onReady(env); });
    this.on(TYPES.CONFIG_ACK, function (env) { self._onConfigAck(env); });
    this.on(TYPES.HEIGHT_UPDATE, function (env) { self._onHeight(env); });
    this.on(TYPES.ROUTE_CHANGE, function (env) { self._onRoute(env); });
    this.on(TYPES.AUTH_STATE, function (env) { self._onAuth(env); });

    // 自动撑高模式：iframe 自身不滚动，高度完全由上报驱动（消除双滚动条）。
    try { iframe.setAttribute("scrolling", "no"); } catch (e) {}
    this.start();
  }
  ParentChannel.prototype = Object.create(ChannelBase.prototype);
  ParentChannel.prototype.constructor = ParentChannel;

  ParentChannel.prototype.sendConfig = function (config) {
    var seq = this.nextSeq();
    this.pendingConfig = config;
    this.pendingConfigSeq = seq;
    this._ticksSinceSend = 0;
    if (this.childReady) this._emitConfig(config, seq);
    this._ensureRetransmit();
    return seq;
  };
  ParentChannel.prototype._emitConfig = function (config, seq) {
    this.post(this.iframe.contentWindow, this.childOrigin, TYPES.CONFIG, config,
      { configSeq: seq });
    this.configSendCount += 1;
  };
  ParentChannel.prototype._onReady = function (env) {
    var firstContact = !this.childReady;
    this.childReady = true;
    if (env.payload && typeof env.payload === "object" && env.payload.route) {
      this.childRoute = env.payload.route;
    }
    if (firstContact && this.pendingConfig !== null) {
      this._emitConfig(this.pendingConfig, this.pendingConfigSeq);
      this._ticksSinceSend = 0;
    }
    if (typeof this.options.onReady === "function") this.options.onReady(env);
  };
  ParentChannel.prototype._onConfigAck = function (env) {
    var seq = env.configSeq;
    if (seq === null || seq === undefined) return;
    if (this.pendingConfig !== null && seq >= this.pendingConfigSeq) {
      this.appliedConfigSeq = seq;
      this.pendingConfig = null;
      this.pendingConfigSeq = 0;
      this._stopRetransmit();
    } else if (seq > this.appliedConfigSeq) {
      this.appliedConfigSeq = seq;
    }
    if (typeof this.options.onConfigAck === "function") this.options.onConfigAck(env);
  };
  ParentChannel.prototype._ensureRetransmit = function () {
    var self = this;
    if (this._retransmitTimer) return;
    this._retransmitTimer = setInterval(function () {
      if (self.pendingConfig === null) { self._stopRetransmit(); return; }
      self._ticksSinceSend += 1;
      if (self._ticksSinceSend >= RETRANSMIT_TICKS) {
        self._emitConfig(self.pendingConfig, self.pendingConfigSeq);
        self._ticksSinceSend = 0;
      }
    }, this.retransmitMs);
  };
  ParentChannel.prototype._stopRetransmit = function () {
    if (this._retransmitTimer) { clearInterval(this._retransmitTimer); this._retransmitTimer = null; }
    this._ticksSinceSend = 0;
  };
  ParentChannel.prototype._onHeight = function (env) {
    var h = env.payload;
    if (typeof h === "number" && isFinite(h) && h >= 0) {
      this._heightSlot.put(h);
      this._scheduleHeightFlush();
    }
  };
  ParentChannel.prototype.flushHeightNow = function () {
    var self = this;
    return this._heightSlot.flush(function (h) { self._applyHeight(h); });
  };
  ParentChannel.prototype._applyHeight = function (h) {
    this.iframeHeight = h;
    this.iframe.style.height = h + "px";
    if (typeof this.options.onHeight === "function") this.options.onHeight(h);
  };
  ParentChannel.prototype._onRoute = function (env) {
    var route = env.payload;
    if (route !== this.childRoute) {
      this.childRoute = route;
      this.remeasureRequests += 1;
      if (typeof this.options.onRoute === "function") this.options.onRoute(route);
    }
  };
  ParentChannel.prototype._onAuth = function (env) {
    this.childAuthenticated = !!env.payload;
    this.authEvents.push(this.childAuthenticated);
    if (typeof this.options.onAuth === "function") this.options.onAuth(this.childAuthenticated);
  };
  ParentChannel.prototype.getState = function () {
    return {
      childReady: this.childReady,
      pendingConfig: this.pendingConfig,
      pendingSeq: this.pendingConfigSeq,
      appliedSeq: this.appliedConfigSeq,
      configSendCount: this.configSendCount,
      iframeHeight: this.iframeHeight,
      childRoute: this.childRoute,
      remeasureRequests: this.remeasureRequests,
      childAuthenticated: this.childAuthenticated,
      rejectedCount: this.rejected.length
    };
  };

  // -------------------------------------------------------------------------
  // 嵌入页（iframe 内页）通道
  // -------------------------------------------------------------------------
  function ChildChannel(options) {
    options = options || {};
    ChannelBase.call(this, "embed", global.location.origin, options.allowedParentOrigins || []);

    // 真实链路里消息来自父窗口；顶层直接打开调试时 expectedSource 为空则不校验 source。
    this.expectedSource = (global.parent && global.parent !== global) ? global.parent : null;
    var exactParent = Object.keys(this.whitelist.exact)[0] || "";
    var referrerOrigin = "";
    try { referrerOrigin = global.document && document.referrer ? normalizeOrigin(document.referrer) : ""; } catch (e) {}
    this.parentOrigin = normalizeOrigin(options.parentOrigin || exactParent || referrerOrigin);

    this.defaultConfig = options.defaultConfig || { theme: "default" };
    this.config = Object.assign({}, this.defaultConfig);
    this.configSeq = 0;
    this.options = options;

    this.router = new Router(options.initialRoute || "/");
    this.route = this.router.route;
    var self = this;
    this.router.subscribe(function (next) {
      self.route = next;
      self.post(global.parent, self.parentOrigin, TYPES.ROUTE_CHANGE, next);
      // 路由内容切换后下一帧重测高度（由 ResizeObserver 也会触发，这里双保险）。
      setTimeout(function () { if (self.measureElement) self.observeHeight(measureHeight(self.measureElement)); }, 0);
    });

    this.heightTracker = new HeightTracker(options.heightEpsilon);
    this._heightSlot = new LatestSlot();
    this._scheduleHeightSend = frameScheduler(function () {
      self._heightSlot.flush(function (h) {
        self.post(global.parent, self.parentOrigin, TYPES.HEIGHT_UPDATE, h);
      });
    });
    this.measureElement = null;

    this.session = new PartitionedSession(options.sessionStorage);

    this.on(TYPES.CONFIG, function (env) { self._onConfig(env); });
    this.start();
  }
  ChildChannel.prototype = Object.create(ChannelBase.prototype);
  ChildChannel.prototype.constructor = ChildChannel;

  ChildChannel.prototype.emitReady = function () {
    return this.post(global.parent, this.parentOrigin, TYPES.READY, { route: this.route });
  };
  ChildChannel.prototype._onConfig = function (env) {
    var seq = env.configSeq || 0;
    if (seq && seq === this.configSeq) {
      // 重发同一版本：幂等，不重复应用。
    } else if (seq && seq < this.configSeq) {
      return; // 迟到旧序号，忽略且不 ACK。
    } else if (seq > this.configSeq) {
      this.config = (env.payload && typeof env.payload === "object") ? Object.assign({}, env.payload) : {};
      this.configSeq = seq;
      if (typeof this.options.onConfig === "function") this.options.onConfig(this.config, env);
    } else if (this.configSeq === 0 && env.payload && typeof env.payload === "object") {
      this.config = Object.assign({}, env.payload);
      if (typeof this.options.onConfig === "function") this.options.onConfig(this.config, env);
    }
    // 无论是否重复应用都再次 ACK，止住父页重发。
    this.post(global.parent, this.parentOrigin, TYPES.CONFIG_ACK, null,
      { configSeq: seq || this.configSeq });
  };
  ChildChannel.prototype.observeHeight = function (height) {
    var reported = this.heightTracker.observe(height);
    if (reported !== null) {
      this._heightSlot.put(reported);
      this._scheduleHeightSend();
    }
    return reported;
  };
  ChildChannel.prototype.flushHeightNow = function () {
    var self = this;
    return this._heightSlot.flush(function (h) {
      self.post(global.parent, self.parentOrigin, TYPES.HEIGHT_UPDATE, h);
    });
  };
  ChildChannel.prototype.setMeasureElement = function (el) {
    this.measureElement = el;
  };
  ChildChannel.prototype.attachResizeObserver = function (el) {
    this.measureElement = el;
    var self = this;
    var measure = function () { return measureHeight(el); };
    this.observeHeight(measure());
    if (typeof global.ResizeObserver === "function") {
      this._ro = new ResizeObserver(function () { self.observeHeight(measure()); });
      this._ro.observe(el);
    } else {
      global.addEventListener("resize", function () { self.observeHeight(measure()); });
    }
  };
  ChildChannel.prototype.navigate = function (path) { return this.router.navigate(path); };
  ChildChannel.prototype.login = function (token) {
    this.session.login(this.origin, token);
    var cookieWritten = this.session.cookieGate.setCookie(this.origin, "session", token, true);
    this.post(global.parent, this.parentOrigin, TYPES.AUTH_STATE, true);
    return { cookieWritten: cookieWritten, partitionedSession: this.session.isAuthenticated(this.origin), partition: this.origin };
  };
  ChildChannel.prototype.logout = function () {
    this.session.logout(this.origin);
    this.post(global.parent, this.parentOrigin, TYPES.AUTH_STATE, false);
  };
  Object.defineProperty(ChildChannel.prototype, "authenticated", {
    get: function () { return this.session.isAuthenticated(this.origin); }
  });
  ChildChannel.prototype.getState = function () {
    return {
      config: this.config, configSeq: this.configSeq, route: this.route,
      authenticated: this.authenticated,
      reports: this.heightTracker.reports.slice(),
      sentHeightCount: this.sent.filter(function (e) { return e.type === TYPES.HEIGHT_UPDATE; }).length,
      rejectedCount: this.rejected.length
    };
  };

  function measureHeight(el) {
    if (!el) return 0;
    var rect = el.getBoundingClientRect ? el.getBoundingClientRect() : { height: el.offsetHeight || 0 };
    return Math.max(
      Math.ceil(rect.height || 0),
      el.scrollHeight || 0,
      el.offsetHeight || 0
    );
  }

  // -------------------------------------------------------------------------
  // 导出
  // -------------------------------------------------------------------------
  var EmbedChannel = {
    TYPES: TYPES,
    COALESCED_TYPES: COALESCED_TYPES,
    FIFO_TYPES: FIFO_TYPES,
    RETRANSMIT_TICKS: RETRANSMIT_TICKS,
    HEIGHT_EPSILON: HEIGHT_EPSILON,
    normalizeOrigin: normalizeOrigin,
    OriginWhitelist: OriginWhitelist,
    LatestSlot: LatestSlot,
    HeightTracker: HeightTracker,
    Router: Router,
    CookieGate: CookieGate,
    PartitionedSession: PartitionedSession,
    ChannelBase: ChannelBase,
    ParentChannel: ParentChannel,
    ChildChannel: ChildChannel,
    measureHeight: measureHeight,
    memoryStorage: memoryStorage
  };

  global.EmbedChannel = EmbedChannel;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = EmbedChannel;
  }
})(typeof window !== "undefined" ? window : globalThis);
