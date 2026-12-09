# Console dashboard and keyboard controls.

import asyncio
import os
import queue
import shutil
import sys
import threading
import time
from . import runtime as rt
from .console_fit import clip_line, wrap_line
from .routing import matches_googlevideo
from .runtime import NODES, STATS, EVENTS, vlog

try:
    import msvcrt
except ImportError:
    msvcrt = None


SELECTED_HOST = None
DASH_HOSTS = []
KEY_QUEUE = queue.Queue()
KEY_READER_STARTED = False

# Cyrillic letters (RU/UK/BE) share physical keys with the Latin letters bound below.
# Only those bindings are mapped: the table is meant for the dashboard keys, not as a transliteration.
LAYOUT_KEYS = {"ф": "a", "в": "d", "ц": "w", "з": "p"}
EXTENDED_KEYS = {"H": "up", "P": "down"}

def normalize_key(char):
    """Lower-case a typed character and map non-Latin layout letters to the dashboard keys."""
    lowered = char.lower()
    return LAYOUT_KEYS.get(lowered, lowered)

def read_key(getwch):
    """Read one key press via `getwch` (msvcrt.getwch); return a dashboard key name or None."""
    char = getwch()
    if char in ("\x00", "\xe0"):
        return EXTENDED_KEYS.get(getwch())
    return normalize_key(char) if char else None

_speed_t = [None]
def update_speeds(now):
    previous = _speed_t[0]; _speed_t[0] = now
    if previous is None: return
    elapsed = max(0.2, now - previous)
    for stats in NODES.values():
        stats["speed"] = (stats["down"] - stats["prev_down"]) / 1024.0 / elapsed
        stats["prev_down"] = stats["down"]

