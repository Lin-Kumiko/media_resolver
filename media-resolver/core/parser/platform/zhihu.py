"""知乎解析器（[local patch] zhihu）：回答、专栏文章、想法、视频、问题。

知乎对机房 IP 不登录就要求登录，所以必须配置登录 Cookie：配置项 ``zhihu.cookie`` 或
``zhihu.cookie_file``（推荐，文件里放整段 Cookie；每次解析都重新读取，换 Cookie 不用重启）。

数据来源（都带 Cookie，普通 HTTP 即可，不需要无头浏览器）：
- 回答    www.zhihu.com/api/v4/answers/{id}
- 专栏    zhuanlan.zhihu.com/api/articles/{id}
- 想法    www.zhihu.com/api/v4/pins/{id}
- 视频    www.zhihu.com/api/v4/zvideos/{id}，播放地址走 lens.zhihu.com/api/v4/videos/{video_id}
- 问题    www.zhihu.com/question/{id} 网页里的 js-initialData（v4 接口需要签名）
回答、专栏正文里内嵌的视频（data-lens-id）同样走 lens 接口取地址。
"""

import asyncio
import html as html_lib
import json
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp

from ...constants import Config
from ..utils import build_request_headers
from .base import BaseVideoParser


PC_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ZHIHU_REFERER = "https://www.zhihu.com/"
MAX_IMAGES = 20
MAX_VIDEOS = 5
URL_TAIL_RE = r"[^\s<>\"'()，。！？；：）】》」]*"
LINK_RE = re.compile(
    rf"https?://(?:(?:www|m|zhuanlan)\.)?zhihu\.com/{URL_TAIL_RE}", re.IGNORECASE
)
ZHIHU_HOSTS = frozenset({"zhihu.com", "www.zhihu.com", "m.zhihu.com"})
PATH_PATTERNS = (
    ("answer", re.compile(r"^/question/\d+/answer/(\d+)")),
    ("answer", re.compile(r"^/answer/(\d+)")),
    ("pin", re.compile(r"^/pin/(\d+)")),
    ("zvideo", re.compile(r"^/zvideo/(\d+)")),
    ("question", re.compile(r"^/question/(\d+)/?$")),
)
INITIAL_DATA_RE = re.compile(
    r'<script id="js-initialData" type="text/json">(.*?)</script>', re.DOTALL
)
LENS_QUALITY_ORDER = ("HD", "SD", "FHD", "LD")
INLINE_QUALITY_ORDER = ("hd", "sd", "fhd", "ld")


def _fmt_count(value: Any) -> str:
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return "0"
    if n >= 10000:
        text = f"{n / 10000:.1f}万"
        return text[:-3] + "万" if text.endswith(".0万") else text
    return str(n)


def _stats_line(**counts: Any) -> str:
    """点赞/评论/浏览，映射到卡片统计徽章。"""
    icons = (("view", "👀"), ("like", "👍"), ("comment", "💬"))
    parts = []
    for key, icon in icons:
        value = counts.get(key)
        if value not in (None, "", 0, "0"):
            parts.append(f"{icon} {_fmt_count(value)}")
    return " ".join(parts)


def _format_ts(value: Any) -> str:
    try:
        ts = int(float(value))
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    if ts > 10**12:
        ts //= 1000
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def html_to_text(content: str) -> str:
    """知乎正文 HTML 转纯文本：保留段落与列表，公式取 TeX，视频占位为 [视频]。"""
    s = str(content or "")
    if not s:
        return ""
    s = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", "", s)
    s = re.sub(
        r'(?is)<a[^>]*class="[^"]*video-box[^"]*"[^>]*>.*?</a>', "\n[视频]\n", s
    )
    s = re.sub(r'(?is)<img[^>]*\bdata-formula="([^"]*)"[^>]*>', r" \1 ", s)
    s = re.sub(r"(?is)<img[^>]*>", "", s)
    s = re.sub(r"(?is)<br\s*/?>", "\n", s)
    s = re.sub(r"(?is)<li[^>]*>", "\n• ", s)
    s = re.sub(r"(?is)</(p|div|h[1-6]|li|blockquote|figure|tr|ul|ol|pre)>", "\n", s)
    s = re.sub(r"(?is)<hr[^>]*>", "\n——\n", s)
    s = re.sub(r"(?s)<[^>]+>", "", s)
    s = html_lib.unescape(s).replace("​", "")
    lines = [line.strip() for line in s.splitlines()]
    out: List[str] = []
    for line in lines:
        if not line and (not out or not out[-1]):
            continue
        out.append(line)
    return "\n".join(out).strip()


