// yt-proxy-worker.js — один Cloudflare Worker для обоих клиентов
//
//   youtube-ws-proxy.py ->  WebSocket  /ws?dst=<host>&k=TOKEN      (TCP-реле, TLS сквозной)
//   gv-cf.user.js     ->  HTTP       /gv/<host>/videoplayback?...&__k=TOKEN
//   оба клиента       ->  проверка   /diag?__k=TOKEN             (режимы, дата-центр, исходящий IP)
//
// Установка (через панель Cloudflare):
//   1. Workers & Pages -> Create -> Hello World -> Edit code -> вставить этот файл -> Deploy.
//   2. Settings -> Variables and Secrets -> Add -> тип Secret, имя TOKEN, значение — длинная случайная строка.
//      (Либо впиши её в TOKEN_FALLBACK ниже, но секрет надёжнее.)
//      Токен — не короче 32 символов (MIN_TOKEN_LENGTH); с более коротким Worker отвечает 500.
//   3. TOKEN укажи в youtube-ws-proxy.py (--token). Он открывает все маршруты, включая /ws (любой TCP).
//   4. Для gv-cf.user.js создай второй секрет GV_TOKEN (другая случайная строка) и впиши в скрипт его.
//      Токен userscript виден скриптам страницы youtube.com, поэтому он открывает только /gv/ и /diag.
//
// Необязательные переменные окружения:
//   GV_TOKEN         — токен только для /gv/ и /diag (для userscript); не короче 32 символов, не равен TOKEN
//   ALLOWED_ORIGINS  — через запятую, откуда разрешён CORS (по умолчанию YouTube)
//   TCP_IP_CIDRS     — allowlist IP/CIDR для /ws; по умолчанию пустой (IP запрещены)
//   TCP_PORTS        — allowlist портов для /ws: числа и диапазоны через запятую ("80,443,8000-8100");
//                      по умолчанию "80,443"
//   TCP_IDLE_SECONDS — через сколько секунд без трафика /ws-туннель закрывается; по умолчанию 600, 0 — не закрывать

import { connect } from "cloudflare:sockets";

const VERSION = "2.3";
const PLACEHOLDER = "CHANGE_ME_LONG_RANDOM_STRING";
// Tokens travel in the URL query and there is no rate limit on guesses, so length is the only brake.
// The client generates 40-character tokens (ytws_client/setup_help.py).
const MIN_TOKEN_LENGTH = 32;
const DEFAULT_TCP_PORTS = "80,443";
const DEFAULT_TCP_IDLE_SECONDS = 600;
// Messages from the client wait in a promise chain until the destination accepts them; the Workers
// WebSocket API has no receive backpressure, so a cap is the only protection for the isolate's memory.
const MAX_QUEUED_BYTES = 8 * 1024 * 1024;
const MAX_CONNECT_ATTEMPTS = 3;
const TOKEN_FALLBACK = PLACEHOLDER;

const DEFAULT_ORIGINS = ["https://www.youtube.com", "https://youtube.com", "https://m.youtube.com", "https://music.youtube.com",
  "https://tv.youtube.com", "https://studio.youtube.com"];
const CF_BLOCKED_TCP_PORTS = new Set([25]);

// HTTP-режим: только узлы googlevideo.com и путь /videoplayback
const GV_HOST = /^(?:[a-z0-9-]+\.)+googlevideo\.com$/;
const GV_PATH = /^\/gv\/([^/]+)(\/videoplayback(?:\/.*)?)$/;

// какие заголовки клиента пересылаем в googlevideo (куки — никогда)
const FWD_REQ_HEADERS = ["range", "content-type", "accept", "accept-language", "user-agent", "origin", "referer"];
// что вырезаем из ответа
const DROP_RES_HEADERS = ["set-cookie", "content-security-policy", "content-security-policy-report-only", "strict-transport-security", "alt-svc", "report-to", "nel"];

// ===== конфигурация из окружения =====
function makeCfg(env) {
  env = env || {};
  const token = String(env.TOKEN || TOKEN_FALLBACK);
  const gvToken = String(env.GV_TOKEN || "");
  // Fail loudly: a GV_TOKEN equal to TOKEN would silently remove the scope separation.
  if (gvToken && (gvToken.length < MIN_TOKEN_LENGTH || gvToken === token)) {
    throw new Error("GV_TOKEN must be at least " + MIN_TOKEN_LENGTH + " characters and differ from TOKEN");
  }
  return {
    token,
    gvToken,
    configured: token !== PLACEHOLDER && token.length >= MIN_TOKEN_LENGTH,
    origins: v_origins(env.ALLOWED_ORIGINS),
    tcpIpCidrs: parseCidrs(env.TCP_IP_CIDRS || ""),
    tcpPorts: parsePorts(env.TCP_PORTS || DEFAULT_TCP_PORTS),
    tcpIdleMs: parseIdleSeconds(env.TCP_IDLE_SECONDS),
  };
}