def render_dashboard(cfg, color=True, now=None, width=None):
    global DASH_HOSTS, SELECTED_HOST
    now = time.monotonic() if now is None else now
    def C(code, text): return ("\x1b[%sm%s\x1b[0m" % (code, text)) if color else text
    rows = []
    for host, stats in NODES.items():
        if not matches_googlevideo(host):
            continue
        idle = now - stats["last"] if stats["last"] else 1e9
        if stats["active"] == 0 and idle > cfg.dash_keep: continue
        awaiting = [now - item["t_up"] for item in stats["cx"] if item.get("t_up") is not None and not item.get("got")]
        wait_s = max(awaiting) if awaiting else 0
        quiet = now - stats["last_down"] if stats["last_down"] else None
        if stats["active"] == 0: state, color_code = "нет соединений (%d с назад)" % idle, "90"
        elif wait_s > 6: state, color_code = "ЗАВИС: нет ответа %d с" % wait_s, "31;1"
        elif wait_s > 2.5: state, color_code = "ждёт ответа %d с" % wait_s, "33"
        elif stats["speed"] >= 1.0: state, color_code = "работает", "32"
        elif quiet is not None and quiet > 6: state, color_code = "нет данных %d с" % quiet, "33"
        else: state, color_code = "простой", "90"
        if stats["cut"] and now - stats["cut"][0] < 600:
            state += " | ОБРЕЗАН на %.0f КБ" % stats["cut"][1]
            if stats["active"] == 0 or color_code in ("90", "32"): color_code = "31;1"
        route = cfg.dec.get(host) if cfg.dec.is_manual(host) else stats["path"]
        path = {"direct": "прямой", "worker": "Worker"}.get(route, "—")
        if host in cfg.dec.forced: path += "*"
        rows.append((stats["active"], stats["speed"], stats["last"], host, stats, path, state, color_code))
    rows.sort(key=lambda row: (-row[0], -row[1], -row[2]))
    DASH_HOSTS = [row[3] for row in rows]
    if SELECTED_HOST not in DASH_HOSTS: SELECTED_HOST = DASH_HOSTS[0] if DASH_HOSTS else None
    active = sum(stats["active"] for stats in NODES.values())
    bridge = getattr(cfg, "http_bridge", None)
    bridge_port = bridge.port if bridge is not None else cfg.http_connect_port
    header = "youtube-ws-proxy | SOCKS5 %s:%d | PAC %s | HTTP-мост %s | Worker %s" % (
        cfg.listen_host, cfg.listen_port,
        ("http://%s:%d/proxy.pac" % (cfg.listen_host, cfg.pac_port)) if cfg.pac_port else "выкл",
        ("http://%s:%d" % (cfg.listen_host, bridge_port)) if cfg.http_connect_port else "выкл",
        cfg.w_host)
    top = [C("1", header),
           "Worker: " + C("32" if cfg.worker_state.startswith("OK") else "31;1", cfg.worker_state), bridge_line(cfg)] + [
             "Узлов в таблице: %d | Соединений: %d | Прямой: %d | Через Worker: %d | Переключений: %d | Обрезаний: %d | Сбоев Worker: %d | ↓ %.1f МБ  ↑ %.1f МБ" %
             (len(rows), active, STATS["direct"], STATS["worker"], STATS["switched"], STATS["stalls"], STATS["failed"], STATS["down"] / 1048576.0, STATS["up"] / 1048576.0),
             "Трафик: прямой ↓ %.1f МБ  ↑ %.1f МБ | Worker ↓ %.1f МБ  ↑ %.1f МБ" %
             (STATS["direct_down"] / 1048576.0, STATS["direct_up"] / 1048576.0,
              STATS["worker_down"] / 1048576.0, STATS["worker_up"] / 1048576.0)]
    if width:
        # Info lines carry " | " separators: wrap them there so no figure is cut off.
        top = [piece for line in top for piece in wrap_line(line, width)]
    lines = top + ["",
             "Узел".ljust(30) + "Путь".ljust(8) + "Ping".rjust(8) + "Соед".rjust(5) + "↓КБ/с".rjust(9) + "↓МБ".rjust(8) + "↑КБ".rjust(8) + "TTFB".rjust(8) + "Сбои".rjust(6) + "  Состояние"]
    if not rows: lines.append(C("90", "Пока нет соединений с googlevideo. Запусти видео на YouTube."))
    for active_count, speed, _, host, stats, path, state, color_code in rows:
        short = host.replace(".googlevideo.com", "")[:29]
        ttfb = ("%d мс" % stats["ttfb"]) if stats["ttfb"] is not None else "—"
        ping = ("%d мс" % stats["ping_ms"]) if stats["ping_ms"] is not None else (stats["ping_state"] or "--")
        manual = "!" if cfg.dec.is_manual(host) else ""
        line = short.ljust(30) + (path + manual).ljust(8) + ping.rjust(8) + str(active_count).rjust(5) + ("%.0f" % speed).rjust(9) + ("%.1f" % (stats["down"] / 1048576.0)).rjust(8) + ("%.0f" % (stats["up"] / 1024.0)).rjust(8) + ttfb.rjust(8) + str(stats["fails"]).rjust(6) + "  "
        if host == SELECTED_HOST: line = C("7", line)
        lines.append(line + C(color_code, state))
    hint = C("90", "↑/↓ выбрать | D — direct | W — Worker | A — автомат | P — обновить прямой TCP ping | -- = ещё не измерялся | Ctrl+C — выход")
    lines.extend([""] + (wrap_line(hint, width) if width else [hint]))
    if EVENTS: lines.extend(["", "Последние события (%s):" % events_scope_label()] + ["  " + event for event in EVENTS])
    if width: lines = [clip_line(line, width) for line in lines]
    return lines

def events_scope_label():
    return "только PAC и YouTube" if rt.EVENTS_SCOPE != "all" else "все"

def bridge_line(cfg, color=True):
    """One header line for the HTTP CONNECT bridge, or its disabled state."""
    def C(code, text): return ("\x1b[%sm%s\x1b[0m" % (code, text)) if color else text
    if not cfg.http_connect_port:
        return C("90", "HTTP CONNECT-мост: выкл")
    bridge = getattr(cfg, "http_bridge", None)
    if bridge is None:
        return "HTTP CONNECT-мост: слушает %s:%d" % (cfg.listen_host, cfg.http_connect_port)
    port = bridge.port or cfg.http_connect_port
    last = bridge.last_tunnel
    when = "—" if last is None else "%d с назад" % max(0, int(time.monotonic() - last[2]))
    return ("HTTP CONNECT-мост: %s:%d | Соединений %d | Активных %d | Отклонено %d | Последнее: %s | %s | ↓ %.1f МБ  ↑ %.1f МБ" %
            (cfg.listen_host, port, bridge.conns, bridge.active, bridge.rejected,
             "%s:%d" % (last[0], last[1]) if last else "—", when,
             STATS["bridge_down"] / 1048576.0, STATS["bridge_up"] / 1048576.0))

