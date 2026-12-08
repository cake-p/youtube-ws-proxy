# Modular implementation package for the youtube-ws-proxy application.

from .config import Cfg, ConfigurationError, validate_worker_url
from .routing import matches_googlevideo, select_socks_route, make_pac
from .decisions import Decisions
from .worker_ws import WebSocket
from .proxy import (
    SOCKS_OK, REPLAY_MAX, REQ_MIN, DRAIN_TIMEOUT, socks_err, direct_connect, open_ws,
    try_open_ws, run_pair, reply_ok, via_worker, race_direct, handle_gv,
    handle_socks, pump_tcp_to_tcp, pump_tcp_to_ws, pump_ws_to_tcp, write_eof,
    client_chunk, server_chunk, note_cut, close_writer, close_ws,
)
from .dashboard import (
    render_dashboard, update_speeds, direct_ping, ping_node,
    handle_dashboard_key, dashboard, bridge_line,
)
from .diagnostics import http_get, tls_probe, direct_probe, run_check, worker_health
from .http_connect import (
    MAX_HEADER_BYTES, HttpConnectConfig, ProxyRequestError, Socks5ConnectError, parse_authority,
    parse_http_connect_request, read_connect_request, is_loopback_bind,
    normalize_host, validate_bridge_port, http_error_bytes, connect_established_bytes,
    encode_socks_address, socks5_connect, send_http_error,
)
from .http_connect_bridge import HttpConnectBridge, connect_failure, relay_http_connect
from .cli import handle_pac, parse_args, build_cfg, amain, main
from .runtime import EventLog, err_text, emit, conn_end, resolve_ips, node, log, vlog
from .runtime import STATS, EVENTS, NODES, HOST_RE, DOMAINS, VERSION, event_log
from .runtime import _bg, new_node_stats, set_verbose, set_dashboard, set_event_log
from .runtime import EVENT_SCOPES, EVENTS_SCOPE, set_events_scope, is_console_event
from .worker_ws import GUID, _mask
from .websocket import WebSocket as LegacyWebSocket, _mask as legacy_mask
from .dashboard import SELECTED_HOST, DASH_HOSTS, KEY_QUEUE, KEY_READER_STARTED
from . import runtime as _runtime
from . import dashboard as _dashboard


def matches(cfg, host):
    normalized = host.lower().rstrip(".")
    return any(normalized == domain or normalized.endswith("." + domain) for domain in cfg.domains)

def __getattr__(name):
    if name in ("ELOG", "DASH", "VERBOSE", "EVENTS_SCOPE"):
        return getattr(_runtime, name)
    if name in ("SELECTED_HOST", "DASH_HOSTS", "KEY_QUEUE", "KEY_READER_STARTED"):
        return getattr(_dashboard, name)
    raise AttributeError(name)


__all__ = [name for name in globals() if not name.startswith("_")]
__all__ += ["ELOG", "DASH", "VERBOSE", "EVENTS_SCOPE"]
__all__ += ["SELECTED_HOST", "DASH_HOSTS", "KEY_QUEUE", "KEY_READER_STARTED"]
__all__ += ["_mask", "_bg", "new_node_stats", "set_verbose", "set_dashboard", "set_event_log", "LegacyWebSocket", "legacy_mask"] 
