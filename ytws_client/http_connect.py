# HTTP CONNECT bridge: request parsing and SOCKS5 client.
#
# The bridge accepts HTTP CONNECT from applications that speak only HTTP proxies,
# then tunnels through the existing local SOCKS5 listener so the Worker routing
# rules stay in one place. This module owns config, parsing, HTTP responses and
# the SOCKS5 client handshake; the listener and relay live in http_connect_bridge.py.

import asyncio
import ipaddress
import re
from dataclasses import dataclass

from .config import ConfigurationError

MAX_HEADER_BYTES = 16 * 1024
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


class ProxyRequestError(Exception):
    # A rejection answered with an HTTP status; the status is already mapped
    # from parse or SOCKS5 failures so handle_client stays thin.
    def __init__(self, status, reason, message):
        super().__init__(message)
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class HttpConnectConfig:
    listen_host: str = "127.0.0.1"
    listen_port: int = 0
    socks_host: str = "127.0.0.1"
    socks_port: int = 1080
    connect_timeout: float = 15.0
    handshake_timeout: float = 10.0
    header_timeout: float = 10.0


def is_loopback_bind(host):
    try:
        address = ipaddress.ip_address(str(host).split("%", 1)[0])
    except ValueError:
        return False
    if address.is_loopback:
        return True
    # Python < 3.13 does not treat IPv4-mapped loopback (::ffff:127.0.0.1) as loopback.
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


def normalize_host(host):
    """Return the lowercase, IDNA-encoded, trailing-dot-free DNS name.

    Header bytes are read as latin-1, so a non-ASCII name must be re-encoded to
    UTF-8 before the idna codec; passing latin-1 text would make the codec treat
    each character as a raw label byte and produce a wrong name.
    """
    if host.endswith("."):
        host = host[:-1]
    if not host.isascii():
        host = host.encode("latin-1").decode("utf-8")
    host = host.lower()
    if not host.isascii():
        host = host.encode("idna").decode("ascii")
    return host


def validate_bridge_port(port):
    """Return the bridge port; 0 disables the listener, 1..65535 enables it."""
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ConfigurationError("порт --http-connect-port должен быть 0 или находиться в диапазоне 1-65535")
    return port


def _literal_ip(value):
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def parse_authority(authority):
    """Validate CONNECT host:port and return (host, atyp, port).

    atyp is 1 for IPv4, 4 for IPv6 and 3 for a DNS name. Numeric forms that
    ipaddress rejects (127.1, 2130706433) stay DNS names so they are sent to
    SOCKS5 as ATYP 3, never silently treated as IP literals.
    """
    if authority.startswith("["):
        host, _, port_text = authority.partition("]:")
        address = _literal_ip(host[1:]) if port_text else None
        if address is None or address.version != 6:
            raise ProxyRequestError(400, "Bad Request", "invalid bracketed IPv6 authority")
        return str(address), 4, _parse_port(port_text)
    if authority.count(":") != 1:
        raise ProxyRequestError(400, "Bad Request", "CONNECT target must be host:port")
    host, port_text = authority.rsplit(":", 1)
    port = _parse_port(port_text)
    address = _literal_ip(host)
    if address is not None:
        return str(address), (4 if address.version == 6 else 1), port
    try:
        host = normalize_host(host)
    except UnicodeError:
        raise ProxyRequestError(400, "Bad Request", "invalid international hostname")
    if not host or len(host) > 253 or not all(_DNS_LABEL_RE.fullmatch(label) for label in host.split(".")):
        raise ProxyRequestError(400, "Bad Request", "invalid DNS hostname")
    return host, 3, port


def _parse_port(port_text):
    if not port_text or not port_text.isascii() or not port_text.isdecimal():
        raise ProxyRequestError(400, "Bad Request", "invalid CONNECT port")
    port = int(port_text, 10)
    if not 1 <= port <= 65535:
        raise ProxyRequestError(400, "Bad Request", "CONNECT port is out of range")
    return port


def _parse_header_lines(text):
    # Header names are validated only; no client header or credential is ever
    # forwarded to SOCKS5.
    for line in text.split("\r\n"):
        if not line or line[0] in " \t" or ":" not in line:
            raise ProxyRequestError(400, "Bad Request", "malformed HTTP header")
        name, value = line.split(":", 1)
        if not _TOKEN_RE.fullmatch(name) or any(
                (ord(character) < 0x20 and character != "\t") or ord(character) == 0x7F
                for character in value):
            raise ProxyRequestError(400, "Bad Request", "malformed HTTP header")


