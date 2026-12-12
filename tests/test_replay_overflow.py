import asyncio
import sys
import unittest
import ytws_client as client
from ytws_client import runtime as rt
from pathlib import Path
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HOST = "rr1---sn-test.googlevideo.com"
UPLOAD = client.REPLAY_MAX * 3  # more than the replay buffer holds, sent before any reply


class OverflowCase(unittest.IsolatedAsyncioTestCase):
    """handle_gv with real sockets on loopback: a client that uploads more than REPLAY_MAX before the reply."""

    async def asyncSetUp(self):
        self.servers = []
        self.cfg = type("Cfg", (), {"direct_timeout": 0.3, "log_conns": False, "worker_state": "test"})()
        self.cfg.dec = client.Decisions(600, None)
        self.before = dict(client.STATS)
        saved_nodes = dict(rt.NODES)  # handle_gv registers the host; other tests render the dashboard from NODES
        self.addCleanup(lambda: (rt.NODES.clear(), rt.NODES.update(saved_nodes)))

    async def asyncTearDown(self):
        for server in self.servers:
            server.close()
            await server.wait_closed()

    def delta(self, key):
        return client.STATS[key] - self.before[key]

    async def run_connection(self, remote_handler):
        """Return what the browser side saw after sending UPLOAD bytes through handle_gv."""
        remote = await asyncio.start_server(remote_handler, "127.0.0.1", 0)
        self.servers.append(remote)
        remote_port = remote.sockets[0].getsockname()[1]

        async def fake_direct(host, port):
            return await asyncio.open_connection("127.0.0.1", remote_port)

        async def serve(reader, writer):
            try:
                await client.handle_gv(self.cfg, reader, writer, HOST)
            finally:
                await client.close_writer(writer)

        proxy = await asyncio.start_server(serve, "127.0.0.1", 0)
        self.servers.append(proxy)
        # The patches must be active before the browser connects: handle_gv starts at that moment.
        with patch("ytws_client.proxy.direct_connect", new=fake_direct), \
             patch("ytws_client.proxy.try_open_ws", new=AsyncMock(side_effect=AssertionError("worker opened"))), \
             patch("ytws_client.proxy.log"):
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])
            try:
                self.assertEqual(await reader.readexactly(10), client.SOCKS_OK)
                writer.write(b"u" * UPLOAD)
                await writer.drain()
                received = bytearray()
                try:
                    while True:
                        chunk = await asyncio.wait_for(reader.read(65536), 5)
                        if not chunk:
                            break
                        received.extend(chunk)
                except ConnectionError:
                    pass
                return bytes(received)
            finally:
                writer.close()

async def answer_after_upload(reader, writer, size=500_000):
    got = 0
    while got < UPLOAD:
        data = await reader.read(65536)
        if not data:
            return
        got += len(data)
    writer.write(b"x" * size)
    await writer.drain()
    writer.close()


async def never_answer(reader, writer):
    try:
        while await reader.read(65536):
            pass
    finally:
        writer.close()


class ReplayOverflowTests(OverflowCase):
    async def test_healthy_direct_reply_after_large_upload_is_not_a_cut(self):
        received = await self.run_connection(answer_after_upload)
        self.assertEqual(len(received), 500_000)
        self.assertEqual(self.delta("stalls"), 0)
        self.assertEqual(self.delta("switched"), 0)
        self.assertEqual(self.delta("direct"), 1)
        self.assertEqual(self.cfg.dec.get(HOST), "direct")

    async def test_real_stall_marks_node_for_worker_and_counts_once(self):
        received = await self.run_connection(never_answer)
        self.assertEqual(received, b"")  # the connection is dropped: more than REPLAY_MAX cannot be replayed
        self.assertEqual(self.delta("stalls"), 1)
        self.assertEqual(self.delta("switched"), 1)
        self.assertEqual(self.delta("direct"), 0)
        self.assertEqual(self.cfg.dec.get(HOST), "worker")  # the browser's retry must go through the Worker

    async def test_manual_direct_is_never_switched_by_a_stall(self):
        self.cfg.dec.set(HOST, "direct", manual=True)
        await self.run_connection(never_answer)
        self.assertEqual(self.cfg.dec.get(HOST), "direct")
        self.assertTrue(self.cfg.dec.is_manual(HOST))
        self.assertEqual(self.delta("switched"), 0)
        self.assertEqual(self.delta("stalls"), 0)


if __name__ == "__main__":
    unittest.main()
