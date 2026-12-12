import asyncio
import sys
import unittest
import ytws_client as client
from pathlib import Path
from unittest.mock import AsyncMock, patch
from ytws_client import diagnostics, runtime as rt


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BASE_ARGS = ["--worker", "https://example.workers.dev", "--token", "TEST_TOKEN", "--no-log"]
HOST = "rr1---sn-test.googlevideo.com"


class RecordingWriter:
    def __init__(self):
        self.data = bytearray()

    def write(self, data):
        self.data.extend(data)

    async def drain(self):
        return None

    def close(self):
        return None


class SocksHandshakeTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def run_handshake(self, prefix):
        reader, writer = asyncio.StreamReader(), RecordingWriter()
        if prefix:
            reader.feed_data(prefix)  # no EOF: the peer simply stays silent
        with patch("ytws_client.proxy.SOCKS_HANDSHAKE_TIMEOUT", 0.2), patch("ytws_client.proxy.log"):
            await asyncio.wait_for(client.handle_socks(type("Cfg", (), {})(), reader, writer), 3)
        return bytes(writer.data)

    async def test_silent_client_does_not_hold_the_handler(self):
        self.assertEqual(await self.run_handshake(b""), b"")

    async def test_client_that_stops_after_the_greeting_is_released(self):
        self.assertEqual(await self.run_handshake(b"\x05\x01\x00"), b"\x05\x00")


class DrainAfterClientEofTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_reply_survives_longer_than_two_seconds_after_the_client_half_closes(self):
        saved_nodes = dict(rt.NODES)  # handle_gv registers the host; other tests render the dashboard from NODES
        self.addCleanup(lambda: (rt.NODES.clear(), rt.NODES.update(saved_nodes)))
        async def remote(reader, writer):
            await reader.read(65536)
            writer.write(b"A" * 1000)
            await writer.drain()
            await asyncio.sleep(2.4)  # the old hard-coded 2 s cut the tail off here
            writer.write(b"B" * 1000)
            await writer.drain()
            writer.close()

        remote_server = await asyncio.start_server(remote, "127.0.0.1", 0)
        remote_port = remote_server.sockets[0].getsockname()[1]
        cfg = type("Cfg", (), {"direct_timeout": 3, "log_conns": False, "worker_state": "test"})()
        cfg.dec = client.Decisions(600, None)

        async def fake_direct(host, port):
            return await asyncio.open_connection("127.0.0.1", remote_port)

        async def serve(reader, writer):
            try:
                await client.handle_gv(cfg, reader, writer, HOST)
            finally:
                await client.close_writer(writer)

        proxy = await asyncio.start_server(serve, "127.0.0.1", 0)
        try:
            with patch("ytws_client.proxy.direct_connect", new=fake_direct), \
                 patch("ytws_client.proxy.DRAIN_TIMEOUT", 6.0), patch("ytws_client.proxy.log"):
                reader, writer = await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])
                await reader.readexactly(10)  # SOCKS success reply
                writer.write(b"request")
                await writer.drain()
                first = await reader.readexactly(1000)  # the node has answered: "first_down" is set
                writer.write_eof()  # the browser half-closes while the body is still coming
                rest = await asyncio.wait_for(reader.read(), 10)
                writer.close()
        finally:
            for server in (proxy, remote_server):
                server.close()
                await server.wait_closed()
        self.assertEqual(first, b"A" * 1000)
        self.assertEqual(rest, b"B" * 1000)


class ListenerConfigErrorTests(unittest.IsolatedAsyncioTestCase):
    def args(self, *extra):
        return client.parse_args(BASE_ARGS + ["--pac-port", "0", "--http-connect-port", "0",
                                              "--no-dashboard", "--status", "1"] + list(extra))

    async def busy_port(self):
        blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        self.addAsyncCleanup(self.close, blocker)
        return blocker.sockets[0].getsockname()[1]

    async def close(self, server):
        server.close()
        await server.wait_closed()

    def test_listen_without_a_numeric_port_is_a_configuration_error(self):
        for value in ("127.0.0.1:abc", "127.0.0.1", "127.0.0.1:"):
            with self.subTest(value=value):
                with self.assertRaises(client.ConfigurationError):
                    client.build_cfg(self.args("--listen", value))

    async def test_busy_socks_port_is_a_configuration_error(self):
        taken = await self.busy_port()
        with self.assertRaises(client.ConfigurationError):
            await asyncio.wait_for(client.amain(self.args("--listen", "127.0.0.1:%d" % taken)), 5)

    async def test_busy_pac_port_is_a_configuration_error(self):
        taken = await self.busy_port()
        args = client.parse_args(BASE_ARGS + ["--listen", "127.0.0.1:0", "--pac-port", str(taken),
                                              "--http-connect-port", "0", "--no-dashboard", "--status", "1"])
        with self.assertRaises(client.ConfigurationError):
            await asyncio.wait_for(client.amain(args), 5)


