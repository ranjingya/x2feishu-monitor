"""协调两路采集与飞书投递。"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from itertools import groupby
from typing import Any

from .cards import build_post_card, build_reset_card, local_time, md, plain, split_card
from .clients import DidClient, DidLimit, ExternalServiceError, FeishuClient, XClient
from .config import Settings
from .images import ImageUploader
from .state import StateStore
from .translation import TranslationClient, TranslationError

LOGGER = logging.getLogger(__name__)
X_FAILURE_LIMIT = 10
X_FAILURE_WINDOW = 3600
DID_PAGE_LIMIT = 2
DID_BATCH_LIMIT = 5
DID_OVERLAP = 900
DID_MAX_AGE = 7200


def did_keys(record):
    """按类型生成兼容旧库的信号键和来源推文键。"""
    if (
        not isinstance(record, dict)
        or not record.get("id")
        or record.get("kind") not in ("reset_scheduled", "reset_completed")
    ):
        raise ExternalServiceError("Did 事件字段异常")
    kind = record["kind"]
    signal = record.get("signalId") or record["id"]
    post = (record.get("source") or {}).get("postId") or record["id"]
    return f"did:{kind}:{signal}", f"did:post:{kind}:{post}"


def did_timestamp(value):
    """只接受带时区的接口时间。"""
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.timestamp() if stamp.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def did_event_time(record, now, cutoff):
    """判断事件是否仍可通知。

    参数 record：Did 记录。参数 now：当前时间戳。参数 cutoff：补查起点。
    返回值：用于排序的时间戳，过期或时间异常时返回空值。
    """
    announced = record.get("announcedAt")
    effective = record.get("effectiveAt")
    if record["kind"] == "reset_scheduled":
        deadline = effective or (record.get("scheduleWindow") or {}).get("endAt")
        if deadline and (did_timestamp(deadline) or 0) <= now:
            return None
    elif not announced:
        # 人工确认可能晚于实际生效时间。
        cutoff = now - DID_MAX_AGE
    stamp = did_timestamp(announced or effective or record.get("completedAt"))
    if stamp is None or stamp < cutoff:
        return None
    return stamp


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
        self.deferred = False
        self.settings = settings
        self.x_client = x_client
        self.targets = destinations(settings)
        self.clients = {
            name: (feishu_client if i == 0 else FeishuClient(config))
            for i, (name, config) in enumerate(self.targets.items())
        }
        self.did = did_client or DidClient(settings)
        self.images = (
            ImageUploader(settings)
            if settings.image_app_id and settings.image_app_secret
            else None
        )
        self.state_store = state_store
        self.translation_client = translation_client

    def _fetch_x(self, **kwargs):
        """读取 X 并跟踪整轮结果。

        功能说明：分页和 HTTP 重试合计一次，成功空响应也重置计数。
        参数 kwargs：传给 X 客户端的游标和分页选项。
        返回值：完整推文列表，失败时向上抛出采集异常。
        """
        target = next((r for r in self.settings.robots if r.x_alerts), None)
        try:
            posts = self.x_client.fetch_posts(**kwargs)
        except (ExternalServiceError, ValueError) as exc:
            if target:
                self._record_failure(target, exc)
            raise
        if self.state_store.get("x:failures"):
            self.state_store.delete("x:failures")
            LOGGER.debug("X 接口恢复正常，连续失败次数已清零")
        return posts

    def _record_failure(self, target, error):
        """按滚动窗口判定是否告警。

        功能说明：保存最近一小时的连续失败时间，当天首次达到阈值时生成单群告警。
        参数 target：指定的飞书告警机器人。
        参数 error：本轮最终的 X 采集异常。
        返回值：无。
        """
        now = time.time()
        store = self.state_store
        timestamps = json.loads(store.get("x:failures") or "[]")
        failures = [t for t in timestamps if 0 <= now - t <= X_FAILURE_WINDOW]
        failures.append(now)
        failures = failures[-X_FAILURE_LIMIT:]
        store.set("x:failures", json.dumps(failures))
        LOGGER.debug("X 最近一小时连续获取失败 %d 次", len(failures))
        if len(failures) < X_FAILURE_LIMIT:
            return
        stamp = local_time(datetime.fromtimestamp(now, UTC).isoformat(), self.settings)
        day = stamp[:10]
        if store.get("x:alert_day") == day:
            LOGGER.debug("本日已生成 X 告警，跳过重复通知")
            return
        reason = (
            str(error).split(" | ", 1)[0]
            if isinstance(error, ExternalServiceError)
            and str(error).startswith(("X API 返回 HTTP ", "X API Credits"))
            else "请求失败或接口响应异常"
        )
        card = {
            "header": {
                "template": "red",
                "title": plain(f"【{target.keyword}】X 接口连续获取失败"),
            },
            "elements": [
                md(
                    f"**@{self.settings.x_username} 最近一小时内连续 {X_FAILURE_LIMIT} 次获取失败**\n"
                    f"最近一次失败时间：{stamp}\n{reason}\n请检查 X 接口状态、账户余额和服务日志。"
                )
            ],
        }
        store.enqueue("x-alert", day, {target.name: [card]}, {"x:alert_day": day})
        LOGGER.debug("已生成 X 接口告警，日期=%s", day)

    def _deliver_alert(self):
        """独立投递当日告警，避免普通消息积压影响告警。"""
        for robot in self.settings.robots:
            if not robot.x_alerts:
                continue
            for seq, day, raw in self.state_store.pending("x-alert", robot.name):
                today = local_time(
                    datetime.fromtimestamp(time.time(), UTC).isoformat(),
                    self.settings,
                    "%Y-%m-%d",
                )
                if day != today:
                    LOGGER.info("跳过过期 X 告警：%s", day)
                else:
                    try:
                        self.clients[robot.name].send_card(json.loads(raw))
                    except ExternalServiceError as exc:
                        LOGGER.warning("X 告警投递失败，下轮重试：%s", exc)
                        return
                    LOGGER.info("X 告警已发送：%s", day)
                self.state_store.acknowledge(seq)

    def initialize(self) -> None:
        """建立首次运行基线。

        功能说明：首次启动时使用指定游标或当前最新帖子作为基线，不推送历史内容。
        参数：无。
        返回值：无。
        """
        if self.state_store.get("initialized") == "1":
            return

        LOGGER.debug("开始初始化监控基线")
        baseline_id = self.settings.initial_since_id
        if baseline_id is None:
            latest_posts = self._fetch_x(
                since_id=None,
                max_pages=1,
                max_results=5,
                require_complete=False,
            )
            if latest_posts:
                baseline_id = max(latest_posts, key=lambda post: int(post.id)).id

        if baseline_id:
            self.state_store.set("last_seen_id", baseline_id)
        self.state_store.set("initialized", "1")
        LOGGER.info("X 已建立基线，最新推文=%s", baseline_id or "暂无")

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
                LOGGER.warning(
                    "%s 事件=%s 模型=%s 翻译失败，保留原文：%s",
                    source.upper(),
                    event,
                    self.settings.translation_model,
                    exc,
                )
        options = {}
        if is_x and item.image_urls:
            if self.images:
                options["image_keys"] = self.images.upload_all(event, item.image_urls)
            else:
                LOGGER.warning("X 事件=%s 未配置飞书应用 A，发送文字卡片", event)
        cards = {
            name: split_card(
                build(item, config, translation, failed, **options),
                config.feishu_message_max_length,
            )
            for name, config in self.targets.items()
        }
        self.state_store.enqueue(source, event, cards, progress)
        if is_x:
            self.state_store.delete("translation:" + event)
        LOGGER.debug("已入队：%s %s，机器人数量=%d", source, event, len(cards))

    def _deliver(self, source, name):
        """按顺序投递一个机器人待发的卡片。

        功能说明：单张确认，失败保留队列并等待下个周期。
        参数 source：来源标识。
        参数 name：机器人名称。
        返回值：完整送达的事件列表和失败原因。
        """
        sent = []
        rows = self.state_store.pending(source, name)
        for event, pages in groupby(rows, key=lambda row: row[1]):
            for seq, _, raw in pages:
                try:
                    self.clients[name].send_card(json.loads(raw))
                except ExternalServiceError as exc:
                    return sent, f"{name} 事件={event}，{exc}"
                self.state_store.acknowledge(seq)
                LOGGER.debug("%s 卡片已确认，队列编号=%s 机器人=%s", source, seq, name)
            sent.append(event)
        return sent, None

    def run_cycle(self, source="x"):
        """独立执行一个来源的一轮采集和投递。

        功能说明：采集异常时仍尝试清空积压，各机器人并行投递。
        参数 source：x 或 did。
        返回值：本轮送达的不同事件数。
        """
        LOGGER.debug("开始轮询 %s", source)
        self.deferred = False
        failed = []
        delivered = {}
        collected = False
        try:
            if source == "x":
                self._poll_x()
            else:
                self._poll_did()
            collected = True
        finally:
            if source == "x":
                self._deliver_alert()
            with ThreadPoolExecutor(max_workers=len(self.targets)) as pool:
                tasks = {
                    name: pool.submit(self._deliver, source, name)
                    for name in self.targets
                }
                for name, task in tasks.items():
                    events, error = task.result()
                    for event in events:
                        delivered.setdefault(event, []).append(name)
                    if error:
                        failed.append(error)
            for event, names in delivered.items():
                LOGGER.info(
                    "%s 事件=%s 已送达 %d 个机器人：%s",
                    source.upper(),
                    event,
                    len(names),
                    "、".join(names),
                )
            if failed and not collected:
                LOGGER.warning(
                    "%s 飞书投递失败，保留队列待重试：%s",
                    source.upper(),
                    "；".join(failed),
                )
        if failed:
            raise ExternalServiceError("飞书投递失败，已保留队列：" + "；".join(failed))
        LOGGER.debug("%s 轮询完成，送达事件数=%d", source, len(delivered))
        return len(delivered)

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
        for post in sorted(self._fetch_x(since_id=last), key=lambda p: int(p.id)):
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
            self.deferred = True
            LOGGER.debug("Did 尚在限流等待期")
            return
        try:
            self._sync_did()
        except DidLimit as exc:
            store.set("did:retry", str(time.time() + exc.seconds))
            raise

    def _did_history(self, kind, first, changes):
        """有限翻页查找上次游标，丢失时仅建立新基线。

        参数 kind：事件类型。参数 first：是否首次同步。参数 changes：待保存的游标及基线。
        返回值：游标之前的增量记录列表。
        """
        cursor = "did:head:" + kind
        previous = self.state_store.get(cursor)
        rows = []
        for page in range(1, DID_PAGE_LIMIT + 1):
            items, more = self.did.page(page, kind)
            for item in items:
                key, post = did_keys(item)
                if item["kind"] != kind:
                    raise ExternalServiceError("Did 历史记录类型不符")
                if not rows:
                    changes[cursor] = key
                if key == previous:
                    if not self.state_store.get(post):
                        changes[post] = "1"
                    return rows
                rows.append(item)
            if first or not previous or not more or not items:
                break
        if first and not rows:
            changes[cursor] = "empty"
        if first or previous == "empty" or not rows:
            return rows
        LOGGER.warning(
            "Did %s 游标丢失，重建基线，跳过 %d 条历史记录，原游标=%s",
            kind,
            len(rows),
            previous,
        )
        for item in rows:
            changes.update(dict.fromkeys(did_keys(item), "1"))
        return []

    def _sync_did(self):
        """合并实时状态与有限时间内的历史增量，按类型和来源去重。

        参数：无。
        返回值：无。
        """
        store = self.state_store
        first = not store.get("did:initialized")
        now = time.time()
        checked = float(store.get("did:checked") or 0)
        cutoff = max(now - DID_MAX_AGE, checked - DID_OVERLAP)
        changes = {}
        records = list(self.did.status())
        if first or now - checked >= self.settings.reconcile_interval:
            for kind in ("reset_scheduled", "reset_completed"):
                records.extend(self._did_history(kind, first, changes))
            changes["did:checked"] = str(now)

        pending = []
        seen = set()
        for record in records:
            keys = did_keys(record)
            unseen = [
                k
                for k in keys
                if k not in changes and k not in seen and not store.get(k)
            ]
            if first or len(unseen) != len(keys):
                seen.update(keys)
                changes.update(dict.fromkeys(unseen, "1"))
                continue
            stamp = did_event_time(record, now, cutoff)
            if stamp is None:
                LOGGER.debug(
                    "Did 跳过过期或时间异常事件=%s 公告=%s 生效=%s",
                    keys[0],
                    record.get("announcedAt"),
                    record.get("effectiveAt"),
                )
                continue
            seen.update(keys)
            pending.append((stamp, keys, record))

        if first:
            changes["did:initialized"] = "1"
            LOGGER.info(
                "Did 已建立基线，共 %d 条", len({did_keys(r)[0] for r in records})
            )
        elif len(pending) > DID_BATCH_LIMIT:
            LOGGER.warning(
                "Did 新增 %d 条超过上限 %d，仅记录基线，事件=%s",
                len(pending),
                DID_BATCH_LIMIT,
                [keys[0] for _, keys, _ in pending],
            )
            for _, keys, _ in pending:
                changes.update(dict.fromkeys(keys, "1"))
        else:
            for _, keys, record in sorted(pending, key=lambda row: row[0]):
                self._queue("did", keys[0], record, dict.fromkeys(keys, "1"))
        if changes:
            store.enqueue("did", "", {}, changes)
