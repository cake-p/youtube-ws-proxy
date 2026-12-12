import asyncio
import sys
import tempfile
import unittest
import ytws_client as client
from pathlib import Path
from unittest.mock import AsyncMock, patch
from ytws_client import runtime as rt


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

GV_HOST = "rr1---sn-test.googlevideo.com"
OTHER_HOST = "private-site.example"


class Cfg:
    def __init__(self, log_conns=False):
        self.log_conns = log_conns
        self.dec = client.Decisions(600, None)
        self.direct_timeout = 3
        self.ttl = 600
        self.worker_state = "test"


class LogCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "events.log")
        self.elog = rt.EventLog(self.path)
        self.previous = rt.event_log()
        rt.set_event_log(self.elog)

    async def asyncTearDown(self):
        rt.set_event_log(self.previous)
        for handler in list(self.elog.logger.handlers):
            handler.close()
            self.elog.logger.removeHandler(handler)
        self.tmp.cleanup()

    def text(self):
        return Path(self.path).read_text(encoding="utf-8")


class EmitPrivacyTests(LogCase):
    async def test_other_destination_is_not_written_without_log_conns(self):
        with patch.object(rt, "resolve_ips", new=AsyncMock(side_effect=AssertionError("resolved locally"))):
            rt.emit(Cfg(), "WORKER_REJECTED", OTHER_HOST, port=443, error="boom")
            await asyncio.gather(*list(rt._BG))
        self.assertEqual(self.text(), "")

    async def test_other_destination_is_never_resolved_locally_even_with_log_conns(self):
        with patch.object(rt, "resolve_ips", new=AsyncMock(side_effect=AssertionError("resolved locally"))):
            rt.emit(Cfg(log_conns=True), "WORKER_REJECTED", OTHER_HOST, port=443, error="boom", brief=True)
            await asyncio.gather(*list(rt._BG))
        line = self.text()
        self.assertIn(OTHER_HOST, line)       # the opt-in log names it ...
        self.assertNotIn("ip=", line)         # ... but without any local DNS answer
        self.assertNotIn("ip_source", line)

    async def test_googlevideo_host_is_logged_and_resolved_as_before(self):
        with patch.object(rt, "resolve_ips", new=AsyncMock(return_value=["203.0.113.5"])) as resolve:
            rt.emit(Cfg(), "SWITCH_TO_WORKER", GV_HOST, brief=True, reason="no_response")
            await asyncio.gather(*list(rt._BG))
        resolve.assert_awaited_once_with(GV_HOST)
        line = self.text()
        self.assertIn(GV_HOST, line)
        self.assertIn("203.0.113.5", line)
        self.assertIn("ip_source=dns", line)

    async def test_known_peer_ip_is_used_without_resolving(self):
        with patch.object(rt, "resolve_ips", new=AsyncMock(side_effect=AssertionError("resolved"))):
            rt.emit(Cfg(), "CONN", GV_HOST, ip="203.0.113.9", brief=True)
        self.assertIn("ip_source=direct_peer", self.text())


class SocksRouteLoggingTests(LogCase):
    async def route(self, cfg, host):
        class Writer:
            def __init__(self): self.data = bytearray()
            def write(self, data): self.data.extend(data)
            async def drain(self): return None
            def close(self): return None
        reader = asyncio.StreamReader()
        encoded = host.encode("ascii")
        reader.feed_data(b"\x05\x01\x00" + b"\x05\x01\x00\x03" + bytes([len(encoded)]) + encoded + b"\x01\xbb")
        reader.feed_eof()
        with patch("ytws_client.proxy.try_open_ws", new=AsyncMock(return_value=None)), \
             patch("ytws_client.proxy.handle_gv", new=AsyncMock()), \
             patch("ytws_client.proxy.log"):
            await client.handle_socks(cfg, reader, Writer())

    async def test_other_destination_is_not_in_the_file_by_default(self):
        await self.route(Cfg(), OTHER_HOST)
        self.assertNotIn(OTHER_HOST, self.text())
        self.assertEqual(self.text(), "")

    async def test_other_destination_is_logged_only_with_log_conns(self):
        await self.route(Cfg(log_conns=True), OTHER_HOST)
        self.assertIn("SOCKS_ROUTE", self.text())
        self.assertIn(OTHER_HOST, self.text())
        self.assertIn("worker_only", self.text())

    async def test_googlevideo_route_is_always_logged(self):
        await self.route(Cfg(), GV_HOST)
        self.assertIn("SOCKS_ROUTE", self.text())
        self.assertIn("googlevideo_dns_443", self.text())


if __name__ == "__main__":
    unittest.main()
