"""从 TOML 和进程环境加载服务配置。"""

from __future__ import annotations

import hashlib
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlparse


class ConfigError(ValueError):
    """表示环境变量配置不完整或格式不正确。"""


def _required(environ: Mapping[str, str], name: str) -> str:
    """读取必填环境变量并清理首尾空白。"""
    value = environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"缺少必填环境变量：{name}")
    return value


def _integer(
    environ: Mapping[str, str],
    name: str,
    default: int,
    minimum: int,
    maximum: int | None = None,
) -> int:
    """读取带范围约束的整数环境变量。"""
    raw_value = environ.get(name, str(default)).strip()
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是整数") from exc
    if value < minimum or (maximum is not None and value > maximum):
        range_text = (
            f"{minimum} 到 {maximum}" if maximum is not None else f"不小于 {minimum}"
        )
        raise ConfigError(f"{name} 必须位于{range_text}之间")
    return value


def _boolean(environ: Mapping[str, str], name: str, default: bool) -> bool:
    """读取布尔环境变量。"""
    raw_value = environ.get(name, str(default)).strip().lower()
    truthy = {"1", "true", "yes", "on"}
    falsy = {"0", "false", "no", "off"}
    if raw_value in truthy:
        return True
    if raw_value in falsy:
        return False
    raise ConfigError(f"{name} 必须是 true 或 false")


@dataclass(frozen=True, slots=True)
class Robot:
    """以稳定名称区分接收方。"""

    name: str
    webhook: str
    keyword: str
    x_alerts: bool = False


