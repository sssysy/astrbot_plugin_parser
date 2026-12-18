"""Exercise Pixiv's optional cover with synthetic media and no QQ or HTTP calls."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot_plugin_parser.core.data import FileContent
from astrbot_plugin_parser.core.exception import DownloadException, SizeLimitException
from astrbot_plugin_parser.core.parsers.pixiv import PixivParser
from astrbot_plugin_parser.core.render import Renderer
from astrbot_plugin_parser.core.sender import MessageSender
from PIL import Image


class PixivCoverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache = Path(tmp.name)
        parser = self.parser = object.__new__(PixivParser)
        parser.mycfg = SimpleNamespace(max_page=0, nsfw="send", use_proxy=False)
        parser.cfg = SimpleNamespace(
            parser=SimpleNamespace(pixiv=parser.mycfg),
            cache_dir=cache,
            emoji_cdn="https://example.invalid/",
            emoji_style="twemoji",
            single_heavy_render_card=False,
            forward_threshold=10,
        )
        self.body = {
            "title": "Fixture",
            "urls": {"regular": "https://example.invalid/cover"},
        }
        self.original = cache / "original.jpg"
        Image.new("RGB", (4, 4)).save(self.original)
        parser.api = SimpleNamespace(
            get_user_detail=AsyncMock(return_value={"name": "Author"}),
            get_pages=AsyncMock(
                return_value=[{"urls": {"original": "https://example.invalid/orig"}}]
            ),
        )
        parser.downloader = SimpleNamespace(
            download_img=AsyncMock(side_effect=[DownloadException(), self.original]),
            download_imgs_without_raise=AsyncMock(return_value=[self.original]),
        )

    async def test_failed_cover_still_delivers_card_and_original(self):
        result = await self.parser._handle_illust("123", self.body)
        self.assertEqual(result.contents, [])
        Renderer.load_resources()
        sender = MessageSender(self.parser.cfg, Renderer(self.parser.cfg))
        event = SimpleNamespace(chain_result=lambda chain: chain, send=AsyncMock())
        await sender.send_parse_result(event, result)
        self.assertEqual(event.send.await_count, 2)
        self.assertEqual(
            await result.send_groups[1].contents[0].get_path(), self.original
        )
        self.assertEqual(len(list(self.parser.cfg.cache_dir.glob("card_*.png"))), 1)

    async def test_failed_cover_keeps_novel_text(self):
        body = {"coverUrl": "https://example.invalid/cover", "content": "Chapter 1"}
        result = await self.parser._handle_novel_core("123", body)
        self.assertEqual(result.contents, [])
        path = await result.send_groups[1].contents[0].get_path()
        self.assertEqual(path.read_text(encoding="utf-8"), "Chapter 1")

    async def test_failed_cover_keeps_animation(self):
        self.parser.api.get_ugoira_meta_safe = AsyncMock(return_value={"frames": [{}]})
        path = self.parser.cfg.cache_dir / "fixture.gif"
        self.parser._build_gif = AsyncMock(return_value=path)
        result = await self.parser._handle_illust("123", dict(self.body, illustType=2))
        self.assertEqual(result.contents, [])
        self.assertEqual(await result.send_groups[1].contents[0].get_path(), path)

    async def test_failed_cover_never_previews_unblurred_page(self):
        self.parser.mycfg.nsfw = "blur"
        result = await self.parser._handle_illust("123", dict(self.body, xRestrict=1))
        self.assertEqual(result.contents, [])
        self.assertEqual(result.send_groups[0].contents, [])
        (media,) = result.send_groups[1].contents
        self.assertIsInstance(media, FileContent)
        self.assertEqual((await media.get_path()).suffix, ".pdf")

    async def test_failed_cover_does_not_bypass_manga_page_limit(self):
        self.parser.mycfg.max_page = 1
        result = await self.parser._handle_manga("123", dict(self.body, pageCount=2))
        self.parser.api.get_pages.assert_not_awaited()
        self.assertIn("超过最大页数", result.extra_info)

    async def test_limits_and_cancellation_still_propagate(self):
        for error in (SizeLimitException, asyncio.CancelledError):
            self.parser.downloader.download_img.side_effect = error
            with self.assertRaises(error):
                await self.parser._handle_illust("123", self.body)
        self.parser.api.get_pages.assert_not_awaited()