// Seconds without traffic in either direction before a /ws tunnel is closed; 0 disables it.
// Fails loudly like the other settings.
function parseIdleSeconds(value) {
  if (value === undefined || value === null || String(value).trim() === "") return DEFAULT_TCP_IDLE_SECONDS * 1000;
  const seconds = Number(value);
  if (!Number.isFinite(seconds) || seconds < 0 || seconds > 86400) throw new Error("invalid TCP_IDLE_SECONDS");
  return seconds * 1000;
}

// "80,443,8000-8100" -> [[80, 80], [443, 443], [8000, 8100]]. Fails loudly: a typo must not silently widen or close ports.
function parsePorts(value) {
  return String(value).split(",").map((entry) => {
    const m = /^\s*(\d{1,5})(?:\s*-\s*(\d{1,5}))?\s*$/.exec(entry);
    if (!m) throw new Error("invalid TCP_PORTS entry");
    const lo = Number(m[1]);
    const hi = m[2] === undefined ? lo : Number(m[2]);
    if (lo < 1 || hi > 65535 || lo > hi) throw new Error("invalid TCP_PORTS range");
    return [lo, hi];
  });
}

function portAllowed(cfg, port) {
  return cfg.tcpPorts.some(([lo, hi]) => port >= lo && port <= hi);
}

// Best-effort constant-time comparison: the loop length depends only on the secret, not on the guess.
function safeEqual(presented, secret) {
  const a = new TextEncoder().encode(String(presented == null ? "" : presented));
  const b = new TextEncoder().encode(String(secret));
  let diff = a.length ^ b.length;
  for (let i = 0; i < b.length; i++) diff |= (i < a.length ? a[i] : 0) ^ b[i];
  return diff === 0;
}
function v_origins(v) {
  return v ? String(v).split(",").map((s) => s.trim()).filter(Boolean) : DEFAULT_ORIGINS;
}

function presentedKey(url) {
  return url.searchParams.get("__k") || url.searchParams.get("k");
}

// scope "full" (/ws): only TOKEN. scope "gv" (/gv/, /diag): TOKEN or, if set, GV_TOKEN.
function authorized(cfg, url, scope) {
  if (!cfg.configured) return false;
  const k = presentedKey(url);
  const full = safeEqual(k, cfg.token);
  const gv = scope === "gv" && cfg.gvToken !== "" && safeEqual(k, cfg.gvToken);
  return full || gv;
}

function corsHeaders(cfg, request) {
  const h = new Headers();
  const origin = request.headers.get("origin");
  if (origin && cfg.origins.includes(origin)) {
    h.set("access-control-allow-origin", origin);
    h.set("access-control-allow-credentials", "true");
    h.set("vary", "Origin");
  }
  return h;
}

function deny(cfg, request, status, text) {
  return new Response(text, { status, headers: corsHeaders(cfg, request) });
}

// общая проверка доступа: 500 — нет токена в Worker'е, 403 — неверный токен
function gate(cfg, request, url, scope) {
  if (!cfg.configured) return deny(cfg, request, 500, "TOKEN не задан или короче " + MIN_TOKEN_LENGTH + " символов (Settings -> Variables and Secrets)");
  if (!authorized(cfg, url, scope)) return deny(cfg, request, 403, "forbidden");
  return null;
}

