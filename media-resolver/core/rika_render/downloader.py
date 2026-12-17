"""惰性下载：把 URL 列表下载到缓存目录，返回第一个成功文件的路径。"""
from __future__ import annotations

import asyncio
import hashlib
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import aiohttp
from PIL import Image

from ..logger import logger
from ..downloader.budget import DEFAULT_IMAGE_MAX_BYTES, MAX_IMAGE_PIXELS
from ..downloader.security import create_public_only_connector, safe_request


# 插件实例拥有会话，ContextVar 让卡片的子任务继承同一个池，不把运行时对象放入元数据。
_current: ContextVar[CardResources | None] = ContextVar("card_resources", default=None)


def _new_session(proxy):
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20, connect=8),
        connector=create_public_only_connector(trusted_proxy_urls=[proxy] if proxy else []),
    )


class CardResources:
    """[local patch] 跨消息限制渲染数量，按代理和请求头隔离闲置连接。"""

    def __init__(self):
        self._slots = asyncio.Semaphore(2)
        self._idle: list[tuple[bytes, aiohttp.ClientSession]] = []
        self._closed = False

    @asynccontextmanager
    async def render_slot(self):
        async with self._slots:
            token = _current.set(self)
            try:
                yield
            finally:
                _current.reset(token)

    @asynccontextmanager
    async def session(self, proxy, headers):
        # 一个请求独占一个会话，保留原有跳转行为。归还时清空服务端设置的 Cookie。
        # 用指纹索引，闲置池不保留请求头明文。
        key = hashlib.sha256(repr((proxy, sorted(headers.items()))).encode()).digest()
        for index, (identity, session) in enumerate(self._idle):
            if identity == key:
                self._idle.pop(index)
                break
        else:
            session = _new_session(proxy)
        try:
            yield session
        finally:
            session.cookie_jar.clear()
            if self._closed or session.closed:
                await session.close()
            else:
                self._idle.append((key, session))
                if len(self._idle) > 6:
                    await self._idle.pop(0)[1].close()

    async def close(self):
        self._closed = True
        sessions, self._idle = self._idle, []
        await asyncio.gather(*(session.close() for _, session in sessions))


async def _finish_io(func, *args):
    # 取消等待不会停止磁盘线程，先等它退出再关闭句柄、清理临时文件。
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def _verify(path: Path):
    with Image.open(path) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise ValueError("卡片图片超过像素上限")
        image.verify()


async def _download_one(url: str, cache_dir: Path, metadata: Dict[str, Any]) -> Optional[Path]:
    if url.startswith("//"):
        url = "https:" + url
    source_url = str(metadata.get("url") or "").strip()
    try:
        parsed_source = urlparse(source_url)
        referer = (
            f"{parsed_source.scheme}://{parsed_source.netloc}/"
            if parsed_source.scheme and parsed_source.netloc
            else "https://www.bilibili.com/"
        )
    except Exception:
        referer = "https://www.bilibili.com/"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/120.0 Safari/537.36",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Referer": referer,
    }
    image_headers = metadata.get("image_headers") or {}
    if isinstance(image_headers, dict):
        headers.update({k: str(v) for k, v in image_headers.items()})

    proxy = None
    if metadata.get("use_image_proxy") and metadata.get("proxy_url"):
        proxy = metadata["proxy_url"]

    out = cache_dir / f"rika_{uuid.uuid4().hex}.jpg"
    created = False
    complete = False
    try:
        pool = _current.get()
        async with (pool.session(proxy, headers) if pool else _new_session(proxy)) as session:
            async with await safe_request(session, "GET", url, headers=headers, proxy=proxy) as resp:
                if resp.status != 200 or (resp.content_length or 0) > DEFAULT_IMAGE_MAX_BYTES:
                    return None
                # 合并小网络块，避免每次都切线程。内存占用不随文件大小增长。
                total = 0
                buffer = bytearray()
                cache_dir.mkdir(parents=True, exist_ok=True)
                with out.open("xb") as target:
                    created = True
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        total += len(chunk)
                        if total > DEFAULT_IMAGE_MAX_BYTES:
                            return None
                        buffer.extend(chunk)
                        if len(buffer) >= 512 * 1024:
                            await _finish_io(target.write, buffer)
                            buffer.clear()
                    if buffer:
                        await _finish_io(target.write, buffer)
        if not total:
            return None
        await _finish_io(_verify, out)
        complete = True
        return out
    except Exception as exc:
        logger.debug(f"rika 素材下载或校验失败: {type(exc).__name__}")
        return None
    finally:
        if created and not complete:
            try:
                out.unlink(missing_ok=True)
            except OSError:
                pass


async def download_first_to_cache(
    urls: List[str],
    *,
    cache_dir: Path,
    metadata: Dict[str, Any],
    kind: str = "image",
) -> Path:
    """依次尝试下载，返回第一个成功的本地路径；全部失败抛异常。"""
    for url in urls:
        path = await _download_one(url, cache_dir, metadata)
        if path is not None:
            logger.debug(f"rika {kind} 下载成功")
            return path
    raise RuntimeError(f"rika {kind} 下载失败")
