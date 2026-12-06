#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
yt-ws-client.py — локальный клиент: узлы *.googlevideo.com, которые не открываются напрямую, идут через Cloudflare Worker.

Как работает:
  браузер --SOCKS5--> 127.0.0.1:1080 (этот скрипт)
     1) узел googlevideo пробуется НАПРЯМУЮ (через твой zapret, как обычно);
     2) если за --direct-timeout секунд сервер не ответил, или соединение сброшено, клиент без разрыва
        для браузера переигрывает уже отправленное (ClientHello) через Worker:
        --WebSocket/TLS--> Worker (/ws) --TCP:443--> узел googlevideo;
     3) решение по узлу запоминается на --ttl секунд (следующие соединения идут сразу нужным путём);
     4) всё, что не *.googlevideo.com:443, идёт напрямую как есть.
  TLS между браузером и googlevideo остаётся сквозным, Worker и клиент видят только шифртекст.

Запуск (только стандартная библиотека, Python 3.12):
  python yt-ws-client.py --worker https://NAME.SUBDOMAIN.workers.dev --token ТВОЙ_ТОКЕН
  python yt-ws-client.py --worker ... --token ... --check [--host rr1---sn-xxxx.googlevideo.com]

Подключение браузера:
  - PAC-скрипт: http://127.0.0.1:8089/proxy.pac  (в PAC только *.googlevideo.com, остальное DIRECT)
  - или SOCKS5 127.0.0.1:1080 (Chrome: --proxy-server="socks5://127.0.0.1:1080")
  В браузере лучше отключить QUIC (иначе часть трафика пойдёт мимо прокси).

Лог переключений: yt-ws-client.log рядом со скриптом (--log-file, --no-log, --log-json, --log-conns).
Каждое переключение узла на Worker (и обратно) пишется строкой: время, хост, IP, причина, сколько байт получено,
через сколько мс, статистика узла и состояние Worker'а. Файл ротируется (2 МБ x 5).

Принудительно через Worker: файл gv-bad.txt рядом со скриптом (или --force-file). В нём хосты/URL/строки
hosts-формата, например экспорт «hosts» из GV Watch. Файл перечитывается сам при изменении.

Параметры можно положить в yt-ws-client.json: {"worker": "...", "token": "..."}.
Сборка в exe: pip install pyinstaller && pyinstaller --onefile yt-ws-client.py
"""
import argparse
import asyncio
import base64
import collections
import datetime
import hashlib
import json
import logging
import logging.handlers
import os
import re
import socket
import ssl
import struct
import sys
import threading
import queue
import time
try:
    import msvcrt
except ImportError:
    msvcrt = None
SELECTED_HOST = None
DASH_HOSTS = []
KEY_QUEUE = queue.Queue()
KEY_READER_STARTED = False
from urllib.parse import quote, urlsplit

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
VERSION = "1.0"

# домены, для которых вообще рассматривается Worker (должны входить в TCP_ALLOW Worker'а)
DOMAINS = ["googlevideo.com"]
HOST_RE = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.googlevideo\.com", re.I)

STATS = {"direct": 0, "switched": 0, "worker": 0, "failed": 0, "stalls": 0, "up": 0, "down": 0, "active": 0}
VERBOSE = False
DASH = False                                   # включена ли живая таблица (логи тогда идут в EVENTS)
EVENTS = collections.deque(maxlen=10)          # последние события для таблицы
NODES = {}                                     # узел googlevideo -> статистика


def log(*a):
    msg = " ".join(str(x) for x in a)
    if DASH:
        EVENTS.append(time.strftime("%H:%M:%S") + " " + msg)
    else:
        print(time.strftime("%H:%M:%S"), msg, flush=True)


def node(host):
    nd = NODES.get(host)
    if nd is None:
        nd = NODES[host] = {"path": "?", "active": 0, "conns": 0, "up": 0, "down": 0, "fails": 0,
                            "last_up": 0.0, "last_down": 0.0, "last": 0.0, "ttfb": None,
                            "speed": 0.0, "prev_down": 0, "cx": [], "maxd": {}, "cut": None,
                            "ping_ms": None, "ping_state": "--", "ping_task": None, "ping_next": 0.0}
    return nd


def vlog(*a):
    if VERBOSE:
        log(*a)


# ---------------------------------------------------------------- WebSocket (RFC 6455, клиент)
def _mask(data: bytes, key: bytes) -> bytes:
    n = len(data)
    if n == 0:
        return b""
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")


class WebSocket:
    def __init__(self, reader, writer):
        self.r = reader
        self.w = writer
        self.closed = False

    @classmethod
    async def connect(cls, host, port, path, ssl_ctx, connect_host=None, timeout=12):
        r, w = await asyncio.wait_for(
            asyncio.open_connection(connect_host or host, port, ssl=ssl_ctx,
                                    server_hostname=host if ssl_ctx else None),
            timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            req = ("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n"
                   "User-Agent: yt-ws-client/%s\r\n\r\n") % (path, host, key, VERSION)
            w.write(req.encode())
            await w.drain()
            head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout)
            lines = head.decode("latin1").split("\r\n")
            parts = lines[0].split(" ", 2)
            if len(parts) < 2 or parts[1] != "101":
                raise ConnectionError("WS handshake: " + lines[0])
            hdrs = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()
            expect = base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode()
            if hdrs.get("sec-websocket-accept") != expect:
                raise ConnectionError("WS handshake: bad Sec-WebSocket-Accept")
        except BaseException:
            w.close()
            raise
        return cls(r, w)

    def _frame(self, opcode, payload):
        n = len(payload)
        hdr = bytearray([0x80 | opcode])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        key = os.urandom(4)
        hdr += key
        return bytes(hdr) + _mask(payload, key)

    async def send(self, data: bytes):
        self.w.write(self._frame(0x2, data))
        await self.w.drain()

    async def recv(self):
        """Следующий кусок данных или None, если соединение закрыто."""
        try:
            while True:
                b1, b2 = await self.r.readexactly(2)
                op = b1 & 0x0F
                n = b2 & 0x7F
                if n == 126:
                    n = struct.unpack(">H", await self.r.readexactly(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", await self.r.readexactly(8))[0]
                key = await self.r.readexactly(4) if (b2 & 0x80) else None
                payload = await self.r.readexactly(n) if n else b""
                if key:
                    payload = _mask(payload, key)
                if op in (0x0, 0x1, 0x2):
                    return payload
                if op == 0x8:
                    return None
                if op == 0x9:
                    self.w.write(self._frame(0xA, payload[:125]))
                    await self.w.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            return None

    async def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.w.write(self._frame(0x8, struct.pack(">H", 1000)))
            await asyncio.wait_for(self.w.drain(), 2)
        except Exception:
            pass
        try:
            self.w.close()
        except Exception:
            pass


# ---------------------------------------------------------------- туннель
class Cfg:
    pass


class ConfigurationError(ValueError):
    pass


def validate_worker_url(value):
    """Проверяет адрес Worker и возвращает (host, port)."""
    if not value or not isinstance(value, str):
        raise ConfigurationError("Worker URL не задан")
    if "://" not in value:
        raise ConfigurationError("Worker URL должен начинаться с https://")
    try:
        u = urlsplit(value)
    except ValueError as e:
        raise ConfigurationError("некорректный Worker URL: %s" % e)
    if u.scheme.lower() != "https":
        if u.scheme:
            raise ConfigurationError("Worker URL должен использовать HTTPS, а не %s://" % u.scheme.lower())
        raise ConfigurationError("Worker URL должен начинаться с https://")
    if not u.netloc:
        raise ConfigurationError("Worker URL должен содержать имя хоста")
    if u.username is not None or u.password is not None:
        raise ConfigurationError("Worker URL не должен содержать имя пользователя или пароль")
    if u.path not in ("", "/"):
        raise ConfigurationError("Worker URL должен указывать на корень Worker, без пути")
    if u.query or u.fragment:
        raise ConfigurationError("Worker URL не должен содержать query или fragment")
    try:
        host = u.hostname
        port = u.port
    except ValueError as e:
        raise ConfigurationError("некорректный Worker URL: %s" % e)
    if not host:
        raise ConfigurationError("Worker URL должен содержать имя хоста")
    if any(ch.isspace() or ord(ch) < 32 for ch in host):
        raise ConfigurationError("Worker URL содержит некорректное имя хоста")
    if port is not None and not (1 <= port <= 65535):
        raise ConfigurationError("порт Worker должен находиться в диапазоне 1-65535")
    return host, port or 443


def err_text(e):
    m = str(e)
    return "%s: %s" % (type(e).__name__, m) if m else type(e).__name__


class EventLog:
    """Файловый журнал событий: переключения узлов на Worker и обратно, сбои Worker'а, запуск/остановка."""

    def __init__(self, path=None, as_json=False, max_mb=2.0, backups=5):
        self.path = path
        self.as_json = as_json
        self.logger = None
        if path:
            try:
                lg = logging.getLogger("yt-ws-client.events.%d" % id(self))
                lg.setLevel(logging.INFO)
                lg.propagate = False
                h = logging.handlers.RotatingFileHandler(path, maxBytes=int(max_mb * 1024 * 1024),
                                                         backupCount=backups, encoding="utf-8")
                h.setFormatter(logging.Formatter("%(message)s"))
                lg.addHandler(h)
                self.logger = lg
            except OSError as e:
                print("Не удалось открыть лог-файл %s: %s" % (path, e))

    @staticmethod
    def now():
        return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")

    def event(self, kind, ts, fields):
        if not self.logger:
            return
        try:
            if self.as_json:
                rec = {"ts": ts, "event": kind}
                rec.update(fields)
                line = json.dumps(rec, ensure_ascii=False)
            else:
                parts = [ts, kind]
                for k, v in fields.items():
                    if v is None:
                        continue
                    if isinstance(v, bool):
                        v = "true" if v else "false"
                    elif isinstance(v, (list, tuple)):
                        v = ",".join(str(x) for x in v)
                    v = str(v)
                    if not v or " " in v or "=" in v or '"' in v:
                        v = json.dumps(v, ensure_ascii=False)
                    parts.append("%s=%s" % (k, v))
                line = " ".join(parts)
            self.logger.info(line)
        except Exception:
            pass   # журнал никогда не должен ломать проксирование

    def simple(self, kind, **fields):
        self.event(kind, self.now(), fields)


