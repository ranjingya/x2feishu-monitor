"""验证常驻服务的日志密度和故障恢复提示。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.test_monitor import FakeFeishuClient, FakeXClient, make_settings
from x2feishu_monitor.app import run_forever
from x2feishu_monitor.clients import ExternalServiceError
from x2feishu_monitor.models import Post
from x2feishu_monitor.service import MonitorService
from x2feishu_monitor.state import StateStore


class LoggingTests(unittest.TestCase):
    def test_idle_and_delivery(self):
        """无更新时保持静默，同一事件多个接收方合并显示。"""
        with tempfile.TemporaryDirectory() as folder:
            settings = make_settings(Path(folder) / "state.db")
            state = StateStore(settings.state_db_path)
            state.set("initialized", "1")
            x = FakeXClient([[], [Post("102", "正文", None)]])
            service = MonitorService(settings, x, FakeFeishuClient(), state)
            service.targets["second"] = settings
            service.clients["second"] = FakeFeishuClient()
            with self.assertNoLogs("x2feishu_monitor", level="INFO"):
                service.run_cycle()
            with self.assertLogs("x2feishu_monitor", level="INFO") as logs:
                service.run_cycle()
            self.assertEqual(len(logs.records), 1)
            self.assertIn("已送达 2 个机器人", logs.output[0])
            self.assertNotIn("正文", logs.output[0])

    def test_repeated_failure_and_summary(self):
        """连续相同错误只告警一次，限流等待结束且采集成功后记录恢复。"""
        service = Mock()
        stop = Mock()
        stop.is_set.side_effect = [False] * 4 + [True]

        def poll(source):
            n = service.run_cycle.call_count
            if n < 3:
                raise ExternalServiceError("HTTP 429")
            service.deferred = n == 3
            return 0

        service.run_cycle.side_effect = poll
        with (
            patch(
                "x2feishu_monitor.app.time.monotonic",
                side_effect=[0, 0, 1, 90, 91, 180, 181, 3600, 3601],
            ),
            self.assertLogs("x2feishu_monitor", level="INFO") as logs,
        ):
            run_forever(service, Mock(), "did", 90, stop)
        self.assertEqual(len(logs.records), 3)
        self.assertIn("HTTP 429", logs.output[0])
        self.assertIn("轮询 2 次，失败 2 次，限流跳过 1 次", logs.output[1])
        self.assertIn("恢复正常", logs.output[2])
