# Runtime shared state, diagnostics and event logging.

import asyncio
import collections
import datetime
import json
import logging
import logging.handlers
import re
import socket
import time

from .routing import matches_googlevideo


HOST_RE = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.googlevideo\.com", re.I)
STATS = {"direct": 0, "switched": 0, "worker": 0, "failed": 0, "stalls": 0, "up": 0, "down": 0, "active": 0,
         "direct_up": 0, "direct_down": 0, "worker_up": 0, "worker_down": 0,
         "bridge_up": 0, "bridge_down": 0}
VERBOSE = False
DASH = False
EVENTS = collections.deque(maxlen=10)
EVENT_SCOPES = ("all", "gv")
EVENTS_SCOPE = "all"
NODES = {}
# Version is shared with the WebSocket handshake implementation.
VERSION = "1.0"
ELOG = None
_BG = set()

def set_verbose(value):
    global VERBOSE
    VERBOSE = value

def set_dashboard(value):
    global DASH
    DASH = value

def set_event_log(value):
    global ELOG
    ELOG = value

def set_events_scope(value):
    global EVENTS_SCOPE
    if value not in EVENT_SCOPES:
        raise ValueError("unknown events scope: %r" % (value,))
    EVENTS_SCOPE = value

def is_console_event(message):
    """Return True when an event belongs to the selected console scope.

    The 'gv' scope keeps only PAC, googlevideo and YouTube events; the log file
    is never filtered.
    """
    if EVENTS_SCOPE == "all":
        return True
    lowered = message.lower()
    return any(token in lowered for token in ("googlevideo", "youtube", "proxy.pac", "pac-", "pac_"))

def log(*parts):
    message = " ".join(str(part) for part in parts)
    if DASH:
        if is_console_event(message):
            EVENTS.append("%s %s" % (time.strftime("%H:%M:%S"), message))
    else:
        print(time.strftime("%H:%M:%S"), message, flush=True)

def vlog(*parts):
    if VERBOSE:
        log(*parts)

def new_node_stats():
    return {"path": "?", "active": 0, "conns": 0, "up": 0, "down": 0, "fails": 0,
            "worker_bytes": 0, "worker_retry_at": None,
            "last_down": 0.0, "last": 0.0, "ttfb": None,
            "speed": 0.0, "prev_down": 0, "cx": [], "maxd": {}, "cut": None,
            "ping_ms": None, "ping_state": "--", "ping_task": None, "ping_next": 0.0}

NODES_MAX = 2000

def prune_nodes(keep=None):
    # Every destination that went through the Worker gets a node, so the table needs a bound.
    # Only idle nodes are dropped (oldest first); decisions live in Decisions and are not affected.
    keep = NODES_MAX * 9 // 10 if keep is None else keep
    idle = sorted((stats["last"], host) for host, stats in NODES.items()
                  if not stats["active"] and not stats["cx"]
                  and not (stats["ping_task"] and not stats["ping_task"].done()))
    for _, host in idle[:max(0, len(NODES) - keep)]:
        del NODES[host]

def node(host):
    stats = NODES.get(host)
    if stats is None and len(NODES) >= NODES_MAX:
        prune_nodes()
    if stats is None:
        stats = NODES[host] = new_node_stats()
    return stats