ELOG = EventLog(None)
_BG = set()


def _bg(coro):
    t = asyncio.ensure_future(coro)
    _BG.add(t)
    t.add_done_callback(_BG.discard)


async def resolve_ips(host):
    """IP-адреса узла по DNS (для журнала, когда напрямую подключиться не удалось)."""
    try:
        infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM), 3)
    except Exception:
        return []
    out = []
    for i in infos:
        a = i[4][0]
        if a not in out:
            out.append(a)
    return out[:8]


def emit(cfg, kind, host, ip=None, nd=None, cx=None, t_start=None, brief=False, **extra):
    """Записывает событие узла в журнал. ip — адрес, с которым соединялись напрямую; если не известен, берётся из DNS."""
    if not ELOG.logger:
        return
    ts = ELOG.now()
    now = time.monotonic()
    f = {}
    if t_start is not None:
        f["elapsed_ms"] = int((now - t_start) * 1000)
    f.update(extra)
    if cx is not None:
        f["bytes_up"] = cx.get("up", 0)
        f["bytes_down"] = cx.get("down", 0)
        if cx.get("req_t") is not None:
            f["since_request_ms"] = int((now - cx["req_t"]) * 1000)
    if nd is not None:
        f["node_conns"] = nd["conns"]
        f["node_fails"] = nd["fails"]
        f["node_max_kb_direct"] = int(nd["maxd"].get("direct", 0) / 1024)
        f["node_max_kb_worker"] = int(nd["maxd"].get("worker", 0) / 1024)
    if not brief:
        f["forced"] = host in cfg.dec.forced
        f["direct_timeout_s"] = cfg.direct_timeout
        f["ttl_s"] = cfg.ttl
        f["switches_total"] = STATS["switched"]
        f["worker"] = cfg.worker_state[:80]

    def write(ips, source):
        head = {"host": host}
        if ips:
            head["ip"] = ips
            head["ip_source"] = source
        head.update(f)
        ELOG.event(kind, ts, head)

    if ip:
        write(ip, "direct_peer")
    else:
        async def go():
            write(await resolve_ips(host), "dns")
        _bg(go())


def conn_end(cfg, path, host, nd, cx, ip=None):
    """Итог одного соединения (только с --log-conns)."""
    if not (ELOG.logger and cfg.log_conns):
        return
    extra = {"path": path}
    if cx.get("t_up") is not None and cx.get("t_first") is not None:
        extra["ttfb_ms"] = int((cx["t_first"] - cx["t_up"]) * 1000)
    emit(cfg, "CONN", host, ip=ip, cx=cx, t_start=cx.get("t0"), brief=True, **extra)


