"""Resume interrupted Pixiv images without exposing unfinished cache files."""

import asyncio
from asyncio import sleep
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from weakref import WeakValueDictionary

import aiofiles
from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout

from astrbot.api import logger

from .exception import DownloadException, SizeLimitException, ZeroSizeException
from .utils import safe_unlink

_IO_TIMEOUT = ClientTimeout(total=None, connect=12, sock_read=10)


def _validator(response: ClientResponse) -> str | None:
    etag = response.headers.get("ETag", "")
    if len(etag) >= 2 and etag.startswith('"') and etag.endswith('"'):
        return etag
    if etag:
        return None
    # Only use a date for If-Range when it qualifies as a strong validator.
    modified = response.headers.get("Last-Modified")
    date = response.headers.get("Date")
    if not modified or not date:
        return None
    try:
        age = parsedate_to_datetime(date) - parsedate_to_datetime(modified)
    except (TypeError, ValueError, OverflowError):
        return None
    return modified if age.total_seconds() >= 60 else None


class PximgDownloader:
    def __init__(self):
        self._locks: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()
        self._files = asyncio.Semaphore(3)

    @staticmethod
    def supports(url: str) -> bool:
        parts = urlsplit(url)
        return parts.scheme == "https" and (parts.hostname or "").endswith(".pximg.net")

    async def download(
        self,
        client: ClientSession,
        url: str,
        path: Path,
        headers: dict[str, str],
        proxy: str | None,
        *,
        max_bytes: int,
        retries: int,
        timeout: float,
    ) -> Path:
        lock = self._locks.setdefault(path, asyncio.Lock())
        async with lock:
            tmp = None
            try:
                if path.is_file():
                    size = path.stat().st_size
                    if size > max_bytes:
                        raise SizeLimitException
                    if size:
                        return path
                async with self._files:
                    tmp = path.with_name(f".{path.name}.{uuid4().hex}.part")
                    await asyncio.wait_for(
                        _fetch(client, url, tmp, headers, proxy, max_bytes, retries),
                        timeout=timeout or None,
                    )
                    tmp.replace(path)
                    tmp = None
                    return path
            except (ClientError, asyncio.TimeoutError, OSError) as exc:
                logger.warning(f"Pixiv 下载失败 ({type(exc).__name__})")
                raise DownloadException("Pixiv 媒体下载失败") from None
            finally:
                if tmp is not None:
                    await safe_unlink(tmp)


async def _fetch(
    client: ClientSession,
    url: str,
    tmp: Path,
    headers: dict[str, str],
    proxy: str | None,
    max_bytes: int,
    retries: int,
) -> None:
    base = {
        k: v
        for k, v in headers.items()
        if k.lower() not in {"range", "if-range", "accept-encoding"}
    }
    base["Accept-Encoding"] = "identity"
    pos = 0
    size = validator = None
    for attempt in range(max(0, retries) + 1):
        request = base.copy()
        if pos and validator:
            request.update({"Range": f"bytes={pos}-", "If-Range": validator})
        try:
            async with client.get(
                url,
                headers=request,
                proxy=proxy,
                allow_redirects=False,
                timeout=_IO_TIMEOUT,
            ) as response:
                if (
                    response.headers.get("Content-Encoding", "identity") != "identity"
                    or response.content_type.startswith("text/")
                    or response.content_type == "application/json"
                ):
                    raise ClientError("Unexpected Pixiv payload")
                if response.status == 200:
                    # Includes If-Range returning a new representation. Discard old bytes.
                    pos = 0
                    size = response.content_length
                    validator = _validator(response)
                    chunked = (
                        response.headers.get("Transfer-Encoding", "").lower()
                        == "chunked"
                    )
                    if "Content-Range" in response.headers or (
                        size is None and not chunked
                    ):
                        raise ClientError("Unverifiable Pixiv response")
                    if size is not None and size > max_bytes:
                        raise SizeLimitException
                elif not (
                    response.status == 206
                    and pos
                    and validator
                    and size is not None
                    and response.headers.get("Content-Range")
                    == f"bytes {pos}-{size - 1}/{size}"
                    and response.content_length in (None, size - pos)
                    and _validator(response) == validator
                ):
                    pos = 0
                    raise ClientError("Invalid Pixiv response or range")

                async with aiofiles.open(tmp, "ab" if pos else "wb") as out:
                    async for block in response.content.iter_chunked(64 * 1024):
                        if pos + len(block) > max_bytes:
                            raise SizeLimitException
                        if size is not None and pos + len(block) > size:
                            pos = 0
                            raise ClientError("Excess Pixiv data")
                        if await out.write(block) != len(block):
                            raise DownloadException("Pixiv 临时文件写入不完整")
                        pos += len(block)
                if not pos:
                    raise ZeroSizeException
                if (size is not None and pos != size) or tmp.stat().st_size != pos:
                    raise ClientError("Incomplete Pixiv response")
                return
        except (ClientError, asyncio.TimeoutError):
            if attempt >= retries:
                raise
            if not validator or size is None or pos == size:
                pos = 0
            await sleep(1 + attempt)
