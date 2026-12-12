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


class EventsFilterTests(unittest.TestCase):
    def tearDown(self):
        client.set_events_scope("all")

    def test_all_scope_keeps_everything(self):
        client.set_events_scope("all")
        self.assertTrue(client.is_console_event("случайная строка"))
        self.assertTrue(client.is_console_event("узел a.googlevideo.com переключён"))

    def test_gv_scope_keeps_pac_googlevideo_and_youtube(self):
        client.set_events_scope("gv")
        for message in (
            "PAC-скрипт: http://127.0.0.1:8089/proxy.pac",
            "PAC_POLICY enabled=true",
            "узел rr1---sn.example.googlevideo.com напрямую",
            "YouTube video started",
        ):
            with self.subTest(message=message):
                self.assertTrue(client.is_console_event(message))

    def test_gv_scope_drops_unrelated_events(self):
        client.set_events_scope("gv")
        for message in (
            "Worker недоступен для example.org:443",
            "HTTP CONNECT-мост отклонил запрос",
            "ошибка в туннеле: boom",
        ):
            with self.subTest(message=message):
                self.assertFalse(client.is_console_event(message))

    def test_unknown_scope_is_rejected(self):
        with self.assertRaises(ValueError):
            client.set_events_scope("nothing")

    def test_dashboard_event_deque_is_filtered(self):
        client.set_events_scope("gv")
        client.set_dashboard(True)
        try:
            client.EVENTS.clear()
            client.log("узел a.googlevideo.com напрямую")
            client.log("посторонняя строка")
        finally:
            client.set_dashboard(False)
        self.assertEqual(len(client.EVENTS), 1)
        self.assertIn("googlevideo", client.EVENTS[0])