async def direct_ping(host, timeout=6):
    started = time.monotonic(); writer = None
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, 443), timeout)
        return int((time.monotonic() - started) * 1000), None
    except Exception as error: return None, type(error).__name__
    finally:
        if writer is not None:
            writer.close()
            try: await writer.wait_closed()
            except Exception: pass

async def ping_node(host, stats):
    stats["ping_state"], stats["ping_ms"] = "…", None
    stats["ping_next"] = time.monotonic() + 30
    try: milliseconds, error = await direct_ping(host)
    except asyncio.CancelledError: raise
    except Exception as error: milliseconds = None
    stats["ping_ms"] = milliseconds
    stats["ping_state"] = "ошибка" if milliseconds is None else "--"
    if milliseconds is None: vlog("прямой ping", host, type(error).__name__ if 'error' in locals() else "error")

def start_key_reader():
    global KEY_READER_STARTED
    if KEY_READER_STARTED or msvcrt is None: return
    KEY_READER_STARTED = True
    def read_keys():
        while True:
            key = read_key(msvcrt.getwch)
            if key:
                KEY_QUEUE.put(key)
    threading.Thread(target=read_keys, daemon=True).start()

async def handle_dashboard_key(cfg, key):
    global SELECTED_HOST
    if not key or not DASH_HOSTS: return
    if key in ("up", "down"):
        try: index = DASH_HOSTS.index(SELECTED_HOST)
        except ValueError: index = 0
        SELECTED_HOST = DASH_HOSTS[(index + (-1 if key == "up" else 1)) % len(DASH_HOSTS)]; return
    host = SELECTED_HOST
    if key in ("d", "w"):
        decision = "direct" if key == "d" else "worker"
        cfg.dec.set(host, decision, manual=True); rt.node(host)["path"] = decision
        rt.log("ручной режим:", host, "->", decision); event_log = rt.event_log()
        if event_log: event_log.simple("MANUAL_ROUTE", host=host, path=decision)
    elif key == "a":
        cfg.dec.set_auto(host); rt.node(host)["path"] = "?"; rt.log("автоматический режим:", host)
        event_log = rt.event_log()
        if event_log: event_log.simple("AUTO_ROUTE", host=host)
    elif key == "p":
        stats = rt.node(host); stats["ping_next"] = time.monotonic() + 30
        task = stats.get("ping_task")
        if task is None or task.done(): stats["ping_task"] = asyncio.create_task(ping_node(host, stats))

async def dashboard(cfg, color):
    sys.stdout.write("\x1b[2J"); start_key_reader(); last_render = 0.0
    while True:
        try:
            await asyncio.sleep(0.05); got_key = False
            while True:
                try: key = KEY_QUEUE.get_nowait()
                except queue.Empty: break
                await handle_dashboard_key(cfg, key); got_key = True
            now = time.monotonic()
            for host in DASH_HOSTS:
                stats = rt.node(host); task = stats.get("ping_task")
                if now >= stats.get("ping_next", 0.0) and (task is None or task.done()): stats["ping_task"] = asyncio.create_task(ping_node(host, stats))
            if not got_key and now - last_render < cfg.dash_interval: continue
            last_render = now; update_speeds(now)
            # One column is left free: writing into the last column makes some Windows consoles wrap early.
            width = shutil.get_terminal_size((100, 30)).columns - 1
            sys.stdout.write("\x1b[H" + "".join(line + "\x1b[K\n" for line in render_dashboard(cfg, color, width=width)) + "\x1b[J"); sys.stdout.flush()
        except asyncio.CancelledError: raise
        except Exception as error: EVENTS.append("ошибка таблицы: %r" % (error,))