class EventLog:
    def __init__(self, path=None, as_json=False, max_mb=2.0, backups=5):
        self.path, self.as_json, self.logger = path, as_json, None
        if path:
            try:
                logger = logging.getLogger("youtube-ws-proxy.events.%d" % id(self))
                logger.setLevel(logging.INFO)
                logger.propagate = False
                handler = logging.handlers.RotatingFileHandler(path, maxBytes=int(max_mb * 1024 * 1024), backupCount=backups, encoding="utf-8")
                handler.setFormatter(logging.Formatter("%(message)s"))
                logger.addHandler(handler)
                self.logger = logger
            except OSError as error:
                print("Не удалось открыть лог-файл %s: %s" % (path, error))

    @staticmethod
    def now():
        return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")

    def event(self, kind, timestamp, fields):
        if not self.logger:
            return
        try:
            if self.as_json:
                line = json.dumps({"ts": timestamp, "event": kind, **fields}, ensure_ascii=False)
            else:
                parts = [timestamp, kind]
                for key, value in fields.items():
                    if value is None:
                        continue
                    if isinstance(value, bool):
                        value = "true" if value else "false"
                    elif isinstance(value, (list, tuple)):
                        value = ",".join(map(str, value))
                    value = str(value)
                    if not value or chr(32) in value or "=" in value or chr(34) in value:
                        value = json.dumps(value, ensure_ascii=False)
                    parts.append("%s=%s" % (key, value))
                line = " ".join(parts)
            self.logger.info(line)
        except Exception:
            pass

    def simple(self, kind, **fields):
        self.event(kind, self.now(), fields)

def err_text(error):
    message = str(error)
    return "%s: %s" % (type(error).__name__, message) if message else type(error).__name__

async def resolve_ips(host):
    try:
        records = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM), 3)
    except Exception:
        return []
    result = []
    for record in records:
        address = record[4][0]
        if address not in result:
            result.append(address)
    return result[:8]

def host_loggable(cfg, host):
    # The log file names googlevideo hosts only; any other destination needs the explicit --log-conns.
    return matches_googlevideo(host) or bool(getattr(cfg, "log_conns", False))

def emit(cfg, kind, host, ip=None, nd=None, cx=None, t_start=None, brief=False, **extra):
    elog = ELOG
    if not elog or not elog.logger or not host_loggable(cfg, host):
        return
    timestamp, now = elog.now(), time.monotonic()
    fields = dict(extra)
    if t_start is not None:
        fields["elapsed_ms"] = int((now - t_start) * 1000)
    if cx is not None:
        fields["bytes_up"] = cx.get("up", 0)
        fields["bytes_down"] = cx.get("down", 0)
        if cx.get("req_t") is not None:
            fields["since_request_ms"] = int((now - cx["req_t"]) * 1000)

    if nd is not None:
        fields.update(node_conns=nd["conns"], node_fails=nd["fails"],
                      node_max_kb_direct=int(nd["maxd"].get("direct", 0) / 1024),
                      node_max_kb_worker=int(nd["maxd"].get("worker", 0) / 1024))
    if not brief:
        fields.update(forced=host in cfg.dec.forced, direct_timeout_s=cfg.direct_timeout,
                      ttl_s=cfg.ttl, switches_total=STATS["switched"], worker=cfg.worker_state[:80])

    def write(ips, source):
        record = {"host": host}
        if ips:
            record.update(ip=ips, ip_source=source)
        record.update(fields)
        elog.event(kind, timestamp, record)

    if ip:
        write(ip, "direct_peer")
    elif matches_googlevideo(host):
        async def resolve_and_write():
            write(await resolve_ips(host), "dns")
        task = asyncio.create_task(resolve_and_write())
        _BG.add(task)
        task.add_done_callback(_BG.discard)
    else:
        # Worker-only destination: resolving it here would hand the name to the local DNS resolver.
        write(None, None)

def conn_end(cfg, path, host, nd, cx, ip=None):
    if not (ELOG and ELOG.logger and cfg.log_conns):
        return
    extra = {"path": path, "node_conns": nd["conns"], "node_fails": nd["fails"],
             "node_max_kb_direct": int(nd["maxd"].get("direct", 0) / 1024),
             "node_max_kb_worker": int(nd["maxd"].get("worker", 0) / 1024)}
    if cx.get("t_up") is not None and cx.get("t_first") is not None:
        extra["ttfb_ms"] = int((cx["t_first"] - cx["t_up"]) * 1000)
    emit(cfg, "CONN", host, ip=ip, cx=cx, t_start=cx.get("t0"), brief=True, **extra)

def event_log():
    return ELOG
