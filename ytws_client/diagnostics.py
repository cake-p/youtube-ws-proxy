# Worker health checks and TLS probe routines.

import asyncio
import re
import ssl
import time
import json
from urllib.parse import quote
from .runtime import log
from .proxy import open_ws


async def http_get(cfg, path):
    reader, writer = await asyncio.wait_for(asyncio.open_connection(cfg.connect_ip or cfg.w_host, cfg.w_port, ssl=cfg.w_ssl,
                                                                    server_hostname=cfg.w_host if cfg.w_ssl else None), 12)
    try:
        authority = cfg.w_host if cfg.w_port == 443 else "%s:%d" % (cfg.w_host, cfg.w_port)
        writer.write(("GET %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\nUser-Agent: youtube-ws-proxy/%s\r\n\r\n" %
                      (path, authority, "1.0")).encode())
        await writer.drain(); data = await asyncio.wait_for(reader.read(), 15)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError):
            pass
    head, _, body = data.partition(b"\r\n\r\n")
    return head.split(b"\r\n", 1)[0].decode("latin1"), body.decode("utf-8", "replace")

async def tls_probe(cfg, host, ctx):
    ws = await open_ws(cfg, host)
    try:
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        tls = ctx.wrap_bio(incoming, outgoing, server_hostname=host)
        async def flush():
            data = outgoing.read()
            if data: await ws.send(data)
        async def feed():
            data = await asyncio.wait_for(ws.recv(), 12)
            if data is None: incoming.write_eof()
            else: incoming.write(data)
        while True:
            try: tls.do_handshake(); break
            except ssl.SSLWantReadError: await flush(); await feed()
        await flush()
        tls.write(("HEAD / HTTP/1.1\r\nHost: %s\r\nConnection: close\r\nUser-Agent: youtube-ws-proxy\r\n\r\n" % host).encode())
        await flush(); response = b""
        while b"\r\n" not in response:
            try:
                chunk = tls.read(4096)
                if not chunk: break
                response += chunk
            except ssl.SSLWantReadError: await flush(); await feed()
            except ssl.SSLError: break
        return response.split(b"\r\n", 1)[0].decode("latin1") or "(пустой ответ)"
    finally: await ws.close()

async def direct_probe(host, ctx, timeout=6):
    started = time.time()
    _, writer = await asyncio.wait_for(asyncio.open_connection(host, 443, ssl=ctx, server_hostname=host), timeout)
    writer.close()
    try:
        await writer.wait_closed()
    except (ConnectionError, OSError):
        pass
    return time.time() - started

async def run_check(cfg, hosts):
    ok = True
    log("Worker:", "https://" + cfg.w_host)
    try:
        status, body = await http_get(cfg, "/diag?__k=" + quote(cfg.token, safe=""))
        log("/diag:", status)
        match = re.search(r"\{.*\}", body, re.S)
        if match: log("       ", match.group(0))
        if " 200" not in status:
            ok = False; log("  -> неверный TOKEN в клиенте/Worker'е, в Worker'е не задан секрет TOKEN или Worker не задеплоен")
    except Exception as error:
        ok = False; log("/diag: ошибка:", repr(error)); log("  -> до workers.dev не достучаться: добавь workers.dev в список zapret")
    context = ssl.create_default_context(cafile=cfg.probe_cafile) if cfg.probe_cafile else ssl.create_default_context()
    for host in hosts:
        try: elapsed = await direct_probe(host, context); log("напрямую   -> %-40s OK (%.1f с)" % (host, elapsed))
        except Exception as error: log("напрямую   -> %-40s НЕТ (%s)" % (host, type(error).__name__))
        started = time.time()
        try: result = await tls_probe(cfg, host, context); log("через Worker -> %-40s %s (%.1f с)" % (host, result, time.time() - started))
        except Exception as error: ok = False; log("через Worker -> %-40s ОШИБКА: %r" % (host, error))
    log("ИТОГ:", "Worker и туннель работают" if ok else "есть проблемы, см. выше")
    log("Важно: проверка показывает только TLS. Если видео через Worker не грузится (403), URL привязан к IP — см. проверку curl'ом.")
    return ok

async def worker_health(cfg):
    last = None
    while True:
        try:
            status, body = await http_get(cfg, "/diag?__k=" + quote(cfg.token, safe=""))
            match = re.search(r"\{.*\}", body, re.S); info = {}
            if match:
                try: info = json.loads(match.group(0))
                except Exception: pass
            if " 200" in status: state = "OK, дата-центр %s, исходящий IP %s" % (info.get("colo", "?"), info.get("egress_ip", "?"))
            elif " 403" in status: state = "ОШИБКА 403: неверный TOKEN"
            elif " 500" in status: state = "ОШИБКА 500: в Worker'е не задан секрет TOKEN"
            else: state = "ОШИБКА: " + status
        except asyncio.CancelledError: raise
        except Exception as error: state = "НЕДОСТУПЕН (%s): добавь workers.dev в список zapret" % type(error).__name__
        cfg.worker_state = state
        if state != last: log("Worker:", state); last = state
        await asyncio.sleep(60)
