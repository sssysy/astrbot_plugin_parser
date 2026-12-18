"""Synthetic page fixtures exercising XHS parsing without HTTP or media I/O."""

import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from astrbot_plugin_parser.core.exception import ParseException
from astrbot_plugin_parser.core.parsers.xhs import XHSParser as Parser


URL = "https://www.xiaohongshu.com/explore/sample"
TEXT = 'undefined, new Set([]), "noteDetailMap": {"fake":123} \\ [ ]'


def response(state, url=URL):
    html = f"<script>window.__INITIAL_STATE__ =\n{state};\n</script>"
    page = SimpleNamespace(url=url, status=200, text=AsyncMock(return_value=html))
    return AsyncMock(__aenter__=AsyncMock(return_value=page))


def desktop(count):
    note = dict(
        noteId="sample",
        type="normal",
        title="undefined",
        desc=TEXT,
        user=dict(nickname="author", avatar="avatar"),
        imageList=[{"urlDefault": f"image/{i}"} for i in range(count)],
    )
    return json.dumps({"noteDetailMap": {"sample": {"note": note}}})


def mobile(note_id="sample"):
    note = dict(
        noteId=note_id,
        type="normal",
        title="title",
        desc=TEXT,
        user=dict(nickName="author", avatar="avatar"),
        time=1000,
        lastUpdateTime=2000,
        imageList=[dict(url="mobile")],
    )
    return json.dumps({"data": {"noteData": note}})


class XHSStateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.parser = object.__new__(Parser)
        self.parser._session = Mock(closed=False)
        self.parser.headers = {}
        self.parser.ios_headers = {}
        self.parser.create_author = Mock(return_value="author")
        self.parser.create_image_contents = lambda urls: urls
        self.match = re.search(
            r"(?P<query>(?P<xhs_id>sample)\?.+)", URL + "?share=test"
        )

    async def test_desktop_ignores_other_js_and_never_needs_login_fallback(self):
        for count in (3, 11):
            with self.subTest(count=count):
                state = (
                    '{"filters":new Map([]),"note":'
                    + desktop(count)
                    + ',"ids":new Set([])}'
                )
                self.parser.session.get = Mock(side_effect=[response(state)])
                result = await self.parser._parse_common(self.match)
                self.assertEqual(result.contents, [f"image/{i}" for i in range(count)])
                self.assertEqual(result.text, TEXT)
                self.assertEqual(result.title, "undefined")
                self.parser.session.get.assert_called_once()

    async def test_undefined_and_empty_sets_inside_note_leave_strings_untouched(self):
        data = desktop(1).replace(
            '"note": {', '"note": {"x":undefined,"y":new Set( [ ] ),'
        )
        self.parser.session.get.return_value = response('{"note":' + data + "}")
        result = await self.parser.parse_explore(URL, "sample")
        self.assertEqual(result.title, "undefined")
        self.assertEqual(result.text, TEXT)
        self.assertEqual(result.contents, ["image/0"])

    async def test_unrelated_notes_can_contain_non_json_values(self):
        data = desktop(1).replace('"sample":', '"other":new Map([]),"sample":')
        self.parser.session.get.return_value = response('{"note":' + data + "}")
        result = await self.parser.parse_explore(URL, "sample")
        self.assertEqual(result.contents, ["image/0"])

    async def test_missing_note_still_falls_back_to_mobile_without_matching_related_notes(
        self,
    ):
        state = (
            '{"other":{"noteData":' + mobile("other") + '},"noteData":' + mobile() + "}"
        )
        self.parser.session.get.side_effect = [
            response('{"related":{"note":' + desktop(2) + "}}"),
            response(state),
        ]
        result = await self.parser._parse_common(self.match)
        self.assertEqual(result.contents, ["mobile"])
        self.assertEqual(result.text, TEXT)
        self.assertEqual(self.parser.session.get.call_count, 2)

    async def test_mobile_mismatched_id_is_rejected(self):
        self.parser.session.get.return_value = response(
            '{"noteData":' + mobile("other") + "}"
        )
        with self.assertRaisesRegex(ParseException, "目标笔记"):
            await self.parser._parse_common(self.match)
        self.parser.create_author.assert_not_called()

    async def test_login_redirect_is_not_reported_as_deleted(self):
        self.parser.session.get.side_effect = [
            response("{}", "https://www.xiaohongshu.com/login"),
            response("{}", "https://www.xiaohongshu.com/website-login?from=fixture"),
        ]
        with self.assertRaisesRegex(ParseException, "^小红书要求登录后查看笔记$"):
            await self.parser._parse_common(self.match)

    async def test_json_strings_survive_even_on_a_single_line(self):
        html = '<script>window.__INITIAL_STATE__={"note":' + desktop(1) + "}</script>"
        page = SimpleNamespace(url=URL, status=200, text=AsyncMock(return_value=html))
        self.parser.session.get.return_value = AsyncMock(
            __aenter__=AsyncMock(return_value=page)
        )
        result = await self.parser.parse_explore(URL, "sample")
        self.assertEqual((result.title, result.text), ("undefined", TEXT))

    async def test_malformed_page_does_not_echo_content_or_evaluate_script(self):
        for html in (
            "<p>fixture</p>",
            '<script>window.__INITIAL_STATE__={"noteData":{"x":fixture()}}</script>',
            '<script>window.__INITIAL_STATE__={"noteData":{"x":"fixture"}}',
        ):
            with self.subTest(html=html):
                with self.assertRaisesRegex(ParseException, "^小红书") as caught:
                    page = SimpleNamespace(
                        url=URL, status=200, text=AsyncMock(return_value=html)
                    )
                    self.parser.session.get.return_value = AsyncMock(
                        __aenter__=AsyncMock(return_value=page)
                    )
                    await self.parser._parse_common(self.match)
                self.assertNotIn("fixture", str(caught.exception))
