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

Запуск (только стандартная библиотека, Python 3.8+):
  python yt-ws-client.py --worker https://NAME.SUBDOMAIN.workers.dev --token ТВОЙ_ТОКЕН
  python yt-ws-client.py --worker ... --token ... --check [--host rr1---sn-xxxx.googlevideo.com]

Подключение браузера:
  - PAC-скрипт: http://127.0.0.1:8089/proxy.pac  (в PAC только *.googlevideo.com, остальное DIRECT)
  - или SOCKS5 127.0.0.1:1080 (Chrome: --proxy-server="socks5://127.0.0.1:1080")
  В браузере лучше отключить QUIC (иначе часть трафика пойдёт мимо прокси).

Принудительно через Worker: файл gv-bad.txt рядом со скриптом (или --force-file). В нём хосты/URL/строки
hosts-формата, например экспорт «hosts» из GV Watch. Файл перечитывается сам при изменении.

Параметры можно положить в yt-ws-client.json: {"worker": "...", "token": "..."}.
Сборка в exe: pip install pyinstaller && pyinstaller --onefile yt-ws-client.py
"""
import argparse
import asyncio
import base64
from collections import deque
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import struct
import sys
import time
from urllib.parse import quote, urlsplit

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
VERSION = "1.0"

# домены, для которых вообще рассматривается Worker (должны входить в TCP_ALLOW Worker'а)
DOMAINS = ["googlevideo.com"]
HOST_RE = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.googlevideo\.com", re.I)

STATS = {"direct": 0, "switched": 0, "worker": 0, "failed": 0, "up": 0, "down": 0, "active": 0}
ACTIVE_NODES = {}
NEXT_ACTIVE_ID = 0
DASHBOARD = None
VERBOSE = False


def log(*a):
    message = "%s %s" % (time.strftime("%H:%M:%S"), " ".join(str(x) for x in a))
    if DASHBOARD is None:
        print(message, flush=True)
    else:
        DASHBOARD.add_message(message)


def track_active_node(host, route):
    global NEXT_ACTIVE_ID
    NEXT_ACTIVE_ID += 1
    ACTIVE_NODES[NEXT_ACTIVE_ID] = (host, route)
    return NEXT_ACTIVE_ID


def untrack_active_node(connection_id):
    ACTIVE_NODES.pop(connection_id, None)


def enable_virtual_terminal():
    if os.name != "nt":
        return True
    try:
        import ctypes
        handle = ctypes.windll.kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint()
        if not ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(ctypes.windll.kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except (AttributeError, OSError):
        return False


class Dashboard:
    def __init__(self):
        self.messages = deque(maxlen=5)

    def add_message(self, message):
        self.messages.append(message)

    def render(self):
        terminal_width = shutil.get_terminal_size((100, 24)).columns
        width = max(64, min(terminal_width, 110))
        content_width = width - 4
        border = "+" + "-" * (width - 2) + "+"

        def row(text=""):
            return "| " + text[:content_width].ljust(content_width) + " |"

        node_width = max(20, content_width - 5 - 19 - 2)
        lines = [
            border,
            row("YT WS CLIENT  |  АКТИВНЫЕ УЗЛЫ"),
            border,
            row("%-5s %-*s %-19s" % ("ID", node_width, "УЗЕЛ", "МАРШРУТ")),
            row("-" * content_width),
        ]
        nodes = list(ACTIVE_NODES.items())
        terminal_height = shutil.get_terminal_size((100, 24)).lines
        visible_nodes = max(1, terminal_height - 13)
        for connection_id, (host, route) in nodes[:visible_nodes]:
            lines.append(row("%-5d %-*s %-19s" % (connection_id, node_width, host, route)))
        if not nodes:
            lines.append(row("Нет активных соединений"))
        elif len(nodes) > visible_nodes:
            lines.append(row("... и ещё %d" % (len(nodes) - visible_nodes)))

        lines.extend([
            border,
            row("Активно: %d  |  Напрямую: %d  |  Через Worker: %d  |  Переключений: %d" %
                (STATS["active"], STATS["direct"], STATS["worker"], STATS["switched"])),
            row("Трафик: отправлено %s байт  |  получено %s байт" %
                (format(STATS["up"], ","), format(STATS["down"], ","))),
            border,
            row("События:"),
        ])
        for message in self.messages:
            lines.append(row(message))
        lines.append(border)
        sys.stdout.write("\x1b[H\x1b[2J" + "\n".join(lines) + "\n")
        sys.stdout.flush()

    async def run(self):
        sys.stdout.write("\x1b[?1049h\x1b[?25l")
        sys.stdout.flush()
        try:
            while True:
                self.render()
                await asyncio.sleep(0.5)
        finally:
            sys.stdout.write("\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()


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


class Decisions:
    """Запоминает, каким путём ходить к узлу: 'direct' или 'worker' (на ttl секунд)."""

    def __init__(self, ttl, force_file):
        self.ttl = ttl
        self.force_file = force_file
        self.d = {}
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
            except OSError:
                self.forced = set()

    def get(self, host):
        self._reload()
        if host in self.forced:
            return "worker"
        v = self.d.get(host)
        if v and v[1] > time.time():
            return v[0]
        return None

    def set(self, host, decision):
        if self.d.get(host, (None, 0))[0] != decision:
            vlog("решение:", host, "->", decision)
        self.d[host] = (decision, time.time() + self.ttl)
        if len(self.d) > 4000:
            now = time.time()
            self.d = {k: v for k, v in self.d.items() if v[1] > now}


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
        log("Worker недоступен для %s: %s" % (host, e))
        return None


def matches(cfg, host):
    h = host.lower().rstrip(".")
    return any(h == d or h.endswith("." + d) for d in cfg.domains)


async def pump_tcp_to_ws(reader, ws):
    while True:
        data = await reader.read(65536)
        if not data:
            return
        STATS["up"] += len(data)
        await ws.send(data)


async def pump_ws_to_tcp(ws, writer):
    while True:
        data = await ws.recv()
        if data is None:
            return
        STATS["down"] += len(data)
        writer.write(data)
        await writer.drain()


async def pump_tcp_to_tcp(reader, writer, key):
    while True:
        data = await reader.read(65536)
        if not data:
            return
        STATS[key] += len(data)
        writer.write(data)
        await writer.drain()


async def run_pair(t1, t2):
    tasks = [asyncio.ensure_future(t1), asyncio.ensure_future(t2)]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


SOCKS_OK = b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00"


def socks_err(code):
    return bytes([5, code, 0, 1, 0, 0, 0, 0, 0, 0])


async def via_worker(cfg, reader, writer, ws, host, first=b""):
    """Гоним трафик клиента через уже открытый туннель; first — то, что клиент успел отправить раньше."""
    try:
        if first:
            await ws.send(first)
        STATS["worker"] += 1
        STATS["active"] += 1
        connection_id = track_active_node(host, "Через Worker")
        try:
            await run_pair(pump_tcp_to_ws(reader, ws), pump_ws_to_tcp(ws, writer))
        finally:
            untrack_active_node(connection_id)
            STATS["active"] -= 1
    finally:
        await ws.close()


async def race_direct(cfg, reader, writer, rr, rw):
    """Прямое соединение. Возвращает (нужно_переключиться, что_успел_отправить_клиент)."""
    buffered = bytearray()
    first_down = asyncio.Event()
    up_started = asyncio.Event()

    async def up():
        while True:
            data = await reader.read(65536)
            if not data:
                return "client_eof"
            STATS["up"] += len(data)
            if not first_down.is_set() and len(buffered) < 65536:
                buffered.extend(data)
            up_started.set()
            rw.write(data)
            await rw.drain()

    async def down():
        while True:
            data = await rr.read(65536)
            if not data:
                return "remote_eof"
            STATS["down"] += len(data)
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
    switch = False
    try:
        while pending and not switch:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                err = t.exception()
                res = None if err else t.result()
                if t is wd_t:
                    if res == "timeout":
                        switch = True
                elif t is up_t and res == "client_eof" and err is None:
                    # браузер сам закрыл соединение: переключаться незачем
                    if not first_down.is_set():
                        return False, b""
                    pending = set(pending) - {down_t}
                    # дождёмся хвоста ответа недолго
                    await asyncio.wait([down_t], timeout=2)
                    return False, b""
                else:
                    # ошибка записи/чтения у удалённой стороны или EOF от сервера
                    if not first_down.is_set() and buffered:
                        switch = True
                    else:
                        return False, b""
        return switch, bytes(buffered)
    finally:
        for t in (up_t, down_t, wd_t):
            t.cancel()
        await asyncio.gather(up_t, down_t, wd_t, return_exceptions=True)
        try:
            rw.close()
        except Exception:
            pass


async def handle_gv(cfg, reader, writer, host):
    dec = cfg.dec.get(host)
    if dec == "worker":
        ws = await try_open_ws(cfg, host)
        if ws is not None:
            writer.write(SOCKS_OK)
            await writer.drain()
            vlog("worker  ->", host)
            await via_worker(cfg, reader, writer, ws, host)
            return
        if not cfg.fallback:
            writer.write(socks_err(4))
            return
    # пробуем напрямую
    try:
        rr, rw = await asyncio.wait_for(direct_connect(host, 443), cfg.direct_timeout + 2)
    except Exception as e:
        vlog("direct connect fail", host, repr(e))
        ws = await try_open_ws(cfg, host)
        if ws is None:
            writer.write(socks_err(4))
            return
        cfg.dec.set(host, "worker")
        STATS["switched"] += 1
        writer.write(SOCKS_OK)
        await writer.drain()
        await via_worker(cfg, reader, writer, ws, host)
        return
    writer.write(SOCKS_OK)
    await writer.drain()
    STATS["active"] += 1
    connection_id = track_active_node(host, "Напрямую")
    try:
        switch, first = await race_direct(cfg, reader, writer, rr, rw)
    finally:
        untrack_active_node(connection_id)
        STATS["active"] -= 1
    if not switch:
        STATS["direct"] += 1
        if dec != "direct":
            cfg.dec.set(host, "direct")
        vlog("direct  ->", host)
        return
    log("узел %s не открывается напрямую, переключаю на Worker" % host)
    ws = await try_open_ws(cfg, host)
    if ws is None:
        return
    cfg.dec.set(host, "worker")
    STATS["switched"] += 1
    await via_worker(cfg, reader, writer, ws, host, first)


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
            log("  -> неверный TOKEN в клиенте/Worker'е или Worker не задеплоен")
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
    ap.add_argument("--token", help="TOKEN из кода Worker'а")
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
    if not a.worker or not a.token:
        print("Нужны --worker и --token (или yt-ws-client.json). Подробнее: python yt-ws-client.py -h")
        sys.exit(2)
    u = urlsplit(a.worker if "://" in a.worker else "https://" + a.worker)
    cfg = Cfg()
    cfg.w_ssl = ssl.create_default_context() if u.scheme == "https" else None
    cfg.w_host = u.hostname
    cfg.w_port = u.port or (443 if u.scheme == "https" else 80)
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
    return cfg


async def amain(a):
    global DASHBOARD
    cfg = build_cfg(a)
    if a.check:
        hosts = [h.lower() for h in (a.host or [])] or ["redirector.googlevideo.com"]
        return 0 if await run_check(cfg, hosts) else 1
    srv = await asyncio.start_server(lambda r, w: handle_socks(cfg, r, w), cfg.listen_host, cfg.listen_port)
    servers = [srv]
    if cfg.pac_port:
        pac = make_pac(cfg.domains, cfg.listen_host, cfg.listen_port)
        psrv = await asyncio.start_server(lambda r, w: handle_pac(pac, r, w), cfg.listen_host, cfg.pac_port)
        servers.append(psrv)
    dashboard_task = None
    if sys.stdout.isatty() and enable_virtual_terminal():
        DASHBOARD = Dashboard()
        dashboard_task = asyncio.create_task(DASHBOARD.run())
    log("SOCKS5 слушает %s:%d. Через Worker только %s и только если узел не открывается напрямую (>%.0f с)" % (cfg.listen_host, cfg.listen_port, ", ".join("*." + d for d in cfg.domains), cfg.direct_timeout))
    if cfg.pac_port:
        log("PAC-скрипт: http://%s:%d/proxy.pac" % (cfg.listen_host, cfg.pac_port))
    log("Остановить: Ctrl+C. Проверка цепочки: --check")
    try:
        while True:
            await asyncio.sleep(30)
            if VERBOSE:
                log("статистика:", STATS)
    finally:
        for s in servers:
            s.close()
        if dashboard_task is not None:
            dashboard_task.cancel()
            await asyncio.gather(dashboard_task, return_exceptions=True)
            DASHBOARD = None
    return 0


def main():
    global VERBOSE
    a = parse_args(sys.argv[1:])
    VERBOSE = a.verbose
    try:
        rc = asyncio.run(amain(a))
    except KeyboardInterrupt:
        rc = 0
        log("Остановлено. Итого:", STATS)
    sys.exit(rc)


if __name__ == "__main__":
    main()
