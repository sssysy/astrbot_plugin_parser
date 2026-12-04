"""Synthetic response, retry and cache checks for Bilibili media downloads."""

import asyncio
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ServerTimeoutError

from astrbot_plugin_parser.core import download
from astrbot_plugin_parser.core.parsers.bilibili import candidates

PRIMARY = "https://primary.example.invalid/media"
BACKUP = "https://backup.example.invalid/media"


class Response:
    def __init__(self, counts, *, length=None, status=200, content_range=None):
        self.status = status
        self.content_length = length
        self.headers = {} if content_range is None else {"Content-Range": content_range}
        self.body = counts

    @property
    def content(self):
        return self

    async def iter_chunked(self, chunk_size):
        async for chunk in self.body:
            yield chunk

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


async def output(*chunks):
    for chunk in chunks:
        yield chunk


class BilibiliSlowCDNTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = Path(folder.name)
        self.downloader = download.Downloader(
            SimpleNamespace(
                source_max_size=8,
                download_timeout=120,
                download_retry_times=2,
                cache_dir=self.cache,
            )
        )
        await self.downloader.client.close()
        self.downloader.client = SimpleNamespace(get=Mock(), close=AsyncMock())
        self.get = self.downloader.client.get
        self.addAsyncCleanup(self.downloader.close)
        progress = patch.object(
            self.downloader,
            "get_progress_bar",
            side_effect=lambda *args: nullcontext(SimpleNamespace(update=Mock())),
        )
        progress.start()
        self.addCleanup(progress.stop)
        self.now = 0
        clock = patch.object(download, "_monotonic", lambda: self.now, create=True)
        clock.start()
        self.addCleanup(clock.stop)

    async def fetch(self, *urls):
        return await candidates.download_candidates(
            self.downloader, urls, headers={}, proxy=None, file_name="video.mp4"
        )

    async def test_trickling_primary_gives_way_to_backup(self):
        async def trickle():
            for _ in range(4):
                self.now += 5
                yield b"x" * 512

        self.get.side_effect = [
            Response(trickle()),
            Response(output(b"complete backup"), length=15),
        ]
        path = await self.fetch(PRIMARY, BACKUP)
        self.assertEqual(path.read_bytes(), b"complete backup")
        calls = self.get.call_args_list
        self.assertEqual([call.args[0] for call in calls], [PRIMARY, BACKUP])
        self.assertEqual(calls[0].kwargs["timeout"].total, 120)
        self.assertEqual(calls[0].kwargs["timeout"].connect, 10)
        self.assertEqual(calls[0].kwargs["timeout"].sock_read, 10)
        self.assertNotIn("timeout", calls[1].kwargs)
        self.assertEqual(list(self.cache.iterdir()), [path])

    async def test_stalled_primary_gives_way_to_backup(self):
        async def stalled():
            yield b"partial"
            raise ServerTimeoutError("synthetic read stall")

        self.get.side_effect = [
            Response(stalled()),
            Response(output(b"complete"), length=8),
        ]
        path = await self.fetch(PRIMARY, BACKUP)
        self.assertEqual(path.read_bytes(), b"complete")
        self.assertEqual([call.args[0] for call in self.get.call_args_list], [PRIMARY, BACKUP])
        self.assertEqual(list(self.cache.iterdir()), [path])

    async def test_final_candidate_can_complete_a_slow_transfer(self):
        async def trickle():
            for _ in range(4):
                self.now += 5
                yield b"x"

        self.get.return_value = Response(trickle())
        path = await self.fetch(PRIMARY)
        self.assertEqual(path.read_bytes(), b"xxxx")
        self.assertNotIn("timeout", self.get.call_args.kwargs)

    async def test_healthy_transfer_completes_and_skips_backup(self):
        first_chunk = b"a" * (1024 * 1024)

        async def healthy():
            self.now += 15
            yield first_chunk
            self.now += 10
            yield b"b"

        self.get.return_value = Response(healthy(), length=len(first_chunk) + 1)
        path = await self.fetch(PRIMARY, BACKUP)
        self.assertEqual(path.read_bytes(), first_chunk + b"b")
        self.get.assert_called_once()

    async def test_cancelled_transfer_cannot_leave_a_cache_hit(self):
        partial_written = asyncio.Event()

        async def cancelled():
            yield b"partial"
            partial_written.set()
            await asyncio.Future()

        self.get.return_value = Response(cancelled())
        waiting = asyncio.create_task(self.fetch(PRIMARY, BACKUP))
        try:
            await asyncio.wait_for(partial_written.wait(), timeout=2)
            self.assertFalse((self.cache / "video.mp4").exists())
        finally:
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
        self.get.assert_called_once()
        self.assertFalse(list(self.cache.iterdir()))

    async def test_partial_range_is_rejected_before_cache_publish(self):
        self.get.side_effect = [
            Response(output(b"part"), length=4, status=206, content_range="bytes 0-3/8"),
            Response(output(b"complete"), length=8, status=206, content_range="bytes 0-7/8"),
        ]
        path = await self.fetch(PRIMARY, BACKUP)
        self.assertEqual(path.read_bytes(), b"complete")
        self.assertEqual(self.get.call_count, 2)

    async def test_ordinary_download_keeps_existing_timeout(self):
        self.get.return_value = Response(output(b"complete"), length=8)
        await self.downloader.streamd(PRIMARY)
        self.assertNotIn("timeout", self.get.call_args.kwargs)

    async def test_simultaneous_stream_reuses_only_complete_cache(self):
        reached_partial = asyncio.Event()
        release = asyncio.Event()

        async def streaming():
            yield b"partial"
            reached_partial.set()
            await release.wait()
            yield b" completed"

        self.get.return_value = Response(streaming(), length=17)
        first = asyncio.create_task(self.fetch(PRIMARY))
        second = None
        try:
            await asyncio.wait_for(reached_partial.wait(), timeout=2)
            second = asyncio.create_task(self.fetch(PRIMARY))
            await asyncio.sleep(0)
            self.assertFalse((self.cache / "video.mp4").exists())
        finally:
            release.set()
            if second is not None:
                finished = await asyncio.gather(first, second)
            else:
                await first
        self.assertEqual([path.read_bytes() for path in finished], [b"partial completed"] * 2)
        self.get.assert_called_once()

    async def test_parallel_merges_share_complete_cache(self):
        destination = self.cache / "merged.mp4"
        began_merge = asyncio.Event()
        release = asyncio.Event()

        async def merge(v_path, a_path, output_path):
            output_path.write_bytes(b"partial")
            began_merge.set()
            await release.wait()
            output_path.write_bytes(b"complete")

        async def merge_media():
            return await candidates.download_av_candidates(
                self.downloader, (PRIMARY,), (BACKUP,), output_path=destination,
                headers={}, proxy=None,
            )

        with patch.object(candidates, "download_candidates", AsyncMock()), patch.object(
            candidates, "merge_av", AsyncMock(side_effect=merge)
        ) as merger:
            first = asyncio.create_task(merge_media())
            second = None
            try:
                await asyncio.wait_for(began_merge.wait(), timeout=2)
                second = asyncio.create_task(merge_media())
                await asyncio.sleep(0)
                self.assertFalse(destination.exists())
            finally:
                release.set()
                if second is not None:
                    results = await asyncio.gather(first, second)
                else:
                    await first
        self.assertEqual(results, [destination, destination])
        self.assertEqual(destination.read_bytes(), b"complete")
        merger.assert_awaited_once()
