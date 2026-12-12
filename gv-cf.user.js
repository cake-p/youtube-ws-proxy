// ==UserScript==
// @name         GV CF — googlevideo: напрямую, а недоступные узлы через Cloudflare Worker
// @namespace    local.gvcf
// @version      1.0.1
// @description  Браузерная часть youtube-ws-proxy: пробует узел googlevideo напрямую, при зависании или «обрезке» переключает на Worker (/gv/), показывает таблицу узлов
// @match        https://*.youtube.com/*
// @run-at       document-start
// @grant        none
// @noframes
// ==/UserScript==

(function () {
  'use strict';
  if (window.__gvCf) return;
  window.__gvCf = true;

  // ===================== настройки =====================
  const CFG = {
    WORKER: 'https://NAME.SUBDOMAIN.workers.dev',   // адрес Worker'а (без / в конце)
    TOKEN: 'CHANGE_ME_LONG_RANDOM_STRING',          // секрет GV_TOKEN из Worker'а (не TOKEN: этот токен виден скриптам страницы)
    MODE: 'auto',            // auto: напрямую, при сбое Worker | worker: всё через Worker | off: ничего не менять
    DIRECT_TIMEOUT_MS: 3000, // ждать заголовки ответа напрямую, потом уйти на Worker
    WORKER_TIMEOUT_MS: 8000, // то же для Worker'а
    DATA_TIMEOUT_MS: 4000,   // тишина после запроса дольше этого = «обрезан»
    STALL_MAX_KB: 96,        // «обрезан», только если по запросу пришло меньше стольких КБ
    HEALTHY_KB: 256,         // путь, отдавший по одному запросу больше стольких КБ, обрезанным не считается
    TTL_S: 600,              // сколько помнить решение по узлу
    XHR_ON_STALL: 'learn',   // для XHR: learn = только запомнить, abort = ещё и оборвать запрос
    FORCE_HOSTS: [],         // узлы, которые всегда идут через Worker
    IMPORT_GVWATCH: true,    // добавлять в принудительные узлы, помеченные скриптом GV Watch
    KEEP_S: 180,             // сколько показывать в таблице узел без запросов
  };

  const LS = 'gvcf.v1';
  const LS_MODE = 'gvcf.mode';

  // ===================== хранилище решений =====================
  let st = { dec: {} };
  try {
    const raw = localStorage.getItem(LS);
    if (raw) st = JSON.parse(raw);
    if (!st || !st.dec) st = { dec: {} };
    const m = localStorage.getItem(LS_MODE);
    if (m === 'auto' || m === 'worker' || m === 'off') CFG.MODE = m;
  } catch (e) { st = { dec: {} }; }

  let dirty = false;
  // Another tab may have saved since this tab loaded. Keep the entry with the later expiry for each host,
  // so tabs do not erase each other's decisions. A deliberate reset (save(true)) replaces instead.
  function mergeStored() {
    const other = JSON.parse(localStorage.getItem(LS) || 'null');
    if (!other || !other.dec) return;
    for (const h in other.dec) {
      const o = other.dec[h], m = st.dec[h];
      if (Array.isArray(o) && (o[0] === 'direct' || o[0] === 'worker') && typeof o[1] === 'number' && (!m || o[1] > m[1])) st.dec[h] = o;
    }
  }
  function save(replace) {
    if (!dirty) return;
    dirty = false;
    try {
      if (replace !== true) mergeStored();
      localStorage.setItem(LS, JSON.stringify(st));
    } catch (e) { /* квота */ }
  }
  setInterval(save, 3000);
  addEventListener('pagehide', save);

  const forced = new Set(CFG.FORCE_HOSTS.map(function (s) { return String(s).toLowerCase(); }));
  if (CFG.IMPORT_GVWATCH) {
    try {
      const w = JSON.parse(localStorage.getItem('gvwatch.v1') || 'null');
      if (w && w.hosts) for (const h in w.hosts) if (w.hosts[h].flag && h.indexOf('@') < 0) forced.add(h);
    } catch (e) { /* ignore */ }
  }

  function getDec(host) {
    if (forced.has(host)) return 'worker';
    const v = st.dec[host];
    if (v && v[1] > Date.now()) return v[0];
    return null;
  }
  function setDec(host, d) {
    if (forced.has(host)) return;
    const old = st.dec[host];
    if (!old || old[0] !== d) log('Решение: ' + short(host) + ' → ' + (d === 'worker' ? 'Worker' : 'напрямую'));
    st.dec[host] = [d, Date.now() + CFG.TTL_S * 1000];
    dirty = true;
    const keys = Object.keys(st.dec);
    if (keys.length > 400) {
      const now = Date.now();
      for (const k of keys) if (st.dec[k][1] < now) delete st.dec[k];
    }
  }
  function pick(host) {
    if (CFG.MODE === 'off') return 'direct';
    if (CFG.MODE === 'worker') return 'worker';
    return getDec(host) || 'try';
  }

  // ===================== утилиты =====================
  const EVENTS = [];
  function log(msg) {
    const d = new Date();
    const t = ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2) + ':' + ('0' + d.getSeconds()).slice(-2);
    EVENTS.push(t + ' ' + msg);
    if (EVENTS.length > 10) EVENTS.shift();
    console.info('[GV CF]', msg);
  }
  function short(host) { return host.replace('.googlevideo.com', ''); }

  function parseGv(u) {
    try {
      const url = new URL(u, location.href);
      if (!/\.googlevideo\.com$/.test(url.hostname)) return null;
      if (url.pathname.indexOf('/videoplayback') !== 0) return null;
      return url;
    } catch (e) { return null; }
  }
  function workerUrl(u) {
    return CFG.WORKER.replace(/\/+$/, '') + '/gv/' + u.hostname + u.pathname + u.search + (u.search ? '&' : '?') + '__k=' + encodeURIComponent(CFG.TOKEN);
  }

  // ===================== учёт узлов и запросов =====================
  const NODES = {};
  const stats = { w403: 0, cuts: 0, switched: 0 };
  function node(host) {
    return NODES[host] || (NODES[host] = {
      path: '?', active: 0, reqs: 0, down: 0, fails: 0, last: 0, lastDown: 0, ttfb: null,
      speed: 0, prevDown: 0, maxd: {}, cut: null, rq: new Set(),
    });
  }
  function startRq(host, path) {
    const nd = node(host), now = performance.now();
    const rq = { host: host, nd: nd, path: path, t0: now, tHead: 0, down: 0, lastDown: 0, done: false, stalled: false, fail: null, xhr: null, loaded: 0 };
    nd.rq.add(rq); nd.active++; nd.reqs++; nd.last = now; nd.path = path;
    return rq;
  }
  function rqHead(rq) {
    const now = performance.now();
    rq.tHead = now; rq.lastDown = now; rq.nd.ttfb = now - rq.t0;
  }
  function rqData(rq, n) {
    const now = performance.now(), nd = rq.nd;
    rq.down += n; rq.lastDown = now;
    nd.down += n; nd.lastDown = nd.last = now;
    if (rq.down > (nd.maxd[rq.path] || 0)) nd.maxd[rq.path] = rq.down;
  }
  function rqEnd(rq) {
    if (rq.done) return;
    rq.done = true; rq.nd.rq.delete(rq); rq.nd.active--;
  }
  // fromGv: the Worker tags every answer it proxied from googlevideo with x-gv-via; its own errors
  // (bad token, bad path, 502) lack the tag. An old Worker does not expose the tag, so it reads as false.
  function gvTagged(header) { return header === 'cf-worker'; }
  function workerHttpError(rq, status, fromGv) {
    // googlevideo's own 404/416/5xx say nothing about the Worker path. Only its 403 does:
    // the link is usually bound to the client IP, so the Worker (another IP) cannot fetch it.
    if (fromGv && status !== 403) return;
    stats.w403++;
    rq.nd.fails++;
    log((fromGv ? 'googlevideo ответил 403 через Worker для ' : 'Worker вернул ' + status + ' для ') + short(rq.host) + (
      fromGv ? ': ссылка, вероятно, привязана к IP'
        : (status === 403 ? ': неверный TOKEN (или Worker не обновлён)' : '')));
    setDec(rq.host, 'direct');
  }

  // сторож: запрос начат, а данные не идут (HTTP-уровень: знаем, когда ответ завершён)
  setInterval(function () {
    const now = performance.now();
    for (const host in NODES) {
      const nd = NODES[host];
      nd.rq.forEach(function (rq) {
        if (rq.stalled || rq.done) return;
        let stall = false;
        if (rq.tHead) {
          stall = now - rq.lastDown > CFG.DATA_TIMEOUT_MS && rq.down < CFG.STALL_MAX_KB * 1024 &&
            (nd.maxd[rq.path] || 0) < CFG.HEALTHY_KB * 1024;
        } else if (rq.xhr) {
          stall = now - rq.t0 > (rq.path === 'worker' ? CFG.WORKER_TIMEOUT_MS : CFG.DIRECT_TIMEOUT_MS);
        }
        if (stall) onStall(rq);
      });
    }
  }, 500);

  function onStall(rq, settled) {
    rq.stalled = true;
    const nd = rq.nd, other = rq.path === 'direct' ? 'worker' : 'direct';
    nd.fails++;
    if (rq.tHead) { stats.cuts++; nd.cut = [Date.now(), rq.down / 1024]; }
    if (CFG.MODE === 'auto') setDec(rq.host, other);
    log(short(rq.host) + (rq.path === 'direct' ? ' напрямую' : ' через Worker') + ': ' +
      (rq.tHead ? 'нет данных после запроса (получено ' + Math.round(rq.down / 1024) + ' КБ)' : 'нет ответа') +
      '. Дальше: ' + (other === 'worker' ? 'через Worker' : 'напрямую'));
    if (rq.fail) rq.fail(new TypeError('network error'));
    else if (!settled && rq.xhr && CFG.XHR_ON_STALL === 'abort') { try { rq.xhr.abort(); } catch (e) { /* ignore */ } }
  }

  // ===================== fetch =====================
  const origFetch = window.fetch;

  function wrapBody(res, rq, ac, shownUrl) {
    if (!res.body || [101, 204, 205, 304].indexOf(res.status) >= 0) { rqEnd(rq); return res; }
    const reader = res.body.getReader();
    const stream = new ReadableStream({
      start: function (c) {
        rq.fail = function (err) {
          try { c.error(err); } catch (e) { /* ignore */ }
          try { ac.abort(); } catch (e) { /* ignore */ }
          rqEnd(rq);
        };
      },
      pull: function (c) {
        return reader.read().then(function (r) {
          if (r.done) { rqEnd(rq); c.close(); return; }
          rqData(rq, r.value.byteLength);
          c.enqueue(r.value);
        }, function (e) { rqEnd(rq); try { c.error(e); } catch (_) { /* ignore */ } });
      },
      cancel: function (reason) {
        rqEnd(rq);
        try { ac.abort(); } catch (e) { /* ignore */ }
        try { return reader.cancel(reason); } catch (e) { return undefined; }
      },
    });
    const out = new Response(stream, { status: res.status, statusText: res.statusText, headers: res.headers });
    try {
      Object.defineProperty(out, 'url', { value: shownUrl });
      Object.defineProperty(out, 'redirected', { value: false });
      Object.defineProperty(out, 'type', { value: res.type });
    } catch (e) { /* ignore */ }
    return out;
  }

  // один заход по выбранному пути; бросает ошибку с флагом gvTimeout / gvNet при сбое до заголовков
  async function doFetch(path, input, init, u, isReq, headTimeout) {
    const rq = startRq(u.hostname, path);
    const ac = new AbortController();
    const userSignal = (init && init.signal) || (isReq && input.signal) || null;
    let userAborted = false;
    if (userSignal) {
      if (userSignal.aborted) { rqEnd(rq); throw new DOMException('Aborted', 'AbortError'); }
      userSignal.addEventListener('abort', function () { userAborted = true; ac.abort(); });
    }
    let req = input;
    if (path === 'worker') req = isReq ? new Request(workerUrl(u), input) : workerUrl(u);
    const init2 = Object.assign({}, init || {}, { signal: ac.signal });
    let timedOut = false;
    const timer = headTimeout ? setTimeout(function () { timedOut = true; ac.abort(); }, headTimeout) : null;
    let res;
    try {
      res = await origFetch.call(window, req, init2);
    } catch (e) {
      clearTimeout(timer);
      rqEnd(rq);
      if (userAborted) throw e;
      const err = new TypeError(timedOut ? 'gv head timeout' : (e && e.message) || 'network error');
      err.gvTimeout = timedOut;
      err.gvNet = true;
      throw err;
    }
    clearTimeout(timer);
    rqHead(rq);
    if (res.status >= 400) {
      // ошибочные ответы отдаём как есть и не отслеживаем (тело может и не читаться)
      if (path === 'worker') workerHttpError(rq, res.status, gvTagged(res.headers.get('x-gv-via')));
      rqEnd(rq);
      return res;
    }
    return wrapBody(res, rq, ac, u.href);
  }

  async function gvFetch(input, init, u, isReq, replayable) {
    const host = u.hostname, via = pick(host);
    const auto = CFG.MODE === 'auto';
    if (via === 'worker') {
      try {
        return await doFetch('worker', input, init, u, isReq, CFG.WORKER_TIMEOUT_MS);
      } catch (e) {
        if (!(e && e.gvNet) || !auto || !replayable) throw e;
        node(host).fails++;
        setDec(host, 'direct');
        stats.switched++;
        return await doFetch('direct', input, init, u, isReq, 0);
      }
    }
    try {
      return await doFetch('direct', input, init, u, isReq, CFG.MODE === 'off' ? 0 : CFG.DIRECT_TIMEOUT_MS);
    } catch (e) {
      if (!(e && e.gvNet) || !auto || !replayable) throw e;
      node(host).fails++;
      log(short(host) + ' не открывается напрямую, переключаю на Worker');
      setDec(host, 'worker');
      stats.switched++;
      return await doFetch('worker', input, init, u, isReq, CFG.WORKER_TIMEOUT_MS);
    }
  }

  if (typeof origFetch === 'function') {
    window.fetch = function (input, init) {
      let u = null, isReq = false;
      try {
        isReq = typeof Request !== 'undefined' && input instanceof Request;
        u = parseGv(typeof input === 'string' ? input : ((input && input.url) || String(input)));
      } catch (e) { /* ignore */ }
      if (!u) return origFetch.apply(this, arguments);
      const method = String((init && init.method) || (isReq && input.method) || 'GET').toUpperCase();
      const body = init && init.body;
      const replayable = !(isReq && method !== 'GET' && method !== 'HEAD') && !(body && typeof body.getReader === 'function');
      const self = this, args = arguments;
      // gvFetch is async: a bug in this script arrives as a rejection, which a synchronous try/catch never saw.
      // Network errors and aborts belong to the page; only an internal failure falls back to the native fetch.
      return gvFetch(input, init, u, isReq, replayable).catch(function (e) {
        if (!replayable || (e && (e.gvNet || e.name === 'AbortError'))) throw e;
        return origFetch.apply(self, args);
      });
    };
  }

  // ===================== XHR =====================
  const xo = XMLHttpRequest.prototype.open;
  const xs = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url) {
    const u = parseGv(String(url));
    this.__gv = null;
    if (u) {
      const via = pick(u.hostname) === 'worker' ? 'worker' : 'direct';
      this.__gv = { u: u, via: via };
      if (via === 'worker') {
        const a = Array.prototype.slice.call(arguments);
        a[1] = workerUrl(u);
        return xo.apply(this, a);
      }
    }
    return xo.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function () {
    const g = this.__gv;
    if (g) {
      const x = this, rq = startRq(g.u.hostname, g.via);
      rq.xhr = x;
      x.addEventListener('readystatechange', function () {
        if (x.readyState === 2 && !rq.tHead) {
          rqHead(rq);
          if (g.via === 'worker' && x.status >= 400) workerHttpError(rq, x.status, gvTagged(x.getResponseHeader('x-gv-via')));
        }
      });
      x.addEventListener('progress', function (e) {
        const d = e.loaded - rq.loaded;
        rq.loaded = e.loaded;
        if (d > 0) rqData(rq, d);
      });
      // No response at all (refused, reset, CORS, timeout). An XHR cannot be replayed from here, but the page's
      // own retry should take the other path, so record the outcome like a stall.
      const noResponse = function () { if (!rq.tHead && !rq.stalled) onStall(rq, true); };
      x.addEventListener('error', noResponse);
      x.addEventListener('timeout', noResponse);
      x.addEventListener('loadend', function () { rqEnd(rq); });
    }
    return xs.apply(this, arguments);
  };

  // ===================== состояние Worker'а =====================
  let workerState = 'проверяю…';
  async function checkWorker() {
    if (CFG.TOKEN === 'CHANGE_ME_LONG_RANDOM_STRING' || /NAME\.SUBDOMAIN/.test(CFG.WORKER)) {
      workerState = 'не настроен: укажи WORKER и TOKEN в начале скрипта';
      return;
    }
    try {
      const r = await origFetch.call(window, CFG.WORKER.replace(/\/+$/, '') + '/diag?__k=' + encodeURIComponent(CFG.TOKEN));
      if (r.status === 200) {
        const j = await r.json();
        workerState = 'OK, дата-центр ' + (j.colo || '?') + ', исходящий IP ' + (j.egress_ip || '?');
      } else if (r.status === 403) workerState = 'ОШИБКА 403: неверный TOKEN';
      else if (r.status === 500) workerState = 'ОШИБКА 500: в Worker\'е не задан секрет TOKEN или он короче 32 символов';
      else workerState = 'ОШИБКА ' + r.status;
    } catch (e) {
      workerState = 'НЕДОСТУПЕН: ' + (e && e.message) + ' (workers.dev заблокирован или нет CORS: обнови код Worker\'а)';
    }
  }
  setTimeout(checkWorker, 1500);
  setInterval(checkWorker, 60000);

  // ===================== таблица =====================
  let lastSpeedT = performance.now();
  function updateSpeeds() {
    const now = performance.now(), dt = Math.max(0.2, (now - lastSpeedT) / 1000);
    lastSpeedT = now;
    for (const h in NODES) {
      const nd = NODES[h];
      nd.speed = (nd.down - nd.prevDown) / 1024 / dt;
      nd.prevDown = nd.down;
    }
  }

  function rows() {
    const now = performance.now(), out = [];
    for (const host in NODES) {
      const nd = NODES[host];
      const idle = nd.last ? (now - nd.last) / 1000 : 1e9;
      if (nd.active === 0 && idle > CFG.KEEP_S) continue;
      let waiting = 0;
      nd.rq.forEach(function (rq) { if (!rq.tHead) waiting = Math.max(waiting, (now - rq.t0) / 1000); });
      const quiet = nd.lastDown ? (now - nd.lastDown) / 1000 : null;
      let state, level;
      if (nd.active === 0) { state = 'нет запросов (' + Math.round(idle) + ' с назад)'; level = 0; }
      else if (waiting > 6) { state = 'ЗАВИС: нет ответа ' + Math.round(waiting) + ' с'; level = 3; }
      else if (waiting > 2.5) { state = 'ждёт ответа ' + Math.round(waiting) + ' с'; level = 2; }
      else if (nd.speed >= 1) { state = 'работает'; level = 1; }
      else if (quiet !== null && quiet > 6) { state = 'нет данных ' + Math.round(quiet) + ' с'; level = 2; }
      else { state = 'простой'; level = 0; }
      if (nd.cut && Date.now() - nd.cut[0] < 600000) { state += ' | ОБРЕЗАН на ' + Math.round(nd.cut[1]) + ' КБ'; level = Math.max(level, nd.active ? 2 : 3); }
      const dec = getDec(host);
      out.push({ host: host, nd: nd, state: state, level: level, dec: dec, forced: forced.has(host) });
    }
    out.sort(function (a, b) { return (b.nd.active - a.nd.active) || (b.nd.speed - a.nd.speed) || (b.nd.last - a.nd.last); });
    return out;
  }

  function pathLabel(r) {
    const p = r.nd.path === 'worker' ? 'Worker' : (r.nd.path === 'direct' ? 'прямой' : '—');
    return p + (r.forced ? '*' : '');
  }

  function lines() {
    const rs = rows();
    const total = rs.reduce(function (s, r) { return s + r.nd.active; }, 0);
    const out = [];
    out.push('Режим: ' + CFG.MODE + ' | Worker: ' + workerState);
    out.push('узлов: ' + rs.length + ' | запросов в работе: ' + total + ' | переключений: ' + stats.switched + ' | обрезаний: ' + stats.cuts + ' | ошибок Worker и 403 googlevideo: ' + stats.w403);
    out.push(['Узел'.padEnd(26), 'Путь'.padEnd(8), 'Зап'.padStart(4), '↓КБ/с'.padStart(7), '↓МБ'.padStart(7), 'TTFB'.padStart(8), 'Сбои'.padStart(5), ' Состояние'].join(' '));
    rs.forEach(function (r) {
      const nd = r.nd;
      out.push([short(r.host).slice(0, 26).padEnd(26), pathLabel(r).padEnd(8), String(nd.active).padStart(4),
        nd.speed.toFixed(0).padStart(7), (nd.down / 1048576).toFixed(1).padStart(7),
        (nd.ttfb === null ? '—' : Math.round(nd.ttfb) + ' мс').padStart(8), String(nd.fails).padStart(5), ' ' + r.state].join(' '));
    });
    return out;
  }

  // ---------- интерфейс (без innerHTML: у YouTube включены Trusted Types) ----------
  let badge = null, panel = null, listBox = null, statusBox = null, modeBtn = null;
  function el(tag, style, text) {
    const e = document.createElement(tag);
    if (style) Object.assign(e.style, style);
    if (text != null) e.textContent = text;
    return e;
  }
  function setStatus(t) { if (statusBox) statusBox.textContent = t; }

  const COLORS = ['#9aa0a6', '#81c995', '#fdd663', '#f28b82'];
  function render() {
    if (!listBox) return;
    updateSpeeds();
    listBox.textContent = '';
    const rs = rows();
    const cols = '1.6fr 58px 34px 56px 46px 58px 38px 2.4fr';
    const head = el('div', { display: 'grid', gridTemplateColumns: cols, gap: '4px', color: '#9aa0a6', borderBottom: '1px solid #555', padding: '2px 0' });
    ['Узел', 'Путь', 'Зап', '↓КБ/с', '↓МБ', 'TTFB', 'Сбои', 'Состояние'].forEach(function (t) { head.appendChild(el('div', null, t)); });
    listBox.appendChild(head);
    if (!rs.length) listBox.appendChild(el('div', { padding: '8px 0', color: '#9aa0a6' }, 'Пока нет запросов к googlevideo. Запусти видео.'));
    rs.forEach(function (r) {
      const nd = r.nd;
      const line = el('div', { display: 'grid', gridTemplateColumns: cols, gap: '4px', padding: '3px 0', borderBottom: '1px solid #333', whiteSpace: 'nowrap', color: COLORS[r.level] });
      const name = el('div', { overflow: 'hidden', textOverflow: 'ellipsis' }, short(r.host));
      name.title = r.host;
      line.appendChild(name);
      [pathLabel(r), nd.active, nd.speed.toFixed(0), (nd.down / 1048576).toFixed(1),
        nd.ttfb === null ? '—' : Math.round(nd.ttfb) + ' мс', nd.fails, r.state].forEach(function (v) { line.appendChild(el('div', { overflow: 'hidden', textOverflow: 'ellipsis' }, String(v))); });
      listBox.appendChild(line);
    });
    const head2 = el('div', { marginTop: '6px', color: workerState.indexOf('OK') === 0 ? '#81c995' : '#f28b82' }, 'Worker: ' + workerState);
    listBox.insertBefore(head2, listBox.firstChild);
    if (EVENTS.length) {
      listBox.appendChild(el('div', { marginTop: '8px', color: '#9aa0a6' }, 'Последние события:'));
      EVENTS.slice().reverse().forEach(function (e) { listBox.appendChild(el('div', { color: '#bdc1c6' }, '  ' + e)); });
    }
    if (modeBtn) modeBtn.textContent = 'Режим: ' + CFG.MODE;
    updateBadge();
  }

  function updateBadge() {
    if (!badge) return;
    let n = 0;
    for (const h in NODES) if (getDec(h) === 'worker') n++;
    badge.textContent = n ? 'GV ' + n : 'GV';
    badge.style.background = stats.w403 >= 3 ? '#b3261e' : (n ? '#b06000' : '#1f6f43');
  }
  setInterval(updateBadge, 2000);

  function copy(text, label) {
    if (!text) { setStatus('Список пуст'); return; }
    const count = text.split('\n').filter(Boolean).length;
    const ok = function () { setStatus(label + ': скопировано строк — ' + count); };
    const fb = function () {
      const ta = el('textarea'); ta.value = text; document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); ok(); } catch (e) { setStatus('Не удалось скопировать, текст в консоли'); console.log(text); }
      ta.remove();
    };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(ok, fb); else fb();
  }

  function workerHosts() {
    const set = new Set(forced);
    for (const h in st.dec) if (st.dec[h][0] === 'worker' && st.dec[h][1] > Date.now()) set.add(h);
    return Array.from(set).sort();
  }
  function csv() {
    const head = 'host,path,decision,requests,down_kb,fails,ttfb_ms,cut_kb';
    return [head].concat(Object.keys(NODES).map(function (h) {
      const n = NODES[h];
      return [h, n.path, getDec(h) || '', n.reqs, Math.round(n.down / 1024), n.fails, n.ttfb === null ? '' : Math.round(n.ttfb), n.cut ? Math.round(n.cut[1]) : ''].join(',');
    })).join('\n');
  }

  function btn(text, fn) {
    const b = el('button', { background: '#303134', color: '#e8eaed', border: '1px solid #5f6368', borderRadius: '6px', padding: '5px 8px', cursor: 'pointer', font: 'inherit' }, text);
    b.addEventListener('click', fn);
    return b;
  }

  function toggle() {
    if (!panel) return;
    const open = panel.style.display === 'none';
    panel.style.display = open ? 'block' : 'none';
    if (open) render();
  }

  function buildUI() {
    if (badge || !document.body) return;
    const font = '12px/1.3 system-ui, Segoe UI, sans-serif';
    badge = el('div', { position: 'fixed', left: '12px', bottom: '12px', zIndex: '2147483646', background: '#1f6f43', color: '#fff', font: font, padding: '6px 9px', borderRadius: '12px', cursor: 'pointer', opacity: '0.85', userSelect: 'none' }, 'GV');
    badge.title = 'GV CF (Alt+Shift+G)';
    badge.addEventListener('click', toggle);
    panel = el('div', { position: 'fixed', left: '12px', bottom: '46px', zIndex: '2147483647', width: 'min(760px, calc(100vw - 24px))', maxHeight: '72vh', overflow: 'auto', background: '#202124', color: '#e8eaed', font: font, border: '1px solid #5f6368', borderRadius: '10px', padding: '10px', boxShadow: '0 4px 20px rgba(0,0,0,.5)', display: 'none' });
    panel.appendChild(el('div', { fontWeight: '600', marginBottom: '6px' }, 'GV CF: узлы googlevideo (прямой / через Worker)'));
    listBox = el('div');
    const bar = el('div', { display: 'flex', flexWrap: 'wrap', gap: '6px', marginTop: '8px' });
    modeBtn = btn('Режим: ' + CFG.MODE, function () {
      CFG.MODE = CFG.MODE === 'auto' ? 'worker' : (CFG.MODE === 'worker' ? 'off' : 'auto');
      try { localStorage.setItem(LS_MODE, CFG.MODE); } catch (e) { /* ignore */ }
      render();
    });
    bar.appendChild(modeBtn);
    bar.appendChild(btn('gv-bad.txt', function () { copy(workerHosts().join('\n'), 'узлы через Worker'); }));
    bar.appendChild(btn('CSV', function () { copy(csv(), 'CSV'); }));
    bar.appendChild(btn('Проверить Worker', function () { workerState = 'проверяю…'; render(); checkWorker().then(render); }));
    bar.appendChild(btn('Сбросить решения', function () { st.dec = {}; dirty = true; save(true); stats.w403 = 0; setStatus('Решения сброшены'); render(); }));
    bar.appendChild(btn('Закрыть', toggle));
    statusBox = el('div', { marginTop: '6px', color: '#9aa0a6' }, '');
    panel.appendChild(listBox); panel.appendChild(bar); panel.appendChild(statusBox);
    document.body.appendChild(panel);
    document.body.appendChild(badge);
    updateBadge();
    setInterval(function () { if (panel.style.display !== 'none') render(); }, 2000);
  }
  if (document.body) buildUI(); else document.addEventListener('DOMContentLoaded', buildUI);
  addEventListener('keydown', function (e) { if (e.altKey && e.shiftKey && e.code === 'KeyG') toggle(); });

  // ===================== консольный API =====================
  // CFG holds TOKEN; with @grant none any page script can read window.gvCf, so never export it.
  window.gvCf = {
    cfg: Object.freeze({ MODE: CFG.MODE, WORKER_SET: !/NAME\.SUBDOMAIN/.test(CFG.WORKER) }),
    nodes: NODES,
    lines: lines,
    report: function () { console.log(lines().join('\n')); },
    force: function (h) { forced.add(String(h).toLowerCase()); },
    unforce: function (h) { forced.delete(String(h).toLowerCase()); },
    reset: function () { st.dec = {}; dirty = true; save(true); },
    // Anything but the three known modes leaves the mode unchanged; the current mode is returned.
    mode: function (m) {
      if (m === 'auto' || m === 'worker' || m === 'off') { CFG.MODE = m; try { localStorage.setItem(LS_MODE, m); } catch (e) { /* ignore */ } }
      return CFG.MODE;
    },
    check: function () { return checkWorker().then(function () { return workerState; }); },
  };
})();
