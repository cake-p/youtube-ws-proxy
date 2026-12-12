# SOCKS5 protocol, data pumps, tunnel lifecycle and routing handlers.

import asyncio
import socket
import struct
import time
from urllib.parse import quote
from .routing import select_socks_route
from . import runtime as rt
from .worker_ws import WebSocket
from .runtime import STATS, node, vlog, log, err_text, emit, conn_end


SOCKS_OK = b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00"
REPLAY_MAX = 65536
REQ_MIN = 300
DRAIN_TIMEOUT = 30.0
SOCKS_HANDSHAKE_TIMEOUT = 15.0
AUTO_DIRECT_RETRY_BYTES = 5 * 1024 * 1024

def socks_err(code):
    return bytes([5, code, 0, 1, 0, 0, 0, 0, 0, 0])
    
async def direct_connect(host, port):
    return await asyncio.open_connection(host, port)

async def close_writer(writer):
    if writer is None:
        return
    try:
        writer.close()
    except (ConnectionError, OSError):
        return
    wait_closed = getattr(writer, "wait_closed", None)
    if wait_closed is not None:
        try:
            await wait_closed()
        except (ConnectionError, OSError):
            pass

async def close_ws(ws):
    if ws is not None:
        await ws.close()

async def open_ws(cfg, dst, port=443, ip=None):
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("destination port must be between 1 and 65535")
    target = "ip=%s" % quote(ip, safe="") if ip is not None else "dst=%s" % quote(dst, safe="")
    path = "/ws?%s&port=%d&k=%s" % (target, port, quote(cfg.token, safe=""))
    return await WebSocket.connect(cfg.w_host, cfg.w_port, path, cfg.w_ssl, cfg.connect_ip)

async def try_open_ws(cfg, host, port=443, ip=None):
    try:
        return await open_ws(cfg, host, port=port, ip=ip)
    except Exception as error:
        STATS["failed"] += 1
        node(host)["fails"] += 1
        log("Worker недоступен для %s:%d: %s" % (host, port, err_text(error)))
        emit(cfg, "WORKER_REJECTED", host, nd=node(host), port=port, error=err_text(error))
        return None

def client_chunk(cx, size, now):
    if cx.get("t_up") is None:
        cx["t_up"] = now
    cx["up"] = cx.get("up", 0) + size
    if cx.get("got") and size >= REQ_MIN:
        cx["req_t"] = now

def server_chunk(nd, cx, path, size, now):
    if not cx.get("got"):
        cx["got"], cx["t_first"] = True, now
        if cx.get("t_up") is not None:
            nd["ttfb"] = (now - cx["t_up"]) * 1000
    cx["down"] = cx.get("down", 0) + size
    nd["maxd"][path] = max(cx["down"], nd["maxd"].get(path, 0))

def note_cut(cfg, host, nd, path, cx, other):
    kb = cx.get("down", 0) / 1024.0
    nd["fails"] += 1
    nd["cut"] = (time.monotonic(), kb)
    STATS["stalls"] += 1
    next_path = "через Worker" if other == "worker" else "напрямую"
    if host in cfg.dec.forced:
        next_path = "остаётся через Worker (узел в gv-bad.txt)"
    log("узел %s %s: после запроса нет данных (получено %.0f КБ). Дальше: %s" %
        (host, "напрямую" if path == "direct" else "через Worker", kb, next_path))

def remember_worker_route(cfg, host, nd):
    cfg.dec.set(host, "worker")
    if not cfg.dec.is_manual(host) and host not in cfg.dec.forced:
        nd["worker_retry_at"] = nd["worker_bytes"] + AUTO_DIRECT_RETRY_BYTES

async def pump_tcp_to_ws(reader, ws, nd, cx):
    while True:
        data = await reader.read(65536)
        if not data: return
        now = time.monotonic()
        STATS["up"] += len(data); STATS["worker_up"] += len(data); nd["up"] += len(data)
        nd["worker_bytes"] += len(data)
        nd["last"] = now
        client_chunk(cx, len(data), now)
        await ws.send(data)

async def pump_ws_to_tcp(ws, writer, nd, cx):
    while True:
        data = await ws.recv()
        if data is None:
            write_eof(writer); return
        now = time.monotonic()
        STATS["down"] += len(data); STATS["worker_down"] += len(data); nd["down"] += len(data)
        nd["worker_bytes"] += len(data)
        nd["last_down"] = nd["last"] = now
        server_chunk(nd, cx, "worker", len(data), now)
        writer.write(data); await writer.drain()

