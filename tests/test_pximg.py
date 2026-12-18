"""Synthetic Pixiv response streams. No HTTP calls."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import ClientPayloadError

from astrbot_plugin_parser.core.download import Downloader
from astrbot_plugin_parser.core.exception import DownloadException, SizeLimitException

URL = "https://i.pximg.net/fixture.jpg"
REFERER = {"Referer": "https://www.pixiv.net/"}
PROXY = "http://proxy.invalid"
DATA = b"abcdefgh"
ETAG = '"fixture"'


class Response:
    content_type = "image/jpeg"

    def __init__(self, body=DATA, status=200, *, fault=False, tag=ETAG):
        self.content = self
        self.status = status
        self.headers = {"ETag": tag}
        self.body = body
        self.content_length = len(body)
        self.fault = fault

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def iter_chunked(self, _):
        if self.fault:
            yield self.body[:2]
            raise ClientPayloadError("synthetic disconnect")
        yield self.body


def partial(start=2):
    reply = Response(DATA[start:], 206)
    reply.headers["Content-Range"] = f"bytes {start}-7/8"
    return reply


class PximgTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.dest = self.dir / "one.jpg"
        self.cfg = SimpleNamespace(
            cache_dir=self.dir,
            source_max_size=1,
            download_timeout=5,
            download_retry_times=2,
        )
        self.downloader = Downloader(self.cfg)
        await self.downloader.client.close()
        self.addAsyncCleanup(self.downloader.close)
        self.sent = []
        self.responses = []

        def get(url, *, headers, proxy, **kwargs):
            self.assertEqual(proxy, PROXY)
            self.assertEqual(headers["Referer"], REFERER["Referer"])
            self.sent.append(headers.copy())
            return self.responses.pop(0)

        self.downloader.client = SimpleNamespace(get=get, close=AsyncMock())
        delay = patch("astrbot_plugin_parser.core.pximg.sleep", new=AsyncMock())
        delay.start()
        self.addCleanup(delay.stop)

    def download(self, url=URL):
        return self.downloader.download_img(
            url, headers=REFERER, proxy=PROXY, img_name=self.dest.name
        )

    async def test_resume_and_serialize_writers(self):
        middle = partial()
        middle.fault = True
        self.responses = [Response(fault=True), middle, partial(4)]
        a, b = await asyncio.gather(self.download(), self.download())
        self.assertEqual(a, b)
        self.assertEqual(a.read_bytes(), DATA)
        self.assertEqual(
            [h.get("Range") for h in self.sent], [None, "bytes=2-", "bytes=4-"]
        )
        self.assertTrue(all(h.get("If-Range") == ETAG for h in self.sent[1:]))
        self.assertEqual(list(self.dir.iterdir()), [self.dest])
        self.assertNotIn("Range", REFERER)

    async def test_invalid_partial_response_restarts_from_scratch(self):
        bad_tag = partial()
        bad_tag.headers["ETag"] = '"changed"'
        wrong_length = partial()
        wrong_length.content_length += 1
        for reply in (partial(3), bad_tag, wrong_length, Response(status=416)):
            with self.subTest(reply=reply.status):
                self.dest.unlink(missing_ok=True)
                self.responses = [Response(fault=True), reply, Response(b"new")]
                self.assertEqual((await self.download()).read_bytes(), b"new")
                self.assertNotIn("Range", self.sent[-1])

    async def test_date_validator_requires_evidence_of_age(self):
        modified = "Sun, 30 Aug 2026 16:09:54 GMT"
        for date, resume in (
            ("Sun, 30 Aug 2026 16:10:54 GMT", True),
            (modified, False),
        ):
            with self.subTest(date=date):
                self.dest.unlink(missing_ok=True)
                self.responses = [
                    Response(fault=True),
                    partial() if resume else Response(),
                ]
                for reply in self.responses:
                    reply.headers.pop("ETag")
                    reply.headers.update({"Last-Modified": modified, "Date": date})
                self.assertEqual((await self.download()).read_bytes(), DATA)
                self.assertEqual(
                    self.sent[-1].get("If-Range"), modified if resume else None
                )

    async def test_new_full_response_truncates_old_bytes(self):
        for tag in (ETAG, 'W/"weak"'):
            with self.subTest(tag=tag):
                self.dest.unlink(missing_ok=True)
                self.responses = [Response(fault=True, tag=tag), Response(b"x")]
                self.assertEqual((await self.download()).read_bytes(), b"x")
                self.assertEqual("Range" in self.sent[-1], tag == ETAG)

    async def test_incomplete_or_unverifiable_response_is_not_cached(self):
        self.cfg.download_retry_times = 0
        short = Response()
        short.content_length += 1
        excess = Response()
        excess.content_length -= 1
        ambiguous = Response()
        ambiguous.content_length = None
        html = Response()
        html.content_type = "text/html"
        for reply in (partial(), short, excess, ambiguous, html, Response(status=302)):
            with self.subTest(reply=reply.status):
                self.dest.unlink(missing_ok=True)
                self.responses = [reply]
                with self.assertRaises(DownloadException):
                    await self.download()
                self.assertFalse(list(self.dir.iterdir()))

    async def test_size_limit_includes_the_entire_image_and_cache(self):
        self.downloader.max_size = 0
        self.responses = [Response()]
        with self.assertRaises(SizeLimitException):
            await self.download()
        self.assertFalse(list(self.dir.iterdir()))
        self.dest.write_bytes(DATA)
        with self.assertRaises(SizeLimitException):
            await self.download()
        self.assertEqual(self.dest.read_bytes(), DATA)

    async def test_cancel_or_timeout_removes_staging(self):
        started = asyncio.Event()

        class Hung(Response):
            async def iter_chunked(self, _):
                yield b"partial"
                started.set()
                await asyncio.Event().wait()

        self.responses = [Hung(), Hung()]
        task = self.download()
        await asyncio.wait_for(started.wait(), timeout=2)
        self.assertFalse(self.dest.exists())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.cfg.download_timeout = 0.05
        with self.assertRaises(DownloadException):
            await asyncio.wait_for(self.download(), timeout=2)
        self.assertFalse(list(self.dir.iterdir()))

    async def test_unrelated_host_keeps_normal_downloader(self):
        with patch.object(self.downloader, "streamd", new=AsyncMock()) as stream:
            await self.download("https://i.pximg.net.example.org/other.jpg")
            stream.assert_awaited_once()