// ===== HTTP-режим (userscript) =====
async function handleGv(cfg, request, url) {
  if (request.method === "OPTIONS") {
    const bad = gate(cfg, request, url, "gv");
    if (bad) return bad;
    const h = corsHeaders(cfg, request);
    h.set("access-control-allow-methods", "GET, POST, HEAD, OPTIONS");
    h.set("access-control-allow-headers", request.headers.get("access-control-request-headers") || "*");
    h.set("access-control-max-age", "86400");
    return new Response(null, { status: 204, headers: h });
  }
  const bad = gate(cfg, request, url, "gv");
  if (bad) return bad;

  const m = url.pathname.match(GV_PATH);
  if (!m) return deny(cfg, request, 400, "bad path");
  const host = m[1].toLowerCase();
  if (!GV_HOST.test(host)) return deny(cfg, request, 400, "bad host");

  const target = new URL("https://" + host + m[2]);
  // убираем только наши параметры, остальной query не трогаем (подпись googlevideo чувствительна к кодированию)
  const qs = url.search.slice(1).split("&").filter((p) => p && !p.startsWith("__k=") && !p.startsWith("k=")).join("&");
  target.search = qs ? "?" + qs : "";

  const headers = new Headers();
  for (const name of FWD_REQ_HEADERS) {
    const v = request.headers.get(name);
    if (v) headers.set(name, v);
  }
  const init = { method: request.method, headers, redirect: "manual" };
  if (request.method !== "GET" && request.method !== "HEAD") init.body = request.body;

  let up;
  try {
    up = await fetch(target.toString(), init);
  } catch (e) {
    return deny(cfg, request, 502, "upstream error: " + (e && e.message));
  }

  const rh = new Headers();
  for (const [k, v] of up.headers) {
    const lk = k.toLowerCase();
    if (DROP_RES_HEADERS.includes(lk) || lk.startsWith("access-control-")) continue;
    rh.append(k, v);
  }
  if (up.headers.get("content-encoding")) {
    rh.delete("content-length");
    rh.delete("content-encoding");
  }
  for (const [k, v] of corsHeaders(cfg, request)) rh.set(k, v);
  // x-gv-via marks answers that came from googlevideo through this Worker; the Worker's own errors lack it.
  // It must be exposed, or the userscript cannot read it cross-origin.
  rh.set("access-control-expose-headers", [...up.headers.keys(), "x-gv-via"].join(","));
  rh.set("x-gv-via", "cf-worker");

  // редиректы googlevideo (на другой узел) тоже прогоняем через Worker
  if (up.status >= 300 && up.status < 400) {
    const loc = up.headers.get("location");
    if (loc) {
      try {
        const lu = new URL(loc, target);
        if (GV_HOST.test(lu.hostname) && lu.pathname.indexOf("/videoplayback") === 0) {
          rh.set("location", url.origin + "/gv/" + lu.hostname + lu.pathname + lu.search + (lu.search ? "&" : "?") + "__k=" + encodeURIComponent(presentedKey(url)));
        }
      } catch (e) { /* оставляем как есть */ }
    }
  }
  return new Response(up.body, { status: up.status, statusText: up.statusText, headers: rh });
}

// ===== TCP-реле (Python-клиент) =====
function parseIp(value) {
  if (typeof value !== "string" || !value) return null;
  if (value.startsWith("::ffff:")) {
    const mapped = value.slice(7);
    const mappedOctets = mapped.split(".");
    if (mappedOctets.length !== 4 || !mappedOctets.every((part) => /^(0|[1-9]\d{0,2})$/.test(part) && Number(part) <= 255)) return null;
    return { family: 6, words: [0, 0, 0, 0, 0, 0xffff, (Number(mappedOctets[0]) << 8) | Number(mappedOctets[1]), (Number(mappedOctets[2]) << 8) | Number(mappedOctets[3])] };
  }
  const octets = value.split(".");
  if (octets.length === 4 && octets.every((part) => /^(0|[1-9]\d{0,2})$/.test(part) && Number(part) <= 255)) {
    return { family: 4, words: octets.map(Number) };
  }
  if (!value.includes(":") || !/^[0-9a-f:]+$/i.test(value)) return null;
  const halves = value.toLowerCase().split("::");
  if (halves.length > 2) return null;
  const left = halves[0] ? halves[0].split(":") : [];
  const right = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  if (left.concat(right).some((part) => !/^[0-9a-f]{1,4}$/.test(part))) return null;
  const missing = 8 - left.length - right.length;
  if ((halves.length === 1 && missing !== 0) || (halves.length === 2 && missing < 1)) return null;
  return { family: 6, words: left.concat(Array(missing).fill("0"), right).map((part) => parseInt(part || "0", 16)) };
}