class EventsFilterConfigTests(unittest.TestCase):
    def build(self, extra=(), config=None):
        argv = list(BASE_ARGS) + list(extra)
        if config is not None:
            argv += ["--config", config]
        else:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "empty.toml"
                path.write_text("", encoding="utf-8")
                argv += ["--config", str(path)]
        return client.build_cfg(client.parse_args(argv))

    def tearDown(self):
        client.set_events_scope("all")

    def test_default_is_all(self):
        cfg = self.build()
        self.assertEqual(cfg.events_filter, "all")
        self.assertEqual(client.runtime.EVENTS_SCOPE, "all")

    def test_cli_value_is_applied(self):
        cfg = self.build(["--events-filter", "gv"])
        self.assertEqual(cfg.events_filter, "gv")
        self.assertEqual(client.runtime.EVENTS_SCOPE, "gv")

    def test_toml_key_is_recognized(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.toml"
            path.write_text('events_filter = "gv"\n', encoding="utf-8")
            cfg = self.build(config=str(path))
        self.assertEqual(cfg.events_filter, "gv")
        self.assertEqual(client.runtime.EVENTS_SCOPE, "gv")

    def test_invalid_value_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.build(["--events-filter", "pac"])


class TrafficCounterTests(unittest.IsolatedAsyncioTestCase):
    def snapshot(self):
        return {key: client.STATS[key] for key in
                ("up", "down", "direct_up", "direct_down", "worker_up", "worker_down", "bridge_up", "bridge_down")}

    async def test_worker_pumps_count_worker_traffic_only(self):
        before = self.snapshot()

        class Ws:
            def __init__(self):
                self.chunks = [b"abcd", None]

            async def send(self, data):
                return None

            async def recv(self):
                return self.chunks.pop(0)

        class Writer:
            def __init__(self):
                self.data = bytearray()

            def write(self, data):
                self.data.extend(data)

            async def drain(self):
                return None

            def can_write_eof(self):
                return True

            def write_eof(self):
                return None

        reader = asyncio.StreamReader()
        reader.feed_data(b"xy")
        reader.feed_eof()
        nd = client.new_node_stats()
        cx = {}
        await client.run_pair(
            client.pump_tcp_to_ws(reader, Ws(), nd, cx),
            client.pump_ws_to_tcp(Ws(), Writer(), nd, cx),
            drain_timeout=1.0,
        )
        after = self.snapshot()
        self.assertEqual(after["worker_up"] - before["worker_up"], 2)
        self.assertEqual(after["worker_down"] - before["worker_down"], 4)
        self.assertEqual(after["direct_up"] - before["direct_up"], 0)
        self.assertEqual(after["direct_down"] - before["direct_down"], 0)
        self.assertEqual(nd["worker_bytes"], 6)

    async def test_bridge_pumps_count_bridge_traffic_only(self):
        before = self.snapshot()
        up_reader = asyncio.StreamReader()
        up_reader.feed_data(b"123")
        up_reader.feed_eof()
        down_reader = asyncio.StreamReader()
        down_reader.feed_data(b"4567")
        down_reader.feed_eof()

        class Writer:
            def __init__(self):
                self.data = bytearray()

            def write(self, data):
                self.data.extend(data)

            async def drain(self):
                return None

            def can_write_eof(self):
                return True

            def write_eof(self):
                return None

        await client.relay_http_connect(up_reader, Writer(), down_reader, Writer())
        after = self.snapshot()
        self.assertEqual(after["bridge_up"] - before["bridge_up"], 3)
        self.assertEqual(after["bridge_down"] - before["bridge_down"], 4)
        self.assertEqual(after["up"] - before["up"], 0)
        self.assertEqual(after["down"] - before["down"], 0)


class BridgeStatusTests(unittest.IsolatedAsyncioTestCase):
    def config(self, port, socks_port):
        return client.HttpConnectConfig(listen_port=port, socks_port=socks_port, connect_timeout=1.0,
                                        handshake_timeout=1.0, header_timeout=1.0)

    async def reserved_port(self):
        for _ in range(20):
            probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
            port = probe.sockets[0].getsockname()[1]
            probe.close()
            await probe.wait_closed()
            if port not in (1080, 8089, 18080):
                return port
        self.fail("could not reserve a non-default loopback port")

    async def test_counters_and_last_tunnel_are_recorded(self):
        socks = await asyncio.start_server(self.fake_socks, "127.0.0.1", 0)
        self.addAsyncCleanup(self.close_server, socks)
        bridge = client.HttpConnectBridge(self.config(await self.reserved_port(), socks.sockets[0].getsockname()[1]))
        await bridge.start()
        self.addAsyncCleanup(bridge.close)

        reader, writer = await asyncio.open_connection("127.0.0.1", bridge.port)
        writer.write(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com\r\n\r\n")
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2.0)
        self.assertEqual(head, client.connect_established_bytes())
        self.assertEqual(bridge.conns, 1)
        self.assertEqual(bridge.active, 1)
        self.assertIsNotNone(bridge.last_tunnel)
        self.assertEqual(bridge.last_tunnel[:2], ("example.com", 443))
        writer.write(b"ping")
        self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 2.0), b"ping")
        writer.close()
        await writer.wait_closed()
        for _ in range(50):
            if bridge.active == 0:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(bridge.active, 0)

    async def test_rejected_request_is_counted(self):
        socks = await asyncio.start_server(self.fake_socks, "127.0.0.1", 0)
        self.addAsyncCleanup(self.close_server, socks)
        bridge = client.HttpConnectBridge(self.config(await self.reserved_port(), socks.sockets[0].getsockname()[1]))
        await bridge.start()
        self.addAsyncCleanup(bridge.close)
        reader, writer = await asyncio.open_connection("127.0.0.1", bridge.port)
        writer.write(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2.0)
        writer.close()
        await writer.wait_closed()
        self.assertEqual(bridge.rejected, 1)
        self.assertEqual(bridge.active, 0)

    async def test_bridge_line_reports_disabled_and_running(self):
        cfg = type("Cfg", (), {"http_connect_port": 0})()
        self.assertIn("выкл", client.bridge_line(cfg, color=False))
        cfg.http_connect_port = 18080
        cfg.listen_host = "127.0.0.1"
        cfg.http_bridge = None
        self.assertIn("18080", client.bridge_line(cfg, color=False))
        cfg.http_bridge = type("Bridge", (), {"conns": 3, "active": 1, "rejected": 2, "port": 18080,
                                                "last_tunnel": ("a.example", 443, 0.0)})()
        line = client.bridge_line(cfg, color=False)
        self.assertIn("Соединений 3", line)
        self.assertIn("Активных 1", line)
        self.assertIn("Отклонено 2", line)
        self.assertIn("a.example:443", line)

    async def test_dashboard_header_lists_every_listener(self):
        cfg = type("Cfg", (), {
            "listen_host": "127.0.0.1", "listen_port": 1080, "pac_port": 8089,
            "http_connect_port": 18080, "w_host": "worker.example", "worker_state": "OK",
            "dash_keep": 180, "dec": None, "http_bridge": None,
        })()
        lines = client.render_dashboard(cfg, color=False)
        self.assertIn("SOCKS5 127.0.0.1:1080", lines[0])
        self.assertIn("proxy.pac", lines[0])
        self.assertIn("18080", lines[0])
        self.assertIn("HTTP CONNECT-мост", lines[2])
        self.assertTrue(any(line.startswith("Трафик: прямой") for line in lines))

    async def fake_socks(self, reader, writer):
        try:
            _, methods = await reader.readexactly(2)
            await reader.readexactly(methods)
            writer.write(b"\x05\x00")
            await writer.drain()
            _, _, _, atyp = await reader.readexactly(4)
            if atyp == 3:
                await reader.readexactly((await reader.readexactly(1))[0])
            else:
                await reader.readexactly(4 if atyp == 1 else 16)
            await reader.readexactly(2)
            writer.write(bytes([5, 0, 0, 1, 127, 0, 0, 1, 0, 80]))
            await writer.drain()
            while True:
                data = await reader.read(65536)
                if not data:
                    return
                writer.write(data)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def close_server(self, server):
        server.close()
        await server.wait_closed()


if __name__ == "__main__":
    unittest.main()
