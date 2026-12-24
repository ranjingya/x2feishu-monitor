"""验证媒体解析、图片上传及多群复用。"""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests.test_monitor import (
    FakeFeishuClient,
    FakeResponse,
    FakeSession,
    FakeXClient,
    make_settings,
)
from x2feishu_monitor.clients import ExternalServiceError, XClient
from x2feishu_monitor.config import Robot, Settings
from x2feishu_monitor.images import ImageUploader
from x2feishu_monitor.models import Post
from x2feishu_monitor.service import MonitorService
from x2feishu_monitor.state import StateStore

PHOTO = "https://pbs.twimg.com/media/test.jpg"
VIDEO = "https://pbs.twimg.com/ext_tw_video_thumb/test.jpg"


def photo():
    """构造可分块读取的图片。"""
    r = MagicMock(status_code=200, headers={"Content-Type": "image/jpeg"})
    r.__enter__.return_value = r
    r.iter_content.return_value = [b"photo"]
    return r


class ImageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cfg = replace(
            make_settings(Path(temp.name) / "test.db"),
            image_app_id="app",
            image_app_secret="secret",
        )
        self.http = MagicMock()
        self.http.get.side_effect = lambda *a, **kw: photo()
        self.auth = FakeResponse(
            {"code": 0, "tenant_access_token": "token", "expire": 7200}
        )
        self.ok = FakeResponse({"code": 0, "data": {"image_key": "img_one"}})

    def test_settings(self):
        template = (
            Path("config.example.toml")
            .read_text(encoding="utf8")
            .split("robots = [")[0]
        )
        path = self.cfg.state_db_path.with_suffix(".toml")
        path.write_text(
            template + 'robots = ["https://example.org/a"]', encoding="utf8"
        )
        cfg = Settings.load(
            path,
            {
                "X_BEARER_TOKEN": "x",
                "FEISHU_KEYWORD": "通知",
                "FEISHU_APP_ID_A": "app",
                "FEISHU_APP_SECRET_A": "secret",
            },
        )
        self.assertEqual((cfg.image_app_id, cfg.image_app_secret), ("app", "secret"))

    def test_media_order(self):
        """媒体按附件顺序归属，回复扩展与图片扩展并存。"""
        session = FakeSession(
            [
                FakeResponse(
                    {
                        "data": [
                            {
                                "id": "11",
                                "text": "post",
                                "attachments": {
                                    "media_keys": ["b", "a", "b", "missing"]
                                },
                            },
                            {
                                "id": "12",
                                "text": "post",
                                "attachments": {"media_keys": ["c"]},
                            },
                        ],
                        "includes": {
                            "media": [
                                {"media_key": "a", "type": "photo", "url": PHOTO},
                                {
                                    "media_key": "b",
                                    "type": "video",
                                    "preview_image_url": VIDEO,
                                },
                                {
                                    "media_key": "c",
                                    "type": "animated_gif",
                                    "preview_image_url": "gif",
                                },
                            ]
                        },
                    }
                )
            ]
        )
        posts = XClient(replace(self.cfg, include_replies=True), session).fetch_posts(
            "10"
        )
        params = session.calls[0][2]["params"]
        self.assertIn("attachments.media_keys", params["expansions"])
        self.assertIn("referenced_tweets.id", params["expansions"])
        self.assertIn("preview_image_url", params["media.fields"])
        self.assertEqual(posts[0].image_urls, (VIDEO, PHOTO))
        self.assertEqual(posts[1].image_urls, ("gif",))

    def test_download_and_upload(self):
        self.http.post.side_effect = [
            self.auth,
            self.ok,
            FakeResponse({"code": 0, "data": {"image_key": "img_two"}}),
        ]
        keys = ImageUploader(self.cfg, self.http).upload_all("1", (PHOTO, VIDEO))
        self.assertEqual(keys, ["img_one", "img_two"])
        self.assertEqual(self.http.post.call_count, 3)
        self.assertFalse(self.http.get.call_args.kwargs["allow_redirects"])
        self.assertNotIn("headers", self.http.get.call_args.kwargs)
        self.assertEqual(
            self.http.post.call_args.kwargs["data"], {"image_type": "message"}
        )

    def test_partial_failure(self):
        self.http.post.side_effect = [self.auth, self.ok, FakeResponse({"code": 999})]
        keys = ImageUploader(self.cfg, self.http).upload_all(
            "2", ("https://example.org/image", PHOTO, VIDEO)
        )
        self.assertEqual(keys, ["img_one"])
        self.assertEqual(self.http.get.call_count, 2)

    def test_size_limit(self):
        with patch("x2feishu_monitor.images.MAX_BYTES", 4):
            self.assertEqual(
                ImageUploader(self.cfg, self.http).upload_all("3", (PHOTO,)), []
            )
        self.http.post.assert_not_called()

    def test_two_groups_and_retry(self):
        """失败的群重新读取已保存的卡片，图片只上传一次。"""
        cfg = replace(
            self.cfg,
            robots=(
                Robot("a", "https://example.org/a", "甲"),
                Robot("b", "https://example.org/b", "乙"),
            ),
        )
        store = StateStore(cfg.state_db_path)
        store.set("initialized", "1")
        post = Post("11", "原文", None, image_urls=(PHOTO,))
        first, second = FakeFeishuClient(), FakeFeishuClient(1)
        svc = MonitorService(cfg, FakeXClient([[post], []]), first, store)
        svc.clients["b"] = second
        self.http.post.side_effect = [self.auth, self.ok]
        svc.images = ImageUploader(cfg, self.http)
        with self.assertRaises(ExternalServiceError):
            svc.run_cycle()
        svc.run_cycle()
        for client in (first, second):
            self.assertEqual(len(client.cards), 1)
            image = next(e for e in client.cards[0]["elements"] if e["tag"] == "img")
            self.assertEqual(image["alt"]["content"], "")
            self.assertEqual(image["custom_width"], 280)
            self.assertNotIn("mode", image)
            self.assertTrue(image["preview"])
            self.assertEqual(
                [
                    e["img_key"]
                    for e in client.cards[0]["elements"]
                    if e["tag"] == "img"
                ],
                ["img_one"],
            )
        self.assertEqual(self.http.post.call_count, 2)
        self.assertEqual(self.http.get.call_count, 1)

    def test_auth_failure_keeps_text(self):
        store = StateStore(self.cfg.state_db_path)
        store.set("initialized", "1")
        client = FakeFeishuClient()
        svc = MonitorService(
            self.cfg,
            FakeXClient([[Post("12", "正文", None, image_urls=(PHOTO,))]]),
            client,
            store,
        )
        self.http.post.return_value = FakeResponse({"code": 400})
        svc.images = ImageUploader(self.cfg, self.http)
        self.assertEqual(svc.run_cycle(), 1)
        self.assertIn("正文", str(client.cards))
        self.assertNotIn("img_key", str(client.cards))
