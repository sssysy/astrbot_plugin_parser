import json
import re
from typing import Any, ClassVar
from urllib.parse import urlsplit

from msgspec import Struct, convert, field

from astrbot.api import logger

from ..config import PluginConfig
from ..cookie import CookieJar
from ..download import Downloader
from .base import BaseParser, ParseException, Platform, handle


class XHSParser(BaseParser):
    # 平台信息
    platform: ClassVar[Platform] = Platform(name="xhs", display_name="小红书")

    def __init__(self, config: PluginConfig, downloader: Downloader):
        super().__init__(config, downloader)
        self.mycfg = config.parser.xhs
        self.cookies = self.mycfg.cookies
        self.headers.update(
            {
                "accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                    "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
                )
            }
        )
        self.ios_headers.update(
            {
                "origin": "https://www.xiaohongshu.com",
                "x-requested-with": "XMLHttpRequest",
                "sec-fetch-site": "same-origin",
                "sec-fetch-mode": "cors",
                "sec-fetch-dest": "empty",
            }
        )
        self.cookiejar = CookieJar(config, self.mycfg, domain="xiaohongshu.com")
        if self.cookiejar.cookies_str:
            self.headers["cookie"] = self.cookiejar.cookies_str
            self.ios_headers["cookie"] = self.cookiejar.cookies_str

    @handle("xhslink.com", r"xhslink\.com/[A-Za-z0-9._?%&+=/#@-]+")
    @handle("xhslink.cn", r"xhslink\.cn/[A-Za-z0-9._?%&+=/#@-]+")
    async def _parse_short_link(self, searched: re.Match[str]):
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url, self.ios_headers)

    @handle(
        "xiaohongshu.com",
        r"(explore|discovery/item)/(?P<query>(?P<xhs_id>[0-9a-zA-Z]+)\?[A-Za-z0-9._%&+=/#@-]+)",
    )
    async def _parse_common(self, searched: re.Match[str]):
        xhs_domain = "https://www.xiaohongshu.com"
        query, xhs_id = searched.group("query", "xhs_id")

        try:
            return await self.parse_explore(f"{xhs_domain}/explore/{query}", xhs_id)
        except Exception as e:
            logger.warning(
                f"parse_explore failed ({type(e).__name__}), fallback to parse_discovery"
            )
            return await self.parse_discovery(
                f"{xhs_domain}/discovery/item/{query}", xhs_id
            )

    async def parse_explore(self, url: str, xhs_id: str):
        async with self.session.get(url, headers=self.headers) as resp:
            html = await resp.text()
            note_data = self._state_field(
                html, str(resp.url), ("note", "noteDetailMap", xhs_id, "note")
            )

        if not note_data or note_data.get("noteId", xhs_id) != xhs_id:
            raise ParseException("小红书页面未返回目标笔记")

        class Image(Struct):
            urlDefault: str

        class User(Struct):
            nickname: str
            avatar: str

        class NoteDetail(Struct):
            type: str
            title: str
            desc: str
            user: User
            imageList: list[Image] = field(default_factory=list)
            video: Video | None = None

            @property
            def nickname(self) -> str:
                return self.user.nickname

            @property
            def avatar_url(self) -> str:
                return self.user.avatar

            @property
            def image_urls(self) -> list[str]:
                return [item.urlDefault for item in self.imageList]

            @property
            def video_url(self) -> str | None:
                if self.type != "video" or not self.video:
                    return None
                return self.video.video_url

        note_detail = convert(note_data, type=NoteDetail)

        contents = []
        # 添加视频内容
        if video_url := note_detail.video_url:
            # 使用第一张图片作为封面
            cover_url = note_detail.image_urls[0] if note_detail.image_urls else None
            contents.append(self.create_video_content(video_url, cover_url))

        # 添加图片内容
        elif image_urls := note_detail.image_urls:
            contents.extend(self.create_image_contents(image_urls))

        # 构建作者
        author = self.create_author(note_detail.nickname, note_detail.avatar_url)

        return self.result(
            title=note_detail.title,
            text=note_detail.desc,
            author=author,
            contents=contents,
        )

    async def parse_discovery(self, url: str, xhs_id: str | None = None):
        if xhs_id is None:
            xhs_id = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
        async with self.session.get(
            url,
            headers=self.ios_headers,
            allow_redirects=True,
        ) as resp:
            html = await resp.text()
            page = self._state_field(html, str(resp.url), ("noteData",))

        preload_data = page.get("normalNotePreloadData", {})
        data = page.get("data")
        note_data = data.get("noteData") if isinstance(data, dict) else None
        if not isinstance(note_data, dict) or not note_data:
            raise ParseException("小红书页面未返回目标笔记")
        if note_data.get("noteId", xhs_id) != xhs_id:
            raise ParseException("小红书页面未返回目标笔记")

        class Image(Struct):
            url: str
            urlSizeLarge: str | None = None

        class User(Struct):
            nickName: str
            avatar: str

        class NoteData(Struct):
            type: str
            title: str
            desc: str
            user: User
            time: int
            lastUpdateTime: int
            imageList: list[Image] = []  # 有水印
            video: Video | None = None

            @property
            def image_urls(self) -> list[str]:
                return [item.url for item in self.imageList]

            @property
            def video_url(self) -> str | None:
                if self.type != "video" or not self.video:
                    return None
                return self.video.video_url

        class NormalNotePreloadData(Struct):
            title: str
            desc: str
            imagesList: list[Image] = []  # 无水印, 但只有一只，用于视频封面

            @property
            def image_urls(self) -> list[str]:
                return [item.urlSizeLarge or item.url for item in self.imagesList]

        note_data = convert(note_data, type=NoteData)

        contents = []
        if video_url := note_data.video_url:
            if preload_data:
                preload_data = convert(preload_data, type=NormalNotePreloadData)
                img_urls = preload_data.image_urls
            else:
                img_urls = note_data.image_urls
            contents.append(self.create_video_content(video_url, img_urls[0]))
        elif img_urls := note_data.image_urls:
            contents.extend(self.create_image_contents(img_urls))

        return self.result(
            title=note_data.title,
            author=self.create_author(note_data.user.nickName, note_data.user.avatar),
            contents=contents,
            text=note_data.desc,
            timestamp=note_data.time // 1000,
        )

    @staticmethod
    def _state_field(html: str, url: str, path: tuple[str, ...]) -> dict[str, Any]:
        """只读取笔记所在对象，忽略其他模块中的 JavaScript 表达式。"""
        if urlsplit(url).path.rstrip("/") in ("/login", "/website-login"):
            raise ParseException("小红书要求登录后查看笔记")

        start = re.search(r"window\.__INITIAL_STATE__\s*=", html)
        end = html.find("</script>", start.end()) if start else -1
        if not start or end < 0:
            raise ParseException("小红书页面缺少笔记数据")

        state = html[start.end() : end]
        # 跟踪对象层级，完整跳过字符串，避免把描述或推荐列表当成当前笔记。
        stack = []
        key = ""
        for token in _STATE_TOKEN.finditer(state):
            value = token[0]
            if token["key"]:
                key = value[1 : value.rfind('"')]
            elif value in ("}", "]"):
                if not stack:
                    break
                stack.pop()
                if not stack:
                    break
            elif value in ("{", "["):
                stack.append(key)
                key = ""
                if value == "{" and stack == ["", *path]:
                    return _decode_object(state, token.start())
        raise ParseException("小红书页面未返回目标笔记数据")


