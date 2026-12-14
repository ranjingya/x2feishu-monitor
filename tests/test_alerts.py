"""X 接口告警的时间窗口及投递测试。"""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from tests.test_monitor import FakeFeishuClient, FakeResponse, FakeSession
from x2feishu_monitor.clients import ExternalServiceError, XClient
from x2feishu_monitor.config import ConfigError, Settings
from x2feishu_monitor.service import MonitorService
from x2feishu_monitor.state import StateStore


class AlertTests(unittest.TestCase):
    def setUp(self):
        """使用临时数据库和两个模拟机器人。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "state.db"
        self.path = self.db.with_suffix(".toml")
        template = (
            Path(__file__).resolve().parents[1] / "config.example.toml"
        ).read_text(encoding="utf8")
        self.path.write_text(
            template.split("robots = [")[0]
            + 'robots = ["https://example.org/normal",{webhook="https://example.org/alerts",x_alerts=true,keyword="运维"}]',
            encoding="utf8",
        )
        self.env = {"X_BEARER_TOKEN": "token", "FEISHU_KEYWORD": "默认"}
        self.settings = Settings.load(self.path, self.env)
        self.normal = FakeFeishuClient()
        self.alert = FakeFeishuClient()
        self.x = Mock()
        self.x.fetch_posts.side_effect = ExternalServiceError("X API 返回 HTTP 503")
        self.now = datetime.fromisoformat("2026-12-14T23:30:00+08:00").timestamp()
        self.restart()

    def restart(self):
        """重新打开持久化状态。"""
        self.service = MonitorService(
            self.settings, self.x, self.normal, StateStore(self.db)
        )
        self.service.clients[self.settings.robots[1].name] = self.alert

    def fail(self, count):
        """每分钟模拟一次失败轮询。"""
        for _ in range(count):
            with (
                patch("x2feishu_monitor.service.time.time", return_value=self.now),
                self.assertRaises(ExternalServiceError),
            ):
                self.service.run_cycle()
            self.now += 60

    def test_threshold_restart_and_midnight(self):
        self.fail(9)
        self.assertFalse(self.alert.cards)
        self.restart()
        self.fail(1)
        self.assertEqual(len(self.alert.cards), 1)
        self.assertIn("运维", str(self.alert.cards))
        self.assertIn("503", str(self.alert.cards))
        self.restart()
        self.fail(20)
        self.assertEqual(len(self.alert.cards), 1)
        self.fail(1)
        self.assertEqual(len(self.alert.cards), 2)
        self.assertFalse(self.normal.cards)

    def test_window_and_recovery(self):
        self.fail(9)
        self.now += 3601
        self.fail(9)
        self.assertFalse(self.alert.cards)
        self.x.fetch_posts.side_effect = None
        self.x.fetch_posts.return_value = []
        self.service.run_cycle()
        self.x.fetch_posts.side_effect = ExternalServiceError("失败")
        self.fail(9)
        self.assertFalse(self.alert.cards)
        self.fail(1)
        self.assertEqual(len(self.alert.cards), 1)

    def test_retry(self):
        self.alert = FakeFeishuClient(1)
        self.restart()
        self.fail(10)
        self.assertFalse(self.alert.cards)
        self.restart()
        self.fail(3)
        self.assertEqual(len(self.alert.cards), 1)
        self.assertFalse(self.normal.cards)

    def test_response_errors(self):
        client = XClient(
            self.settings,
            FakeSession(
                [
                    FakeResponse({"errors": [{"title": "无权限"}]}),
                    FakeResponse({"meta": {"result_count": 0}}),
                ]
            ),
        )
        with self.assertRaises(ExternalServiceError):
            client.fetch_posts(None)
        self.assertEqual(client.fetch_posts(None), [])

    def test_duplicate_alert_target(self):
        self.path.write_text(
            self.path.read_text(encoding="utf8").replace(
                '"https://example.org/normal"',
                '{webhook="https://example.org/normal",x_alerts=true}',
            ),
            encoding="utf8",
        )
        with self.assertRaises(ConfigError):
            Settings.load(self.path, self.env)