def write_eof(writer):
    try:
        if hasattr(writer, "can_write_eof") and writer.can_write_eof(): writer.write_eof()
    except (ConnectionError, OSError, BrokenPipeError): pass
    except Exception as error: vlog("ошибка передачи EOF:", err_text(error))

async def pump_tcp_to_tcp(reader, writer, key):
    while True:
        data = await reader.read(65536)
        if not data:
            write_eof(writer); return
        STATS[key] += len(data); writer.write(data); await writer.drain()

async def run_pair(*coros, **kwargs):
    drain_timeout = kwargs.pop("drain_timeout", DRAIN_TIMEOUT)
    if kwargs: raise TypeError("неизвестный параметр run_pair")
    tasks = [asyncio.create_task(coro) for coro in coros]
    results, pending = [], set(tasks)
    def collect(done):
        for task in done:
            if task.cancelled(): continue
            error = task.exception()
            if error is None: results.append(task.result())
            elif isinstance(error, (ConnectionError, OSError, asyncio.IncompleteReadError)): vlog("обрыв соединения:", err_text(error))
            else: log("ошибка в туннеле:", err_text(error))
    try:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        collect(done)
        if pending:
            done, pending = await asyncio.wait(pending, timeout=drain_timeout)
            collect(done)
    finally:
        for task in tasks:
            if not task.done(): task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return results

async def reply_ok(writer, ws=None, rw=None):
    try:
        writer.write(SOCKS_OK); await writer.drain()
    except BaseException:
        if ws is not None:
            try:
                await ws.close()
            except Exception as error:
                vlog("ошибка закрытия Worker до SOCKS_OK:", err_text(error))
        if rw is not None:
            try:
                rw.close()
                wait_closed = getattr(rw, "wait_closed", None)
                if wait_closed is not None:
                    await wait_closed()
            except Exception as error:
                vlog("ошибка закрытия direct до SOCKS_OK:", err_text(error))
        raise

async def via_worker(cfg, reader, writer, ws, host, nd, first=b""):
    cx = {"t0": time.monotonic()}; nd["cx"].append(cx)
    try:
        if first:
            cx["t_up"], cx["up"] = time.monotonic(), len(first)
            await ws.send(first)
            STATS["worker_up"] += len(first)
            nd["worker_bytes"] += len(first)
        STATS["worker"] += 1; STATS["active"] += 1; nd["active"] += 1
        nd["path"] = "worker"
        try:
            await run_pair(pump_tcp_to_ws(reader, ws, nd, cx), pump_ws_to_tcp(ws, writer, nd, cx))
        finally:
            STATS["active"] -= 1; nd["active"] -= 1
    finally:
        if cx in nd["cx"]: nd["cx"].remove(cx)
        await ws.close()
    conn_end(cfg, "worker", host, nd, cx)

async def race_direct(cfg, reader, writer, rr, rw, nd):
    buffered = bytearray(); first_down = asyncio.Event(); up_started = asyncio.Event()
    cx = {"t0": time.monotonic()}; nd["cx"].append(cx)
    async def up():
        while True:
            try: data = await reader.read(65536)
            except (ConnectionError, OSError): return "client_error"
            if not data: return "client_eof"
            now = time.monotonic(); STATS["up"] += len(data); STATS["direct_up"] += len(data); nd["up"] += len(data)
            nd["last"] = now; client_chunk(cx, len(data), now)
            if not first_down.is_set():
                if len(buffered) + len(data) <= REPLAY_MAX: buffered.extend(data)
                else: cx["replay_overflow"] = True
            up_started.set()
            try:
                rw.write(data); await rw.drain()
            except (ConnectionError, OSError):
                return "remote_write_error"
    async def down():
        while True:
            data = await rr.read(65536)
            if not data: return "remote_eof"
            now = time.monotonic(); STATS["down"] += len(data); STATS["direct_down"] += len(data); nd["down"] += len(data)
            nd["last_down"] = nd["last"] = now
            if not first_down.is_set(): nd["path"] = "direct"
            server_chunk(nd, cx, "direct", len(data), now); first_down.set()
            try:
                writer.write(data); await writer.drain()
            except (ConnectionError, OSError):
                return "client_error"

    async def watchdog():
        await up_started.wait()
        if first_down.is_set(): return "ok"
        try: await asyncio.wait_for(first_down.wait(), cfg.direct_timeout); return "ok"
        except TimeoutError: return "timeout"

    tasks = [asyncio.create_task(coro) for coro in (up(), down(), watchdog())]
    up_task, down_task, watch_task = tasks; pending = set(tasks); mode = "ok"
    try:
        while pending and mode == "ok":
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                error = task.exception(); result = None if error else task.result()
                if task is watch_task:
                    if result == "timeout":
                        cx["reason"], mode = "no_response", "switch"
                elif task is up_task:
                    if error is not None:
                        # A browser-side read/write failure is not evidence that the node failed.
                        return "client_error", b"", cx
                    if result == "client_error":
                        # The browser reset is not a reason to switch the destination route.
                        return "client_error", b"", cx
                    if result == "remote_write_error":
                        if first_down.is_set():
                            return "client_error", b"", cx
                        cx["reason"] = "direct_write_failed"
                        mode = "switch"
                    elif result == "client_eof":
                        write_eof(rw)
                        if first_down.is_set(): await asyncio.wait([down_task], timeout=DRAIN_TIMEOUT)
                        return "ok", b"", cx
                elif task is down_task and result == "client_error":
                    return "client_error", b"", cx
                elif task is down_task and (error is not None or result == "remote_eof"):
                    if not first_down.is_set() and cx.get("replay_overflow"):
                        cx["reason"] = "replay_overflow"
                        mode = "switch"
                    elif not first_down.is_set() and buffered:
                        cx["reason"] = ("reset:" + type(error).__name__) if error else "remote_closed_before_response"
                        mode = "switch"
                    elif error is not None:
                        vlog("direct read failed after response:", err_text(error))
                        return "client_error", b"", cx
                    else:
                        return "ok", b"", cx
        if mode == "switch" and cx.get("replay_overflow"):
            cx["reason"], mode = "replay_overflow", "stall"
        return mode, bytes(buffered), cx
    finally:
        if cx in nd["cx"]: nd["cx"].remove(cx)
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await close_writer(rw)