_STRING = r'"[^"\\]*(?:\\.[^"\\]*)*"'
_STATE_TOKEN = re.compile(_STRING + r"(?P<key>\s*:)?|[{}\[\]]")
_JS_LITERAL = re.compile(
    _STRING + r"|\bundefined\b|\bnew\s+Set\s*\(\s*(?:\[\s*\]\s*)?\)"
)


def _decode_object(state: str, offset: int) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    try:
        # raw_decode 在目标对象末尾停止，不要求剩余页面状态是合法 JSON。
        return decoder.raw_decode(state, offset)[0]
    except (ValueError, RecursionError):
        pass

    # 仅处理目标对象内部常见的 JS 字面量，保留正文、标题和 URL 内的同名文本。
    def normalize(match: re.Match[str]) -> str:
        if match[0].startswith('"'):
            return match[0]
        return "null" if match[0] == "undefined" else "[]"

    try:
        return decoder.raw_decode(_JS_LITERAL.sub(normalize, state[offset:]))[0]
    except (ValueError, RecursionError):
        raise ParseException("小红书笔记数据格式无法解析") from None


class Stream(Struct):
    h264: list[dict[str, Any]] | None = None
    h265: list[dict[str, Any]] | None = None
    av1: list[dict[str, Any]] | None = None
    h266: list[dict[str, Any]] | None = None


class Media(Struct):
    stream: Stream


class Video(Struct):
    media: Media

    @property
    def video_url(self) -> str | None:
        stream = self.media.stream

        # h264 有水印，h265 无水印
        if stream.h265:
            return stream.h265[0]["masterUrl"]
        elif stream.h264:
            return stream.h264[0]["masterUrl"]
        elif stream.av1:
            return stream.av1[0]["masterUrl"]
        elif stream.h266:
            return stream.h266[0]["masterUrl"]
        return None