class Decisions:
    """Запоминает, каким путём ходить к узлу: 'direct' или 'worker' (на ttl секунд)."""

    def __init__(self, ttl, force_file):
        self.ttl = ttl
        self.force_file = force_file
        self.d = {}
        self.manual = {}
        self.forced = set()
        self._mt = None

    def _reload(self):
        if not self.force_file:
            return
        try:
            mt = os.path.getmtime(self.force_file)
        except OSError:
            self.forced, self._mt = set(), None
            return
        if mt != self._mt:
            self._mt = mt
            try:
                with open(self.force_file, encoding="utf-8-sig", errors="ignore") as f:
                    self.forced = {m.group(0).lower() for m in HOST_RE.finditer(f.read())}
                log("gv-bad: принудительно через Worker узлов: %d" % len(self.forced))
                ELOG.simple("FORCED_FILE_LOADED", file=self.force_file, count=len(self.forced))
            except OSError:
                self.forced = set()

    def get(self, host):
        self._reload()
        if host in self.manual:
            return self.manual[host]
        if host in self.forced:
            return "worker"
        v = self.d.get(host)
        if v and v[1] > time.time():
            return v[0]
        return None

    def set(self, host, decision, manual=False):
        if self.d.get(host, (None, 0))[0] != decision:
            vlog("решение:", host, "->", decision)
        self.d[host] = (decision, time.time() + self.ttl)
        if manual:
            self.manual[host] = decision
        if len(self.d) > 4000:
            now = time.time()
            self.d = {k: v for k, v in self.d.items() if v[1] > now}

    def is_manual(self, host):
        return host in self.manual


    def set_auto(self, host):
        self.manual.pop(host, None)
        self.d.pop(host, None)

async def direct_connect(host, port):
    return await asyncio.open_connection(host, port)


async def open_ws(cfg, dst):
    path = "/ws?dst=%s&k=%s" % (quote(dst, safe=""), quote(cfg.token, safe=""))
    return await WebSocket.connect(cfg.w_host, cfg.w_port, path, cfg.w_ssl, cfg.connect_ip)


async def try_open_ws(cfg, host):
    try:
        return await open_ws(cfg, host)
    except Exception as e:
        STATS["failed"] += 1
        node(host)["fails"] += 1
        log("Worker недоступен для %s: %s" % (host, e))
        emit(cfg, "WORKER_FAILED", host, nd=node(host), error=err_text(e))
        return None


def matches(cfg, host):
    h = host.lower().rstrip(".")
    return any(h == d or h.endswith("." + d) for d in cfg.domains)


REPLAY_MAX = 65536            # сколько байт клиента запоминаем для повтора через Worker
REQ_MIN = 300                 # клиентская запись не меньше этого размера считается запросом (а не ACK/WINDOW_UPDATE)
DRAIN_TIMEOUT = 30.0          # максимум ждать ответную сторону после EOF одной стороны


def client_chunk(cx, n, now):
    """Клиент что-то отправил. Большой кусок после первых байтов сервера = запрос."""
    if cx.get("t_up") is None:
        cx["t_up"] = now
    cx["up"] = cx.get("up", 0) + n
    if cx.get("got") and n >= REQ_MIN:
        cx["req_t"] = now


def server_chunk(nd, cx, path, n, now):
    """Сервер что-то прислал."""
    if not cx.get("got"):
        cx["got"] = True
        cx["t_first"] = now
        if cx.get("t_up") is not None:
            nd["ttfb"] = (now - cx["t_up"]) * 1000
    cx["down"] = cx.get("down", 0) + n
    cx["last_down_t"] = now
    if cx["down"] > nd["maxd"].get(path, 0):
        nd["maxd"][path] = cx["down"]


def note_cut(cfg, host, nd, path, cx, other):
    kb = cx.get("down", 0) / 1024.0
    nd["fails"] += 1
    nd["cut"] = (time.monotonic(), kb)
    STATS["stalls"] += 1
    nxt = "через Worker" if other == "worker" else "напрямую"
    if host in cfg.dec.forced:
        nxt = "остаётся через Worker (узел в gv-bad.txt)"
    log("узел %s %s: после запроса нет данных (получено %.0f КБ). Дальше: %s"
        % (host, "напрямую" if path == "direct" else "через Worker", kb, nxt))


async def pump_tcp_to_ws(reader, ws, nd, cx):
    while True:
        data = await reader.read(65536)
        if not data:
            return
        now = time.monotonic()
        STATS["up"] += len(data)
        nd["up"] += len(data)
        nd["last_up"] = nd["last"] = now
        client_chunk(cx, len(data), now)
        await ws.send(data)


async def pump_ws_to_tcp(ws, writer, nd, cx):
    while True:
        data = await ws.recv()
        if data is None:
            write_eof(writer)
            return
        now = time.monotonic()
        STATS["down"] += len(data)
        nd["down"] += len(data)
        nd["last_down"] = nd["last"] = now
        server_chunk(nd, cx, "worker", len(data), now)
        writer.write(data)
        await writer.drain()


def write_eof(writer):
    """Передает TCP FIN ответной стороне, если ее StreamWriter это поддерживает."""
    try:
        if hasattr(writer, "can_write_eof") and writer.can_write_eof():
            writer.write_eof()
    except (ConnectionError, OSError, BrokenPipeError):
        pass
    except Exception as e:
        vlog("ошибка передачи EOF:", err_text(e))


async def pump_tcp_to_tcp(reader, writer, key):
    while True:
        data = await reader.read(65536)
        if not data:
            write_eof(writer)
            return
        STATS[key] += len(data)
        writer.write(data)
        await writer.drain()


async def run_pair(*coros, **kwargs):
    """Прямое/обратное направление завершаются независимо; ответное направление дренируется ограниченное время."""
    drain_timeout = kwargs.pop("drain_timeout", DRAIN_TIMEOUT)
    if kwargs:
        raise TypeError("неизвестный параметр run_pair")
    tasks = [asyncio.ensure_future(c) for c in coros]
    results = []
    pending = set(tasks)

    def collect(done):
        for t in done:
            if t.cancelled():
                continue
            err = t.exception()
            if err is None:
                results.append(t.result())
            elif isinstance(err, (ConnectionError, OSError, asyncio.IncompleteReadError)):
                vlog("обрыв соединения:", err_text(err))
            else:
                log("ошибка в туннеле:", err_text(err))

    try:
        done, pending = await asyncio.wait(
            pending,
            return_when=asyncio.FIRST_COMPLETED,
            timeout=drain_timeout,
        )
        collect(done)
        if pending:
            done, pending = await asyncio.wait(
                pending,
                return_when=asyncio.FIRST_COMPLETED,
                timeout=drain_timeout,
            )
            collect(done)
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return results