class NodePruningTests(unittest.TestCase):
    def setUp(self):
        self.saved = dict(rt.NODES)
        rt.NODES.clear()

    def tearDown(self):
        rt.NODES.clear()
        rt.NODES.update(self.saved)

    def test_table_stays_bounded_and_keeps_busy_and_recent_nodes(self):
        with patch.object(rt, "NODES_MAX", 20):
            busy = rt.node("busy.example")
            busy["active"] = 1  # a live connection: never dropped, however old
            for index in range(100):
                rt.node("host%d.example" % index)["last"] = float(index + 1)
            self.assertLessEqual(len(rt.NODES), 20)
            self.assertIn("busy.example", rt.NODES)
            self.assertIn("host99.example", rt.NODES)      # the newest idle node survives
            self.assertNotIn("host0.example", rt.NODES)    # the oldest idle node is gone

    def test_pruned_host_gets_a_fresh_node_on_next_use(self):
        with patch.object(rt, "NODES_MAX", 5):
            for index in range(10):
                rt.node("h%d" % index)["last"] = float(index + 1)
            self.assertEqual(rt.node("h0")["conns"], 0)


class DiagParsingTests(unittest.TestCase):
    def test_status_code_reads_the_code_not_a_substring(self):
        self.assertEqual(diagnostics.status_code("HTTP/1.1 200 OK"), 200)
        self.assertEqual(diagnostics.status_code("HTTP/2 403"), 403)
        self.assertEqual(diagnostics.status_code("HTTP/1.1 500 Failed after 200 ms"), 500)
        for garbage in ("", "200 OK", "HTTP/1.1 ok", "SSH-2.0-OpenSSH"):
            self.assertIsNone(diagnostics.status_code(garbage), garbage)

    def test_parse_diag_needs_a_json_object(self):
        self.assertEqual(diagnostics.parse_diag(' {"colo": "FRA"}\n'), {"colo": "FRA"})
        for bad in ("", "oops", "[1, 2]", '{"a": 1} trailing {x}', "7b\r\n{}"):
            self.assertEqual(diagnostics.parse_diag(bad), {}, bad)

    def test_decode_body_handles_chunked_and_content_length(self):
        chunked = b"7\r\n{\"a\":1}\r\n0\r\n\r\n"
        head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked"
        self.assertEqual(diagnostics.decode_body(head, chunked), b'{"a":1}')
        head = b"HTTP/1.1 200 OK\r\nContent-Length: 7"
        self.assertEqual(diagnostics.decode_body(head, b'{"a":1}extra'), b'{"a":1}')
        self.assertEqual(diagnostics.decode_body(b"HTTP/1.1 200 OK", b"plain"), b"plain")
        broken = diagnostics.decode_body(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked", b"zz\r\nnot hex")
        self.assertIsInstance(broken, bytes)  # malformed framing must not raise


class HttpGetTests(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, response):
        async def serve(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(response)
            await writer.drain()
            writer.close()
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        self.addAsyncCleanup(self.close, server)
        cfg = type("Cfg", (), {"connect_ip": None, "w_host": "127.0.0.1", "w_ssl": None,
                               "w_port": server.sockets[0].getsockname()[1]})()
        return await diagnostics.http_get(cfg, "/diag")

    async def close(self, server):
        server.close()
        await server.wait_closed()

    async def test_chunked_diag_answer_parses(self):
        body = b'{"colo": "FRA", "egress_ip": "203.0.113.7"}'
        raw = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n"
        status, text = await self.fetch(raw)
        self.assertEqual(diagnostics.status_code(status), 200)
        self.assertEqual(diagnostics.parse_diag(text)["colo"], "FRA")

    async def test_error_page_is_not_an_ok(self):
        status, text = await self.fetch(b"HTTP/1.1 500 Server Error\r\nContent-Length: 4\r\n\r\nboom")
        self.assertEqual(diagnostics.status_code(status), 500)
        self.assertEqual(diagnostics.parse_diag(text), {})


if __name__ == "__main__":
    unittest.main()
