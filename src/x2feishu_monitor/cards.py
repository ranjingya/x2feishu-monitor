"""生成飞书卡片及长消息分段。"""

import json
import logging
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote, urlsplit

from .config import Settings
from .models import Post

LOGGER = logging.getLogger(__name__)


def local_time(raw, settings, fmt="%Y-%m-%d %H:%M:%S"):
    """按配置转换时间。"""
    if not raw:
        return ""
    offset = settings.display_utc_offset
    zone = timezone(
        timedelta(hours=int(offset[1:3]), minutes=int(offset[4:]))
        * (1 if offset[0] == "+" else -1)
    )
    return datetime.fromisoformat(raw).astimezone(zone).strftime(fmt)


def plain(value):
    return {"tag": "plain_text", "content": value}


def md(value):
    return {"tag": "div", "text": {"tag": "lark_md", "content": value}}


def safe(value):
    """保留段落并转义正文中的标记。"""
    text = escape(
        "\n".join(line for line in value.splitlines() if line.strip()), quote=False
    )
    for ch in "\\\x60*_~[]":
        text = text.replace(ch, "\\" + ch)
    return text


def make_card(settings, title, color, sections, note, links):
    """构建带操作按钮的卡片。"""
    actions = [
        {
            "tag": "button",
            "type": "default" if n else "primary",
            "text": plain(label),
            "url": url,
        }
        for n, (label, url) in enumerate(links)
    ]
    elements = []
    for section in sections:
        if elements:
            elements.append({"tag": "hr"})
        elements.append(section)
    if note:
        elements.append({"tag": "note", "elements": [plain("发布时间  ·  " + note)]})
    elements.append({"tag": "action", "actions": actions})
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": color,
            "title": plain(f"【{settings.feishu_keyword}】{title}"),
        },
        "elements": elements,
    }


def body(text, translation, failed):
    """译文在前，原文在后。"""
    if failed:
        translation = "翻译服务暂时不可用，本次仅推送原文。"
    if not translation:
        return [md(safe(text))]
    return [md(safe(translation)), md('<font color="grey">' + safe(text) + "</font>")]


def build_post_card(
    post: Post,
    settings: Settings,
    translation=None,
    translation_failed=False,
    image_keys=(),
):
    """生成日常动态或回复通知。

    功能说明：将完整帖子和可选上下文组合为蓝色卡片。
    参数 post：X 帖子。
    参数 settings：目标机器人的配置。
    参数 translation：译文。
    参数 translation_failed：翻译是否失败。
    参数 image_keys：按推文顺序排列的飞书图片标识。
    返回值：飞书卡片字典。
    """
    name = settings.display_name or "@" + settings.x_username
    title = f"{name} 发布了新推文"
    sections = []
    links = [("查看推文", f"https://x.com/{settings.x_username}/status/{post.id}")]
    if post.reply_to_post_id:
        target = (
            "@" + post.reply_to_username
            if post.reply_to_username
            else post.reply_to_name or "原作者"
        )
        title = f"{name} 回复了 {target}"
        sections.append(
            md("**被回复的推文**\n" + safe(post.reply_to_text or "原推文内容不可用"))
        )
        links.append(
            (
                "查看被回复推文",
                f"https://x.com/{post.reply_to_username or 'i/web'}/status/{post.reply_to_post_id}",
            )
        )
    if post.text.strip() or translation or not image_keys:
        sections.extend(body(post.text, translation, translation_failed))
    for index, key in enumerate(image_keys, 1):
        sections.append(
            {
                "tag": "img",
                "img_key": key,
                "mode": "fit_horizontal",
                "alt": plain(f"推文配图 {index}"),
            }
        )
    stamp = local_time(post.created_at, settings)
    return make_card(
        settings, title, "blue", sections, stamp + " · x" if stamp else "", links
    )


def field(label, value):
    return {
        "is_short": True,
        "text": {"tag": "lark_md", "content": f"{label}\n**{safe(value)}**"},
    }


def build_reset_card(record, settings, translation=None, translation_failed=False):
    """生成重置通知。

    功能说明：区分预计时间、实际生效时间和公告发布时间。
    参数 record：Did 返回的事件。
    参数 settings：目标机器人的配置。
    参数 translation：事件译文。
    参数 translation_failed：翻译降级标志。
    返回值：飞书卡片字典。
    """
    scheduled = record["kind"] == "reset_scheduled"
    kind = {"global": "全局", "banked": "预存", "global_and_banked": "全局及预存"}.get(
        record.get("resetType"), ""
    )
    title = "Codex " + kind + ("重置预告" if scheduled else "重置已完成")
    announced = record["announcedAt"]
    effective = record.get("effectiveAt")
    if scheduled:
        label = (
            "预计最晚重置时间"
            if record.get("scheduleConstraint") == "deadline"
            else "预计重置时间"
        )
        stamp = effective or (record.get("scheduleWindow") or {}).get("endAt")
    else:
        label = "重置生效时间" if effective else "重置完成公告时间"
        stamp = effective or announced or record.get("completedAt")
    plans = (record.get("scope") or {}).get("plans") or []
    scope = "全部套餐" if "all" in plans else "、".join(plans) or "未说明"
    fields = [
        field(label, local_time(stamp, settings, "%m 月 %d 日 %H:%M") or "待定"),
        field("适用套餐", scope),
    ]
    sections = [{"tag": "div", "fields": fields}]
    if record.get("text") or translation:
        sections.extend(body(record.get("text") or "", translation, translation_failed))
    base = urlsplit(settings.did_url)
    millis = round(
        datetime.fromisoformat(
            announced or effective or record["completedAt"]
        ).timestamp()
        * 1000
    )
    detail = f"{base.scheme}://{base.netloc}/zh/history/{millis}.html?event={quote(record['id'], safe='')}"
    links = [
        (
            "查看重置预告" if scheduled else "查看重置详情",
            record.get("detailUrl") or detail,
        )
    ]
    source = record.get("source") or {}
    if source.get("url"):
        links.append(("查看推文", source["url"]))
    return make_card(
        settings,
        title,
        "purple" if scheduled else "green",
        sections,
        local_time(announced, settings),
        links,
    )


def split_card(card, limit):
    """按字节预算拆分超长卡片。

    功能说明：完整保留长文本，续页复用标题、时间和按钮。
    参数 card：完整卡片。
    参数 limit：单条消息的字节预算。
    返回值：按顺序推送的卡片列表。
    """

    def size(data):
        return len(json.dumps({"msg_type": "interactive", "card": data}).encode())

    if size(card) <= limit:
        return [card]
    LOGGER.debug("长卡片分段发送")
    tail = (
        card["elements"][-2:]
        if card["elements"][-2]["tag"] == "note"
        else card["elements"][-1:]
    )
    pages = []
    for element in card["elements"][: -len(tail)]:
        if element["tag"] == "hr":
            continue
        page = {**card, "elements": [element, *tail]}
        if size(page) <= limit:
            pages.append(page)
            continue
        if "text" not in element:
            raise ValueError("卡片字段超过消息预算")
        value = element["text"]["content"]
        prefix = (
            '<font color="grey">' if value.startswith('<font color="grey">') else ""
        )
        suffix = "</font>" if prefix else ""
        value = value.removeprefix(prefix).removesuffix(suffix)
        while value:
            n = min(len(value), limit)
            while n:
                page = {**card, "elements": [md(prefix + value[:n] + suffix), *tail]}
                if size(page) <= limit:
                    break
                n //= 2
            if not n:
                raise ValueError("卡片固定内容超过消息预算")
            pages.append(page)
            value = value[n:]
    return pages