SOCKS_OK = b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00"


def socks_err(code):
    return bytes([5, code, 0, 1, 0, 0, 0, 0, 0, 0])


async def reply_ok(writer, ws=None, rw=None):
    """Отправляет клиенту SOCKS_OK. Если клиент уже пропал, закрывает открытые ws/rw, чтобы они не утекли."""
    try:
        writer.write(SOCKS_OK)
        await writer.drain()
    except BaseException:
        if ws is not None:
            await ws.close()
        if rw is not None:
            try:
                rw.close()
            except Exception:
                pass
        raise


async def via_worker(cfg, reader, writer, ws, host, nd, first=b"", t_start=None):
    """Гоним трафик клиента через уже открытый туннель; first — то, что клиент успел отправить раньше."""
    cx = {"t0": time.monotonic()}
    nd["cx"].append(cx)
    try:
        if first:
            cx["t_up"] = time.monotonic()
            cx["up"] = len(first)
            await ws.send(first)
        STATS["worker"] += 1
        STATS["active"] += 1
        nd["active"] += 1
        nd["path"] = "worker"
        try:
            res = await run_pair(pump_tcp_to_ws(reader, ws, nd, cx), pump_ws_to_tcp(ws, writer, nd, cx))
        finally:
            STATS["active"] -= 1
            nd["active"] -= 1
    finally:
        if cx in nd["cx"]:
            nd["cx"].remove(cx)
        await ws.close()
    conn_end(cfg, "worker", host, nd, cx)

async def race_direct(cfg, reader, writer, rr, rw, nd):
    """Прямое соединение. Возвращает (режим, что_успел_отправить_клиент, cx); режим: ok | switch | stall."""
    buffered = bytearray()
    first_down = asyncio.Event()
    up_started = asyncio.Event()
    cx = {"t0": time.monotonic()}
    nd["cx"].append(cx)

    async def up():
        while True:
            try:
                data = await reader.read(65536)
            except (ConnectionError, OSError):
                return "client_eof"   # браузер сбросил соединение: это не сбой узла, на Worker не переключаемся
            if not data:
                return "client_eof"
            now = time.monotonic()
            STATS["up"] += len(data)
            nd["up"] += len(data)
            nd["last_up"] = nd["last"] = now
            client_chunk(cx, len(data), now)
            if not first_down.is_set():
                if len(buffered) + len(data) <= REPLAY_MAX:
                    buffered.extend(data)
                else:
                    cx["replay_overflow"] = True   # повтор был бы неполным (см. конец race_direct)
            up_started.set()
            rw.write(data)
            await rw.drain()

    async def down():
        while True:
            data = await rr.read(65536)
            if not data:
                return "remote_eof"
            now = time.monotonic()
            STATS["down"] += len(data)
            nd["down"] += len(data)
            nd["last_down"] = nd["last"] = now
            if not first_down.is_set():
                nd["path"] = "direct"
            server_chunk(nd, cx, "direct", len(data), now)
            first_down.set()
            writer.write(data)
            await writer.drain()

    async def watchdog():
        await up_started.wait()
        if first_down.is_set():
            return "ok"
        try:
            await asyncio.wait_for(first_down.wait(), cfg.direct_timeout)
            return "ok"
        except asyncio.TimeoutError:
            return "timeout"

    up_t = asyncio.ensure_future(up())
    down_t = asyncio.ensure_future(down())
    wd_t = asyncio.ensure_future(watchdog())
    pending = {up_t, down_t, wd_t}
    mode = "ok"
    try:
        while pending and mode == "ok":
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                err = t.exception()
                res = None if err else t.result()
                if t is wd_t:
                    if res == "timeout":
                        cx["reason"] = "no_response"
                        mode = "switch"
                elif t is up_t and res == "client_eof" and err is None:
                    # браузер сам закрыл соединение: переключаться незачем
                    if first_down.is_set():
                        await asyncio.wait([down_t], timeout=2)
                    return "ok", b"", cx
                else:
                    # ошибка записи/чтения у удалённой стороны или EOF от сервера
                    if not first_down.is_set() and buffered:
                        cx["reason"] = ("reset:" + type(err).__name__) if err else "remote_closed_before_response"
                        mode = "switch"
                    else:
                        return "ok", b"", cx
        if mode == "switch" and cx.get("replay_overflow"):
            # буфер переполнен: повтор через Worker испортил бы TLS, поэтому рвём соединение,
            # а браузер сам повторит запрос уже на новом соединении
            cx["reason"] = "replay_overflow"
            mode = "stall"
        return mode, bytes(buffered), cx
    finally:
        if cx in nd["cx"]:
            nd["cx"].remove(cx)
        for t in (up_t, down_t, wd_t):
            t.cancel()
        await asyncio.gather(up_t, down_t, wd_t, return_exceptions=True)
        try:
            rw.close()
        except Exception:
            pass


