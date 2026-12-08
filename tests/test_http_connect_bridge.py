import asyncio
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
import ytws_client as client


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BASE_ARGS = ["--worker", "https://example.workers.dev", "--token", "TEST_TOKEN", "--no-log"]


def connect_request(authority="example.com:443", version="HTTP/1.1", method="CONNECT"):
    return ("%s %s %s\r\nHost: %s\r\n\r\n" % (method, authority, version, authority)).encode("ascii")


def parse(raw):
    return client.parse_http_connect_request(raw)


class ConfigLoadingTests(unittest.TestCase):
    def build(self, extra=(), config=None):
        argv = list(BASE_ARGS) + list(extra)
        if config is not None:
            argv += ["--config", config]
        elif not config:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "empty.toml"
                path.write_text("", encoding="utf-8")
                return client.build_cfg(client.parse_args(argv + ["--config", str(path)]))
        return client.build_cfg(client.parse_args(argv))

    def test_default_port_zero_disables_bridge(self):
        cfg = self.build()
        self.assertFalse(cfg.http_connect_port)

    def test_valid_cli_port_is_stored(self):
        cfg = self.build(["--http-connect-port", "18080"])
        self.assertEqual(cfg.http_connect_port, 18080)

    def test_invalid_ports_are_rejected(self):
        for value in ("-1", "65536"):
            with self.subTest(value=value):
                with self.assertRaises(client.ConfigurationError):
                    self.build(["--http-connect-port", value])
        # Non-integer text is rejected by argparse before build_cfg runs.
        for value in ("abc", "0.5"):
            with self.subTest(value=value):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        self.build(["--http-connect-port", value])

    def test_toml_key_is_recognized(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            path.write_text('http_connect_port = 18081\n', encoding="utf-8")
            self.assertEqual(self.build(config=str(path)).http_connect_port, 18081)

    def test_cli_value_overrides_toml_default(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            path.write_text('http_connect_port = 18081\n', encoding="utf-8")
            cfg = self.build(["--http-connect-port", "18082"], config=str(path))
            self.assertEqual(cfg.http_connect_port, 18082)

    def test_toml_invalid_port_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            path.write_text('http_connect_port = 70000\n', encoding="utf-8")
            with self.assertRaises(client.ConfigurationError):
                self.build(config=str(path))

    def test_malformed_toml_is_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            path.write_text('http_connect_port = "unterminated\n', encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                client.parse_args(["--config", str(path)])
        self.assertIn("Не удалось прочитать", output.getvalue())

    def test_toml_non_integer_port_is_rejected(self):
        for value in ("18080", 18080.5, None, True):
            with self.subTest(value=value):
                with self.assertRaises(client.ConfigurationError):
                    client.validate_bridge_port(value)

    def test_validate_bridge_port_accepts_range(self):
        for value in (0, 1, 18080, 65535):
            with self.subTest(value=value):
                self.assertEqual(client.validate_bridge_port(value), value)


class LoopbackTests(unittest.TestCase):
    def test_loopback_addresses(self):
        for host in ("127.0.0.1", "::1", "127.0.0.2", "::ffff:127.0.0.1"):
            with self.subTest(host=host):
                self.assertTrue(client.is_loopback_bind(host))

    def test_non_loopback_and_malformed_addresses(self):
        for host in ("0.0.0.0", "::", "192.168.1.10", "fe80::1", "localhost", "", "example.com"):
            with self.subTest(host=host):
                self.assertFalse(client.is_loopback_bind(host))


class ConnectRequestParsingTests(unittest.TestCase):
    def test_dns_connect(self):
        self.assertEqual(parse(connect_request("example.com:443")), ("example.com", 3, 443))

    def test_dns_non_443_port_and_uppercase(self):
        self.assertEqual(parse(connect_request("Video.Example.COM:8443")), ("video.example.com", 3, 8443))

    def test_trailing_dot_is_removed(self):
        self.assertEqual(parse(connect_request("example.com.:443")), ("example.com", 3, 443))

    def test_idna_is_encoded(self):
        raw = ("CONNECT b\u00fccher.example:443 HTTP/1.1\r\nHost: b\u00fccher.example\r\n\r\n").encode("utf-8")
        self.assertEqual(parse(raw), ("xn--bcher-kva.example", 3, 443))

    def test_ipv4_connect_uses_ip_atyp(self):
        self.assertEqual(parse(connect_request("127.0.0.1:443")), ("127.0.0.1", 1, 443))

    def test_ipv6_connect_uses_ip_atyp(self):
        self.assertEqual(parse(connect_request("[::1]:443")), ("::1", 4, 443))
        self.assertEqual(
            parse(connect_request("[2001:db8::1]:8443")),
            ("2001:db8::1", 4, 8443),
        )

    def test_http_1_0_and_1_1_are_accepted(self):
        for version in ("HTTP/1.0", "HTTP/1.1"):
            with self.subTest(version=version):
                self.assertEqual(parse(connect_request(version=version))[0], "example.com")

    def test_plain_http_methods_are_rejected_as_405(self):
        for method in ("GET", "POST", "HEAD", "OPTIONS", "PUT"):
            with self.subTest(method=method):
                with self.assertRaises(client.ProxyRequestError) as raised:
                    parse(connect_request(method=method))
                self.assertEqual(raised.exception.status, 405)

    def test_unsupported_http_version_is_rejected(self):
        for version in ("HTTP/2", "HTTP/0.9", "http/1.1", "HTTP/1.2"):
            with self.subTest(version=version):
                with self.assertRaises(client.ProxyRequestError) as raised:
                    parse(connect_request(version=version))
                self.assertEqual(raised.exception.status, 400)

    def test_malformed_request_line_is_rejected(self):
        for raw in (
            b"CONNECT\r\n\r\n",
            b"CONNECT example.com:443\r\n\r\n",
            b"CONNECT  example.com:443 HTTP/1.1\r\n\r\n",
            b"CONNECT example.com:443 HTTP/1.1 extra\r\n\r\n",
            b"CONNECT\texample.com:443\tHTTP/1.1\r\n\r\n",
            b"\r\n\r\n",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(client.ProxyRequestError) as raised:
                    parse(raw)
                self.assertEqual(raised.exception.status, 400)

    def test_malformed_headers_are_rejected(self):
        for header in (b"Broken line\r\n", b" Bad-Name: x\r\n", b"Bad Name: x\r\n", b"Host: a\x00b\r\n"):
            with self.subTest(header=header):
                raw = b"CONNECT example.com:443 HTTP/1.1\r\n" + header + b"\r\n"
                with self.assertRaises(client.ProxyRequestError) as raised:
                    parse(raw)
                self.assertEqual(raised.exception.status, 400)

    def test_oversized_header_is_rejected_as_431(self):
        padding = b"X-Pad: " + b"a" * client.MAX_HEADER_BYTES + b"\r\n"
        raw = b"CONNECT example.com:443 HTTP/1.1\r\n" + padding + b"\r\n"
        with self.assertRaises(client.ProxyRequestError) as raised:
            parse(raw)
        self.assertEqual(raised.exception.status, 431)

    def test_incomplete_header_block_is_rejected(self):
        with self.assertRaises(client.ProxyRequestError) as raised:
            parse(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com\r\n")
        self.assertEqual(raised.exception.status, 400)


class AuthorityParsingTests(unittest.TestCase):
    def test_invalid_dns_labels_are_rejected(self):
        for authority in (
            "bad_label.example:443",
            "-bad.example:443",
            "bad-.example:443",
            "example..com:443",
            ":443",
            "example.com:",
        ):
            with self.subTest(authority=authority):
                with self.assertRaises(client.ProxyRequestError) as raised:
                    parse(connect_request(authority))
                self.assertEqual(raised.exception.status, 400)

    def test_invalid_or_out_of_range_port_is_rejected(self):
        for port in ("0", "65536", "4a3", "+443", "-443"):
            with self.subTest(port=port):
                with self.assertRaises(client.ProxyRequestError) as raised:
                    parse(connect_request("example.com:" + port))
                self.assertEqual(raised.exception.status, 400)

    def test_missing_authority_port_is_rejected(self):
        for authority in ("example.com", "[::1]"):
            with self.subTest(authority=authority):
                with self.assertRaises(client.ProxyRequestError) as raised:
                    parse(connect_request(authority))
                self.assertEqual(raised.exception.status, 400)

    def test_bracketed_non_ipv6_is_rejected(self):
        for authority in ("[example.com]:443", "[1.2.3.4]:443", "[::1]:443:443"):
            with self.subTest(authority=authority):
                with self.assertRaises(client.ProxyRequestError):
                    parse(connect_request(authority))

    def test_legacy_numeric_forms_are_not_silent_ip_literals(self):
        # Numeric forms ipaddress rejects stay DNS names: they reach SOCKS5 as
        # ATYP 3 so the upstream policy decides, never as an IP ATYP.
        for host in ("127.1", "2130706433"):
            with self.subTest(host=host):
                hostname, atyp, port = parse(connect_request(host + ":443"))
                self.assertEqual(atyp, 3)
                self.assertEqual(port, 443)

    def test_non_ascii_label_bytes_are_idna_validated(self):
        with self.assertRaises(client.ProxyRequestError):
            parse(b"CONNECT \xff\xfe.example:443 HTTP/1.1\r\n\r\n")


class HeaderReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_is_reported_as_408(self):
        reader = asyncio.StreamReader()
        with self.assertRaises(client.ProxyRequestError) as raised:
            await client.read_connect_request(reader, timeout=0.01)
        self.assertEqual(raised.exception.status, 408)

    async def test_early_close_is_reported_as_400(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b"CONNECT example.com:443 HTTP/1.1\r\n")
        reader.feed_eof()
        with self.assertRaises(client.ProxyRequestError) as raised:
            await client.read_connect_request(reader, timeout=1.0)
        self.assertEqual(raised.exception.status, 400)

    async def test_complete_request_is_parsed(self):
        reader = asyncio.StreamReader()
        reader.feed_data(connect_request("example.com:443"))
        reader.feed_eof()
        self.assertEqual(await client.read_connect_request(reader, timeout=1.0), ("example.com", 3, 443))


class ResponseHelperTests(unittest.TestCase):
    def test_established_response(self):
        self.assertEqual(
            client.connect_established_bytes(),
            b"HTTP/1.1 200 Connection Established\r\nProxy-Agent: local-http-connect-bridge\r\n\r\n",
        )

    def test_error_response_has_status_and_length(self):
        raw = client.http_error_bytes(405, "Method Not Allowed", "only CONNECT")
        head, body = raw.split(b"\r\n\r\n", 1)
        self.assertTrue(head.startswith(b"HTTP/1.1 405 Method Not Allowed\r\n"))
        self.assertIn(b"Connection: close", head)
        self.assertIn(b"Content-Length: %d" % len(body), head)
        self.assertEqual(body, b"only CONNECT\n")


def socks_reply(code, atyp=1):
    if atyp == 1:
        return bytes([5, code, 0, 1, 127, 0, 0, 1, 0, 80])
    if atyp == 4:
        return bytes([5, code, 0, 4]) + b"\x00" * 16 + b"\x00\x50"
    return bytes([5, code, 0, 3, 0]) + b"\x00\x50"


class FakeReader(asyncio.StreamReader):
    async def readexactly(self, n):
        return await super().readexactly(n)


class RecordingWriter:
    def __init__(self):
        self.data = bytearray()
        self.closed = False
        self.eof = False
        self.wait_closed_calls = 0

    def write(self, data):
        self.data.extend(data)

    async def drain(self):
        return None

    def can_write_eof(self):
        return True

    def write_eof(self):
        self.eof = True

    def close(self):
        self.closed = True

    async def wait_closed(self):
        self.wait_closed_calls += 1


def reader_with(data):
    reader = asyncio.StreamReader()
    if data:
        reader.feed_data(data)
    return reader


class Socks5EncodingTests(unittest.TestCase):
    def test_domain_atyp_3(self):
        self.assertEqual(client.encode_socks_address("example.com", 3), b"\x03\x0bexample.com")

    def test_ipv4_atyp_1(self):
        self.assertEqual(client.encode_socks_address("1.2.3.4", 1), b"\x01\x01\x02\x03\x04")

    def test_ipv6_atyp_4(self):
        packed = client.encode_socks_address("::1", 4)
        self.assertEqual(packed, b"\x04" + b"\x00" * 15 + b"\x01")

    def test_unsupported_atyp_is_rejected(self):
        for atyp in (0, 2, 5):
            with self.subTest(atyp=atyp):
                with self.assertRaises(ValueError):
                    client.encode_socks_address("example.com", atyp)


class Socks5HandshakeTests(unittest.IsolatedAsyncioTestCase):
    async def handshake(self, host, atyp, port, reply, greeting=b"\x05\x00", timeout=1.0):
        reader = FakeReader()
        reader.feed_data(greeting + reply)
        writer = RecordingWriter()
        await client.socks5_connect(reader, writer, host, atyp, port, timeout=timeout)
        return bytes(writer.data), reader

    async def test_dns_request_and_greeting(self):
        sent, _ = await self.handshake("example.com", 3, 443, socks_reply(0))
        self.assertEqual(sent[:3], b"\x05\x01\x00")
        self.assertEqual(
            sent[3:],
            b"\x05\x01\x00\x03\x0bexample.com" + (443).to_bytes(2, "big"),
        )

    async def test_ipv4_request(self):
        sent, _ = await self.handshake("127.0.0.1", 1, 8443, socks_reply(0))
        self.assertEqual(sent[3:], b"\x05\x01\x00\x01\x7f\x00\x00\x01" + (8443).to_bytes(2, "big"))

    async def test_ipv6_request(self):
        sent, _ = await self.handshake("::1", 4, 443, socks_reply(0))
        self.assertEqual(sent[3:], b"\x05\x01\x00\x04" + b"\x00" * 15 + b"\x01" + (443).to_bytes(2, "big"))

    async def test_reply_with_domain_bound_address_is_consumed(self):
        body = b"\x05\x00\x00\x03\x07bnd.x.y"
        reader = FakeReader()
        reader.feed_data(b"\x05\x00" + body + b"\x00\x50" + b"TRAIL")
        await client.socks5_connect(reader, RecordingWriter(), "example.com", 3, 443, timeout=1.0)
        # BND.ADDR for ATYP 3 has a length byte; only the rest may stay buffered.
        self.assertEqual(await reader.readexactly(5), b"TRAIL")

    async def test_non_zero_replies_raise_socks_error(self):
        for reply in range(1, 9):
            with self.subTest(reply=reply):
                with self.assertRaises(client.Socks5ConnectError) as raised:
                    await self.handshake("example.com", 3, 443, socks_reply(reply))
                self.assertEqual(raised.exception.reply, reply)

    async def test_invalid_version_and_reserved_are_rejected(self):
        for header in (b"\x04\x00\x00\x01", b"\x05\x00\x01\x01"):
            with self.subTest(header=header):
                with self.assertRaises(ConnectionError):
                    await self.handshake("example.com", 3, 443, header + b"\x7f\x00\x00\x01\x00\x50")

    async def test_invalid_reply_atyp_is_rejected(self):
        with self.assertRaises(ConnectionError):
            await self.handshake("example.com", 3, 443, b"\x05\x00\x00\x09\x00\x00")

    async def test_auth_method_rejected_by_upstream(self):
        with self.assertRaises(ConnectionError):
            await self.handshake("example.com", 3, 443, b"", greeting=b"\x05\xff")

    async def test_empty_greeting_is_a_connection_error(self):
        with self.assertRaises(asyncio.IncompleteReadError):
            reader = FakeReader()
            reader.feed_eof()
            await client.socks5_connect(reader, RecordingWriter(), "example.com", 3, 443, timeout=1.0)


class Socks5TimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_handshake_times_out(self):
        reader = FakeReader()  # never feeds the greeting
        with self.assertRaises(asyncio.TimeoutError):
            await client.socks5_connect(reader, RecordingWriter(), "example.com", 3, 443, timeout=0.02)


class BridgeFailureMappingTests(unittest.TestCase):
    def test_reply_two_maps_to_403(self):
        error = client.connect_failure(client.Socks5ConnectError(2))
        self.assertEqual(error.status, 403)

    def test_other_replies_map_to_502(self):
        for reply in (1, 3, 4, 5, 6, 7, 8):
            with self.subTest(reply=reply):
                self.assertEqual(client.connect_failure(client.Socks5ConnectError(reply)).status, 502)

    def test_timeout_maps_to_504(self):
        self.assertEqual(client.connect_failure(asyncio.TimeoutError()).status, 504)

    def test_connect_error_maps_to_502(self):
        self.assertEqual(client.connect_failure(ConnectionRefusedError()).status, 502)


class BridgeListenerTests(unittest.IsolatedAsyncioTestCase):
    def config(self, port, socks_port):
        return client.HttpConnectConfig(listen_port=port, socks_port=socks_port, connect_timeout=1.0,
                                        handshake_timeout=1.0, header_timeout=1.0)

    async def reserved_port(self):
        # The bridge refuses port 0 itself, so tests pick a real ephemeral port.
        for _ in range(20):
            probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
            port = probe.sockets[0].getsockname()[1]
            probe.close()
            await probe.wait_closed()
            if port not in (1080, 8089, 18080):
                return port
        self.fail("could not reserve a non-default loopback port")

    async def start_bridge(self, socks_port):
        bridge = client.HttpConnectBridge(self.config(await self.reserved_port(), socks_port))
        try:
            await bridge.start()
        except OSError as error:
            self.skipTest("loopback listen unavailable: %s" % error)
        self.addAsyncCleanup(bridge.close)
        return bridge

    async def open(self, port):
        return await asyncio.open_connection("127.0.0.1", port)

    async def test_non_loopback_bind_is_refused(self):
        bridge = client.HttpConnectBridge(self.config(0, 1))
        bridge.config = client.HttpConnectConfig(listen_host="0.0.0.0", listen_port=0, socks_port=1)
        with self.assertRaises(client.ConfigurationError):
            await bridge.start()
        self.assertIsNone(bridge.server)

    async def test_disabled_port_is_refused(self):
        bridge = client.HttpConnectBridge(self.config(0, 1))
        with self.assertRaises(client.ConfigurationError):
            await bridge.start()

    async def test_bind_is_loopback(self):
        bridge = await self.start_bridge(1)
        self.assertTrue(bridge.port)
        for sock in bridge.server.sockets:
            self.assertTrue(client.is_loopback_bind(sock.getsockname()[0]))
        self.assertEqual(bridge.server.sockets[0].getsockname()[0], "127.0.0.1")

    async def test_close_closes_listener(self):
        bridge = await self.start_bridge(1)
        port = bridge.port
        await bridge.close()
        self.assertIsNone(bridge.server)
        with self.assertRaises(OSError):
            await asyncio.wait_for(self.open(port), 1.0)

    async def test_plain_http_is_rejected_and_listener_stays_up(self):
        bridge = await self.start_bridge(1)
        reader, writer = await self.open(bridge.port)
        writer.write(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1.0)
        self.assertTrue(head.startswith(b"HTTP/1.1 405 Method Not Allowed"))
        writer.close()

        reader, writer = await self.open(bridge.port)
        writer.write(b"CONNECT example.com:443 HTTP/2\r\n\r\n")
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1.0)
        self.assertTrue(head.startswith(b"HTTP/1.1 400 Bad Request"))
        writer.close()

    async def test_upstream_connection_failure_is_502(self):
        # Nothing listens on the reserved port: the SOCKS5 connection cannot open.
        bridge = client.HttpConnectBridge(self.config(await self.reserved_port(), await self.reserved_port()))
        bridge.config = client.HttpConnectConfig(
            listen_port=bridge.config.listen_port, socks_port=bridge.config.socks_port,
            connect_timeout=0.2, handshake_timeout=0.2, header_timeout=1.0)
        await bridge.start()
        self.addAsyncCleanup(bridge.close)
        reader, writer = await self.open(bridge.port)
        writer.write(connect_request("example.com:443"))
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3.0)
        self.assertTrue(head.startswith(b"HTTP/1.1 502 Bad Gateway") or
                        head.startswith(b"HTTP/1.1 504 Gateway Timeout"), head)
        writer.close()


class FakeSocks5Server:
    """Fake local SOCKS5 that records the CONNECT destination and replies with a code."""

    def __init__(self, reply_code=0, reply_delay=0.0, greeting=b"\x05\x00"):
        self.reply_code = reply_code
        self.reply_delay = reply_delay
        self.greeting = greeting
        self.targets = []
        self.server = None
        self.port = 0
        self.tasks = []

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()
        await self.server.wait_closed()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def handle(self, reader, writer):
        self.tasks.append(asyncio.ensure_future(self._serve(reader, writer)))

    async def _serve(self, reader, writer):
        try:
            version, methods = await reader.readexactly(2)
            await reader.readexactly(methods)
            writer.write(self.greeting)
            await writer.drain()
            if self.greeting != b"\x05\x00":
                return
            _, _, _, atyp = await reader.readexactly(4)
            if atyp == 1:
                host = ".".join(str(b) for b in await reader.readexactly(4))
            elif atyp == 4:
                import ipaddress
                host = str(ipaddress.IPv6Address(await reader.readexactly(16)))
            else:
                host = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
            port = int.from_bytes(await reader.readexactly(2), "big")
            self.targets.append((host, atyp, port))
            if self.reply_delay:
                await asyncio.sleep(self.reply_delay)
            writer.write(socks_reply(self.reply_code))
            await writer.drain()
            if self.reply_code != 0:
                return
            await self.echo(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def echo(self, reader, writer):
        while True:
            data = await reader.read(65536)
            if not data:
                try:
                    writer.write_eof()
                except (ConnectionError, OSError):
                    pass
                return
            writer.write(data)
            await writer.drain()


class BridgeTunnelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.socks = FakeSocks5Server()
        try:
            await self.socks.start()
        except OSError as error:
            self.skipTest("loopback listen unavailable: %s" % error)
        self.addAsyncCleanup(self.socks.close)
        probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = probe.sockets[0].getsockname()[1]
        probe.close()
        await probe.wait_closed()
        self.bridge = client.HttpConnectBridge(client.HttpConnectConfig(
            listen_port=port, socks_port=self.socks.port, connect_timeout=1.0,
            handshake_timeout=1.0, header_timeout=1.0))
        await self.bridge.start()
        self.addAsyncCleanup(self.bridge.close)

    async def open(self):
        return await asyncio.open_connection("127.0.0.1", self.bridge.port)

    async def established(self, authority):
        reader, writer = await self.open()
        writer.write(connect_request(authority))
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1.0)
        return reader, writer, head

    async def test_dns_connect_sends_atyp_3_and_returns_200(self):
        reader, writer, head = await self.established("Example.COM.:443")
        self.assertEqual(head, client.connect_established_bytes())
        writer.close()
        await writer.wait_closed()
        self.assertEqual(self.socks.targets, [("example.com", 3, 443)])

    async def test_ipv4_connect_sends_atyp_1(self):
        reader, writer, head = await self.established("127.0.0.1:8080")
        self.assertEqual(head, client.connect_established_bytes())
        writer.close()
        await writer.wait_closed()
        self.assertEqual(self.socks.targets, [("127.0.0.1", 1, 8080)])

    async def test_ipv6_connect_sends_atyp_4(self):
        reader, writer, head = await self.established("[::1]:443")
        self.assertEqual(head, client.connect_established_bytes())
        writer.close()
        await writer.wait_closed()
        self.assertEqual(self.socks.targets, [("::1", 4, 443)])

    async def test_bidirectional_relay(self):
        reader, writer, head = await self.established("example.com:443")
        self.assertEqual(head, client.connect_established_bytes())
        writer.write(b"hello")
        self.assertEqual(await asyncio.wait_for(reader.readexactly(5), 1.0), b"hello")
        writer.write(b"x" * 200000)
        await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.readexactly(200000), 2.0), b"x" * 200000)
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), 1.0)

    async def test_client_eof_still_drains_server_data(self):
        reader, writer, head = await self.established("example.com:443")
        self.assertEqual(head, client.connect_established_bytes())
        writer.write(b"request")
        writer.write_eof()
        self.assertEqual(await asyncio.wait_for(reader.readexactly(7), 1.0), b"request")
        # Server sees EOF, half-closes, and the client sees a clean EOF too.
        self.assertEqual(await asyncio.wait_for(reader.read(), 1.0), b"")
        writer.close()
        await writer.wait_closed()

    async def test_server_eof_still_propagates(self):
        reader, writer, head = await self.established("example.com:443")
        self.assertEqual(head, client.connect_established_bytes())
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), 1.0)
        self.assertEqual(await asyncio.wait_for(reader.read(), 1.0), b"")

    async def test_non_zero_reply_becomes_502(self):
        self.socks.reply_code = 5
        reader, writer, head = await self.established("example.com:443")
        self.assertTrue(head.startswith(b"HTTP/1.1 502 Bad Gateway"))
        self.assertEqual(await asyncio.wait_for(reader.read(), 1.0), b"upstream SOCKS5 CONNECT failed: connection refused\n")
        writer.close()
        await writer.wait_closed()

    async def test_ruleset_reply_becomes_403(self):
        self.socks.reply_code = 2
        reader, writer, head = await self.established("example.com:443")
        self.assertTrue(head.startswith(b"HTTP/1.1 403 Forbidden"))
        writer.close()
        await writer.wait_closed()

    async def test_handshake_timeout_becomes_504(self):
        self.socks.reply_delay = 1.0
        self.bridge.config = client.HttpConnectConfig(
            listen_port=self.bridge.config.listen_port, socks_port=self.socks.port,
            connect_timeout=1.0, handshake_timeout=0.05, header_timeout=1.0)
        reader, writer, head = await self.established("example.com:443")
        self.assertTrue(head.startswith(b"HTTP/1.1 504 Gateway Timeout"))
        writer.close()
        await writer.wait_closed()

    async def test_no_bytes_before_socks_success(self):
        self.socks.reply_delay = 0.1
        reader, writer = await self.open()
        writer.write(connect_request("example.com:443") + b"early")
        try:
            await asyncio.wait_for(reader.read(1), 0.05)
        except asyncio.TimeoutError:
            pass
        else:
            self.fail("bridge sent bytes before the SOCKS5 reply")
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1.0)
        self.assertEqual(head, client.connect_established_bytes())
        # Message sent with the request is not lost: it reaches the server after 200.
        self.assertEqual(await asyncio.wait_for(reader.readexactly(5), 1.0), b"early")
        writer.close()
        await writer.wait_closed()


class BridgeCloseSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_writer_waiting_twice_is_safe(self):
        writer = RecordingWriter()
        await client.close_writer(writer)
        await client.close_writer(writer)
        self.assertTrue(writer.closed)
        self.assertEqual(writer.wait_closed_calls, 2)

    async def test_run_pair_cancels_remaining_direction_on_error(self):
        cancelled = asyncio.Event()

        async def failing():
            raise RuntimeError("boom")

        async def hanging():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        await client.run_pair(failing(), hanging(), drain_timeout=0.01)
        await asyncio.sleep(0)
        self.assertTrue(cancelled.is_set())

    async def test_relay_leaves_no_task(self):
        before = len(asyncio.all_tasks())
        client_reader = reader_with(b"")
        client_reader.feed_eof()
        socks_reader = reader_with(b"")
        socks_reader.feed_eof()
        client_writer, socks_writer = RecordingWriter(), RecordingWriter()
        await client.relay_http_connect(client_reader, client_writer, socks_reader, socks_writer)
        self.assertEqual(len(asyncio.all_tasks()), before)
        self.assertTrue(client_writer.eof)
        self.assertTrue(socks_writer.eof)

    async def test_relay_copies_both_directions(self):
        client_reader = reader_with(b"up-bytes")
        client_reader.feed_eof()
        socks_reader = reader_with(b"down-bytes")
        socks_reader.feed_eof()
        client_writer, socks_writer = RecordingWriter(), RecordingWriter()
        await client.relay_http_connect(client_reader, client_writer, socks_reader, socks_writer)
        self.assertEqual(bytes(socks_writer.data), b"up-bytes")
        self.assertEqual(bytes(client_writer.data), b"down-bytes")


