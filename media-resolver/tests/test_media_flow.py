"""离线回归，只使用合成数据和临时目录。运行方式见仓库 README。"""

import asyncio
import importlib
import io
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image


def setUpModule():
    global main, shim, bili, render, live, downloader, manager
    modules = patch.dict(sys.modules, {
        name: MagicMock() for name in (
            "nonebot", "nonebot.adapters.onebot.v11", "nonebot.exception",
        )
    })
    modules.start()
    unittest.addModuleCleanup(modules.stop)
    shim = importlib.import_module("astrbot_shim")
    tmp = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(tmp.cleanup)
    shim.install(tmp.name)
    main = importlib.import_module("media-resolver.main")
    bili = importlib.import_module("media-resolver.core.parser.platform.bilibili")
    render = importlib.import_module("media-resolver.core.rika_render")
    live = importlib.import_module("media-resolver.core.rika_render.live_card")
    downloader = importlib.import_module("media-resolver.core.rika_render.downloader")
    manager = importlib.import_module("media-resolver.core.downloader.manager")


class MediaFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def test_parts_stay_ordered_and_distinct(self):
        parser = bili.BilibiliParser()
        root = "https://www.bilibili.com/video/"
        link = root + "BV12xx345678"
        text = (
            "https://m.bilibili.com/video/BV12xx345678/?from=test&p=3 "
            f"av12 {link}?p=2 BV12xx345678 {link}?p=1 {link}?p=3 "
            f"{root}aV12?p=4 https://example.org/av123"
        )
        links = main.ParserManager([parser]).extract_all_links(text)
        self.assertEqual([url for url, _ in links], [
            link + "?p=3", root + "av12", link + "?p=2", link, root + "av12?p=4",
        ])

    def test_non_video_links_keep_their_routes(self):
        urls = [
            "https://b23.tv/test", "https://bili2233.cn/test",
            "https://www.bilibili.com/bangumi/play/ep12",
            "https://www.bilibili.com/bangumi/play/ss12",
            "https://www.bilibili.com/opus/23", "https://m.bilibili.com/dynamic/34",
            "https://t.bilibili.com/45", "https://live.bilibili.com/56",
        ]
        self.assertEqual(bili.BilibiliParser().extract_links("，".join(urls)), urls)

    async def test_same_link_concurrent_renders_own_their_output(self):
        for draw in (render.render_card_rika, live.render_live_card):
            md = {"title": "demo", "platform": "bilibili", "url": "https://example.org/demo"}
            first, second = await asyncio.gather(*(
                draw(md.copy(), save_dir=str(self.directory)) for _ in range(2)
            ))
            self.assertNotEqual(first, second)
            first.unlink()
            with Image.open(second) as png:
                png.verify()

    async def test_cancel_waits_for_drawing_thread(self):
        started = asyncio.Event()
        finish = threading.Event()
        loop = asyncio.get_running_loop()
        out = self.directory / "test.png"

        def draw(path):
            loop.call_soon_threadsafe(started.set)
            finish.wait(3)
            path.write_bytes(b"partial")
            return path

        task = asyncio.create_task(live.render_to_file(draw, out_path=out))
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(out.exists())

    async def test_cancelled_card_delivery_keeps_text_fallback(self):
        path = self.directory / "card.png"
        path.write_bytes(b"stub")
        md = {"_card_file_path": str(path)}
        event = SimpleNamespace(
            send=AsyncMock(side_effect=asyncio.CancelledError()),
            chain_result=lambda chain: chain,
        )
        paths = await main.MessageSender().send_rendered_cards(event, [md])
        self.assertEqual(paths, [str(path)])
        self.assertFalse(md["_card_sent_separately"])

    async def test_cancel_reaps_live_capture(self):
        started = asyncio.Event()
        proc = MagicMock(returncode=None)

        async def wait():
            if proc.returncode is None:
                started.set()
                await asyncio.Future()
            return proc.returncode

        proc.wait = AsyncMock(side_effect=wait)
        proc.kill.side_effect = lambda: setattr(proc, "returncode", -1)
        md = {"_live_card": {"live_status": 1, "keyframe_stream": "dummy"}}
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            task = asyncio.create_task(live.render_live_card(md, save_dir=str(self.directory)))
            await asyncio.wait_for(started.wait(), 3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        proc.kill.assert_called_once()
        self.assertEqual(proc.wait.await_count, 2)

    async def test_cancel_cleans_completed_sibling_download(self):
        dm = manager.DownloadManager(cache_dir=str(self.directory), cache_dir_available=True)
        started = asyncio.Event()

        async def download(**kwargs):
            folder = self.directory / kwargs["media_id"]
            folder.mkdir(exist_ok=True)
            if kwargs["index"] == 0:
                path = folder / "first.jpg"
                path.write_bytes(b"first")
                return {"file_path": str(path), "success": True}
            started.set()
            await asyncio.Future()

        md = {"image_urls": ["first", "second"]}
        with patch.object(manager, "download_media", side_effect=download):
            task = asyncio.create_task(dm.process_metadata(None, md))
            await asyncio.wait_for(started.wait(), 3)
            self.assertTrue(list(self.directory.rglob("first.jpg")))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(list(self.directory.iterdir()))
        self.assertFalse(dm._active_tasks)

    async def test_forward_rejection_restores_full_visible_text_and_live_card(self):
        body = "a" * 4200 + "END"
        media = [
            {"title": "post", "desc": body, "image_urls": [["unused"]],
             "_text_metadata_fields": {"author": False}, "author": "hidden"},
            {"title": "live room", "_card_only": True, "url": "https://example.org/live"},
        ]
        for idx, md in enumerate(media):
            path = self.directory / f"card_{idx}.png"
            path.write_bytes(b"card")
            md.update(_card_file_path=str(path), _enable_rich_media=False)
        plugin = main.VideoParserPlugin.__new__(main.VideoParserPlugin)
        plugin.logger = MagicMock()
        plugin.message_sender = main.MessageSender()
        plugin._render_cards = AsyncMock()
        plugin._cache_cleanup_lock = asyncio.Lock()
        plugin._active_media_flows = 0
        cfg = SimpleNamespace(
            download=SimpleNamespace(large_video_threshold_mb=50, max_video_size_mb=100),
            admin=SimpleNamespace(debug_mode=False), relay=SimpleNamespace(enabled=False),
            message=SimpleNamespace(aggregation=MagicMock()),
        )
        event = SimpleNamespace(
            send=AsyncMock(side_effect=[RuntimeError("rejected"), None]),
            chain_result=lambda chain: chain,
        )
        await plugin._process_and_send_metadata(
            event=event, session=None, metadata_list=media, cfg=cfg, sender_name="demo",
            sender_id=1, quote_source_message_id="", zip_requested=False,
            translation_task=None, translation_metadata_list=[],
        )
        self.assertEqual(event.send.await_count, 2)
        forwarded = event.send.await_args.args[0][0]
        chunks = [part.text for node in forwarded.nodes for part in node.content]
        self.assertTrue(all(len(chunk) <= 4000 for chunk in chunks))
        combined = "".join(chunks)
        self.assertIn(body, combined)
        self.assertIn("https://example.org/live", combined)
        self.assertNotIn("hidden", combined)
        self.assertFalse(list(self.directory.glob("*.png")))

    async def test_thumbnail_download_checks_bytes_and_pixels(self):
        raw = io.BytesIO()
        Image.new("RGB", (8, 8)).save(raw, format="PNG")
        payload = raw.getvalue()

        async def chunks(size):
            yield payload[:12]
            yield payload[12:]

        response = MagicMock(status=200, content_length=None)
        response.__aenter__.return_value = response
        response.content.iter_chunked = chunks
        args = ("https://example.org/image", self.directory, {})
        with patch.object(downloader, "safe_request", return_value=response) as request:
            with patch.object(downloader, "DEFAULT_IMAGE_MAX_BYTES", len(payload) - 1):
                self.assertIsNone(await downloader._download_one(*args))
            with patch.object(downloader, "MAX_IMAGE_PIXELS", 63):
                self.assertIsNone(await downloader._download_one(*args))
            self.assertFalse(list(self.directory.iterdir()))
            path = await downloader._download_one(*args)
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(request.await_count, 3)