async def handle_gv(cfg, reader, writer, host):
    nd = node(host)
    nd["conns"] += 1
    nd["last"] = time.monotonic()
    t_start = time.monotonic()
    dec = cfg.dec.get(host)
    if dec == "worker":
        ws = await try_open_ws(cfg, host)
        if ws is not None:
            await reply_ok(writer, ws=ws)
            vlog("worker  ->", host)
            await via_worker(cfg, reader, writer, ws, host, nd, t_start=t_start)
            return
        if not cfg.fallback or cfg.dec.is_manual(host):
            writer.write(socks_err(4))
            return
    # пробуем напрямую
    try:
        rr, rw = await asyncio.wait_for(direct_connect(host, 443), cfg.direct_timeout + 2)
    except Exception as e:
        vlog("direct connect fail", host, repr(e))
        nd["fails"] += 1
        if cfg.dec.is_manual(host):
            log("ручной режим direct: %s недоступен напрямую" % host)
            writer.write(socks_err(4))
            return
        emit(cfg, "SWITCH_TO_WORKER", host, nd=nd, t_start=t_start, reason="direct_connect_failed",
             error=err_text(e))
        ws = await try_open_ws(cfg, host)
        if ws is None:
            writer.write(socks_err(4))
            return
        cfg.dec.set(host, "worker")
        STATS["switched"] += 1
        await reply_ok(writer, ws=ws)
        await via_worker(cfg, reader, writer, ws, host, nd, t_start=t_start)
        return
    peer = rw.get_extra_info("peername")
    peer_ip = peer[0] if peer else None
    await reply_ok(writer, rw=rw)
    STATS["active"] += 1
    nd["active"] += 1
    try:
        mode, first, cx = await race_direct(cfg, reader, writer, rr, rw, nd)
    finally:
        STATS["active"] -= 1
        nd["active"] -= 1
    if mode == "ok":
        STATS["direct"] += 1
        if dec != "direct" and cx.get("got"):   # «напрямую работает» только если узел реально что-то ответил
            cfg.dec.set(host, "direct")
        vlog("direct  ->", host)
        conn_end(cfg, "direct", host, nd, cx, peer_ip)
        return
    if cfg.dec.is_manual(host):
        log("ручной режим direct: %s не получил ответ, Worker не используется" % host)
        try:
            writer.transport.abort()
        except Exception:
            pass
        return
    if mode == "stall":
        note_cut(cfg, host, nd, "direct", cx, "worker")
        emit(cfg, "SWITCH_TO_WORKER", host, ip=peer_ip, nd=nd, cx=cx, t_start=t_start, reason=cx.get("reason", "data_stall"))
        cfg.dec.set(host, "worker")
        STATS["switched"] += 1
        try:
            writer.transport.abort()   # браузер повторит запрос на новом соединении, уже через Worker
        except Exception:
            pass
        return
    log("узел %s не открывается напрямую, переключаю на Worker" % host)
    nd["fails"] += 1
    emit(cfg, "SWITCH_TO_WORKER", host, ip=peer_ip, nd=nd, cx=cx, t_start=t_start,
         reason=cx.get("reason", "no_response"), buffered_bytes=len(first))
    ws = await try_open_ws(cfg, host)
    if ws is None:
        return
    cfg.dec.set(host, "worker")
    STATS["switched"] += 1
    await via_worker(cfg, reader, writer, ws, host, nd, first, t_start=t_start)


async def handle_socks(cfg, reader, writer):
    remote = None
    try:
        ver, n = await reader.readexactly(2)
        if ver != 5:
            return
        await reader.readexactly(n)
        writer.write(b"\x05\x00")
        await writer.drain()
        ver, cmd, _, atyp = await reader.readexactly(4)
        if atyp == 1:
            host = socket.inet_ntoa(await reader.readexactly(4))
        elif atyp == 3:
            ln = (await reader.readexactly(1))[0]
            host = (await reader.readexactly(ln)).decode("ascii", "ignore").lower()
        elif atyp == 4:
            host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
        else:
            writer.write(socks_err(8))
            return
        port = struct.unpack(">H", await reader.readexactly(2))[0]
        if cmd != 1:
            writer.write(socks_err(7))
            return

        if port == 443 and atyp == 3 and matches(cfg, host):
            await handle_gv(cfg, reader, writer, host)
            return

        # всё остальное — напрямую, как есть
        try:
            remote = await asyncio.wait_for(direct_connect(host, port), 12)
        except Exception as e:
            vlog("direct fail", host, port, e)
            writer.write(socks_err(4))
            return
        writer.write(SOCKS_OK)
        await writer.drain()
        rr, rw = remote
        await run_pair(pump_tcp_to_tcp(reader, rw, "up"), pump_tcp_to_tcp(rr, writer, "down"))
    except (asyncio.IncompleteReadError, ConnectionError, OSError):
        pass
    except Exception as e:
        log("ошибка соединения:", repr(e))
    finally:
        if remote is not None:
            try:
                remote[1].close()
            except Exception:
                pass
        try:
            writer.close()
        except Exception:
            pass


# ---------------------------------------------------------------- PAC
def make_pac(domains, host, port):
    conds = " || ".join('host == "%s" || dnsDomainIs(host, ".%s")' % (d, d) for d in domains)
    proxy = "SOCKS5 %s:%d; SOCKS %s:%d; DIRECT" % (host, port, host, port)
    return ('function FindProxyForURL(url, host) {\n  host = host.toLowerCase();\n'
            '  if (%s) return "%s";\n  return "DIRECT";\n}\n') % (conds, proxy)


async def handle_pac(pac, reader, writer):
    try:
        await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        body = pac.encode()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/x-ns-proxy-autoconfig\r\n"
                     b"Content-Length: %d\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n" % len(body) + body)
        await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


# ---------------------------------------------------------------- состояние Worker'а
async def worker_health(cfg):
    """Раз в минуту спрашивает /diag у Worker'а и показывает результат в шапке таблицы."""
    last = None
    while True:
        try:
            status, body = await http_get(cfg, "/diag?__k=" + quote(cfg.token, safe=""))
            m = re.search(r"\{.*\}", body, re.S)
            info = {}
            if m:
                try:
                    info = json.loads(m.group(0))
                except Exception:
                    pass
            if " 200" in status:
                state = "OK, дата-центр %s, исходящий IP %s" % (info.get("colo", "?"), info.get("egress_ip", "?"))
            elif " 403" in status:
                state = "ОШИБКА 403: неверный TOKEN"
            elif " 500" in status:
                state = "ОШИБКА 500: в Worker'е не задан секрет TOKEN"
            else:
                state = "ОШИБКА: " + status
        except asyncio.CancelledError:
            raise
        except Exception as e:
            state = "НЕДОСТУПЕН (%s): добавь workers.dev в список zapret" % type(e).__name__
        cfg.worker_state = state
        if state != last:
            log("Worker:", state)
            # ELOG.simple("WORKER_STATE", state=state)
            last = state
        await asyncio.sleep(60)


# ---------------------------------------------------------------- таблица узлов в консоли
_speed_t = [None]


def update_speeds(now):
    """Считает текущую скорость загрузки (КБ/с) по каждому узлу за период с прошлого вызова."""
    prev = _speed_t[0]
    _speed_t[0] = now
    if prev is None:
        return
    dt = max(0.2, now - prev)
    for nd in NODES.values():
        nd["speed"] = (nd["down"] - nd["prev_down"]) / 1024.0 / dt
        nd["prev_down"] = nd["down"]


