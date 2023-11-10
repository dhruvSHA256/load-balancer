"""Verify the generator rejects bad responses and does not hide failed latency."""
import asyncio
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path
import tempfile

from loadtest.run import exchange, measure, payload, percentiles, run


class Writer:
    def write(self, data):
        pass

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


class HarnessTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_results_are_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory, "results.json")
            marker.write_text("preserved baseline")
            with self.assertRaises(FileExistsError):
                await run(SimpleNamespace(output=directory))
            self.assertEqual(marker.read_text(), "preserved baseline")

    async def response(self, body, size=1024, length=None, status=b"200 OK"):
        reader = asyncio.StreamReader()
        length = len(body) if length is None else length
        reader.feed_data(b"HTTP/1.1 " + status + f"\r\nContent-Length: {length}\r\nX-Backend: 1\r\n\r\n".encode() + body)
        reader.feed_eof()

        async def connect(*args):
            return reader, Writer()

        with patch("loadtest.run.asyncio.open_connection", connect), patch("loadtest.run.uuid.uuid4", return_value=SimpleNamespace(hex="a" * 32)):
            return await exchange(1, size, .1)

    async def test_valid_binary_response_and_large_body(self):
        for size in (1, 1024, 262144):
            result = await self.response(payload("a" * 32, size)[:size], size)
            self.assertIsNone(result["error"])
            self.assertEqual(result["backend"], "1")

    async def test_other_clients_body_is_rejected(self):
        result = await self.response(payload("b" * 32, 1024)[:1024])
        self.assertEqual(result["error"], "payload_mismatch")

    async def test_truncated_body_is_rejected(self):
        result = await self.response(b"short", length=1024)
        self.assertEqual(result["error"], "incomplete_response")

    async def test_oversized_body_is_rejected(self):
        result = await self.response(b"", length=100000000)
        self.assertEqual(result["error"], "unexpected_length")

    async def test_http_error_is_rejected(self):
        result = await self.response(b"", status=b"503 Unavailable")
        self.assertEqual(result["error"], "http_status")

    async def test_body_received_instead_of_header_is_counted(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b"x" * 70000)
        reader.feed_eof()

        async def connect(*args):
            return reader, Writer()

        with patch("loadtest.run.asyncio.open_connection", connect):
            result = await exchange(1, 262144, .1)
        self.assertEqual(result["error"], "malformed_response_header")

    async def test_connection_timeout_is_bounded(self):
        async def stalled(*args):
            await asyncio.sleep(10)

        with patch("loadtest.run.asyncio.open_connection", stalled):
            result = await exchange(1, 1024, .01)
        self.assertEqual(result["error"], "timeout")
        self.assertLess(result["latency_ms"], 1000)

    async def test_metrics_include_failure_and_drain(self):
        calls = 0

        async def synthetic(*args):
            nonlocal calls
            calls += 1
            await asyncio.sleep(.02)
            return {"latency_ms": 20, "ttfb_ms": 1, "error": None if calls == 1 else "timeout", "backend": "1"}

        with patch("loadtest.run.exchange", synthetic), patch("loadtest.run.process_stats", return_value=None):
            result = await measure(1, 1, .03, 1, 1024, 1)
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["successful"], 1)
        self.assertEqual(result["error_percent"], 50)
        self.assertGreaterEqual(result["elapsed_including_drain_seconds"], .04)
        self.assertLessEqual(result["successful_rps"], 25)

    def test_nearest_rank_percentiles_and_empty_samples(self):
        self.assertEqual(percentiles(list(range(1, 101)))["p99"], 99)
        self.assertIsNone(percentiles([])["p50"])


if __name__ == "__main__":
    unittest.main()