def _attr(tag: str, name: str) -> str:
    m = re.search(rf'\b{name}="([^"]*)"', tag, re.IGNORECASE)
    return html_lib.unescape(m.group(1)).strip() if m else ""


def _image_key(url: str) -> str:
    """同一张图的不同尺寸（_720w/_r/_b、不同 picN 域名）归为一张。"""
    m = re.search(r"(v2-[0-9a-f]{16,})", url)
    return m.group(1) if m else url.split("?")[0]


def images_from_html(content: str, limit: int = MAX_IMAGES) -> List[List[str]]:
    """正文里的图片（原图优先），去掉公式图、占位图与重复项。"""
    result: List[List[str]] = []
    seen = set()
    for tag in re.findall(r"(?is)<img[^>]*>", str(content or "")):
        cls = _attr(tag, "class")
        if "ztext-math" in cls or _attr(tag, "eeimg") or _attr(tag, "data-formula"):
            continue
        candidates = []
        for name in ("data-original", "data-actualsrc", "src"):
            value = _attr(tag, name)
            if value.startswith("//"):
                value = "https:" + value
            if value.startswith(("http://", "https://")) and value not in candidates:
                candidates.append(value)
        if not candidates:
            continue
        key = _attr(tag, "data-original-token") or _image_key(candidates[0])
        if key in seen:
            continue
        seen.add(key)
        result.append(candidates)
        if len(result) >= limit:
            break
    return result


def lens_ids_from_html(content: str) -> List[str]:
    ids: List[str] = []
    text = str(content or "")
    for vid in re.findall(r'data-lens-id="(\d+)"', text) + re.findall(
        r"zhihu\.com/video/(\d+)", text
    ):
        if vid not in ids:
            ids.append(vid)
    return ids[:MAX_VIDEOS]


