# Command-line configuration and application lifecycle.

import argparse
import asyncio
import ipaddress
import json
import os
import ssl
import sys
import time
import tomllib
from .config import Cfg, ConfigurationError, validate_worker_url
from .http_connect import HttpConnectConfig, validate_bridge_port
from .http_connect_bridge import HttpConnectBridge
from .decisions import Decisions
from . import runtime as rt
from .runtime import EventLog, STATS, NODES, log, VERSION
from .proxy import handle_socks
from .routing import make_pac
from .dashboard import dashboard, render_dashboard, update_speeds, bridge_line
from .diagnostics import run_check, worker_health
from .setup_help import missing_setup_message


async def handle_pac(pac, reader, writer):
    try:
        request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        if not request.startswith((b"GET /proxy.pac ", b"GET / ")):
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        body = pac.encode() 
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/x-ns-proxy-autoconfig\r\nContent-Length: %d\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n" % len(body) + body)
        await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError):
            pass

def parse_args(argv):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(description="SOCKS5: googlevideo:443 DIRECT -> Worker; остальные TCP destinations через Worker")
    parser.add_argument("--config", default=os.path.join(here, "youtube-ws-proxy.toml"))
    parser.add_argument("--worker", help="https://NAME.SUBDOMAIN.workers.dev")
    parser.add_argument("--token", help="TOKEN (секрет Worker'а); надёжнее хранить в youtube-ws-proxy.toml: аргументы командной строки видны другим пользователям в списке процессов")
    parser.add_argument("--listen", default="127.0.0.1:1080", help="адрес SOCKS5 (по умолчанию 127.0.0.1:1080)")
    parser.add_argument("--pac-port", type=int, default=8089, help="порт PAC-сервера, 0 — выключить; в PAC только googlevideo через SOCKS5")
    parser.add_argument("--http-connect-port", type=int, default=0, help="порт локального HTTP CONNECT-моста (loopback), 0 — выключить (0)")
    parser.add_argument("--direct-timeout", type=float, default=3.0, help="сколько секунд ждать ответ узла напрямую, прежде чем уйти на Worker (3)")
    parser.add_argument("--auto-direct-retry", action=argparse.BooleanOptionalAction, default=True,
                        help="повторно проверять direct для автоматических Worker-узлов (отключить: --no-auto-direct-retry)")
    parser.add_argument("--ttl", type=int, default=600, help="сколько секунд помнить решение по узлу (600)")
    parser.add_argument("--force-file", default=os.path.join(here, "gv-bad.txt"), help="файл с узлами, которые всегда идут через Worker (gv-bad.txt)")
    parser.add_argument("--connect-ip", help="подключаться к этому IP Cloudflare, сохраняя SNI/Host Worker'а")
    parser.add_argument("--probe-cafile", help=argparse.SUPPRESS)
    parser.add_argument("--check", action="store_true", help="проверить Worker и цепочку, затем выйти")
    parser.add_argument("--host", action="append", help="узел для --check (можно несколько раз)")
    parser.add_argument("--log-file", default=os.path.join(here, "youtube-ws-proxy.log"), help="файл журнала переключений узлов")
    parser.add_argument("--no-log", action="store_true", help="не писать файл журнала")
    parser.add_argument("--log-json", action="store_true", help="журнал в формате JSON Lines вместо key=value")
    parser.add_argument("--log-conns", action="store_true", help="писать в журнал итог каждого соединения (CONN) и все хосты назначения, не только googlevideo")
    parser.add_argument("--log-max-mb", type=float, default=2.0, help="размер файла журнала до ротации, МБ (2)")
    parser.add_argument("--no-dashboard", action="store_true", help="не рисовать живую таблицу узлов")
    parser.add_argument("--no-color", action="store_true", help="таблица без цветов")
    parser.add_argument("--dash-interval", type=float, default=2.0, help="период обновления таблицы, с (2)")
    parser.add_argument("--events-filter", choices=("all", "gv"), default="all",
                        help="какие события показывать в таблице: all — все, gv — только PAC, googlevideo и YouTube (all)")
    parser.add_argument("--keep", type=int, default=180, help="сколько секунд показывать узел без соединений (180)")
    parser.add_argument("--status", type=int, default=0, help="без таблицы: печатать текстовый снимок узлов каждые N секунд")
    parser.add_argument("-v", "--verbose", action="store_true")
    preliminary, _ = parser.parse_known_args(argv)
    if os.path.exists(preliminary.config):
        try:
            with open(preliminary.config, "rb") as source:
                settings = tomllib.load(source)
                parser.set_defaults(**{key.replace("-", "_"): value for key, value in settings.items()})
        except (OSError, tomllib.TOMLDecodeError) as error:
            print("Не удалось прочитать", preliminary.config, error)
    return parser.parse_args(argv)