@dataclass(frozen=True, slots=True)
class Settings:
    """服务的全部运行配置。"""

    x_bearer_token: str
    x_user_id: str
    x_username: str
    feishu_webhook_url: str
    feishu_keyword: str
    state_db_path: Path
    poll_interval_seconds: int
    request_timeout_seconds: int
    x_max_results: int
    x_max_pages_per_poll: int
    include_replies: bool
    include_retweets: bool
    initial_since_id: str | None
    feishu_message_max_length: int
    display_utc_offset: str
    translation_enabled: bool
    translation_api_url: str | None
    translation_api_key: str | None
    translation_model: str | None
    translation_target_language: str
    translation_timeout_seconds: int
    log_level: str
    robots: tuple[Robot, ...] = ()
    x_enabled: bool = True
    display_name: str = ""
    did_enabled: bool = False
    did_url: str = ""
    did_interval: int = 90
    reconcile_interval: int = 900
    image_app_id: str = ""
    image_app_secret: str = field(default="", repr=False)

    @classmethod
    def load(
        cls, path: Path = Path("config.toml"), environ: Mapping[str, str] | None = None
    ) -> Settings:
        """加载运行配置。

        功能说明：读取本地列表，解析机器人地址、可选关键词和服务密钥。
        参数 path：配置文件位置。
        参数 environ：密钥映射，默认读取进程环境。
        返回值：通过校验的服务配置。
        """
        secrets = os.environ if environ is None else environ
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
            x = data["x"]
            did = data["didcodexreset"]
            robots = _robots(data["feishu"]["robots"], secrets)
            values = {}
            for group, prefix in [
                ("monitor", ""),
                ("translation", "TRANSLATION_"),
                ("x", "X_"),
                ("feishu", "FEISHU_"),
            ]:
                for k, v in data[group].items():
                    if k not in ("robots", "enabled", "display_name"):
                        values[prefix + k.upper()] = str(v)
            for k in ("POLL_INTERVAL_SECONDS", "INITIAL_SINCE_ID"):
                values[k] = values.pop("X_" + k, "60" if k.startswith("POLL") else "")
            x_enabled, did_enabled = _flag(x, "enabled"), _flag(did, "enabled")
            if not (x_enabled or did_enabled):
                raise ConfigError("至少启用一个数据源")
            base = did["base_url"].rstrip("/")
            if urlparse(base).scheme != "https" or not urlparse(base).hostname:
                raise ConfigError("Did 地址必须为 HTTPS")
            values.update(
                X_BEARER_TOKEN=secrets.get("X_BEARER_TOKEN", ""),
                FEISHU_WEBHOOK_URL=robots[0].webhook,
                FEISHU_KEYWORD=robots[0].keyword,
                TRANSLATION_API_KEY=secrets.get("TRANSLATION_API_KEY", ""),
                TRANSLATION_ENABLED=str(_flag(data["translation"], "enabled")),
                DID_INTERVAL=str(did["poll_interval_seconds"]),
                RECONCILE_INTERVAL=str(did.get("reconcile_interval_seconds", 900)),
            )
            return replace(
                cls.from_env(values, x_enabled=x_enabled),
                robots=tuple(robots),
                image_app_id=secrets.get("FEISHU_APP_ID_A", "").strip(),
                image_app_secret=secrets.get("FEISHU_APP_SECRET_A", "").strip(),
                display_name=x.get("display_name", "").strip(),
                x_enabled=x_enabled,
                did_enabled=did_enabled,
                reconcile_interval=_integer(values, "RECONCILE_INTERVAL", 900, 90),
                did_url=base,
                did_interval=_integer(values, "DID_INTERVAL", 90, 60),
            )
        except (
            OSError,
            KeyError,
            TypeError,
            AttributeError,
            tomllib.TOMLDecodeError,
        ) as exc:
            raise ConfigError(f"请检查配置文件 {path}：{exc}") from exc

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None, *, x_enabled: bool = True
    ) -> Settings:
        """从环境变量构建配置。

        功能说明：读取、校验并规范化监控服务需要的全部环境变量。
        参数 x_enabled：是否要求 X 凭证。
        参数 environ：环境变量映射；为空时读取当前进程环境。
        返回值：校验通过的不可变 Settings 配置对象。
        """
        values = os.environ if environ is None else environ
        user_id = _required(values, "X_USER_ID")
        if not user_id.isdigit():
            raise ConfigError("X_USER_ID 必须是纯数字用户 ID")

        webhook_url = _required(values, "FEISHU_WEBHOOK_URL")
        parsed_webhook = urlparse(webhook_url)
        if parsed_webhook.scheme != "https" or not parsed_webhook.netloc:
            raise ConfigError("FEISHU_WEBHOOK_URL 必须是有效的 HTTPS 地址")

        initial_since_id = values.get("INITIAL_SINCE_ID", "").strip() or None
        if initial_since_id is not None and not initial_since_id.isdigit():
            raise ConfigError("INITIAL_SINCE_ID 必须是纯数字帖子 ID")

        log_level = values.get("LOG_LEVEL", "INFO").strip().upper()
        if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ConfigError("LOG_LEVEL 必须是标准日志级别")

        display_utc_offset = values.get("DISPLAY_UTC_OFFSET", "+08:00").strip()
        offset_match = re.fullmatch(r"([+-])(\d{2}):([0-5]\d)", display_utc_offset)
        if offset_match is None:
            raise ConfigError("DISPLAY_UTC_OFFSET 必须使用 +08:00 形式")
        offset_hours = int(offset_match.group(2))
        offset_minutes = int(offset_match.group(3))
        if offset_hours > 14 or (offset_hours == 14 and offset_minutes != 0):
            raise ConfigError("DISPLAY_UTC_OFFSET 必须位于 -14:00 到 +14:00 之间")

        translation_enabled = _boolean(values, "TRANSLATION_ENABLED", False)
        translation_api_url = values.get("TRANSLATION_API_URL", "").strip() or None
        translation_model = values.get("TRANSLATION_MODEL", "").strip() or None
        if translation_enabled:
            if translation_api_url is None:
                raise ConfigError("启用翻译时必须配置 TRANSLATION_API_URL")
            parsed_translation_url = urlparse(translation_api_url)
            if (
                parsed_translation_url.scheme not in {"http", "https"}
                or not parsed_translation_url.netloc
            ):
                raise ConfigError("TRANSLATION_API_URL 必须是有效的 HTTP 或 HTTPS 地址")
            if translation_model is None:
                raise ConfigError("启用翻译时必须配置 TRANSLATION_MODEL")

        translation_target_language = values.get(
            "TRANSLATION_TARGET_LANGUAGE", "简体中文"
        ).strip()
        if not translation_target_language:
            raise ConfigError("TRANSLATION_TARGET_LANGUAGE 不能为空")

        return cls(
            x_bearer_token=_required(values, "X_BEARER_TOKEN") if x_enabled else "",
            x_user_id=user_id,
            x_username=_required(values, "X_USERNAME").lstrip("@"),
            feishu_webhook_url=webhook_url,
            feishu_keyword=_required(values, "FEISHU_KEYWORD"),
            state_db_path=Path(values.get("STATE_DB_PATH", "/data/state.db").strip()),
            poll_interval_seconds=_integer(values, "POLL_INTERVAL_SECONDS", 60, 30),
            request_timeout_seconds=_integer(
                values, "REQUEST_TIMEOUT_SECONDS", 20, 1, 120
            ),
            x_max_results=_integer(values, "X_MAX_RESULTS", 100, 5, 100),
            x_max_pages_per_poll=_integer(values, "X_MAX_PAGES_PER_POLL", 10, 1, 100),
            include_replies=_boolean(values, "X_INCLUDE_REPLIES", False),
            include_retweets=_boolean(values, "X_INCLUDE_RETWEETS", False),
            initial_since_id=initial_since_id,
            feishu_message_max_length=_integer(
                values, "FEISHU_MESSAGE_MAX_LENGTH", 19000, 500, 30000
            ),
            display_utc_offset=display_utc_offset,
            translation_enabled=translation_enabled,
            translation_api_url=translation_api_url,
            translation_api_key=values.get("TRANSLATION_API_KEY", "").strip() or None,
            translation_model=translation_model,
            translation_target_language=translation_target_language,
            translation_timeout_seconds=_integer(
                values, "TRANSLATION_TIMEOUT_SECONDS", 30, 1, 120
            ),
            log_level=log_level,
        )