function parseCidrs(value) {
  if (!value) return [];
  return String(value).split(",").map((entry) => {
    const parts = entry.trim().split("/");
    const ip = parseIp(parts[0]);
    if (!ip || parts.length > 2 || (parts.length === 2 && !/^\d+$/.test(parts[1]))) throw new Error("invalid TCP_IP_CIDRS entry");
    if (formatIp(ip) !== parts[0].toLowerCase()) throw new Error("TCP_IP_CIDRS address must be normalized");
    const bits = ip.family === 4 ? 32 : 128;
    const prefix = parts.length === 2 ? Number(parts[1]) : bits;
    if (prefix < 0 || prefix > bits) throw new Error("invalid TCP_IP_CIDRS prefix");
    const network = { ...ip, prefix };
    for (let index = 0; index < network.words.length; index++) {
      const width = ip.family === 4 ? 8 : 16;
      const used = Math.max(0, Math.min(width, prefix - index * width));
      if (used < width) {
        const hostBits = width - used;
        const hostMask = hostBits === width ? (1 << width) - 1 : (1 << hostBits) - 1;
        if ((network.words[index] & hostMask) !== 0) throw new Error("TCP_IP_CIDRS must contain network addresses");
      }
    }
    return network;
  });
}

function formatIp(ip) {
  if (ip.family === 4) return ip.words.join(".");
  const words = ip.words;
  let bestStart = -1;
  let bestLength = 1;
  for (let i = 0; i < words.length;) {
    if (words[i] !== 0) { i++; continue; }
    let end = i;
    while (end < words.length && words[end] === 0) end++;
    if (end - i > bestLength) { bestStart = i; bestLength = end - i; }
    i = end;
  }
  if (words.slice(0, 5).every((word) => word === 0) && words[5] === 0xffff) {
    const a = words[6] >> 8, b = words[6] & 255, c = words[7] >> 8, d = words[7] & 255;
    return `::ffff:${a}.${b}.${c}.${d}`;
  }
  if (bestStart < 0) return words.map((word) => word.toString(16)).join(":");
  const left = words.slice(0, bestStart).map((word) => word.toString(16)).join(":");
  const right = words.slice(bestStart + bestLength).map((word) => word.toString(16)).join(":");
  return left + "::" + right;
}

function cidrContains(cidr, ip) {
  if (cidr.family !== ip.family) return false;
  const width = cidr.family === 4 ? 8 : 16;
  for (let i = 0; i < cidr.words.length; i++) {
    const used = Math.max(0, Math.min(width, cidr.prefix - i * width));
    if (used && (cidr.words[i] >> (width - used)) !== (ip.words[i] >> (width - used))) return false;
  }
  return true;
}

const DENIED_IP_CIDRS = [
  "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
  "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16",
  "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
  "::/128", "::1/128", "::ffff:0.0.0.0/96", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "100::/64", "2001::/23",
  "2001:db8::/32", "fc00::/7", "fe80::/10", "ff00::/8",
  // Reserved or deprecated space that must never be a destination: ::/8 holds the IPv4-compatible
  // form (::7f00:1), 3fff::/20 is documentation (RFC 9637), fec0::/10 is deprecated site-local.
  "::/8", "3fff::/20", "fec0::/10",
].map((value) => {
  const [address, prefix] = value.split("/");
  const ip = parseIp(address);
  // Fail loudly: an unparsable entry would silently never match.
  if (!ip) throw new Error("invalid DENIED_IP_CIDRS entry: " + value);
  return { ...ip, prefix: Number(prefix) };
});

// Deny rules always take precedence over explicit IP allowlist entries.
function ipDenied(ip) {
  // IPv4-mapped IPv6: also check the embedded IPv4 against the IPv4 rules.
  const w = ip.words;
  if (ip.family === 6 && w.slice(0, 5).every((x) => x === 0) && w[5] === 0xffff) {
    if (ipDenied({ family: 4, words: [w[6] >> 8, w[6] & 255, w[7] >> 8, w[7] & 255] })) return true;
  }
  for (const cidr of DENIED_IP_CIDRS) {
    if (cidrContains(cidr, ip)) return true;
  }
  return false;
}

function ipAllowed(cfg, value) {
  const ip = parseIp(value);
  if (!ip || ipDenied(ip)) return false;
  return cfg.tcpIpCidrs.some((cidr) => cidrContains(cidr, ip));
}

function isValidDnsName(dst) {
  if (!dst || dst.length > 253 || !/^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*$/i.test(dst)) return false;
  if (dst === "localhost" || dst.endsWith(".localhost") || parseIp(dst) ||
      dst === "internal" || dst.endsWith(".internal") || dst === "local" || dst.endsWith(".local")) return false;
  return true;
}

