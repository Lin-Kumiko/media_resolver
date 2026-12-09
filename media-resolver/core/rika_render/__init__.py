"""rika 风格卡片渲染器（移植自 astrbot_plugin_rika_share，MIT）。"""
from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from ..logger import logger
from .adapter import build_parse_result
from .data import ParseResult
from .render import ShareCardRenderer

__all__ = ["ShareCardRenderer", "ParseResult", "build_parse_result", "render_card_rika"]


async def render_card_rika(
    metadata: Dict[str, Any],
    *,
    save_dir: str,
    custom_font: str = "",
    theme: str = "dark",
    layout: str = "standard",
    width: int = 800,
    cover_full_size: bool = False,
    show_play_button: bool = False,
    cache_key: Optional[str] = None,
) -> Optional[Path]:
    """用 rika 渲染器渲染卡片，成功返回 PNG 路径，失败返回 None。"""
    temp_tasks: list = []  # [local patch] rika temp cleanup
    try:
        save_path = Path(save_dir)
        save_path.mkdir(parents=True, exist_ok=True)

        metadata["_render_save_dir"] = str(save_path)
        result = build_parse_result(
            metadata, save_dir=save_path, temp_tasks=temp_tasks
        )
        if not (result.title or result.text or result.author):
            return None

        font_path = custom_font
        if not font_path or not Path(font_path).is_file():
            font_path = None
        renderer = ShareCardRenderer(
            cache_dir=save_path,
            enabled=True,
            width=width,
            theme=theme,
            layout=layout,
            font_path=font_path,
            cover_full_size=cover_full_size,
            show_play_button=show_play_button,
        )
        url_key = str(metadata.get("url") or "")
        parts = [url_key]
        _a = str(metadata.get("avatar_url") or "")
        if _a:
            parts.append("a:" + _a)
        _covers = metadata.get("video_cover_urls") or []
        if _covers:
            _c = _covers[0]
            parts.append("c:" + str(_c[0] if isinstance(_c, list) else _c))
        _images = metadata.get("image_urls") or []
        if _images:
            _i = _images[0]
            parts.append("i:" + str(_i[0] if isinstance(_i, list) else _i))
        key = cache_key or "|".join(parts)
        return await renderer.render(result, cache_key=key)
    except Exception as e:
        logger.warning(f"rika 卡片渲染失败: {metadata.get('url', '')}, 错误: {e}")
        return None
    finally:
        _discard_temp_downloads(temp_tasks)


def _discard_temp_downloads(temp_tasks: list) -> None:
    """[local patch] rika temp cleanup: 删除渲染用的头像/封面临时下载。

    卡片已画好（或放弃渲染）后这些文件不再使用；仍在下载的直接取消
    （下载协程写文件前没有 await，取消后不会再落盘）。
    """
    for path_task in temp_tasks:
        task = getattr(path_task, "_task", None)
        if task is None:
            continue
        if not task.done():
            task.cancel()
            continue
        if task.cancelled():
            continue
        if task.exception() is not None:
            continue
        try:
            Path(task.result()).unlink(missing_ok=True)
        except Exception as e:
            logger.debug(f"rika 临时文件删除失败: {e}")