def lifecycle_args(extra=()):
    return client.parse_args(list(BASE_ARGS) + ["--pac-port", "0", "--http-connect-port", "0",
                                                "--no-dashboard", "--status", "1"] + list(extra))


class LocalSocks5Connect:
    """Stand-in for handle_socks(): real handshake, connects to a local endpoint.

    The Worker is unreachable in tests, so the app's SOCKS5 handler is replaced
    with this loopback-only version. The bridge still tunnels through the real
    SOCKS5 listener opened by amain(); nothing here bypasses it.
    """

    def __init__(self, endpoint_host="127.0.0.1", endpoint_port=0):
        self.targets = []
        # DNS names are not resolved: they always reach the local echo endpoint.
        self.endpoint_host = endpoint_host
        self.endpoint_port = endpoint_port

    async def __call__(self, cfg, reader, writer):
        remote_writer = None
        try:
            _, methods = await reader.readexactly(2)
            await reader.readexactly(methods)
            writer.write(b"\x05\x00")
            await writer.drain()
            _, _, _, atyp = await reader.readexactly(4)
            if atyp == 1:
                host = ".".join(str(b) for b in await reader.readexactly(4))
            elif atyp == 4:
                import ipaddress
                host = str(ipaddress.IPv6Address(await reader.readexactly(16)))
            else:
                host = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
            port = int.from_bytes(await reader.readexactly(2), "big")
            self.targets.append((host, atyp, port))
            remote_host, remote_port = (host, port) if atyp in (1, 4) else (self.endpoint_host, self.endpoint_port)
            remote_reader, remote_writer = await asyncio.open_connection(remote_host, remote_port)
            writer.write(socks_reply(0))
            await writer.drain()
            await client.relay_http_connect(reader, writer, remote_reader, remote_writer)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            for stream in (remote_writer, writer):
                try:
                    await client.close_writer(stream)
                except Exception:
                    pass


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    """amain() must start/stop the bridge without starting one in --check."""

    async def asyncSetUp(self):
        # The bridge forwards to the SOCKS5 listener amain() opens; replace only
        # its handler so the destination stays a local echo endpoint (no Worker).
        try:
            self.endpoint = await asyncio.start_server(self.echo, "127.0.0.1", 0)
        except OSError as error:
            self.skipTest("loopback listen unavailable: %s" % error)
        self.addAsyncCleanup(self._close_server, self.endpoint)
        self.endpoint_port = self.endpoint.sockets[0].getsockname()[1]
        self.socks = LocalSocks5Connect("127.0.0.1", self.endpoint_port)
        self.original_socks = client.cli.handle_socks
        client.cli.handle_socks = self.socks
        self.addAsyncCleanup(self.restore_socks)

    def restore_socks(self):
        client.cli.handle_socks = self.original_socks

    async def _close_server(self, server):
        server.close()
        await server.wait_closed()

    async def echo(self, reader, writer):
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    try:
                        writer.write_eof()
                    except (ConnectionError, OSError):
                        pass
                    return
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def free_port(self):
        for _ in range(20):
            probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
            port = probe.sockets[0].getsockname()[1]
            probe.close()
            await probe.wait_closed()
            if port not in (1080, 8089, 18080):
                return port
        self.fail("could not reserve a non-default loopback port")

    async def start_app(self, *extra):
        # --listen 0 asks for an ephemeral SOCKS5 port; amain() updates cfg.listen_port
        # after bind, and the bridge must tunnel to the port that was actually bound.
        args = lifecycle_args(["--listen", "127.0.0.1:0"] + list(extra))
        task = asyncio.ensure_future(client.amain(args))

        async def stop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.addAsyncCleanup(stop)
        return task

    async def tunnel(self, port, authority):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(connect_request(authority))
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2.0)
        return head, reader, writer

    async def test_bridge_tunnels_dns_and_ip_targets_with_clean_eof(self):
        port = await self.free_port()
        await self.start_app("--http-connect-port", str(port))
        for _ in range(100):
            try:
                head, reader, writer = await self.tunnel(port, "127.0.0.1:%d" % self.endpoint_port)
                break
            except (ConnectionRefusedError, OSError):
                await asyncio.sleep(0.02)
        else:
            self.fail("bridge listener never accepted a connection")
        self.assertEqual(head, client.connect_established_bytes())
        writer.write(b"hello")
        await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.readexactly(5), 2.0), b"hello")
        # clean EOF client -> server: the echo endpoint half-closes, client sees EOF.
        writer.write_eof()
        self.assertEqual(await asyncio.wait_for(reader.read(), 2.0), b"")
        writer.close()
        await writer.wait_closed()
        self.assertEqual(self.socks.targets, [("127.0.0.1", 1, self.endpoint_port)])

    async def test_dns_target_is_forwarded_to_socks5(self):
        port = await self.free_port()
        await self.start_app("--http-connect-port", str(port))
        for _ in range(100):
            try:
                head, reader, writer = await self.tunnel(port, "example.com:%d" % self.endpoint_port)
                break
            except (ConnectionRefusedError, OSError):
                await asyncio.sleep(0.02)
        else:
            self.fail("bridge listener never accepted a connection")
        self.assertEqual(head, client.connect_established_bytes())
        writer.close()
        await writer.wait_closed()
        self.assertEqual(self.socks.targets, [("example.com", 3, self.endpoint_port)])

    async def test_amain_closes_bridge_on_shutdown(self):
        port = await self.free_port()
        task = await self.start_app("--http-connect-port", str(port))
        for _ in range(100):
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                break
            except (ConnectionRefusedError, OSError):
                await asyncio.sleep(0.02)
        else:
            self.fail("bridge never started")
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        with self.assertRaises(OSError):
            await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 1.0)

    async def test_bridge_port_conflict_raises_configuration_error(self):
        blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        self.addAsyncCleanup(self._close_server, blocker)
        taken = blocker.sockets[0].getsockname()[1]
        args = lifecycle_args(["--listen", "127.0.0.1:0", "--http-connect-port", str(taken)])
        with self.assertRaises(client.ConfigurationError):
            await asyncio.wait_for(client.amain(args), 5.0)

    async def test_check_mode_returns_before_starting_bridge(self):
        port = await self.free_port()
        started, checks = [], []
        original_start = client.HttpConnectBridge.start
        original_check = client.cli.run_check

        async def spy_start(bridge):
            started.append(bridge)
            return await original_start(bridge)

        async def spy_check(cfg, hosts):
            checks.append(hosts)
            return True
        client.HttpConnectBridge.start = spy_start
        client.cli.run_check = spy_check
        try:
            args = client.parse_args(list(BASE_ARGS) + ["--check", "--http-connect-port", str(port)])
            result = await client.amain(args)
        finally:
            client.HttpConnectBridge.start = original_start
            client.cli.run_check = original_check
        self.assertEqual(started, [])
        self.assertEqual(checks, [["redirector.googlevideo.com"]])
        self.assertEqual(result, 0)

    async def test_pac_and_bridge_run_together(self):
        bridge_port = await self.free_port()
        pac_port = await self.free_port()
        await self.start_app("--http-connect-port", str(bridge_port), "--pac-port", str(pac_port))
        for _ in range(100):
            try:
                pac_reader, pac_writer = await asyncio.open_connection("127.0.0.1", pac_port)
                break
            except (ConnectionRefusedError, OSError):
                await asyncio.sleep(0.02)
        else:
            self.fail("PAC listener never started")
        pac_writer.write(b"GET /proxy.pac HTTP/1.1\r\nHost: x\r\n\r\n")
        head = await asyncio.wait_for(pac_reader.readuntil(b"\r\n\r\n"), 2.0)
        pac_writer.close()
        self.assertTrue(head.startswith(b"HTTP/1.1 200 OK"))
        head, reader, writer = await self.tunnel(bridge_port, "127.0.0.1:%d" % self.endpoint_port)
        writer.close()
        self.assertEqual(head, client.connect_established_bytes())


class LoopbackBindPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_always_binds_loopback_host_from_config(self):
        socks = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        self.addAsyncCleanup(self._close, socks)
        probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = probe.sockets[0].getsockname()[1]
        probe.close()
        await probe.wait_closed()
        bridge = client.HttpConnectBridge(client.HttpConnectConfig(
            listen_host="127.0.0.1", listen_port=port, socks_port=self.port(socks)))
        self.addAsyncCleanup(bridge.close)
        await bridge.start()
        self.assertEqual(bridge.server.sockets[0].getsockname()[0], "127.0.0.1")

    async def _close(self, server):
        server.close()
        await server.wait_closed()

    @staticmethod
    def port(server):
        return server.sockets[0].getsockname()[1]


if __name__ == "__main__":
    unittest.main()