async function resolveTcpTarget(hostname) {
  const lookup = async (type, recordType, family) => {
    const url = new URL("https://cloudflare-dns.com/dns-query");
    url.searchParams.set("name", hostname);
    url.searchParams.set("type", type);
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 2500);
    try {
      const response = await fetch(url.toString(), {
        headers: { Accept: "application/dns-json" },
        signal: controller.signal,
      });
      if (!response.ok) throw new Error("DNS lookup HTTP " + response.status);
      const result = await response.json();
      if (!result || result.Status !== 0) throw new Error("DNS lookup failed (rcode " + (result && result.Status) + ")");
      const answers = Array.isArray(result.Answer) ? result.Answer : [];
      return answers.filter((record) => record && record.type === recordType)
        .map((record) => ({ value: record.data, family }));
    } finally {
      clearTimeout(timeoutId);
    }
  };

  // One family failing (timeout, SERVFAIL) must not take down a name that the other family resolves.
  const settled = await Promise.allSettled([lookup("A", 1, 4), lookup("AAAA", 28, 6)]);
  const records = settled.flatMap((result) => (result.status === "fulfilled" ? result.value : []));
  if (!records.length || records.length > 32) throw new Error("DNS returned no usable A/AAAA records");

  const addresses = records.map((record) => {
    const ip = parseIp(record.value);
    if (!ip || ip.family !== record.family || ipDenied(ip)) {
      throw new Error("destination resolves to an internal or invalid IP");
    }
    return formatIp(ip);
  });
  return [...new Set(addresses)];
}

async function toBytes(data) {
  if (data instanceof ArrayBuffer) return new Uint8Array(data);
  if (ArrayBuffer.isView(data)) return new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
  if (typeof data === "string") return new TextEncoder().encode(data);
  if (data && typeof data.arrayBuffer === "function") return new Uint8Array(await data.arrayBuffer());
  return new Uint8Array();
}

function payloadSize(data) {
  if (typeof data === "string") return data.length;
  return (data && (data.byteLength || data.size)) || 0;
}

// Tries the validated addresses in order and returns the first socket that opened.
async function openTcp(targets, port) {
  const perAttemptMs = targets.length > 1 ? 4000 : 8000;
  let lastError = new Error("no address to connect to");
  for (const hostname of targets.slice(0, MAX_CONNECT_ATTEMPTS)) {
    let candidate;
    let timeoutId;
    try {
      candidate = connect({ hostname, port });
      await Promise.race([
        candidate.opened,
        new Promise((_, reject) => { timeoutId = setTimeout(() => reject(new Error("TCP open timeout")), perAttemptMs); }),
      ]);
      return candidate;
    } catch (e) {
      lastError = e;
      if (candidate) {
        try { candidate.close().catch(() => {}); } catch (closeError) { /* ignore */ }
      }
    } finally {
      clearTimeout(timeoutId);
    }
  }
  throw lastError;
}

