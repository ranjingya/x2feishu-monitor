"""为外部请求生成精简、脱敏的故障说明。"""

import re
from http import HTTPStatus

import requests


def _clean(value, settings):
    """隐藏本地凭证、网址和常见鉴权参数，限制单项长度。"""
    text = " ".join(str(value).split())
    secrets = [
        settings.x_bearer_token,
        settings.translation_api_key,
        settings.feishu_webhook_url,
    ]
    secrets.extend(r.webhook for r in settings.robots)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[已隐藏]")
            if "://" in secret:
                token = secret.rstrip("/").rsplit("/", 1)[-1]
                if len(token) >= 8:
                    text = text.replace(token, "[已隐藏]")
    text = re.sub(
        r"(?i)https?://\S+|/open-apis/bot/v2/hook/\S+|sk-[\w-]+", "[已隐藏]", text
    )
    text = re.sub(
        r"(?i)\b(?:bearer|api[_-]?key|token|password|secret)\b[\s:=]+[^\s,;]+",
        "[已隐藏]",
        text,
    )
    return text[:180]


def response_detail(response, settings, payload=None):
    """生成 HTTP 响应诊断摘要。

    功能说明：只提取错误字段和定位请求所需的响应头，忽略完整响应正文。
    参数 response：外部服务返回的响应。
    参数 settings：用于遮蔽本地凭证的运行配置。
    参数 payload：已解析的错误对象，省略时尝试读取 JSON。
    返回值：单行诊断文本。
    """
    status = response.status_code
    parts = [f"HTTP {status}"]
    if status >= 400 and status in HTTPStatus:
        parts[0] += " " + HTTPStatus(status).phrase
    if payload is None:
        try:
            payload = response.json()
        except ValueError:
            payload = {}
    if isinstance(payload, dict):
        errors = payload.get("errors")
        error = (
            errors[0] if isinstance(errors, list) and errors else payload.get("error")
        )
        fields = error if isinstance(error, dict) else payload
        code = fields.get("code", fields.get("StatusCode"))
        if code is not None:
            parts.append("code=" + _clean(code, settings))
        reasons = []
        for value in [
            error,
            fields.get("title"),
            fields.get("detail"),
            fields.get("message"),
            fields.get("msg"),
            fields.get("StatusMessage"),
        ]:
            if isinstance(value, str) and value and value not in reasons:
                reasons.append(value)
        if reasons:
            parts.append(_clean("，".join(reasons), settings))
    headers = getattr(response, "headers", {})
    if headers.get("Retry-After"):
        parts.append("Retry-After=" + _clean(headers["Retry-After"], settings))
    for key in ("x-request-id", "x-transaction-id", "x-tt-logid", "x-log-id"):
        if headers.get(key):
            parts.append("请求ID=" + _clean(headers[key], settings))
            break
    return " | ".join(parts)


def network_detail(exc, timeout):
    """区分网络异常类型，避免直接输出带凭证的请求地址。"""
    for category, reason in (
        (requests.ConnectTimeout, "连接超时"),
        (requests.ReadTimeout, "读取超时"),
        (requests.Timeout, "请求超时"),
        (requests.exceptions.SSLError, "TLS 握手或证书验证失败"),
        (requests.exceptions.ProxyError, "代理连接失败"),
        (requests.ConnectionError, "网络连接失败"),
    ):
        if isinstance(exc, category):
            return f"{reason}（{type(exc).__name__}，超时设置 {timeout} 秒）"
    return type(exc).__name__
