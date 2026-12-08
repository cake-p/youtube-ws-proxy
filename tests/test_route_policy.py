import asyncio
import sys
import unittest
import ytws_client as client
from pathlib import Path
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

class RoutePolicyTests(unittest.TestCase):
    def test_real_manual_decisions_support_direct_worker_and_auto(self):
        decisions = client.Decisions(ttl=60, force_file=None)

        decisions.set("a.googlevideo.com", "direct", manual=True)
        self.assertEqual(decisions.get("a.googlevideo.com"), "direct")
        self.assertTrue(decisions.is_manual("a.googlevideo.com"))

        decisions.set("a.googlevideo.com", "worker", manual=True)
        self.assertEqual(decisions.get("a.googlevideo.com"), "worker")

        decisions.set_auto("a.googlevideo.com")
        self.assertFalse(decisions.is_manual("a.googlevideo.com"))
        self.assertIsNone(decisions.get("a.googlevideo.com"))

    def test_googlevideo_exact_and_suffix(self):
        self.assertTrue(client.matches_googlevideo("googlevideo.com"))
        self.assertTrue(client.matches_googlevideo("rr1---sn.example.googlevideo.com"))
        self.assertFalse(client.matches_googlevideo("bad_label.googlevideo.com"))
        self.assertFalse(client.matches_googlevideo("-bad.googlevideo.com"))
        self.assertFalse(client.matches_googlevideo("notgooglevideo.com"))
        self.assertFalse(client.matches_googlevideo("googlevideo.com.example.org"))

    def test_selects_only_googlevideo_dns_443_for_auto(self):
        self.assertEqual(client.select_socks_route("googlevideo.com", 443, 3), "googlevideo-auto")
        self.assertEqual(client.select_socks_route("a.googlevideo.com", 443, 3), "googlevideo-auto")
        for host, port, atyp in (
            ("a.googlevideo.com", 80, 3),
            ("example.com", 443, 3),
            ("8.8.8.8", 443, 1),
            ("2001:4860:4860::8888", 443, 4),
            ("googlevideo.com", 443, 1),
        ):
            with self.subTest(host=host, port=port, atyp=atyp):
                self.assertEqual(client.select_socks_route(host, port, atyp), "worker")

    def test_pac_matches_only_googlevideo_and_otherwise_direct(self):
        pac = client.make_pac(["example.org"], "127.0.0.1", 1080)
        self.assertIn('host == "googlevideo.com"', pac)
        self.assertIn('dnsDomainIs(host, ".googlevideo.com")', pac)
        self.assertNotIn("example.org", pac)
        self.assertIn('return "DIRECT"', pac)
        self.assertNotIn("; DIRECT", pac.splitlines()[2])

    def test_pac_can_be_disabled_without_changing_socks_policy(self):
        args = client.parse_args([
            "--worker", "https://example.workers.dev", "--token", "TEST_TOKEN",
            "--pac-port", "0", "--no-log",
        ])
        cfg = client.build_cfg(args)
        self.assertEqual(cfg.pac_port, 0)
        self.assertEqual(client.select_socks_route("video.googlevideo.com", 443, 3), "googlevideo-auto")
        self.assertEqual(client.select_socks_route("example.org", 443, 3), "worker")

class WorkerRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_timeout_logs_exception_type(self):
        cfg = object()
        nd = {"fails": 0}
        with patch("ytws_client.proxy.open_ws", new=AsyncMock(side_effect=TimeoutError)), \
                patch("ytws_client.proxy.STATS", {"failed": 0}), \
                patch("ytws_client.proxy.node", return_value=nd), \
                patch("ytws_client.proxy.emit"), \
                patch("ytws_client.proxy.log") as log:
            result = await client.try_open_ws(cfg, "timeout.example")

        self.assertIsNone(result)
        self.assertIn("TimeoutError", log.call_args.args[0])
        self.assertEqual(nd["fails"], 1)

    async def test_worker_url_includes_exact_destination_port(self):
        cfg = type("Cfg", (), {
            "token": "TEST_TOKEN", "w_host": "worker.example", "w_port": 443,
            "w_ssl": object(), "connect_ip": None,
        })()
        with patch.object(client.WebSocket, "connect", new=AsyncMock(return_value="ws")) as connect:
            result = await client.open_ws(cfg, "example.org", port=8443)
        self.assertEqual(result, "ws")
        path = connect.await_args.args[2]
        self.assertIn("dst=example.org", path)
        self.assertIn("port=8443", path)
        self.assertIn("k=TEST_TOKEN", path)

    async def test_worker_url_rejects_invalid_destination_port(self):
        cfg = type("Cfg", (), {
            "token": "TEST_TOKEN", "w_host": "worker.example", "w_port": 443,
            "w_ssl": object(), "connect_ip": None,
        })()
        for port in (0, 65536, "443", True):
            with self.subTest(port=port):
                with self.assertRaises(ValueError):
                    await client.open_ws(cfg, "example.org", port=port)

    async def test_ip_destination_uses_ip_parameter_not_dst(self):
        cfg = type("Cfg", (), {
            "token": "TEST_TOKEN", "w_host": "worker.example", "w_port": 443,
            "w_ssl": object(), "connect_ip": None,
        })()
        with patch("ytws_client.proxy.WebSocket.connect", new=AsyncMock(return_value="ws")) as connect:
            await client.open_ws(cfg, "2001:4860:4860::8888", port=9443, ip="2001:4860:4860::8888")
        path = connect.await_args.args[2]
        self.assertIn("ip=2001%3A4860%3A4860%3A%3A8888", path)
        self.assertNotIn("dst=", path)
        self.assertIn("port=9443", path)

    async def test_worker_only_socks_route_never_calls_direct_connect(self):
        class Writer:
            def __init__(self):
                self.data = bytearray()
                self.transport = self
            def write(self, data):
                self.data.extend(data)
            async def drain(self):
                return None
            def close(self):
                return None
            def abort(self):
                return None
        class Ws:
            async def close(self):
                return None
        reader = asyncio.StreamReader()
        reader.feed_data(b"\x05\x01\x00" + b"\x05\x01\x00\x03\x0bexample.org" + b"\x20\xfb")
        reader.feed_eof()
        writer = Writer()
        cfg = type("Cfg", (), {"dec": object()})()
        with patch("ytws_client.proxy.try_open_ws", new=AsyncMock(return_value=Ws())) as open_worker, \
             patch("ytws_client.proxy.via_worker", new=AsyncMock()) as via_worker, \
             patch("ytws_client.proxy.direct_connect", new=AsyncMock(side_effect=AssertionError("direct called"))):
            await client.handle_socks(cfg, reader, writer)
        open_worker.assert_awaited_once_with(cfg, "example.org", port=8443, ip=None)
        via_worker.assert_awaited_once()
        self.assertTrue(bytes(writer.data).endswith(client.SOCKS_OK))

    async def test_unsupported_auth_method_is_rejected(self):
        class Writer:
            def __init__(self): self.data = bytearray()
            def write(self, data): self.data.extend(data)
            async def drain(self): return None
            def close(self): return None
        reader = asyncio.StreamReader()
        reader.feed_data(b"\x05\x01\x02")
        reader.feed_eof()
        writer = Writer()
        await client.handle_socks(type("Cfg", (), {})(), reader, writer)
        self.assertEqual(bytes(writer.data), b"\x05\xff")

    async def test_browser_read_error_does_not_open_worker_or_update_route(self):
        class Reader:
            async def read(self, size):
                raise ConnectionResetError("client reset")
        class Writer:
            def __init__(self): self.data = bytearray(); self.transport = self
            def write(self, data): self.data.extend(data)
            async def drain(self): return None
            def close(self): return None
            def abort(self): return None
        cfg = type("Cfg", (), {
            "direct_timeout": 0.01,
            "dec": type("Decisions", (), {"forced": set(), "get": lambda self, host: None, "is_manual": lambda self, host: False,
                                             "set": lambda self, host, value: self.fail("decision changed")})(),
        })()
        rr = asyncio.StreamReader()
        rw = type("RemoteWriter", (), {"write": lambda self, data: None, "drain": AsyncMock(), "close": lambda self: None,
                                        "get_extra_info": lambda self, key: None})()
        writer = Writer()
        with patch("ytws_client.proxy.direct_connect", new=AsyncMock(return_value=(rr, rw))) as direct, \
             patch("ytws_client.proxy.try_open_ws", new=AsyncMock(side_effect=AssertionError("worker fallback"))) as worker:
            await client.handle_gv(cfg, Reader(), writer, "a.googlevideo.com")
        direct.assert_awaited_once()
        worker.assert_not_awaited()
        self.assertEqual(cfg.dec.get("a.googlevideo.com"), None)

    async def test_worker_failure_returns_reply_four_without_direct_fallback(self):
        class Writer:
            def __init__(self): self.data = bytearray()
            def write(self, data): self.data.extend(data)
            async def drain(self): return None
            def close(self): return None
        reader = asyncio.StreamReader()
        reader.feed_data(b"\x05\x01\x00\x05\x01\x00\x03\x0bexample.org\x20\xfb")
        reader.feed_eof()
        writer = Writer()
        cfg = type("Cfg", (), {})()
        with patch("ytws_client.proxy.try_open_ws", new=AsyncMock(return_value=None)) as open_worker:
            with patch("ytws_client.proxy.direct_connect", new=AsyncMock(side_effect=AssertionError("direct called"))):
                await client.handle_socks(cfg, reader, writer)
        open_worker.assert_awaited_once()
        self.assertTrue(bytes(writer.data).endswith(client.socks_err(4)))

if __name__ == "__main__":
    unittest.main()
