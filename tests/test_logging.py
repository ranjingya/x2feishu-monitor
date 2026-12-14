"""验证常驻服务的日志密度和故障恢复提示。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from tests.test_monitor import (
    FakeFeishuClient,
    FakeResponse,
    FakeSession,
    FakeXClient,
    make_settings,
)
from x2feishu_monitor.app import run_forever
from x2feishu_monitor.clients import (
    DidClient,
    DidLimit,
    ExternalServiceError,
    FeishuClient,
    XClient,
)
from x2feishu_monitor.models import Post
from x2feishu_monitor.service import MonitorService
from x2feishu_monitor.state import StateStore
from x2feishu_monitor.translation import TranslationClient, TranslationError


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

    def test_x_details(self):
        """保留接口诊断字段，排除凭证、响应正文及多余换行。"""
        settings = make_settings(Path("test.db"))
        resp = FakeResponse(
            {
                "errors": [
                    {
                        "title": "额度不足",
                        "detail": "稍后重试\nBearer secret " + settings.x_bearer_token,
                    }
                ],
                "data": "帖子正文",
            },
            402,
        )
        resp.headers = {"x-request-id": "id-123"}
        client = XClient(settings, FakeSession([resp]))
        with self.assertRaises(ExternalServiceError) as result:
            client.fetch_posts("123")
        message = str(result.exception)
        for expected in (
            "HTTP 402",
            "额度不足",
            "稍后重试",
            "id-123",
            "页码=1",
            "since_id=123",
        ):
            self.assertIn(expected, message)
        for secret in ("帖子正文", "secret", settings.x_bearer_token, "\n"):
            self.assertNotIn(secret, message)

    def test_service_errors(self):
        """飞书和翻译错误保留业务原因，限流保留等待时间。"""
        settings = make_settings(
            Path("test.db"),
            {
                "TRANSLATION_ENABLED": "true",
                "TRANSLATION_MODEL": "model",
                "TRANSLATION_API_URL": "https://example.org",
                "TRANSLATION_API_KEY": "private-key",
            },
        )
        response = FakeResponse(
            {"code": 19024, "msg": "关键词不匹配 " + settings.feishu_webhook_url}
        )
        with self.assertRaises(ExternalServiceError) as result:
            FeishuClient(settings, FakeSession([response])).send_card({})
        self.assertIn("code=19024", str(result.exception))
        self.assertIn("关键词不匹配", str(result.exception))
        self.assertNotIn(settings.feishu_webhook_url, str(result.exception))
        response = FakeResponse({"error": {"message": "余额不足 private-key"}}, 402)
        with self.assertRaises(TranslationError) as error:
            TranslationClient(settings, FakeSession([response])).translate("原文")
        self.assertIn("余额不足", str(error.exception))
        self.assertNotIn("private-key", str(error.exception))
        response = FakeResponse({"detail": "请求过多"}, 429)
        response.headers = {"Retry-After": "120"}
        with self.assertRaises(DidLimit) as limit:
            DidClient(settings, FakeSession([response])).page(2, "reset_completed")
        self.assertIn("页码=2", str(limit.exception))
        self.assertIn("等待 120 秒", str(limit.exception))
        session = Mock()
        session.get.side_effect = requests.ReadTimeout("secret")
        with self.assertRaisesRegex(ExternalServiceError, "读取超时"):
            DidClient(settings, session).status()

    def test_repeat_details(self):
        """请求标识变化不影响同类错误合并。"""
        service = Mock(deferred=False)
        service.run_cycle.side_effect = [
            ExternalServiceError(f"HTTP 503 | 请求ID=id-{n}") for n in range(1, 11)
        ] + [0]
        stop = Mock()
        stop.is_set.side_effect = [False] * 11 + [True]
        with self.assertLogs("x2feishu_monitor", level="INFO") as logs:
            run_forever(service, Mock(), "x", 60, stop)
        self.assertEqual(len(logs.records), 3)
        self.assertIn("耗时", logs.output[0])
        self.assertIn("请求ID=id-10", logs.output[1])
        self.assertIn("此前连续失败 10 轮", logs.output[2])