def render_dashboard(cfg, color=True, now=None):
    global DASH_HOSTS, SELECTED_HOST
    now = time.monotonic() if now is None else now

    def C(code, text):
        return ("\x1b[%sm%s\x1b[0m" % (code, text)) if color else text

    rows = []
    for host, nd in NODES.items():
        idle = (now - nd["last"]) if nd["last"] else 1e9
        if nd["active"] == 0 and idle > cfg.dash_keep:
            continue
        awaiting = [now - c["t_up"] for c in nd["cx"] if c.get("t_up") is not None and not c.get("got")]
        wait_s = max(awaiting) if awaiting else 0
        quiet = (now - nd["last_down"]) if nd["last_down"] else None
        if nd["active"] == 0:
            st, col = "нет соединений (%d с назад)" % idle, "90"
        elif wait_s > 6:
            st, col = "ЗАВИС: нет ответа %d с" % wait_s, "31;1"
        elif wait_s > 2.5:
            st, col = "ждёт ответа %d с" % wait_s, "33"
        elif nd["speed"] >= 1.0:
            st, col = "работает", "32"
        elif quiet is not None and quiet > 6:
            st, col = "нет данных %d с" % quiet, "33"
        else:
            st, col = "простой", "90"
        if nd["cut"] and now - nd["cut"][0] < 600:
            st += " | ОБРЕЗАН на %.0f КБ" % nd["cut"][1]
            col = "31;1" if nd["active"] == 0 or col in ("90", "32") else col
        route = cfg.dec.get(host) if cfg.dec.is_manual(host) else nd["path"]
        path = {"direct": "прямо", "worker": "Worker"}.get(route, "—")
        if host in cfg.dec.forced:
            path += "*"
        rows.append((nd["active"], nd["speed"], nd["last"], host, nd, path, st, col))
    rows.sort(key=lambda r: (-r[0], -r[1], -r[2]))
    DASH_HOSTS = [r[3] for r in rows]
    if SELECTED_HOST not in DASH_HOSTS:
        SELECTED_HOST = DASH_HOSTS[0] if DASH_HOSTS else None
    total_act = sum(nd["active"] for nd in NODES.values())
    lines = [C("1", "yt-ws-client | SOCKS5 %s:%d | PAC http://%s:%d/proxy.pac | Worker %s"
               % (cfg.listen_host, cfg.listen_port, cfg.listen_host, cfg.pac_port, cfg.w_host))]
    ok_state = cfg.worker_state.startswith("OK")
    lines.append("Worker: " + C("32" if ok_state else "31;1", cfg.worker_state))
    lines.append("узлов в таблице: %d | соединений: %d | прямо: %d | через Worker: %d | переключений: %d | "
                 "обрезаний: %d | сбоев Worker: %d | ↓ %.1f МБ  ↑ %.1f МБ" % (
                     len(rows), total_act, STATS["direct"], STATS["worker"], STATS["switched"],
                     STATS["stalls"], STATS["failed"], STATS["down"] / 1048576.0, STATS["up"] / 1048576.0))
    lines.append("")
    lines.append("Узел".ljust(30) + "Путь".ljust(8) + "Ping".rjust(8) + "Соед".rjust(5) + "↓КБ/с".rjust(9) + "↓МБ".rjust(8)
                 + "↑КБ".rjust(8) + "TTFB".rjust(8) + "Сбои".rjust(6) + "  Состояние")
    if not rows:
        lines.append(C("90", "Пока нет соединений с googlevideo. Запусти видео на YouTube."))
    for act, spd, _, host, nd, path, st, col in rows:
        short = host.replace(".googlevideo.com", "")[:29]
        ttfb = ("%d мс" % nd["ttfb"]) if nd["ttfb"] is not None else "—"
        ping = ("%d мс" % nd["ping_ms"]) if nd["ping_ms"] is not None else (nd["ping_state"] or "--")
        manual = "!" if cfg.dec.is_manual(host) else ""
        line = (short.ljust(30) + (path + manual).ljust(8) + ping.rjust(8) + str(act).rjust(5) + ("%.0f" % spd).rjust(9)
                + ("%.1f" % (nd["down"] / 1048576.0)).rjust(8) + ("%.0f" % (nd["up"] / 1024.0)).rjust(8)
                + ttfb.rjust(8) + str(nd["fails"]).rjust(6) + "  ")
        if host == SELECTED_HOST:
            line = C("7", line)
        lines.append(line + C(col, st))
    lines.append("")
    lines.append(C("90", "↑/↓ выбрать | D — direct | W — Worker | A — автомат | P — обновить прямой TCP ping | -- = ещё не измерялся | Ctrl+C — выход"))
    if EVENTS:
        lines.append("")
        lines.append("Последние события:")
        lines.extend("  " + e for e in EVENTS)
    return lines


async def direct_ping(host, timeout=6):
    "Время прямого TCP-подключения к узлу:443, в миллисекундах."
    started = time.monotonic()
    writer = None
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, 443), timeout)
        return int((time.monotonic() - started) * 1000), None
    except Exception as e:
        return None, type(e).__name__
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
async def ping_node(host, nd):
    nd["ping_state"] = "…"
    nd["ping_ms"] = None
    nd["ping_next"] = time.monotonic() + 30
    try:
        ms, error = await direct_ping(host)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        ms, error = None, type(e).__name__
    nd["ping_ms"] = ms
    nd["ping_state"] = "ошибка" if error else "--"
    if error:
        vlog("прямой ping", host, error)


def start_key_reader():
    global KEY_READER_STARTED
    if KEY_READER_STARTED or msvcrt is None:
        return
    KEY_READER_STARTED = True
    def read_keys():
        while True:
            key = msvcrt.getch()
            if key in (b"\x00", b"\xe0"):
                ext = msvcrt.getch()
                KEY_QUEUE.put({b"H": "up", b"P": "down"}.get(ext))
            elif key:
                try:
                    KEY_QUEUE.put(key.decode("ascii").lower())
                except UnicodeDecodeError:
                    pass
    threading.Thread(target=read_keys, daemon=True).start()

async def handle_dashboard_key(cfg, key):
    global SELECTED_HOST
    if not key or not DASH_HOSTS:
        return
    if key in ("up", "down"):
        try:
            i = DASH_HOSTS.index(SELECTED_HOST)
        except ValueError:
            i = 0
        SELECTED_HOST = DASH_HOSTS[(i + (-1 if key == "up" else 1)) % len(DASH_HOSTS)]
        return
    host = SELECTED_HOST
    if key in ("d", "w"):
        decision = "direct" if key == "d" else "worker"
        cfg.dec.set(host, decision, manual=True)
        nd = node(host)
        nd["path"] = decision
        log("ручной режим:", host, "->", "direct" if decision == "direct" else "Worker")
        ELOG.simple("MANUAL_ROUTE", host=host, path=decision)
    elif key == "a":
        cfg.dec.set_auto(host)
        node(host)["path"] = "?"
        log("автоматический режим:", host)
        ELOG.simple("AUTO_ROUTE", host=host)
    elif key == "p":
        nd = node(host)
        nd["ping_next"] = time.monotonic() + 30
        task = nd.get("ping_task")
        if task is None or task.done():
            nd["ping_task"] = asyncio.ensure_future(ping_node(host, nd))