async def handle_gv(cfg, reader, writer, host):
    nd = node(host); nd["conns"] += 1; nd["last"] = time.monotonic()
    started = time.monotonic(); decision = cfg.dec.get(host)
    if decision == "worker":
        if (cfg.auto_direct_retry and not cfg.dec.is_manual(host)
                and host not in cfg.dec.forced):
            retry_at = nd["worker_retry_at"]
            if retry_at is None:
                nd["worker_retry_at"] = nd["worker_bytes"] + AUTO_DIRECT_RETRY_BYTES
            elif nd["worker_bytes"] >= retry_at:
                nd["worker_retry_at"] = nd["worker_bytes"] + AUTO_DIRECT_RETRY_BYTES
                decision = None
        if decision == "worker":
            nd["path"] = "worker"
            ws = await try_open_ws(cfg, host)
            if ws is not None:
                await reply_ok(writer, ws=ws)
                await via_worker(cfg, reader, writer, ws, host, nd); return
            writer.write(socks_err(4)); await writer.drain(); return
    if decision == "direct" and cfg.dec.is_manual(host):
        # Manual direct never falls back to Worker, even before a socket opens.
        try:
            rr, rw = await asyncio.wait_for(direct_connect(host, 443), cfg.direct_timeout + 2)
        except Exception as error:
            node(host)["fails"] += 1
            log("ручной режим direct: %s недоступен напрямую (%s)" % (host, err_text(error)))
            writer.write(socks_err(4)); await writer.drain(); return
        await reply_ok(writer, rw=rw)
        STATS["active"] += 1; nd["active"] += 1
        try:
            mode, _, cx = await race_direct(cfg, reader, writer, rr, rw, nd)
        finally:
            STATS["active"] -= 1; nd["active"] -= 1
        if mode == "ok" and cx.get("got"):
            STATS["direct"] += 1
            nd["path"] = "direct"
            conn_end(cfg, "direct", host, nd, cx)
        return
    # Automatic/cache-direct only; Decisions.get() already routes force-file hosts to the Worker above.
    try:
        rr, rw = await asyncio.wait_for(direct_connect(host, 443), cfg.direct_timeout + 2)
    except Exception as error:
        nd["fails"] += 1
        if cfg.dec.is_manual(host):
            log("ручной режим direct: %s недоступен напрямую; Worker не используется" % host)
            writer.write(socks_err(4)); await writer.drain(); return
        emit(cfg, "SWITCH_TO_WORKER", host, nd=nd, t_start=started, reason="direct_connect_failed", error=err_text(error))
        ws = await try_open_ws(cfg, host)
        if ws is None:
            writer.write(socks_err(4)); await writer.drain(); return
        remember_worker_route(cfg, host, nd); STATS["switched"] += 1
        await reply_ok(writer, ws=ws); await via_worker(cfg, reader, writer, ws, host, nd); return
    peer = rw.get_extra_info("peername"); peer_ip = peer[0] if peer else None
    await reply_ok(writer, rw=rw); STATS["active"] += 1; nd["active"] += 1
    try: mode, first, cx = await race_direct(cfg, reader, writer, rr, rw, nd)
    finally: STATS["active"] -= 1; nd["active"] -= 1
    if mode == "client_error":
        return
    if mode == "ok":
        if cx.get("got"):
            STATS["direct"] += 1
            if decision != "direct": cfg.dec.set(host, "direct")
            nd["worker_retry_at"] = None
            conn_end(cfg, "direct", host, nd, cx, peer_ip)
        return
    if cfg.dec.is_manual(host):
        log("ручной режим direct: %s не получил ответ, Worker не используется" % host)
        try: writer.transport.abort()
        except Exception: pass
        return
    if mode == "stall":
        # Only race_direct sets this, and only when the replay buffer overflowed before any reply.
        note_cut(cfg, host, nd, "direct", cx, "worker")
        emit(cfg, "SWITCH_TO_WORKER", host, ip=peer_ip, nd=nd, cx=cx, t_start=started, reason=cx.get("reason", "data_stall"),
             buffered_bytes=REPLAY_MAX)
        remember_worker_route(cfg, host, nd); STATS["switched"] += 1
        try: writer.transport.abort()
        except Exception: pass
        return
    log("узел %s не открывается напрямую, переключаю на Worker" % host)
    nd["fails"] += 1
    emit(cfg, "SWITCH_TO_WORKER", host, ip=peer_ip, nd=nd, cx=cx, t_start=started,
         reason=cx.get("reason", "no_response"), buffered_bytes=len(first))
    ws = await try_open_ws(cfg, host)
    if ws is None:
        try: writer.transport.abort()
        except Exception: pass
        return
    remember_worker_route(cfg, host, nd); STATS["switched"] += 1
    await via_worker(cfg, reader, writer, ws, host, nd, first)