def _flag(section: dict, key: str) -> bool:
    """检查开关类型。"""
    if not isinstance(section[key], bool):
        raise ConfigError(f"{key} 必须为布尔值")
    return section[key]


def _robots(bots: list, secrets: Mapping[str, str]) -> list[Robot]:
    """解析飞书机器人列表。

    功能说明：按地址生成稳定队列标识，并校验重复地址和名称。
    参数 bots：Webhook 字符串或包含独立配置的机器人表。
    参数 secrets：环境变量映射，提供默认关键词和可选的凭证引用。
    返回值：已启用的机器人列表。
    """
    if not isinstance(bots, list):
        raise ConfigError("feishu.robots 必须是数组")
    robots = []
    for index, item in enumerate(bots, 1):
        bot = {"webhook": item} if isinstance(item, str) else item
        if not isinstance(bot, dict):
            raise ConfigError(f"机器人第 {index} 项应为地址或配置表")
        if "enabled" in bot and not _flag(bot, "enabled"):
            continue
        url = (
            bot["webhook"].strip()
            if "webhook" in bot
            else _required(secrets, bot["webhook_env"])
        )
        parsed = urlparse(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or any(ch.isspace() for ch in url)
        ):
            raise ConfigError(f"第 {index} 个机器人需要有效的 HTTPS 地址")
        name = (
            bot["name"].strip()
            if "name" in bot
            else "bot-" + hashlib.sha256(url.encode()).hexdigest()[:16]
        )
        if not name or any(r.name == name or r.webhook == url for r in robots):
            raise ConfigError("机器人名称不能为空，名称和地址均须唯一")
        keyword = (
            _required(bot, "keyword")
            if "keyword" in bot
            else _required(secrets, bot.get("keyword_env", "FEISHU_KEYWORD"))
        )
        alerts = "x_alerts" in bot and _flag(bot, "x_alerts")
        if alerts and any(r.x_alerts for r in robots):
            raise ConfigError("仅允许一个机器人接收 X 异常告警")
        robots.append(Robot(name, url, keyword, alerts))
    if not robots:
        raise ConfigError("需要至少一个启用的机器人")
    return robots