async def dashboard(cfg, color):
    sys.stdout.write("\x1b[2J")
    start_key_reader()
    last_render = 0.0
    while True:
        try:
            await asyncio.sleep(0.05)
            got_key = False
            while True:
                try:
                    key = KEY_QUEUE.get_nowait()
                except queue.Empty:
                    break
                await handle_dashboard_key(cfg, key)
                got_key = True
            now = time.monotonic()
            for host in DASH_HOSTS:
                nd = node(host)
                task = nd.get("ping_task")
                if now >= nd.get("ping_next", 0.0) and (task is None or task.done()):
                    nd["ping_task"] = asyncio.ensure_future(ping_node(host, nd))
            if not got_key and now - last_render < cfg.dash_interval:
                continue
            last_render = now
            update_speeds(now)
            lines = render_dashboard(cfg, color)
            sys.stdout.write("\x1b[H" + "".join(l + "\x1b[K\n" for l in lines) + "\x1b[J")
            sys.stdout.flush()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            EVENTS.append("ошибка таблицы: %r" % (e,))


# ---------------------------------------------------------------- проверка (--check)
async def http_get(cfg, path):
    r, w = await asyncio.wait_for(
        asyncio.open_connection(cfg.connect_ip or cfg.w_host, cfg.w_port, ssl=cfg.w_ssl,
                                server_hostname=cfg.w_host if cfg.w_ssl else None), 12)
    try:
        w.write(("GET %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\nUser-Agent: yt-ws-client/%s\r\n\r\n"
                 % (path, cfg.w_host, VERSION)).encode())
        await w.drain()
        data = await asyncio.wait_for(r.read(), 15)
    finally:
        w.close()
    head, _, body = data.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].decode("latin1")
    return status, body.decode("utf-8", "replace")


async def tls_probe(cfg, host, ctx):
    """TLS-рукопожатие и HEAD / с хостом host через туннель Worker'а."""
    ws = await open_ws(cfg, host)
    try:
        inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
        obj = ctx.wrap_bio(inc, out, server_hostname=host)

        async def flush():
            d = out.read()
            if d:
                await ws.send(d)

        async def feed():
            d = await asyncio.wait_for(ws.recv(), 12)
            if d is None:
                inc.write_eof()
            else:
                inc.write(d)

        while True:
            try:
                obj.do_handshake()
                break
            except ssl.SSLWantReadError:
                await flush()
                await feed()
        await flush()
        obj.write(("HEAD / HTTP/1.1\r\nHost: %s\r\nConnection: close\r\nUser-Agent: yt-ws-client\r\n\r\n" % host).encode())
        await flush()
        buf = b""
        while b"\r\n" not in buf:
            try:
                chunk = obj.read(4096)
                if not chunk:
                    break
                buf += chunk
            except ssl.SSLWantReadError:
                await flush()
                await feed()
            except ssl.SSLError:
                break
        return buf.split(b"\r\n", 1)[0].decode("latin1") or "(пустой ответ)"
    finally:
        await ws.close()


async def direct_probe(host, ctx, timeout=6):
    t0 = time.time()
    r, w = await asyncio.wait_for(asyncio.open_connection(host, 443, ssl=ctx, server_hostname=host), timeout)
    w.close()
    return time.time() - t0


async def run_check(cfg, hosts):
    ok = True
    log("Worker:", ("https://" if cfg.w_ssl else "http://") + cfg.w_host)
    try:
        status, body = await http_get(cfg, "/diag?__k=" + quote(cfg.token, safe=""))
        log("/diag:", status)
        m = re.search(r"\{.*\}", body, re.S)
        if m:
            log("       ", m.group(0))
        if " 200" not in status:
            ok = False
            log("  -> неверный TOKEN в клиенте/Worker'е, в Worker'е не задан секрет TOKEN или Worker не задеплоен")
    except Exception as e:
        ok = False
        log("/diag: ошибка:", repr(e))
        log("  -> до workers.dev не достучаться: добавь workers.dev в список zapret (list-general-user.txt)")
    ctx = ssl.create_default_context(cafile=cfg.probe_cafile) if cfg.probe_cafile else ssl.create_default_context()
    for host in hosts:
        try:
            dt = await direct_probe(host, ctx)
            log("напрямую   -> %-40s OK (%.1f с)" % (host, dt))
        except Exception as e:
            log("напрямую   -> %-40s НЕТ (%s)" % (host, type(e).__name__))
        t0 = time.time()
        try:
            res = await tls_probe(cfg, host, ctx)
            log("через Worker -> %-40s %s (%.1f с)" % (host, res, time.time() - t0))
        except Exception as e:
            ok = False
            log("через Worker -> %-40s ОШИБКА: %r" % (host, e))
    log("ИТОГ:", "Worker и туннель работают" if ok else "есть проблемы, см. выше")
    log("Важно: проверка показывает только TLS. Если видео через Worker не грузится (403), URL привязан к IP —"
        " см. проверку curl'ом из инструкции.")
    return ok


