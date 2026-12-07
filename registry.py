"""解析登记表：把每次解析的标题/简介/链接和媒体文件登记下来，供桥接按需查看。

只由 plugins/media_parser/__init__.py 调用，不改 media-resolver/ 本体。
登记失败只记日志，绝不影响解析与发送。

目录（默认 /opt/qqbot/media-registry，可用环境变量 MEDIA_REGISTRY_DIR 改）：
  entries/pm_<8hex>.json   一条解析记录（文字保留 24 小时）
  files/pm_<8hex>/*        视频/图片的硬链接（保留 1 小时，总量封顶）

为什么用硬链接：解析器发送完立刻删除自己的缓存文件；硬链接让文件在原路径被删后仍保留，
且零拷贝（与解析缓存同在一个文件系统）。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import threading
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

try:  # NoneBot 环境用 loguru；单测环境退回标准库
    from nonebot import logger as log
except Exception:  # pragma: no cover
    import logging

    log = logging.getLogger("media_registry")

REGISTRY_DIR = Path(os.environ.get("MEDIA_REGISTRY_DIR", "/opt/qqbot/media-registry"))
TEXT_TTL = int(os.environ.get("MEDIA_REGISTRY_TEXT_TTL", "86400"))
FILE_TTL = int(os.environ.get("MEDIA_REGISTRY_FILE_TTL", "3600"))
MAX_TOTAL_BYTES = int(os.environ.get("MEDIA_REGISTRY_MAX_BYTES", str(2 * 1024**3)))
MAX_COPY_BYTES = 100 * 1024 * 1024  # 硬链接失败（跨文件系统）时回退复制的上限
PRUNE_INTERVAL = 600

REF_RE = re.compile(r"^pm_[0-9a-f]{8}$")
SEND_APIS = frozenset({
    "send_msg", "send_group_msg", "send_private_msg",
    "send_group_forward_msg", "send_private_forward_msg", "send_forward_msg",
})
HEADER_WHITELIST = ("referer", "origin", "user-agent")

_lock = threading.RLock()
_enabled = False


@dataclass
class ParseContext:
    key: str  # group:群号 / private:QQ号
    source_message_id: str  # 触发解析的那条消息（用户引用原链接/卡片时命中）
    refs: list[str] = field(default_factory=list)
    sent_ids: list[str] = field(default_factory=list)


_ctx: ContextVar[Optional[ParseContext]] = ContextVar("media_registry_ctx", default=None)


# ── 路径与读写 ─────────────────────────────────────────────


def _entries_dir() -> Path:
    return REGISTRY_DIR / "entries"


def _files_dir() -> Path:
    return REGISTRY_DIR / "files"


def _entry_path(ref: str) -> Path:
    return _entries_dir() / f"{ref}.json"


def _ensure_dirs() -> None:
    for sub in (_entries_dir(), _files_dir()):
        sub.mkdir(parents=True, exist_ok=True)
        os.chmod(sub, 0o750)


def _read_entry(ref: str) -> Optional[dict]:
    try:
        return json.loads(_entry_path(ref).read_text("utf-8"))
    except Exception:
        return None


def _write_entry(entry: dict) -> None:
    path = _entry_path(entry["ref"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entry, ensure_ascii=False), "utf-8")
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)


def _clip(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _urls(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        v = value.strip()
        if v.lower().startswith(("http://", "https://")):
            out.append(v)
    elif isinstance(value, (list, tuple)):
        for item in value:
            out.extend(_urls(item))
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(_urls(item))
    return out


# ── 解析上下文（每条消息一个，contextvar 在子任务里自动继承）──────────────


def begin(event: Any) -> Optional[Token]:
    if not _enabled:
        return None
    try:
        group_id = getattr(event, "group_id", None)
        key = f"group:{group_id}" if group_id else f"private:{getattr(event, 'user_id', '')}"
        ctx = ParseContext(key=key, source_message_id=str(getattr(event, "message_id", "") or ""))
        return _ctx.set(ctx)
    except Exception:
        log.exception("[media_registry] begin 失败")
        return None


def end(token: Optional[Token]) -> None:
    if token is not None:
        try:
            _ctx.reset(token)
        except Exception:
            pass


# ── 登记 ──────────────────────────────────────────────────


def register_metadata(metadata_list: Any) -> None:
    ctx = _ctx.get()
    if not _enabled or ctx is None or not isinstance(metadata_list, list):
        return
    now = int(time.time())
    for md in metadata_list:
        try:
            if not isinstance(md, dict) or md.get("error") or md.get("_skip_card"):
                continue
            title = _clip(md.get("title"), 120)
            if "r-18" in title.lower():
                continue
            if not (title or md.get("desc") or md.get("video_urls") or md.get("image_urls")):
                continue
            headers = md.get("video_headers") or md.get("image_headers") or {}
            keep_headers = {}
            if isinstance(headers, dict):
                keep_headers = {
                    str(k): str(v)[:300]
                    for k, v in headers.items()
                    if str(k).lower() in HEADER_WHITELIST and isinstance(v, str)
                }
            duration_ms = md.get("timelength_ms")
            try:
                duration = int(float(duration_ms) / 1000) if duration_ms else None
            except (TypeError, ValueError):
                duration = None
            ref = "pm_" + secrets.token_hex(4)
            entry = {
                "ref": ref,
                "key": ctx.key,
                "createdAt": now,
                "expiresAt": now + TEXT_TTL,
                "sourceMessageId": ctx.source_message_id,
                "sentMessageIds": [],
                "platform": _clip(md.get("platform") or md.get("parser_name"), 40),
                "title": title,
                "author": _clip(md.get("author"), 60),
                "desc": _clip(md.get("desc"), 500),
                "url": _clip(md.get("url") or md.get("source_url"), 500),
                "publishedAt": _clip(md.get("timestamp"), 40),
                "durationSec": duration,
                "videoCount": len(md.get("video_urls") or []),
                "imageCount": len(md.get("image_urls") or []),
                "coverUrls": _urls(md.get("video_cover_urls"))[:3],
                "imageUrls": _urls(md.get("image_urls"))[:6],
                "headers": keep_headers,
                "files": {"video": [], "images": []},
                "filesExpireAt": 0,
            }
            with _lock:
                _write_entry(entry)
            md["_registry_ref"] = ref
            ctx.refs.append(ref)
            log.info(f"[media_registry] 登记 {ref} {entry['platform']} 《{title[:30]}》")
        except Exception:
            log.exception("[media_registry] 登记失败（已忽略）")


def capture_files(md: Any) -> None:
    """process_metadata 返回后调用：把本地视频/图片硬链接进登记目录。"""
    if not _enabled or not isinstance(md, dict):
        return
    ref = md.get("_registry_ref")
    if not isinstance(ref, str) or not REF_RE.match(ref):
        return
    paths = md.get("file_paths") or []
    video_count = len(md.get("video_urls") or [])
    try:
        with _lock:
            entry = _read_entry(ref)
            if entry is None:
                return
            files = entry.setdefault("files", {"video": [], "images": []})
            dest_dir = _files_dir() / ref
            added = 0
            for idx, raw in enumerate(paths):
                if not raw:
                    continue
                src = Path(str(raw))
                if not src.is_file():
                    continue
                kind = "video" if idx < video_count else "image"
                name = f"{kind}_{idx}{src.suffix.lower()[:8]}"
                dest = dest_dir / name
                rel = f"{ref}/{name}"
                bucket = files["video"] if kind == "video" else files["images"]
                if dest.exists():
                    if rel not in bucket:
                        bucket.append(rel)
                    continue
                dest_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(dest_dir, 0o750)
                try:
                    os.link(src, dest)
                except OSError:
                    if src.stat().st_size > MAX_COPY_BYTES:
                        continue
                    shutil.copy2(src, dest)
                os.chmod(dest, 0o640)
                bucket.append(rel)
                added += 1
            if added or files["video"] or files["images"]:
                entry["filesExpireAt"] = int(time.time()) + FILE_TTL
            _write_entry(entry)
        if added:
            log.info(f"[media_registry] {ref} 保留 {added} 个媒体文件（{FILE_TTL // 60} 分钟）")
    except Exception:
        log.exception("[media_registry] 保留文件失败（已忽略）")


def record_sent(api: str, result: Any) -> None:
    ctx = _ctx.get()
    if not _enabled or ctx is None or not ctx.refs or api not in SEND_APIS:
        return
    mid = None
    if isinstance(result, dict):
        mid = result.get("message_id", result.get("messageId"))
    elif isinstance(result, (int, str)):
        mid = result
    if mid in (None, "", 0):
        return
    mid = str(mid)
    if mid in ctx.sent_ids:
        return
    ctx.sent_ids.append(mid)
    try:
        with _lock:
            for ref in ctx.refs:
                entry = _read_entry(ref)
                if entry is None:
                    continue
                ids = entry.setdefault("sentMessageIds", [])
                if mid not in ids:
                    ids.append(mid)
                    _write_entry(entry)
        log.info(f"[media_registry] {','.join(ctx.refs)} 机器人消息 id={mid}（{api}）")
    except Exception:
        log.exception("[media_registry] 记录发送 id 失败（已忽略）")


# ── 清理 ──────────────────────────────────────────────────


def _drop_files(ref: str) -> None:
    shutil.rmtree(_files_dir() / ref, ignore_errors=True)


def _dir_bytes(path: Path) -> int:
    total = 0
    try:
        for p in path.rglob("*"):
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def prune(now: Optional[int] = None) -> None:
    if not _enabled:
        return
    now = int(now if now is not None else time.time())
    with _lock:
        entries: dict[str, dict] = {}
        for path in _entries_dir().glob("pm_*.json"):
            ref = path.stem
            entry = _read_entry(ref)
            if entry is None:
                path.unlink(missing_ok=True)
                _drop_files(ref)
                continue
            if now >= int(entry.get("expiresAt") or 0):
                _drop_files(ref)
                path.unlink(missing_ok=True)
                continue
            if entry.get("filesExpireAt") and now >= int(entry["filesExpireAt"]):
                _drop_files(ref)
                entry["files"] = {"video": [], "images": []}
                entry["filesExpireAt"] = 0
                _write_entry(entry)
            entries[ref] = entry
        for tmp in _entries_dir().glob("*.tmp"):
            try:
                if now - tmp.stat().st_mtime > 600:
                    tmp.unlink()
            except OSError:
                pass
        for d in _files_dir().iterdir():
            if d.is_dir() and d.name not in entries:
                shutil.rmtree(d, ignore_errors=True)
        sizes = {ref: _dir_bytes(_files_dir() / ref) for ref in entries if (_files_dir() / ref).is_dir()}
        total = sum(sizes.values())
        if total > MAX_TOTAL_BYTES:
            for ref in sorted(sizes, key=lambda r: int(entries[r].get("createdAt") or 0)):
                if total <= MAX_TOTAL_BYTES:
                    break
                _drop_files(ref)
                entries[ref]["files"] = {"video": [], "images": []}
                entries[ref]["filesExpireAt"] = 0
                _write_entry(entries[ref])
                total -= sizes[ref]
                log.warning(f"[media_registry] 总量超限，提前清理 {ref} 的文件")


async def prune_loop() -> None:
    while True:
        await asyncio.sleep(PRUNE_INTERVAL)
        try:
            await asyncio.to_thread(prune)
        except Exception:
            log.exception("[media_registry] 定时清理失败（已忽略）")


# ── 安装：给解析插件外包一层，不改 media-resolver/ ───────────────────────


def install(plugin: Any, shim: Any) -> bool:
    global _enabled
    try:
        _ensure_dirs()
        _enabled = True
    except Exception:
        _enabled = False
        log.exception("[media_registry] 登记目录不可用，登记功能已停用")
        return False

    pm = plugin.parser_manager
    dm = plugin.download_manager
    if not getattr(pm.parse_text, "_registry_wrapped", False):
        orig_parse = pm.parse_text

        async def parse_text(*args: Any, **kwargs: Any):
            result = await orig_parse(*args, **kwargs)
            try:
                register_metadata(result)
            except Exception:
                log.exception("[media_registry] 登记异常（已忽略）")
            return result

        parse_text._registry_wrapped = True  # type: ignore[attr-defined]
        pm.parse_text = parse_text

    if not getattr(dm.process_metadata, "_registry_wrapped", False):
        orig_process = dm.process_metadata

        async def process_metadata(*args: Any, **kwargs: Any):
            result = await orig_process(*args, **kwargs)
            try:
                md = result if isinstance(result, dict) else (args[1] if len(args) > 1 else kwargs.get("metadata"))
                capture_files(md)
            except Exception:
                log.exception("[media_registry] 保留文件异常（已忽略）")
            return result

        process_metadata._registry_wrapped = True  # type: ignore[attr-defined]
        dm.process_metadata = process_metadata

    if not getattr(shim._call, "_registry_wrapped", False):
        orig_call = shim._call

        async def _call(bot: Any, api: str, **params: Any):
            result = await orig_call(bot, api, **params)
            try:
                record_sent(api, result)
            except Exception:
                log.exception("[media_registry] 记录发送 id 异常（已忽略）")
            return result

        _call._registry_wrapped = True  # type: ignore[attr-defined]
        shim._call = _call

    try:
        prune()
    except Exception:
        log.exception("[media_registry] 启动清理失败（已忽略）")
    log.info(f"[media_registry] 已启用：{REGISTRY_DIR}")
    return True