def build_cfg(args):
    missing = [name for name, value in (("--worker", args.worker), ("--token", args.token)) if not value]
    if missing:
        raise ConfigurationError(missing_setup_message(missing, args.config))
    if not 1 <= args.pac_port <= 65535 and args.pac_port != 0:
        raise ConfigurationError("порт --pac-port должен быть 0 или находиться в диапазоне 1-65535")
    if not 1 <= args.http_connect_port <= 65535 and args.http_connect_port != 0:
        raise ConfigurationError("порт --http-connect-port должен быть 0 или находиться в диапазоне 1-65535")
    if args.ttl < 0:
        raise ConfigurationError("--ttl не может быть отрицательным")
    if args.direct_timeout <= 0:
        raise ConfigurationError("--direct-timeout должен быть больше нуля")
    if args.events_filter not in rt.EVENT_SCOPES:
        raise ConfigurationError("--events-filter должен быть all или gv")
    rt.set_events_scope(args.events_filter)
    worker_host, worker_port = validate_worker_url(args.worker)
    cfg = Cfg(); cfg.w_ssl = ssl.create_default_context(); cfg.w_host = worker_host; cfg.w_port = worker_port
    cfg.token, cfg.connect_ip = args.token, args.connect_ip
    cfg.probe_cafile, cfg.direct_timeout = args.probe_cafile, args.direct_timeout
    cfg.auto_direct_retry = args.auto_direct_retry
    cfg.dec = Decisions(args.ttl, args.force_file)
    value = args.listen
    if value.startswith("[") and "]:" in value: listen_host, _, listen_port = value[1:].partition("]:")
    else: listen_host, _, listen_port = value.rpartition(":")
    try:
        cfg.listen_host, cfg.listen_port = listen_host or "127.0.0.1", int(listen_port)
    except ValueError:
        raise ConfigurationError("--listen должен быть в формате ХОСТ:ПОРТ, например 127.0.0.1:1080")
    try:
        if not ipaddress.ip_address(cfg.listen_host).is_loopback: raise ConfigurationError("--listen должен быть loopback-адресом")
    except ValueError: raise ConfigurationError("--listen должен быть IPv4/IPv6 loopback-адресом")
    if not 0 <= cfg.listen_port <= 65535: raise ConfigurationError("порт --listen должен находиться в диапазоне 0-65535")
    cfg.pac_port, cfg.ttl, cfg.log_conns = args.pac_port, args.ttl, args.log_conns
    cfg.http_connect_port = validate_bridge_port(args.http_connect_port)
    if args.log_max_mb <= 0:
        raise ConfigurationError("--log-max-mb должен быть больше нуля")
    elog = EventLog(args.log_file, args.log_json, args.log_max_mb) if not args.check and not args.no_log and args.log_file else EventLog(None)
    rt.set_event_log(elog)
    cfg.worker_state, cfg.dash_keep, cfg.events_filter = "проверяю…", args.keep, args.events_filter
    cfg.http_bridge = None
    cfg.dash_interval = max(0.5, args.dash_interval)
    return cfg

