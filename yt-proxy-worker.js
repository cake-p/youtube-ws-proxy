// yt-proxy-worker.js — один Cloudflare Worker для обоих клиентов
//
//   yt-ws-client.py   ->  WebSocket  /ws?dst=<host>&k=TOKEN      (TCP-реле, TLS сквозной)
//   gv-cf.user.js     ->  HTTP       /gv/<host>/videoplayback?...&__k=TOKEN
//   оба клиента       ->  проверка   /diag?__k=TOKEN             (режимы, дата-центр, исходящий IP)
//
// Установка (через панель Cloudflare):
//   1. Workers & Pages -> Create -> Hello World -> Edit code -> вставить этот файл -> Deploy.
//   2. Settings -> Variables and Secrets -> Add -> тип Secret, имя TOKEN, значение — длинная случайная строка.
//      (Либо впиши её в TOKEN_FALLBACK ниже, но секрет надёжнее.)
//   3. Ту же строку укажи в yt-ws-client.py (--token) и в gv-cf.user.js (TOKEN).
//
// Необязательные переменные окружения:
//   ALLOWED_ORIGINS  — через запятую, откуда разрешён CORS (по умолчанию YouTube)
//   TCP_DOMAINS      — через запятую, домены для режима /ws (по умолчанию YouTube и googlevideo)

import { connect } from "cloudflare:sockets";

const VERSION = "2.0";
const PLACEHOLDER = "CHANGE_ME_LONG_RANDOM_STRING";
const TOKEN_FALLBACK = PLACEHOLDER;

const DEFAULT_ORIGINS = ["https://www.youtube.com", "https://m.youtube.com", "https://music.youtube.com"];
const DEFAULT_TCP_DOMAINS = ["googlevideo.com", "youtube.com", "youtube-nocookie.com", "ytimg.com", "ggpht.com", "googleusercontent.com", "googleapis.com", "gstatic.com", "google.com"];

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
  const list = (v, dflt) => (v ? String(v).split(",").map((s) => s.trim().toLowerCase()).filter(Boolean) : dflt);
  return {
    token,
    configured: token !== PLACEHOLDER && token.length >= 8,
    origins: v_origins(env.ALLOWED_ORIGINS),
    tcpDomains: list(env.TCP_DOMAINS, DEFAULT_TCP_DOMAINS),
  };
}
function v_origins(v) {
  return v ? String(v).split(",").map((s) => s.trim()).filter(Boolean) : DEFAULT_ORIGINS;
}

function authorized(cfg, url) {
  if (!cfg.configured) return false;
  const k = url.searchParams.get("__k") || url.searchParams.get("k");
  return k === cfg.token;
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
function gate(cfg, request, url) {
  if (!cfg.configured) return deny(cfg, request, 500, "TOKEN не задан в Worker'е (Settings -> Variables and Secrets)");
  if (!authorized(cfg, url)) return deny(cfg, request, 403, "forbidden");
  return null;
}

// ===== HTTP-режим (userscript) =====
async function handleGv(cfg, request, url) {
  if (request.method === "OPTIONS") {
    const bad = gate(cfg, request, url);
    if (bad) return bad;
    const h = corsHeaders(cfg, request);
    h.set("access-control-allow-methods", "GET, POST, HEAD, OPTIONS");
    h.set("access-control-allow-headers", request.headers.get("access-control-request-headers") || "*");
    h.set("access-control-max-age", "86400");
    return new Response(null, { status: 204, headers: h });
  }
  const bad = gate(cfg, request, url);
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
  rh.set("access-control-expose-headers", [...up.headers.keys()].join(","));
  rh.set("x-gv-via", "cf-worker");

  // редиректы googlevideo (на другой узел) тоже прогоняем через Worker
  if (up.status >= 300 && up.status < 400) {
    const loc = up.headers.get("location");
    if (loc) {
      try {
        const lu = new URL(loc, target);
        if (GV_HOST.test(lu.hostname) && lu.pathname.indexOf("/videoplayback") === 0) {
          rh.set("location", url.origin + "/gv/" + lu.hostname + lu.pathname + lu.search + (lu.search ? "&" : "?") + "__k=" + encodeURIComponent(cfg.token));
        }
      } catch (e) { /* оставляем как есть */ }
    }
  }
  return new Response(up.body, { status: up.status, statusText: up.statusText, headers: rh });
}

// ===== TCP-реле (Python-клиент) =====
function domainAllowed(cfg, dst) {
  if (!/^[a-z0-9.-]+$/.test(dst) || dst.length > 253) return false;
  return cfg.tcpDomains.some((d) => dst === d || dst.endsWith("." + d));
}

async function toBytes(data) {
  if (data instanceof ArrayBuffer) return new Uint8Array(data);
  if (ArrayBuffer.isView(data)) return new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
  if (typeof data === "string") return new TextEncoder().encode(data);
  if (data && typeof data.arrayBuffer === "function") return new Uint8Array(await data.arrayBuffer());
  return new Uint8Array();
}

async function handleTcp(cfg, request, url) {
  if ((request.headers.get("Upgrade") || "").toLowerCase() !== "websocket") {
    return new Response("Expected websocket", { status: 426 });
  }
  const bad = gate(cfg, request, url);
  if (bad) return bad;

  const dst = (url.searchParams.get("dst") || "").toLowerCase();
  if (!domainAllowed(cfg, dst)) return new Response("dst not allowed", { status: 403 });

  const pair = new WebSocketPair();
  const client = pair[0];
  const server = pair[1];
  server.accept();

  const socket = connect({ hostname: dst, port: 443 });
  const tcpReader = socket.readable.getReader();
  const tcpWriter = socket.writable.getWriter();
  let closing = false;

  const shutdown = (code, reason) => {
    if (closing) return;
    closing = true;
    try { server.close(code || 1000, reason || ""); } catch (e) { /* ignore */ }
    try { tcpReader.releaseLock(); } catch (e) { /* ignore */ }
    try { socket.close(); } catch (e) { /* ignore */ }
  };

  // быстрый отказ, если TCP не открылся
  if (socket.opened && typeof socket.opened.catch === "function") {
    socket.opened.catch(() => shutdown(1011, "tcp connect failed"));
  }

  // строго по порядку: цепочка промисов, чтобы сообщения не обгоняли друг друга
  let chain = Promise.resolve();
  server.addEventListener("message", (event) => {
    chain = chain.then(async () => {
      if (closing) return;
      try {
        await tcpWriter.write(await toBytes(event.data));
      } catch (e) {
        shutdown(1011, "tcp write failed");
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
        if (value && !closing) server.send(value);
      }
    } catch (e) { /* соединение оборвалось */ }
    shutdown(1000, "");
  })();

  return new Response(null, { status: 101, webSocket: client });
}

// ===== диагностика (оба клиента) =====
let egressCache = { ip: null, t: 0 };
async function handleDiag(cfg, request, url) {
  const bad = gate(cfg, request, url);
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
