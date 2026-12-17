"""惰性下载：把 URL 列表下载到缓存目录，返回第一个成功文件的路径。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from ..logger import logger
from ..downloader.budget import DEFAULT_IMAGE_MAX_BYTES, MAX_IMAGE_PIXELS
from ..downloader.security import create_public_only_connector, safe_request


async def _download_one(url: str, cache_dir: Path, metadata: Dict[str, Any]) -> Optional[Path]:
    import aiohttp
    from PIL import Image
    from io import BytesIO
    import uuid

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

    try:
        timeout = aiohttp.ClientTimeout(total=20, connect=8)
        # [local patch] 卡片素材也走媒体下载的地址校验和资源上限。
        connector = create_public_only_connector(trusted_proxy_urls=[proxy] if proxy else [])
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with await safe_request(session, "GET", url, headers=headers, proxy=proxy) as resp:
                if resp.status != 200:
                    logger.debug(f"rika 下载失败: HTTP {resp.status}")
                    return None
                if (resp.content_length or 0) > DEFAULT_IMAGE_MAX_BYTES:
                    return None
                raw = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    if len(raw) + len(chunk) > DEFAULT_IMAGE_MAX_BYTES:
                        return None
                    raw.extend(chunk)
    except Exception as e:
        logger.debug(f"rika 下载失败: {type(e).__name__}")
        return None

    if not raw:
        return None
    try:
        with Image.open(BytesIO(raw)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                return None
            image.verify()
    except Exception as e:
        logger.debug(f"rika 响应非图片: {type(e).__name__}")
        return None
    out = cache_dir / f"rika_{uuid.uuid4().hex}.jpg"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        out.write_bytes(raw)
        return out
    except Exception as e:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        logger.debug(f"rika 保存失败: {e}")
        return None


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