def parse_http_connect_request(raw):
    """Parse a complete CONNECT header block; return (host, atyp, port)."""
    if len(raw) > MAX_HEADER_BYTES:
        raise ProxyRequestError(431, "Request Header Fields Too Large", "headers too large")
    if not raw.endswith(b"\r\n\r\n"):
        raise ProxyRequestError(400, "Bad Request", "incomplete header block")
    text = raw[:-4].decode("latin-1")
    lines = text.split("\r\n")
    # Request-line separators are SP only; other whitespace is invalid.
    parts = lines[0].split(" ")
    if len(parts) != 3 or not all(parts):
        raise ProxyRequestError(400, "Bad Request", "malformed request line")
    method, authority, version = parts
    if method != "CONNECT":
        raise ProxyRequestError(405, "Method Not Allowed", "only HTTP CONNECT is supported")
    if version not in ("HTTP/1.0", "HTTP/1.1"):
        raise ProxyRequestError(400, "Bad Request", "unsupported HTTP version")
    _parse_header_lines("\r\n".join(lines[1:]))
    return parse_authority(authority)


async def read_connect_request(reader, timeout=10.0):
    """Read the header block with a bounded size and timeout."""
    try:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
    except asyncio.LimitOverrunError:
        raise ProxyRequestError(431, "Request Header Fields Too Large", "headers too large")
    except asyncio.TimeoutError:
        raise ProxyRequestError(408, "Request Timeout", "timed out waiting for CONNECT headers")
    except (asyncio.IncompleteReadError, ConnectionError):
        raise ProxyRequestError(400, "Bad Request", "connection closed before headers completed")
    return parse_http_connect_request(raw)


def http_error_bytes(status, reason, message):
    body = (message + "\n").encode("utf-8", errors="replace")
    head = "HTTP/1.1 %d %s\r\nConnection: close\r\n" % (status, reason)
    head += "Content-Type: text/plain; charset=utf-8\r\nContent-Length: %d\r\n\r\n" % len(body)
    return head.encode("ascii") + body


def connect_established_bytes():
    return b"HTTP/1.1 200 Connection Established\r\nProxy-Agent: local-http-connect-bridge\r\n\r\n"


async def send_http_error(writer, error):
    # Import here: the bridge module imports this one, not the reverse.
    from .proxy import close_writer
    try:
        writer.write(http_error_bytes(error.status, error.reason, str(error)))
        await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        await close_writer(writer)


# --- SOCKS5 client ----------------------------------------------------------

_REPLY_LABELS = {0: "succeeded", 1: "general SOCKS server failure", 2: "connection not allowed by ruleset",
                3: "network unreachable", 4: "host unreachable", 5: "connection refused",
                6: "TTL expired", 7: "command not supported", 8: "address type not supported"}


class Socks5ConnectError(ConnectionError):
    """A SOCKS5 reply other than 0; reply is kept for HTTP status mapping."""

    def __init__(self, reply):
        self.reply = reply
        label = _REPLY_LABELS.get(reply, "reply %d" % reply)
        super().__init__("upstream SOCKS5 CONNECT failed: %s" % label)


def encode_socks_address(host, atyp):
    """Return the ATYP byte followed by the encoded address for a CONNECT."""
    if atyp == 1:
        return b"\x01" + ipaddress.IPv4Address(host).packed
    if atyp == 4:
        return b"\x04" + ipaddress.IPv6Address(host).packed
    if atyp == 3:
        name = host.encode("ascii")
        if not 1 <= len(name) <= 255:
            raise ValueError("SOCKS5 domain name must be 1..255 bytes")
        return b"\x03" + bytes((len(name),)) + name
    raise ValueError("unsupported SOCKS5 address type")


async def _read_socks_reply(reader):
    """Consume the full SOCKS5 CONNECT reply (BND.ADDR + BND.PORT included)."""
    version, reply, reserved, atyp = await reader.readexactly(4)
    if version != 5 or reserved != 0:
        raise ConnectionError("invalid SOCKS5 CONNECT reply header")
    if atyp == 1:
        await reader.readexactly(4)
    elif atyp == 3:
        await reader.readexactly((await reader.readexactly(1))[0])
    elif atyp == 4:
        await reader.readexactly(16)
    else:
        raise ConnectionError("invalid address type in SOCKS5 reply")
    await reader.readexactly(2)
    if reply != 0:
        raise Socks5ConnectError(reply)


async def socks5_connect(reader, writer, host, atyp, port, timeout=10.0):
    """No-auth SOCKS5 CONNECT on an open connection to the local SOCKS5 listener.

    Raises Socks5ConnectError for a non-zero reply, ConnectionError for a malformed
    handshake or EOF, and asyncio.TimeoutError when the exchange stalls.
    """
    async def exchange():
        writer.write(b"\x05\x01\x00")
        await writer.drain()
        if await reader.readexactly(2) != b"\x05\x00":
            raise ConnectionError("upstream SOCKS5 proxy does not accept no-authentication")
        writer.write(b"\x05\x01\x00" + encode_socks_address(host, atyp) + port.to_bytes(2, "big"))
        await writer.drain()
        await _read_socks_reply(reader)

    await asyncio.wait_for(exchange(), timeout)
