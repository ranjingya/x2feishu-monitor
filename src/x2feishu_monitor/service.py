"""协调两路采集与飞书投递。"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

from .cards import build_post_card, build_reset_card, split_card
from .clients import DidClient, DidLimit, ExternalServiceError, FeishuClient, XClient
from .config import Settings
from .state import StateStore
from .translation import TranslationClient, TranslationError

LOGGER = logging.getLogger(__name__)


def destinations(settings):
    """构建每个机器人的独立配置。"""
    return {
        r.name: replace(
            settings, feishu_keyword=r.keyword, feishu_webhook_url=r.webhook
        )
        for r in settings.robots
    } or {"main": settings}


def build_test_card(settings: Settings) -> dict[str, Any]:
    """生成用于验证飞书 Webhook 的测试卡片。"""
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "green",
            "title": {
                "tag": "plain_text",
                "content": f"【{settings.feishu_keyword}】连接测试成功",
            },
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "X2Feishu Monitor 已成功连接飞书机器人。",
                },
            }
        ],
    }


class MonitorService:
    """协调 X 查询、飞书推送与状态持久化。"""

    def __init__(
        self,
        settings: Settings,
        x_client: XClient,
        feishu_client: FeishuClient,
        state_store: StateStore,
        translation_client: TranslationClient | None = None,
        did_client: DidClient | None = None,
    ) -> None:
        """初始化监控服务。

        功能说明：注入配置、外部客户端和状态存储，形成可测试的主流程对象。
        参数 settings：服务运行配置。
        参数 x_client：X API 客户端。
        参数 feishu_client：飞书 Webhook 客户端。
        参数 state_store：SQLite 状态存储。
        参数 did_client：可选的重置事件客户端。
        参数 translation_client：可选的帖子翻译客户端。
        返回值：无。
        """
        self.settings = settings
        self.x_client = x_client
        self.targets = destinations(settings)
        self.clients = {
            name: (feishu_client if i == 0 else FeishuClient(config))
            for i, (name, config) in enumerate(self.targets.items())
        }
        self.did = did_client or DidClient(settings)
        self.state_store = state_store
        self.translation_client = translation_client

    def initialize(self) -> None:
        """建立首次运行基线。

        功能说明：首次启动时使用指定游标或当前最新帖子作为基线，不推送历史内容。
        参数：无。
        返回值：无。
        """
        if self.state_store.get("initialized") == "1":
            return

        LOGGER.info("开始初始化监控基线")
        baseline_id = self.settings.initial_since_id
        if baseline_id is None:
            latest_posts = self.x_client.fetch_posts(
                since_id=None,
                max_pages=1,
                max_results=5,
                require_complete=False,
            )
            if latest_posts:
                baseline_id = max(latest_posts, key=lambda post: int(post.id)).id

        if baseline_id:
            self.state_store.set("last_seen_id", baseline_id)
            LOGGER.info("监控基线已保存：post_id=%s", baseline_id)
        else:
            LOGGER.info("目标用户暂无帖子，后续出现的首批帖子将正常推送")
        self.state_store.set("initialized", "1")
        LOGGER.info("监控基线初始化完成")

    def _queue(self, source, event, item, progress):
        """构建并保存每个机器人的待发卡片。

        功能说明：共享一次翻译结果，优先采用 Did 自带译文。
        参数 source：来源标识。
        参数 event：事件唯一键。
        参数 item：推文或重置记录。
        参数 progress：随卡片提交的进度。
        返回值：无。
        """
        is_x = source == "x"
        build = build_post_card if is_x else build_reset_card
        text = item.text if is_x else item.get("text")
        translation = (
            self.state_store.get("translation:" + event)
            if is_x
            else (item.get("translatedText") or "").strip()
        )
        failed = False
        if not translation and text and self.translation_client:
            try:
                translation = self.translation_client.translate(text)
            except TranslationError as exc:
                failed = True
                LOGGER.warning("翻译失败，保留原文：%s %s", event, exc)
        cards = {
            name: split_card(
                build(item, config, translation, failed),
                config.feishu_message_max_length,
            )
            for name, config in self.targets.items()
        }
        self.state_store.enqueue(source, event, cards, progress)
        if is_x:
            self.state_store.delete("translation:" + event)
        LOGGER.info("已入队：%s %s，机器人数量=%d", source, event, len(cards))

    def _deliver(self, source, name):
        """按顺序投递一个机器人待发的卡片。

        功能说明：单张确认，失败保留队列并等待下个周期。
        参数 source：来源标识。
        参数 name：机器人名称。
        返回值：成功推送的事件集合。
        """
        sent = set()
        for seq, event, raw in self.state_store.pending(source, name):
            self.clients[name].send_card(json.loads(raw))
            self.state_store.acknowledge(seq)
            sent.add(event)
            LOGGER.info("投递成功：%s %s 机器人=%s", source, event, name)
        return sent

    def run_cycle(self, source="x"):
        """独立执行一个来源的一轮采集和投递。

        功能说明：采集异常时仍尝试清空积压，各机器人并行投递。
        参数 source：x 或 did。
        返回值：本轮送达的不同事件数。
        """
        LOGGER.info("开始轮询 %s", source)
        failed = []
        sent = set()
        try:
            if source == "x":
                self._poll_x()
            else:
                self._poll_did()
        finally:
            with ThreadPoolExecutor(max_workers=len(self.targets)) as pool:
                tasks = {
                    name: pool.submit(self._deliver, source, name)
                    for name in self.targets
                }
                for name, task in tasks.items():
                    try:
                        sent.update(task.result())
                    except ExternalServiceError as exc:
                        failed.append(name)
                        LOGGER.warning(
                            "机器人 %s 投递失败，保留待发消息：%s", name, exc
                        )
        if failed:
            raise ExternalServiceError("投递失败：" + ",".join(failed))
        LOGGER.info("%s 轮询完成，已发送事件数=%d", source, len(sent))
        return len(sent)

    def _poll_x(self):
        """采集 X 推文。

        功能说明：首次建立基线，此后按帖子编号升序入队。
        参数：无。
        返回值：无。
        """
        if self.state_store.get("initialized") != "1":
            self.initialize()
            return
        last = self.state_store.get("last_seen_id")
        for post in sorted(
            self.x_client.fetch_posts(since_id=last), key=lambda p: int(p.id)
        ):
            if last and int(post.id) <= int(last):
                continue
            self._queue("x", post.id, post, {"last_seen_id": post.id})
            last = post.id

    def _poll_did(self):
        """采集重置公告。

        功能说明：首次保存当前记录，以后按稳定信号及事件类型去重，跨页追赶新增公告。
        参数：无。
        返回值：无。
        """
        store = self.state_store
        if float(store.get("did:retry") or 0) > time.time():
            LOGGER.warning("Did 尚在限流等待期")
            return
        try:
            self._sync_did()
        except DidLimit as exc:
            store.set("did:retry", str(time.time() + exc.seconds))
            raise

    def _sync_did(self):
        """合并状态快照与分类历史。

        功能说明：首次只建基线，定期按分类游标补齐快照之间的短暂事件。
        参数：无。
        返回值：无。
        """
        store = self.state_store
        first = not store.get("did:initialized")
        now = time.time()
        changes = {}
        records = {}

        def collect(r):
            if (
                not isinstance(r, dict)
                or not r.get("id")
                or r.get("kind") not in ("reset_scheduled", "reset_completed")
            ):
                raise ExternalServiceError("Did 事件字段异常")
            identity = r.get("signalId") or r["id"]
            key = f"did:{r['kind']}:{identity}"
            records.setdefault(key, r)
            return key

        for r in self.did.status():
            collect(r)
        if (
            first
            or now - float(store.get("did:checked") or 0)
            >= self.settings.reconcile_interval
        ):
            for kind in ("reset_scheduled", "reset_completed"):
                cursor = "did:head:" + kind
                previous = store.get(cursor)
                page = 1
                while True:
                    items, more = self.did.page(page, kind)
                    keys = []
                    for r in items:
                        keys.append(collect(r))
                        if keys[-1] == previous:
                            break
                    if page == 1 and keys:
                        changes[cursor] = keys[0]
                    if first or previous in keys or not more or not items:
                        break
                    page += 1
                    if page > 100:
                        raise ExternalServiceError("Did 分页超限")
            changes["did:checked"] = str(now)
        if first:
            changes.update(dict.fromkeys(records, "1"))
            changes["did:initialized"] = "1"
            LOGGER.info("Did 已建立基线，共 %d 条", len(records))
        else:

            def timestamp(pair):
                r = pair[1]
                return (
                    r.get("announcedAt")
                    or r.get("effectiveAt")
                    or r.get("completedAt")
                    or ""
                )

            for key, record in sorted(records.items(), key=timestamp):
                if not store.get(key):
                    self._queue("did", key, record, {key: "1"})
        if changes:
            store.enqueue("did", "", {}, changes)