async def amain(args):
    cfg = build_cfg(args)
    if args.check:
        hosts = [host.lower() for host in (args.host or [])] or ["redirector.googlevideo.com"]
        return 0 if await run_check(cfg, hosts) else 1
    try:
        server = await asyncio.start_server(lambda reader, writer: handle_socks(cfg, reader, writer), cfg.listen_host, cfg.listen_port)
    except OSError as error:
        raise ConfigurationError("не удалось открыть SOCKS5 на %s:%d: %s" % (cfg.listen_host, cfg.listen_port, error))
    if server.sockets:
        cfg.listen_port = server.sockets[0].getsockname()[1]
    log("SOCKS5 слушает %s:%d: googlevideo.com:443 DIRECT -> Worker, остальные TCP — Worker" % (cfg.listen_host, cfg.listen_port))
    elog = rt.event_log()
    if elog: elog.simple("PAC_POLICY", enabled=bool(cfg.pac_port), googlevideo="SOCKS5", other="DIRECT in browser PAC; Worker via SOCKS")
    servers = [server]
    if cfg.pac_port:
        pac = make_pac(cfg.listen_host, cfg.listen_port)
        try:
            pac_server = await asyncio.start_server(lambda reader, writer: handle_pac(pac, reader, writer), cfg.listen_host, cfg.pac_port)
        except OSError as error:
            # A busy PAC port must not leave SOCKS5 half-started.
            for listener in servers: listener.close()
            raise ConfigurationError("не удалось открыть PAC-сервер на %s:%d: %s (другой порт: --pac-port, выключить: --pac-port 0)" %
                                     (cfg.listen_host, cfg.pac_port, error))
        servers.append(pac_server); log("PAC-скрипт: http://%s:%d/proxy.pac" % (cfg.listen_host, cfg.pac_port))
    bridge = None
    if cfg.http_connect_port:
        # Listen on the host that actually accepted --listen, and use the bound
        # SOCKS5 port (ephemeral when --listen 0 was given), not the requested one.
        bridge = HttpConnectBridge(HttpConnectConfig(
            listen_host=cfg.listen_host, listen_port=cfg.http_connect_port,
            socks_host=cfg.listen_host, socks_port=cfg.listen_port))
        try:
            await bridge.start()
        except OSError as error:
            # A port conflict (or a failed bind) must not leave SOCKS5/PAC half-started.
            for listener in servers: listener.close()
            raise ConfigurationError("не удалось открыть HTTP CONNECT-мост на %s:%d: %s" %
                                     (cfg.listen_host, cfg.http_connect_port, error))
        servers.append(bridge)
        cfg.http_bridge = bridge
        log("HTTP CONNECT-мост слушает http://%s:%d (только CONNECT, через SOCKS5)" % (cfg.listen_host, bridge.port))
    log("Остановить: Ctrl+C. Проверка цепочки: --check")
    if elog and elog.logger:
        log("Журнал переключений: " + os.path.abspath(elog.path))
        elog.simple("START", version=VERSION, worker=cfg.w_host, listen="%s:%d" % (cfg.listen_host, cfg.listen_port),
                    direct_timeout_s=cfg.direct_timeout, ttl_s=cfg.ttl, forced_file=cfg.dec.force_file,
                    python=sys.version.split()[0], platform=sys.platform)
    health_task = asyncio.create_task(worker_health(cfg)); dash_task = None
    if not args.no_dashboard and sys.stdout.isatty():
        os.system(""); rt.set_dashboard(True); dash_task = asyncio.create_task(dashboard(cfg, not args.no_color))
    try:
        tick = args.status if args.status and not rt.DASH else 30
        while True:
            await asyncio.sleep(tick)
            if not rt.DASH and args.status:
                update_speeds(time.monotonic())
                # The bridge line is not part of render_dashboard(): it carries live
                # counters, so the plain status mode prints it ahead of the table.
                print("\n".join([bridge_line(cfg, False)] + render_dashboard(cfg, False)), flush=True)
            elif not rt.DASH and rt.VERBOSE: log("статистика:", STATS)
    finally:
        elog = rt.event_log()
        if elog: elog.simple("STOP", stats=json.dumps(STATS, ensure_ascii=False), nodes=len(NODES), worker_nodes=sum(1 for host in NODES if cfg.dec.get(host) == "worker"))
        health_task.cancel()
        if dash_task: dash_task.cancel()
        for listener in servers:
            # The bridge exposes an async close(); asyncio servers close synchronously.
            if isinstance(listener, HttpConnectBridge): await listener.close()
            else: listener.close()
        await asyncio.gather(*([health_task, dash_task] if dash_task else [health_task]), return_exceptions=True)
    return 0

def main():
    args = parse_args(sys.argv[1:]); rt.set_verbose(args.verbose)
    try: result = asyncio.run(amain(args))
    except ConfigurationError as error:
        print("ОШИБКА КОНФИГУРАЦИИ:", error, file=sys.stderr); result = 2
    except KeyboardInterrupt:
        result = 0; log("Остановлено. Итого:", STATS)
    sys.exit(result)
