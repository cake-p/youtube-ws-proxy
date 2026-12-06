import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


spec = importlib.util.spec_from_file_location(
    "yt_ws_client_half_close",
    str(ROOT / "yt-ws-client.py"),
)
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)


class RunPairHalfCloseTests(unittest.IsolatedAsyncioTestCase):
    async def test_remaining_direction_is_allowed_to_finish(self):
        remaining_started = asyncio.Event()
        remaining_release = asyncio.Event()

        async def first_direction():
            return "client_eof"

        async def remaining_direction():
            remaining_started.set()
            await remaining_release.wait()
            return "server_response_eof"

        task = asyncio.ensure_future(client.run_pair(
            first_direction(),
            remaining_direction(),
            drain_timeout=1.0,
        ))
        await remaining_started.wait()
        await asyncio.sleep(0)
        remaining_release.set()

        results = await asyncio.wait_for(task, 1.0)
        self.assertCountEqual(
            results,
            ["client_eof", "server_response_eof"],
        )

    async def test_remaining_direction_is_cancelled_after_timeout(self):
        cancelled = asyncio.Event()

        async def first_direction():
            return "eof"

        async def remaining_direction():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        results = await client.run_pair(
            first_direction(),
            remaining_direction(),
            drain_timeout=0.01,
        )
        self.assertEqual(results, ["eof"])
        self.assertTrue(cancelled.is_set())

    async def test_tcp_write_eof_allows_server_response_to_drain(self):
        class MockWriter:
            def __init__(self):
                self.data = bytearray()
                self.eof_called = False

            def write(self, data):
                self.data.extend(data)

            async def drain(self):
                return None

            def can_write_eof(self):
                return True

            def write_eof(self):
                self.eof_called = True

        browser_reader = asyncio.StreamReader()
        browser_reader.feed_data(b"GET / HTTP/1.1\r\n\r\n")
        browser_reader.feed_eof()
        remote_writer = MockWriter()

        remote_reader = asyncio.StreamReader()
        remote_writer_to_browser = MockWriter()

        async def release_response():
            await asyncio.sleep(0.01)
            remote_reader.feed_data(b"HTTP/1.1 200 OK\r\n\r\nresponse")
            remote_reader.feed_eof()

        releaser = asyncio.ensure_future(release_response())
        results = await client.run_pair(
            client.pump_tcp_to_tcp(browser_reader, remote_writer, "up"),
            client.pump_tcp_to_tcp(remote_reader, remote_writer_to_browser, "down"),
            drain_timeout=1.0,
        )
        await releaser

        self.assertTrue(remote_writer.eof_called)
        self.assertTrue(remote_writer_to_browser.eof_called)
        self.assertEqual(bytes(remote_writer.data), b"GET / HTTP/1.1\r\n\r\n")
        self.assertEqual(
            bytes(remote_writer_to_browser.data),
            b"HTTP/1.1 200 OK\r\n\r\nresponse",
        )
        self.assertEqual(results, [None, None])


if __name__ == "__main__":
    unittest.main()