class ZhihuParser(BaseVideoParser):
    """知乎回答/专栏/想法/视频/问题解析器。"""

    def __init__(self, cookie: str = "", cookie_file: str = ""):
        super().__init__("zhihu")
        self.cookie = str(cookie or "").strip()
        self.cookie_file = str(cookie_file or "").strip()
        self.semaphore = asyncio.Semaphore(Config.PARSER_MAX_CONCURRENT)

    # ── 链接识别 ─────────────────────────────────────────

    @staticmethod
    def identify(url: str) -> Tuple[str, str]:
        try:
            parsed = urlparse(str(url or "").strip())
        except ValueError:
            return "", ""
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        if host == "zhuanlan.zhihu.com":
            m = re.match(r"^/p/(\d+)", path)
            return ("article", m.group(1)) if m else ("", "")
        if host not in ZHIHU_HOSTS:
            return "", ""
        for kind, pattern in PATH_PATTERNS:
            m = pattern.match(path)
            if m:
                return kind, m.group(1)
        return "", ""

    def can_parse(self, url: str) -> bool:
        return self.identify(url) != ("", "")

    def extract_links(self, text: str) -> List[str]:
        links: List[str] = []
        seen = set()
        for match in LINK_RE.finditer(str(text or "")):
            link = match.group(0).rstrip(".,!?)]}>\"'，。！？；：）】》」")
            ident = self.identify(link)
            if ident == ("", "") or ident in seen:
                continue
            seen.add(ident)
            links.append(link)
        return links

    # ── 请求 ─────────────────────────────────────────────

    def _load_cookie(self) -> str:
        if self.cookie_file:
            try:
                with open(self.cookie_file, encoding="utf-8-sig") as f:
                    value = "".join(f.read().split("\n")).replace("\r", "").strip()
                if value:
                    return value
            except OSError:
                pass
        return self.cookie

    def _headers(self, referer: str = ZHIHU_REFERER, want_json: bool = True) -> Dict[str, str]:
        cookie = self._load_cookie()
        if not cookie:
            raise RuntimeError("知乎解析需要登录 Cookie，管理员还没有配置")
        return {
            "User-Agent": PC_UA,
            "Accept": (
                "application/json, text/plain, */*"
                if want_json
                else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": referer,
            "Cookie": cookie,
        }

    @staticmethod
    def _raise_for_status(status: int, body: str) -> None:
        if status == 200:
            return
        if status in (401, 403):
            if "40362" in body or "请求存在异常" in body:
                raise RuntimeError("知乎风控限制了本次访问，稍后再试")
            raise RuntimeError(f"知乎拒绝访问（HTTP {status}），登录 Cookie 可能已失效")
        if status == 404:
            raise RuntimeError("知乎内容不存在或已被删除")
        raise RuntimeError(f"知乎接口返回 HTTP {status}")

    async def _get_json(
        self, session: aiohttp.ClientSession, url: str, referer: str = ZHIHU_REFERER
    ) -> Dict[str, Any]:
        async with session.get(
            url,
            headers=self._headers(referer),
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            body = await resp.text(errors="ignore")
            self._raise_for_status(resp.status, body)
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise RuntimeError("知乎接口返回的不是 JSON") from exc
        if isinstance(data, dict) and data.get("error"):
            message = (data.get("error") or {}).get("message") or "未知错误"
            raise RuntimeError(f"知乎接口报错：{message}")
        return data if isinstance(data, dict) else {}

    async def _get_initial_state(
        self, session: aiohttp.ClientSession, url: str
    ) -> Dict[str, Any]:
        async with session.get(
            url,
            headers=self._headers(url, want_json=False),
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            body = await resp.text(errors="ignore")
            self._raise_for_status(resp.status, body)
        if "zh-zse-ck" in body:
            raise RuntimeError("知乎要求浏览器验证，登录 Cookie 可能已失效")
        m = INITIAL_DATA_RE.search(body)
        if not m:
            raise RuntimeError("知乎页面里没有找到内容数据")
        try:
            return json.loads(m.group(1)).get("initialState") or {}
        except json.JSONDecodeError as exc:
            raise RuntimeError("知乎页面数据解析失败") from exc

    async def _lens_video(
        self, session: aiohttp.ClientSession, video_id: str
    ) -> Optional[Dict[str, Any]]:
        """lens 接口取一个视频的播放地址（按 HD→SD→FHD→LD 排序作备选）。"""
        try:
            data = await self._get_json(
                session, f"https://lens.zhihu.com/api/v4/videos/{video_id}"
            )
        except RuntimeError as exc:
            self.logger.warning(f"[{self.name}] 视频 {video_id} 取播放地址失败: {exc}")
            return None
        playlist = data.get("playlist") or {}
        urls = []
        for quality in LENS_QUALITY_ORDER:
            item = playlist.get(quality) or playlist.get(quality.lower()) or {}
            url = item.get("play_url") or item.get("url")
            if url and url not in urls:
                urls.append(url)
        if not urls:
            return None
        duration = data.get("duration")
        return {
            "urls": urls,
            "cover": data.get("cover_url") or (data.get("cover_info") or {}).get("thumbnail") or "",
            "duration_ms": int(float(duration) * 1000) if duration else None,
        }

    # ── 结果组装 ─────────────────────────────────────────

    def _metadata(
        self,
        *,
        url: str,
        title: str,
        author: Dict[str, Any],
        desc: str,
        timestamp: Any,
        image_urls: List[List[str]],
        videos: List[Dict[str, Any]],
        stats_line: str,
        kind: str,
    ) -> Dict[str, Any]:
        author = author if isinstance(author, dict) else {}
        metadata: Dict[str, Any] = {
            "url": url,
            "source_url": url,
            "title": str(title or "").strip(),
            "author": str(author.get("name") or "").strip(),
            "avatar_url": self._extract_avatar_url(author),
            "desc": desc,
            "timestamp": _format_ts(timestamp),
            "video_urls": [v["urls"] for v in videos],
            "image_urls": image_urls,
            "image_headers": build_request_headers(
                is_video=False, referer=ZHIHU_REFERER, user_agent=PC_UA
            ),
            "video_headers": build_request_headers(
                is_video=True, referer=ZHIHU_REFERER, user_agent=PC_UA
            ),
            "stats_line": stats_line,
            "zhihu_type": kind,
        }
        covers = [v["cover"] for v in videos]
        if videos and all(covers):
            metadata["video_cover_urls"] = [[c] for c in covers]
        if len(videos) == 1 and videos[0].get("duration_ms"):
            metadata["timelength_ms"] = videos[0]["duration_ms"]
        return metadata

    async def _videos_from_ids(
        self, session: aiohttp.ClientSession, video_ids: List[str]
    ) -> List[Dict[str, Any]]:
        results = await asyncio.gather(*(self._lens_video(session, v) for v in video_ids))
        return [r for r in results if r]

    async def _parse_answer(self, session, answer_id: str) -> Dict[str, Any]:
        data = await self._get_json(
            session,
            f"https://www.zhihu.com/api/v4/answers/{answer_id}"
            "?include=content,voteup_count,comment_count,created_time,question,author",
        )
        content = data.get("content") or ""
        question = data.get("question") or {}
        qid = question.get("id")
        url = (
            f"https://www.zhihu.com/question/{qid}/answer/{answer_id}"
            if qid
            else f"https://www.zhihu.com/answer/{answer_id}"
        )
        return self._metadata(
            url=url,
            title=question.get("title") or "知乎回答",
            author=data.get("author") or {},
            desc=html_to_text(content),
            timestamp=data.get("created_time"),
            image_urls=images_from_html(content),
            videos=await self._videos_from_ids(session, lens_ids_from_html(content)),
            stats_line=_stats_line(
                like=data.get("voteup_count"), comment=data.get("comment_count")
            ),
            kind="answer",
        )

    async def _parse_article(self, session, article_id: str) -> Dict[str, Any]:
        url = f"https://zhuanlan.zhihu.com/p/{article_id}"
        data = await self._get_json(
            session, f"https://zhuanlan.zhihu.com/api/articles/{article_id}", referer=url
        )
        content = data.get("content") or ""
        images = images_from_html(content)
        title_image = data.get("image_url") or data.get("title_image") or ""
        if title_image and all(_image_key(title_image) != _image_key(i[0]) for i in images):
            images = [[title_image]] + images[: MAX_IMAGES - 1]
        return self._metadata(
            url=url,
            title=data.get("title") or "知乎文章",
            author=data.get("author") or {},
            desc=html_to_text(content),
            timestamp=data.get("created"),
            image_urls=images,
            videos=await self._videos_from_ids(session, lens_ids_from_html(content)),
            stats_line=_stats_line(
                like=data.get("voteup_count"), comment=data.get("comment_count")
            ),
            kind="article",
        )

    async def _parse_pin(self, session, pin_id: str) -> Dict[str, Any]:
        data = await self._get_json(session, f"https://www.zhihu.com/api/v4/pins/{pin_id}")
        texts: List[str] = []
        images: List[List[str]] = []
        seen_images = set()
        videos: List[Dict[str, Any]] = []
        for item in data.get("content") or []:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == "text":
                text = html_to_text(item.get("content") or item.get("own_text") or "")
                if text:
                    texts.append(text)
            elif kind == "image" and len(images) < MAX_IMAGES:
                candidates = [
                    u for u in (item.get("original_url"), item.get("url")) if u
                ]
                if candidates and _image_key(candidates[0]) not in seen_images:
                    seen_images.add(_image_key(candidates[0]))
                    images.append(candidates)
            elif kind == "video" and len(videos) < MAX_VIDEOS:
                video = None
                if item.get("video_id"):
                    video = await self._lens_video(session, str(item["video_id"]))
                if not video:
                    playlist = item.get("playlist") or []
                    if isinstance(playlist, dict):
                        playlist = list(playlist.values())
                    ranked = sorted(
                        (p for p in playlist if isinstance(p, dict) and p.get("url")),
                        key=lambda p: INLINE_QUALITY_ORDER.index(p.get("quality"))
                        if p.get("quality") in INLINE_QUALITY_ORDER
                        else len(INLINE_QUALITY_ORDER),
                    )
                    urls = list(dict.fromkeys(p["url"] for p in ranked))
                    if urls:
                        video = {"urls": urls, "cover": item.get("thumbnail") or "", "duration_ms": None}
                if video:
                    if not video.get("cover"):
                        video["cover"] = item.get("thumbnail") or ""
                    if not video.get("duration_ms") and item.get("duration"):
                        video["duration_ms"] = int(float(item["duration"]) * 1000)
                    videos.append(video)
        author = data.get("author") or {}
        return self._metadata(
            url=f"https://www.zhihu.com/pin/{pin_id}",
            title=f"{author.get('name') or '知乎用户'}的想法",
            author=author,
            desc="\n\n".join(texts) or html_to_text(data.get("content_html") or ""),
            timestamp=data.get("created"),
            image_urls=images,
            videos=videos,
            stats_line=_stats_line(
                like=data.get("reaction_count") or data.get("like_count"),
                comment=data.get("comment_count"),
            ),
            kind="pin",
        )

    async def _parse_zvideo(self, session, zvideo_id: str) -> Dict[str, Any]:
        data = await self._get_json(
            session, f"https://www.zhihu.com/api/v4/zvideos/{zvideo_id}"
        )
        video_info = data.get("video") or {}
        videos: List[Dict[str, Any]] = []
        video_id = video_info.get("video_id") or video_info.get("id")
        if video_id:
            video = await self._lens_video(session, str(video_id))
            if video:
                video["cover"] = video_info.get("thumbnail") or data.get("image_url") or video.get("cover") or ""
                if video_info.get("duration"):
                    video["duration_ms"] = int(float(video_info["duration"]) * 1000)
                videos.append(video)
        if not videos:
            raise RuntimeError("知乎视频没有拿到播放地址")
        return self._metadata(
            url=f"https://www.zhihu.com/zvideo/{zvideo_id}",
            title=data.get("title") or "知乎视频",
            author=data.get("author") or {},
            desc=html_to_text(data.get("description") or ""),
            timestamp=data.get("published_at") or data.get("created_at"),
            image_urls=[],
            videos=videos,
            stats_line=_stats_line(
                view=data.get("play_count"),
                like=data.get("voteup_count"),
                comment=data.get("comment_count"),
            ),
            kind="zvideo",
        )

    async def _parse_question(self, session, question_id: str) -> Dict[str, Any]:
        url = f"https://www.zhihu.com/question/{question_id}"
        state = await self._get_initial_state(session, url)
        entities = state.get("entities") or {}
        question = (entities.get("questions") or {}).get(str(question_id)) or {}
        if not question:
            raise RuntimeError("知乎问题页里没有找到问题信息")
        author = question.get("author") or {}
        if isinstance(author, str):
            author = (entities.get("users") or {}).get(author) or {}
        detail = html_to_text(question.get("detail") or "")
        summary = []
        if question.get("answerCount") is not None:
            summary.append(f"{question.get('answerCount')} 个回答")
        if question.get("followerCount") is not None:
            summary.append(f"{_fmt_count(question.get('followerCount'))} 人关注")
        desc = "\n\n".join(x for x in (detail, " · ".join(summary)) if x)
        return self._metadata(
            url=url,
            title=question.get("title") or "知乎问题",
            author=author,
            desc=desc,
            timestamp=question.get("created"),
            image_urls=images_from_html(question.get("detail") or ""),
            videos=[],
            stats_line=_stats_line(
                view=question.get("visitCount"), comment=question.get("commentCount")
            ),
            kind="question",
        )

    async def parse(self, session: aiohttp.ClientSession, url: str) -> Optional[Dict[str, Any]]:
        kind, content_id = self.identify(url)
        if not kind:
            raise RuntimeError("不是受支持的知乎链接")
        handlers = {
            "answer": self._parse_answer,
            "article": self._parse_article,
            "pin": self._parse_pin,
            "zvideo": self._parse_zvideo,
            "question": self._parse_question,
        }
        async with self.semaphore:
            return await handlers[kind](session, content_id)
