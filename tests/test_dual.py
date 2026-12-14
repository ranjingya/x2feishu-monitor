"""双数据源、卡片及多机器人投递测试。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from tests.test_monitor import (
    FakeFeishuClient,
    FakeResponse,
    FakeSession,
    FakeTranslationClient,
    FakeXClient,
)
from x2feishu_monitor.app import schedules
from x2feishu_monitor.cards import build_post_card, build_reset_card, split_card
from x2feishu_monitor.clients import DidClient, DidLimit, ExternalServiceError
from x2feishu_monitor.config import ConfigError, Settings
from x2feishu_monitor.models import Post
from x2feishu_monitor.service import MonitorService
from x2feishu_monitor.state import StateStore


def record(n, kind="reset_completed"):
    """生成模拟重置事件。"""
    return {
        "kind": kind,
        "id": str(n),
        "signalId": f"s{n}",
        "resetType": "global",
        "announcedAt": f"2026-12-12T04:09:{n:02d}.000Z",
        "text": "Full text",
        "translatedText": "完整译文",
        "source": {"url": f"https://x.com/example/status/{n}"},
        "scope": {"plans": ["all"]},
    }


class DualTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.toml"
        self.base = (
            (Path(__file__).resolve().parents[1] / "config.example.toml")
            .read_text(encoding="utf8")
            .split("robots = [")[0]
        )
        self.path.write_text(
            self.base + 'robots = [{name="a",webhook_env="ONE"}]', encoding="utf8"
        )
        self.env = {
            "ONE": "https://example.org/a",
            "FEISHU_KEYWORD": "X 更新",
            "X_BEARER_TOKEN": "token",
            "TWO": "https://example.org/b",
            "OTHER": "另一群",
        }
        self.settings = Settings.load(self.path, self.env)
        self.store = StateStore(self.path.with_suffix(".db"))
        self.bot = FakeFeishuClient()
        self.trans = FakeTranslationClient()
        self.did = Mock()

    def test_delivery(self):
        """新增机器人只收新增内容，重启后只补发失败目标。"""
        self.assertEqual(schedules(self.settings), {"x": 60, "did": 90})
        x = FakeXClient([[Post("1", "旧", None)], [Post("2", "新", None)], []])
        MonitorService(self.settings, x, self.bot, self.store).run_cycle()
        self.path.write_text(
            self.base
            + 'robots = [{name="a",webhook_env="ONE"}, {name="b",webhook_env="TWO",keyword_env="OTHER"}, {enabled=false}]',
            encoding="utf8",
        )
        settings = Settings.load(self.path, self.env)
        service = MonitorService(settings, x, self.bot, self.store, self.trans)
        service.clients["b"] = FakeFeishuClient(1)
        with self.assertRaises(ExternalServiceError):
            service.run_cycle()
        self.assertEqual(len(self.bot.cards), 1)
        self.assertEqual(len(self.store.pending("x", "b")), 1)
        restart = MonitorService(
            settings, x, self.bot, StateStore(self.store.database_path), self.trans
        )
        second = FakeFeishuClient()
        restart.clients["b"] = second
        restart.run_cycle()
        self.assertEqual(len(self.bot.cards), 1)
        self.assertEqual(len(second.cards), 1)
        self.assertIn("另一群", str(second.cards))
        self.assertEqual(self.trans.calls, ["新"])
        self.assertFalse(self.store.pending("x", "b"))

    def test_duplicate(self):
        self.path.write_text(
            self.base
            + 'robots = [{name="a",webhook_env="ONE"},{name="b",webhook_env="ONE"}]',
            encoding="utf8",
        )
        with self.assertRaises(ConfigError):
            Settings.load(self.path, self.env)

    def test_did(self):
        """预告与完成各发一次，跨页按时间排序，同一信号更换来源不再推送。"""
        old = record(1)
        pending = record(2, "reset_scheduled")
        done = {**record(3), "translatedText": None, "signalId": "s2"}
        self.did.status.side_effect = [[old], [done], [{**done, "id": "4"}, pending]]
        self.did.page.side_effect = [
            ([], False),
            ([old], False),
            ([pending], False),
            ([done], True),
            ([old], False),
        ]
        service = MonitorService(
            self.settings, FakeXClient([]), self.bot, self.store, self.trans, self.did
        )
        self.assertEqual(service.run_cycle("did"), 0)
        self.store.set("did:checked", "0")
        self.assertEqual(service.run_cycle("did"), 2)
        self.assertEqual(service.run_cycle("did"), 0)
        self.assertEqual(self.trans.calls, ["Full text"])
        self.assertEqual(
            [c["header"]["template"] for c in self.bot.cards], ["purple", "green"]
        )
        self.assertIn("完整译文", str(self.bot.cards[0]))
        self.assertIsNone(self.store.get("last_seen_id"))

    def test_did_limit(self):
        self.did.status.side_effect = DidLimit(300)
        service = MonitorService(
            self.settings, FakeXClient([]), self.bot, self.store, self.trans, self.did
        )
        with self.assertRaises(DidLimit):
            service.run_cycle("did")
        self.assertEqual(service.run_cycle("did"), 0)
        self.did.status.assert_called_once()

    def test_did_api(self):
        session = FakeSession(
            [
                FakeResponse(
                    {"ok": True, "data": {"items": [record(1)], "hasNext": False}}
                )
            ]
        )
        self.assertEqual(
            DidClient(self.settings, session).page(1, "reset_completed"),
            ([record(1)], False),
        )
        self.assertEqual(session.calls[0][2]["params"]["lang"], "zh-CN")

    def test_formats(self):
        post = Post("55", "Original", "2026-12-12T04:09:55Z")
        card = build_post_card(post, self.settings, "翻译")
        self.assertEqual(card["header"]["template"], "blue")
        self.assertIn("2026-12-12 12:09:55 · x", str(card))
        self.assertIn('<font color="grey">Original</font>', str(card))
        self.assertNotIn("中文译文", str(card))
        card = build_reset_card(record(55), self.settings, "翻译")
        buttons = card["elements"][-1]["actions"]
        self.assertIn("1797048595000.html?event=55", buttons[0]["url"])
        self.assertEqual(buttons[1]["url"], record(55)["source"]["url"])
        self.assertIn("重置完成公告时间", str(card))
        self.assertNotIn("北京时间", str(card))
        self.assertNotIn(" · x", str(card))
        pending = {
            **record(8, "reset_scheduled"),
            "effectiveAt": "2026-12-12T05:00:00Z",
            "scheduleConstraint": "deadline",
            "source": None,
        }
        card = build_reset_card(pending, self.settings)
        self.assertIn("预计最晚重置时间", str(card))
        self.assertIn("13:00", str(card))
        self.assertEqual(len(card["elements"][-1]["actions"]), 1)

    def test_long(self):
        card = build_post_card(
            Post("55", "原" * 25000, None), self.settings, "译" * 21000
        )
        pages = split_card(card, 19000)
        self.assertGreater(len(pages), 2)
        self.assertEqual(str(pages).count("原"), 25000)
        self.assertEqual(str(pages).count("译"), 21000)

    def test_manual(self):
        """人工确认的记录可只有生效时间。"""
        item = {
            **record(1),
            "announcedAt": None,
            "effectiveAt": "2026-12-02T04:44:00Z",
            "source": None,
            "text": None,
            "translatedText": None,
        }
        card = build_reset_card(item, self.settings)
        self.assertIn("12:44", str(card))
        self.assertNotIn("发布时间", str(card))
        self.assertNotIn("查看推文", str(card))

    def test_url_list(self):
        """直接粘贴地址，调整顺序时队列标识保持稳定。"""

        def read(rows):
            self.path.write_text(self.base + "robots = [" + rows + "]", encoding="utf8")
            return Settings.load(self.path, self.env).robots

        a, b = read('"https://example.org/a","https://example.org/b"')
        self.assertEqual(a.keyword, "X 更新")
        self.assertNotIn("https", a.name)
        self.assertEqual(
            (b, a), read('"https://example.org/b","https://example.org/a"')
        )
        self.assertEqual(
            read('{webhook="https://example.org/b",keyword="测试"}')[0].keyword, "测试"
        )
        with self.assertRaises(ConfigError):
            read('"https://example.org/a","https://example.org/a"')
        with self.assertRaises(ConfigError):
            read('"http://example.org"')
