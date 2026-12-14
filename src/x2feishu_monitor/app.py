"""服务命令行入口与常驻主循环。"""

from __future__ import annotations

import argparse
import logging
import re
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from x2feishu_monitor.clients import ExternalServiceError, FeishuClient, XClient
from x2feishu_monitor.config import ConfigError, Settings
from x2feishu_monitor.service import MonitorService, build_test_card, destinations
from x2feishu_monitor.state import StateStore
from x2feishu_monitor.translation import TranslationClient

LOGGER = logging.getLogger(__name__)


def configure_logging(level: str) -> None:
    """配置标准输出日志。"""
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.basicConfig(
        level=getattr(logging, level),
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def build_service(settings: Settings) -> tuple[MonitorService, StateStore]:
    """构建完整监控服务。

    功能说明：创建 SQLite 状态库、X 客户端、飞书客户端和业务服务实例。
    参数 settings：已经校验的运行配置。
    返回值：MonitorService 与 StateStore 组成的元组。
    """
    state_store = StateStore(settings.state_db_path)
    translation_client = (
        TranslationClient(settings) if settings.translation_enabled else None
    )
    service = MonitorService(
        settings=settings,
        x_client=XClient(settings),
        feishu_client=FeishuClient(settings),
        state_store=state_store,
        translation_client=translation_client,
    )
    return service, state_store


def run_forever(
    service: MonitorService,
    state_store: StateStore,
    source: str,
    interval_seconds: int,
    stop_event: threading.Event,
) -> None:
    """持续执行监控轮询。

    功能说明：按固定周期运行监控，记录每轮结果，并在异常后继续下一轮。
    参数 service：负责单轮查询和推送的监控服务。
    参数 state_store：用于更新容器健康检查心跳的状态库。
    参数 source：数据来源标识。
    参数 interval_seconds：两轮开始时间之间的目标间隔秒数。
    参数 stop_event：收到退出信号后用于终止等待和主循环的事件。
    返回值：无。
    """
    label = source.upper()
    report_at = time.monotonic() + 3600
    rounds = failures = deferred = 0
    previous_error = None
    repeats = 0
    consecutive = 0
    while not stop_event.is_set():
        started_at = time.monotonic()
        if started_at >= report_at:
            LOGGER.info(
                "%s 小时汇总 | 轮询 %d 次，失败 %d 次，限流跳过 %d 次",
                label,
                rounds - deferred,
                failures,
                deferred,
            )
            rounds = failures = deferred = 0
            report_at = started_at + 3600
        rounds += 1
        started_request = time.perf_counter()
        try:
            service.run_cycle(source)
        except (ExternalServiceError, ValueError) as exc:
            failures += 1
            consecutive += 1
            signature = re.sub(r"请求ID=[^ |]+", "请求ID", str(exc))
            repeats = repeats + 1 if signature == previous_error else 1
            previous_error = signature
            level = (
                logging.WARNING if repeats == 1 or repeats % 10 == 0 else logging.DEBUG
            )
            LOGGER.log(
                level,
                "%s 连续失败 %d 轮 | 本轮耗时 %.2f 秒 | %s | 后续自动重试",
                label,
                consecutive,
                time.perf_counter() - started_request,
                exc,
            )
        except Exception:
            failures += 1
            consecutive += 1
            previous_error = "未预期异常"
            LOGGER.exception("%s 轮询异常，下轮重试", label)
        else:
            if service.deferred:
                deferred += 1
            elif previous_error is not None:
                LOGGER.info("%s 轮询恢复正常，此前连续失败 %d 轮", label, consecutive)
                consecutive = 0
                repeats = 0
                previous_error = None
        finally:
            state_store.touch_heartbeat(source)

        elapsed_seconds = time.monotonic() - started_at
        wait_seconds = max(1.0, interval_seconds - elapsed_seconds)
        stop_event.wait(wait_seconds)
    LOGGER.debug("%s 轮询已停止", label)


def run_healthcheck(settings: Settings) -> int:
    """执行容器健康检查。

    功能说明：检查主循环心跳是否存在且未超过三个轮询周期。
    参数 settings：包含数据库路径和轮询间隔的运行配置。
    返回值：健康返回 0，不健康返回 1。
    """
    state_store = StateStore(settings.state_db_path)
    for source, interval in schedules(settings).items():
        age = state_store.heartbeat_age_seconds(source)
        if age is None or age > max(180, interval * 3):
            LOGGER.error("%s 心跳异常：%s", source, age)
            return 1
    return 0


def schedules(settings):
    """获取各启用来源的轮询间隔。"""
    result = {}
    if settings.x_enabled:
        result["x"] = settings.poll_interval_seconds
    if settings.did_enabled:
        result["did"] = settings.did_interval
    return result


def _build_parser() -> argparse.ArgumentParser:
    """创建命令行参数解析器。"""
    parser = argparse.ArgumentParser(description="轮询 X 用户新帖子并推送到飞书")
    parser.add_argument("--once", action="store_true", help="只执行一轮后退出")
    parser.add_argument(
        "--healthcheck", action="store_true", help="检查主循环心跳后退出"
    )
    parser.add_argument(
        "--test-feishu", action="store_true", help="发送飞书连接测试消息后退出"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """启动监控服务。

    功能说明：解析命令行、加载配置，并按常驻、单轮或健康检查模式运行。
    参数 argv：可选命令行参数列表；为空时读取当前进程参数。
    返回值：进程退出码，0 表示成功。
    """
    args = _build_parser().parse_args(argv)
    try:
        settings = Settings.load()
    except ConfigError as exc:
        logging.basicConfig(level=logging.ERROR)
        LOGGER.error("配置加载失败：%s", exc)
        return 2

    configure_logging(settings.log_level)
    if args.healthcheck:
        return run_healthcheck(settings)
    if args.test_feishu:
        status = 0
        for name, config in destinations(settings).items():
            try:
                FeishuClient(config).send_card(build_test_card(config))
                LOGGER.info("%s 连接测试成功", name)
            except ExternalServiceError as exc:
                LOGGER.error("%s 连接测试失败：%s", name, exc)
                status = 1
        return status

    jobs = schedules(settings)
    if args.once:
        status = 0
        for source in jobs:
            service, store = build_service(settings)
            try:
                count = service.run_cycle(source)
                store.touch_heartbeat(source)
                LOGGER.info("%s 单轮完成，送达事件数=%d", source.upper(), count)
            except (ExternalServiceError, ValueError) as exc:
                LOGGER.error("%s 单轮执行失败：%s", source, exc)
                status = 1
        return status

    LOGGER.info(
        "监控启动 | %s | 飞书机器人 %d 个",
        "，".join(
            f"{name.upper()} 每 {interval} 秒" for name, interval in jobs.items()
        ),
        len(settings.robots),
    )
    stop_event = threading.Event()

    def handle_signal(signum: int, _frame: object) -> None:
        """收到系统退出信号后通知主循环安全停止。"""
        LOGGER.info("收到退出信号：signal=%s", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = []
        for source, interval in jobs.items():
            service, store = build_service(settings)
            futures.append(
                pool.submit(run_forever, service, store, source, interval, stop_event)
            )
        try:
            for task in as_completed(futures):
                task.result()
        finally:
            stop_event.set()
    LOGGER.info("监控已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
