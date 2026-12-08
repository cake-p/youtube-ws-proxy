# HTTP CONNECT bridge: loopback listener and tunnel relay.
#
# The listener accepts HTTP CONNECT, opens a connection to the existing local
# SOCKS5 listener and relays the raw streams. Routing (googlevideo direct first,
# Worker for everything else) stays in proxy.py; the bridge never connects to a
# destination itself and never falls back to a direct connection.

import asyncio
import time

from .config import ConfigurationError
from .http_connect import (
    MAX_HEADER_BYTES, ProxyRequestError, Socks5ConnectError, connect_established_bytes,
    is_loopback_bind, read_connect_request, send_http_error, socks5_connect,
)
from .proxy import close_writer, pump_tcp_to_tcp, run_pair
from .runtime import err_text, log, vlog


def connect_failure(error):
    """Map a pre-tunnel failure to an HTTP status without leaking the tunnel."""
    if isinstance(error, asyncio.TimeoutError):
        return ProxyRequestError(504, "Gateway Timeout", "upstream SOCKS5 connection timed out")
    if isinstance(error, Socks5ConnectError):
        if error.reply == 2:
            return ProxyRequestError(403, "Forbidden", str(error))
        return ProxyRequestError(502, "Bad Gateway", str(error))
    return ProxyRequestError(502, "Bad Gateway", "upstream SOCKS5 connection failed: %s" % err_text(error))


async def relay_http_connect(client_reader, client_writer, socks_reader, socks_writer):
    """Relay the tunnel both ways; each direction finishes independently.

    Bytes are not added to the global SOCKS traffic totals: the same stream is
    already counted once by handle_socks, so counting it here would double it.
    """
    await run_pair(
        pump_tcp_to_tcp(client_reader, socks_writer, "bridge_up"),
        pump_tcp_to_tcp(socks_reader, client_writer, "bridge_down"),
    )


class HttpConnectBridge:
    """Loopback HTTP CONNECT listener forwarding every request to local SOCKS5."""

    # Last established tunnel (host, port, monotonic start), shown in the dashboard.
    last_tunnel = None

    def __init__(self, config):
        self.config = config
        self.server = None
        self.port = 0
        self.conns = 0
        self.active = 0
        self.rejected = 0
        self.last_tunnel = None

    async def start(self):
        config = self.config
        if not is_loopback_bind(config.listen_host):
            raise ConfigurationError("HTTP CONNECT-мост должен слушать только loopback-адрес")
        if not 1 <= config.listen_port <= 65535:
            raise ConfigurationError("порт HTTP CONNECT-моста должен находиться в диапазоне 1-65535")
        # Do not accept clients until the actual bind address is verified loopback.
        server = await asyncio.start_server(
            self.handle_client, host=config.listen_host, port=config.listen_port,
            limit=MAX_HEADER_BYTES, start_serving=False)
        try:
            sockets = server.sockets or []
            if not sockets:
                raise ConnectionError("HTTP CONNECT listener did not create a socket")
            for sock in sockets:
                if not is_loopback_bind(sock.getsockname()[0]):
                    raise ConfigurationError("HTTP CONNECT-мост не должен слушать не-loopback адрес")
            await server.start_serving()
        except BaseException:
            server.close()
            await server.wait_closed()
            raise
        self.server, self.port = server, sockets[0].getsockname()[1]

    async def close(self):
        server, self.server = self.server, None
        if server is not None:
            server.close()
            await server.wait_closed()

    async def handle_client(self, client_reader, client_writer):
        self.conns += 1
        started = time.monotonic()
        socks_writer = None
        established = False
        try:
            host, atyp, port = await read_connect_request(client_reader, self.config.header_timeout)
            try:
                socks_reader, socks_writer = await asyncio.wait_for(
                    asyncio.open_connection(self.config.socks_host, self.config.socks_port),
                    self.config.connect_timeout)
                await socks5_connect(socks_reader, socks_writer, host, atyp, port,
                                     timeout=self.config.handshake_timeout)
            except (asyncio.TimeoutError, ConnectionError, OSError) as error:
                raise connect_failure(error)
            # The 200 goes out before the pumps start, so no tunnel byte precedes it.
            client_writer.write(connect_established_bytes())
            await client_writer.drain()
            established = True
            self.active += 1
            self.last_tunnel = (host, port, time.monotonic())
            vlog("HTTP CONNECT %s:%d через SOCKS5 установлен" % (host, port))
            try:
                await relay_http_connect(client_reader, client_writer, socks_reader, socks_writer)
            finally:
                self.active -= 1
        except ProxyRequestError as error:
            # A real error: log it briefly, use -v for details.
            self.rejected += 1
            log("HTTP CONNECT-мост отклонил запрос: %s" % error)
            await send_http_error(client_writer, error)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            vlog("HTTP CONNECT-мост: туннель закрыт:", err_text(error))
            # After 200 the stream is raw tunnel data; an HTTP error would corrupt it.
            if not established:
                await send_http_error(client_writer, ProxyRequestError(502, "Bad Gateway", "local bridge error"))
        finally:
            try:
                await close_writer(socks_writer)
            finally:
                await close_writer(client_writer)
        if established:
            # One summary line per closed tunnel, the same way SOCKS5 events read.
            vlog("HTTP CONNECT %s:%d закрыт через %.1f с" % (host, port, time.monotonic() - started))