async function handleTcp(cfg, request, url) {
  if ((request.headers.get("Upgrade") || "").toLowerCase() !== "websocket") {
    return new Response("Expected websocket", { status: 426 });
  }
  const bad = gate(cfg, request, url, "full");
  if (bad) return bad;

  const dstValues = url.searchParams.getAll("dst");
  const ipValues = url.searchParams.getAll("ip");
  const portValues = url.searchParams.getAll("port");
  if (dstValues.length > 1 || ipValues.length > 1 || portValues.length > 1) {
    return new Response("duplicate destination parameter", { status: 400 });
  }
  const dstInput = dstValues[0] || "";
  const dst = dstInput.toLowerCase();
  const ipText = ipValues.length ? ipValues[0] : null;
  const portText = portValues.length ? portValues[0] : null;
  const port = portText === null ? 443 : (/^(?:[1-9]\d{0,4})$/.test(portText) ? Number(portText) : NaN);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    return new Response("invalid port", { status: 400 });
  }
  if (!portAllowed(cfg, port)) return new Response("port not allowed", { status: 403 });
  if (CF_BLOCKED_TCP_PORTS.has(port)) return new Response("port blocked by platform", { status: 403 });
  if (ipText !== null) {
    const parsedIp = parseIp(ipText);
    if (dstValues.length > 0 || portValues.length === 0 || !parsedIp || formatIp(parsedIp) !== ipText || !ipAllowed(cfg, ipText)) {
      return new Response("ip not allowed", { status: 403 });
    }
  } else {
    const rawDst = (url.search.match(/[?&]dst=([^&]*)/) || [])[1];
    if (!rawDst || rawDst !== dstInput || !/^[\x00-\x7f]*$/.test(dstInput) || !isValidDnsName(dst)) return new Response("dst not allowed", { status: 403 });
  }

  let socket;
  let tcpReader;
  let tcpWriter;
  let pair;
  let client;
  let server;
  try {
    // Outbound SocketInfo.remoteAddress is the original host:port, not the resolved peer IP.
    // Resolve DNS first and pin the TCP connection to a validated literal address.
    const targets = ipText !== null ? [formatIp(parseIp(ipText))] : await resolveTcpTarget(dst);
    socket = await openTcp(targets, port);
    pair = new WebSocketPair();
    client = pair[0];
    server = pair[1];
    server.accept();
    tcpReader = socket.readable.getReader();
    tcpWriter = socket.writable.getWriter();
  } catch (e) {
    if (server) {
      try { server.close(1011, "tcp connect failed"); } catch (closeError) { /* ignore */ }
    }
    if (socket) {
      try { await socket.close(); } catch (closeError) { /* ignore */ }
    }
    return new Response("TCP connect failed", { status: 502 });
  }
  let closing = false;
  let idleTimer = null;
  let queuedBytes = 0;

  const shutdown = (code, reason) => {
    if (closing) return;
    closing = true;
    clearTimeout(idleTimer);
    try { server.close(code || 1000, reason || ""); } catch (e) { /* ignore */ }
    try { tcpReader.releaseLock(); } catch (e) { /* ignore */ }
    try { socket.close(); } catch (e) { /* ignore */ }
  };

  // быстрый отказ, если TCP не открылся
  if (socket.opened && typeof socket.opened.catch === "function") {
    socket.opened.catch(() => shutdown(1011, "tcp connect failed"));
  }

  // Any traffic in either direction restarts the idle timer.
  const touch = () => {
    if (!cfg.tcpIdleMs || closing) return;
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => shutdown(1001, "idle"), cfg.tcpIdleMs);
  };
  touch();

  // строго по порядку: цепочка промисов, чтобы сообщения не обгоняли друг друга
  let chain = Promise.resolve();
  server.addEventListener("message", (event) => {
    touch();
    const size = payloadSize(event.data);
    queuedBytes += size;
    if (queuedBytes > MAX_QUEUED_BYTES) {
      shutdown(1011, "client faster than destination");
      return;
    }
    chain = chain.then(async () => {
      if (closing) return;
      try {
        await tcpWriter.write(await toBytes(event.data));
      } catch (e) {
        shutdown(1011, "tcp write failed");
      } finally {
        queuedBytes -= size;
      }
    });
  });

  server.addEventListener("close", () => {
    chain = chain.then(async () => {
      try { await tcpWriter.close(); } catch (e) { /* ignore */ }
      shutdown(1000, "");
    });
  });
  server.addEventListener("error", () => shutdown(1011, "ws error"));

  (async () => {
    try {
      while (true) {
        const { value, done } = await tcpReader.read();
        if (done) break;
        if (value && !closing) { touch(); server.send(value); }
      }
    } catch (e) { /* соединение оборвалось */ }
    shutdown(1000, "");
  })();

  return new Response(null, { status: 101, webSocket: client });
}

// ===== диагностика (оба клиента) =====
let egressCache = { ip: null, t: 0 };
async function handleDiag(cfg, request, url) {
  const bad = gate(cfg, request, url, "gv");
  if (bad) return bad;
  if (!egressCache.ip || Date.now() - egressCache.t > 300000) {
    try {
      egressCache = { ip: (await (await fetch("https://api.ipify.org?format=json")).json()).ip, t: Date.now() };
    } catch (e) { /* ignore */ }
  }
  const cf = request.cf || {};
  return Response.json({
    ok: true,
    version: VERSION,
    modes: ["http", "tcp"],
    colo: cf.colo || null,
    country: cf.country || null,
    client_ip: request.headers.get("cf-connecting-ip"),
    egress_ip: egressCache.ip || "?",
  }, { headers: corsHeaders(cfg, request) });
}

export default {
  async fetch(request, env) {
    const cfg = makeCfg(env);
    const url = new URL(request.url);
    if (url.pathname === "/") return new Response("ok " + VERSION);
    if (url.pathname === "/ws") return handleTcp(cfg, request, url);
    if (url.pathname === "/diag") return handleDiag(cfg, request, url);
    if (url.pathname.startsWith("/gv/")) return handleGv(cfg, request, url);
    return new Response("not found", { status: 404 });
  },
};