# ---------------------------------------------------------------- main
def parse_args(argv):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="SOCKS5-клиент: недоступные узлы googlevideo через Cloudflare Worker")
    ap.add_argument("--config", default=os.path.join(here, "yt-ws-client.json"))
    ap.add_argument("--worker", help="https://NAME.SUBDOMAIN.workers.dev")
    ap.add_argument("--token", help="TOKEN (секрет Worker'а)")
    ap.add_argument("--listen", default="127.0.0.1:1080", help="адрес SOCKS5 (по умолчанию 127.0.0.1:1080)")
    ap.add_argument("--pac-port", type=int, default=8089, help="порт PAC-сервера, 0 — выключить")
    ap.add_argument("--direct-timeout", type=float, default=3.0,
                    help="сколько секунд ждать ответ узла напрямую, прежде чем уйти на Worker (3)")
    ap.add_argument("--ttl", type=int, default=600, help="сколько секунд помнить решение по узлу (600)")
    ap.add_argument("--force-file", default=os.path.join(here, "gv-bad.txt"),
                    help="файл с узлами, которые всегда идут через Worker (gv-bad.txt)")
    ap.add_argument("--domains", help="свой список доменов через запятую (по умолчанию googlevideo.com)")
    ap.add_argument("--connect-ip", help="подключаться к этому IP Cloudflare, сохраняя SNI/Host Worker'а")
    ap.add_argument("--no-fallback", action="store_true", help="не пробовать напрямую, если Worker недоступен")
    ap.add_argument("--probe-cafile", help=argparse.SUPPRESS)
    ap.add_argument("--check", action="store_true", help="проверить Worker и цепочку, затем выйти")
    ap.add_argument("--host", action="append", help="узел для --check (можно несколько раз)")
    ap.add_argument("--log-file", default=os.path.join(here, "yt-ws-client.log"),
                    help="файл журнала переключений узлов (yt-ws-client.log рядом со скриптом)")
    ap.add_argument("--no-log", action="store_true", help="не писать файл журнала")
    ap.add_argument("--log-json", action="store_true", help="журнал в формате JSON Lines вместо key=value")
    ap.add_argument("--log-conns", action="store_true", help="писать в журнал и итог каждого соединения (CONN)")
    ap.add_argument("--log-max-mb", type=float, default=2.0, help="размер файла журнала до ротации, МБ (2)")
    ap.add_argument("--no-dashboard", action="store_true", help="не рисовать живую таблицу узлов")
    ap.add_argument("--no-color", action="store_true", help="таблица без цветов")
    ap.add_argument("--dash-interval", type=float, default=2.0, help="период обновления таблицы, с (2)")
    ap.add_argument("--keep", type=int, default=180, help="сколько секунд показывать узел без соединений (180)")
    ap.add_argument("--status", type=int, default=0,
                    help="без таблицы: печатать текстовый снимок узлов каждые N секунд")
    ap.add_argument("-v", "--verbose", action="store_true")
    pre, _ = ap.parse_known_args(argv)
    if os.path.exists(pre.config):
        try:
            with open(pre.config, encoding="utf-8-sig") as f:
                ap.set_defaults(**{k.replace("-", "_"): v for k, v in json.load(f).items()})
        except Exception as e:
            print("Не удалось прочитать", pre.config, e)
    return ap.parse_args(argv)


def build_cfg(a):
    global ELOG
    if not a.worker or not a.token:
        raise ConfigurationError("нужны --worker и --token (или yt-ws-client.json)")
    w_host, w_port = validate_worker_url(a.worker)
    cfg = Cfg()
    cfg.w_ssl = ssl.create_default_context()
    cfg.w_host = w_host
    cfg.w_port = w_port
    cfg.token = a.token
    cfg.connect_ip = a.connect_ip
    cfg.fallback = not a.no_fallback
    cfg.probe_cafile = a.probe_cafile
    cfg.direct_timeout = a.direct_timeout
    cfg.dec = Decisions(a.ttl, a.force_file)
    if a.domains:
        cfg.domains = [d.strip().lower().lstrip(".") for d in a.domains.split(",") if d.strip()]
    else:
        cfg.domains = list(DOMAINS)
    lh, _, lp = a.listen.rpartition(":")
    cfg.listen_host, cfg.listen_port = (lh or "127.0.0.1"), int(lp)
    cfg.pac_port = a.pac_port
    cfg.ttl = a.ttl
    cfg.log_conns = a.log_conns
    if not a.check and not a.no_log and a.log_file:
        ELOG = EventLog(a.log_file, a.log_json, a.log_max_mb)
    cfg.worker_state = "проверяю…"
    cfg.dash_keep = a.keep
    cfg.dash_interval = max(0.5, a.dash_interval)
    return cfg


async def amain(a):
    global DASH
    cfg = build_cfg(a)
    if a.check:
        hosts = [h.lower() for h in (a.host or [])] or ["redirector.googlevideo.com"]
        return 0 if await run_check(cfg, hosts) else 1
    srv = await asyncio.start_server(lambda r, w: handle_socks(cfg, r, w), cfg.listen_host, cfg.listen_port)
    log("SOCKS5 слушает %s:%d. Через Worker только %s и только если узел не открывается напрямую (>%.0f с)"
        % (cfg.listen_host, cfg.listen_port, ", ".join("*." + d for d in cfg.domains), cfg.direct_timeout))
    servers = [srv]
    if cfg.pac_port:
        pac = make_pac(cfg.domains, cfg.listen_host, cfg.listen_port)
        psrv = await asyncio.start_server(lambda r, w: handle_pac(pac, r, w), cfg.listen_host, cfg.pac_port)
        servers.append(psrv)
        log("PAC-скрипт: http://%s:%d/proxy.pac" % (cfg.listen_host, cfg.pac_port))
    log("Остановить: Ctrl+C. Проверка цепочки: --check")
    if ELOG.logger:
        log("Журнал переключений: " + os.path.abspath(ELOG.path))
        ELOG.simple("START", version=VERSION, worker=cfg.w_host, listen="%s:%d" % (cfg.listen_host, cfg.listen_port),
                    domains=cfg.domains, direct_timeout_s=cfg.direct_timeout,
                    ttl_s=cfg.ttl, fallback=cfg.fallback,
                    forced_file=cfg.dec.force_file, python=sys.version.split()[0], platform=sys.platform)
    health_task = asyncio.ensure_future(worker_health(cfg))
    dash_task = None
    if not a.no_dashboard and sys.stdout.isatty():
        os.system("")  # включает ANSI-последовательности в консоли Windows
        DASH = True
        dash_task = asyncio.ensure_future(dashboard(cfg, not a.no_color))
    try:
        tick = a.status if (a.status and not DASH) else 30
        while True:
            await asyncio.sleep(tick)
            if not DASH and a.status:
                update_speeds(time.monotonic())
                print("\n".join(render_dashboard(cfg, False)), flush=True)
            elif not DASH and VERBOSE:
                log("статистика:", STATS)
    finally:
        ELOG.simple("STOP", stats=json.dumps(STATS, ensure_ascii=False),
                    nodes=len(NODES), worker_nodes=sum(1 for h in NODES if cfg.dec.get(h) == "worker"))
        health_task.cancel()
        if dash_task:
            dash_task.cancel()
        for s_ in servers:
            s_.close()
    return 0


def main():
    global VERBOSE
    a = parse_args(sys.argv[1:])
    VERBOSE = a.verbose
    try:
        rc = asyncio.run(amain(a))
    except ConfigurationError as e:
        print("ОШИБКА КОНФИГУРАЦИИ:", e, file=sys.stderr)
        rc = 2
    except KeyboardInterrupt:
        rc = 0
        log("Остановлено. Итого:", STATS)
    sys.exit(rc)


if __name__ == "__main__":
    main()