async def read_handshake(reader, size):
    # A local client that connects and stays silent must not hold a task forever.
    return await asyncio.wait_for(reader.readexactly(size), SOCKS_HANDSHAKE_TIMEOUT)

async def handle_socks(cfg, reader, writer):
    try:
        version, methods = await read_handshake(reader, 2)
        if version != 5:
            return
        offered = await read_handshake(reader, methods)
        if 0 not in offered:
            writer.write(b"\x05\xff")
            await writer.drain()
            return
        writer.write(b"\x05\x00")
        await writer.drain()
        version, command, _, atyp = await read_handshake(reader, 4)
        if version != 5:
            writer.write(socks_err(1)); await writer.drain(); return
        if atyp == 1: host = socket.inet_ntoa(await read_handshake(reader, 4))
        elif atyp == 3:
            length = (await read_handshake(reader, 1))[0]
            if not length:
                writer.write(socks_err(8)); await writer.drain(); return
            try:
                host = (await read_handshake(reader, length)).decode("ascii").lower()
            except UnicodeDecodeError:
                writer.write(socks_err(8)); await writer.drain(); return
            if host.endswith("."):
                host = host[:-1]
            labels = host.split(".")
            if not host or len(host) > 253 or any(
                    not label or len(label) > 63 or label.startswith("-") or label.endswith("-") or
                    any(not (character.isascii() and (character.isalnum() or character == "-"))
                        for character in label)
                    for label in labels):
                writer.write(socks_err(8)); await writer.drain(); return
        elif atyp == 4:
            host = socket.inet_ntop(socket.AF_INET6, await read_handshake(reader, 16))
        else:
            writer.write(socks_err(8)); await writer.drain(); return
        port = struct.unpack(">H", await read_handshake(reader, 2))[0]
        if command != 1:
            writer.write(socks_err(7)); await writer.drain(); return
        if port == 0:
            writer.write(socks_err(8)); await writer.drain(); return
        route = select_socks_route(host, port, atyp)
        elog = rt.event_log()
        if elog and rt.host_loggable(cfg, host): elog.simple("SOCKS_ROUTE", host=host, port=port, result=route,
                             reason="googlevideo_dns_443" if route == "googlevideo-auto" else "worker_only")
        if route == "googlevideo-auto":
            await handle_gv(cfg, reader, writer, host); return
        ws = await try_open_ws(cfg, host, port=port, ip=host if atyp in (1, 4) else None)
        if ws is None: writer.write(socks_err(4)); await writer.drain(); return
        nd = node(host)
        nd["conns"] += 1; nd["last"] = time.monotonic()
        await reply_ok(writer, ws=ws); await via_worker(cfg, reader, writer, ws, host, nd) 
    except (asyncio.IncompleteReadError, ConnectionError, OSError) as error:
        vlog("обрыв SOCKS5-соединения:", err_text(error))
    except Exception as error:
        log("ошибка соединения:", repr(error))
    finally:
        await close_writer(writer)
