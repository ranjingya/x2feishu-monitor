"""下载 X 配图并通过飞书应用 A 上传消息图片。"""

import logging
import time
from urllib.parse import urlsplit

import requests

from .config import Settings

LOGGER = logging.getLogger(__name__)
API = "https://open.feishu.cn/open-apis"
MAX_BYTES = 10 * 1024 * 1024
FORMATS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}


class ImageError(Exception):
    """可降级的媒体处理错误。"""


class ImageUploader:
    """按应用缓存凭证，图片标识由各群卡片共享。"""

    def __init__(self, settings: Settings, session: requests.Session | None = None):
        self.settings = settings
        self.session = session or requests.Session()
        self.token = ""
        self.expires = 0.0

    def _download(self, url: str):
        """只下载 X 图片域名上的 HTTPS 资源，分块限制大小。"""
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "pbs.twimg.com":
            raise ImageError("非 X 图片地址")
        with self.session.get(
            url,
            stream=True,
            allow_redirects=False,
            timeout=self.settings.request_timeout_seconds,
        ) as response:
            if response.status_code != 200:
                raise ImageError(f"下载 HTTP {response.status_code}")
            mime = (
                response.headers.get("Content-Type", "").split(";")[0].lower().strip()
            )
            if mime not in FORMATS:
                raise ImageError("不支持的图片格式")
            data = bytearray()
            for chunk in response.iter_content(65536):
                if len(data) + len(chunk) >= MAX_BYTES:
                    raise ImageError("图片达到大小上限")
                data.extend(chunk)
            if not data:
                raise ImageError("图片内容为空")
            return ("image." + FORMATS[mime], bytes(data), mime)

    def _post(self, path, **kwargs):
        """检查飞书响应，仅记录接口路径和状态码。"""
        response = self.session.post(
            API + path,
            timeout=self.settings.request_timeout_seconds,
            allow_redirects=False,
            **kwargs,
        )
        if response.status_code != 200:
            raise ImageError(f"{path} HTTP {response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("code") != 0:
            code = payload.get("code") if isinstance(payload, dict) else None
            raise ImageError(
                f"{path} 业务码={code if isinstance(code, int) else '未知'}"
            )
        return payload

    def _access_token(self):
        """读取缓存凭证，在过期前一分钟刷新。"""
        now = time.monotonic()
        if now >= self.expires:
            result = self._post(
                "/auth/v3/tenant_access_token/internal",
                json={
                    "app_id": self.settings.image_app_id,
                    "app_secret": self.settings.image_app_secret,
                },
            )
            token = result.get("tenant_access_token")
            if not isinstance(token, str) or not token:
                raise ImageError("飞书未返回应用凭证")
            self.expires = now + max(0, int(result.get("expire", 0)) - 60)
            self.token = token
        return self.token

    def upload_all(self, event: str, urls: tuple[str, ...]) -> list[str]:
        """处理单条推文的图片。

        功能说明：按顺序下载、上传并隔离单图失败，所有机器人共用结果。
        参数 event：用于定位故障的推文编号。
        参数 urls：去重后的配图及封面地址。
        返回值：成功上传的飞书图片标识列表。
        """
        keys = []
        LOGGER.debug("X 事件=%s 开始处理 %d 张配图", event, len(urls))
        for index, url in enumerate(urls, 1):
            stage = "下载"
            try:
                image = self._download(url)
                stage = "认证"
                token = self._access_token()
                stage = "上传"
                result = self._post(
                    "/im/v1/images",
                    headers={"Authorization": f"Bearer {token}"},
                    data={"image_type": "message"},
                    files={"image": image},
                )
                data = result.get("data")
                key = data.get("image_key") if isinstance(data, dict) else None
                if not isinstance(key, str) or not key:
                    raise ImageError("飞书未返回图片标识")
                keys.append(key)
                LOGGER.debug("X 事件=%s 图片 %d 上传成功", event, index)
            except (
                ImageError,
                requests.RequestException,
                ValueError,
                TypeError,
                OverflowError,
            ) as exc:
                if stage == "上传":
                    self.expires = 0
                LOGGER.warning(
                    "X 事件=%s 图片 %d %s失败，跳过该图：%s",
                    event,
                    index,
                    stage,
                    str(exc) if isinstance(exc, ImageError) else type(exc).__name__,
                )
        LOGGER.info("X 事件=%s 配图上传成功 %d/%d", event, len(keys), len(urls))
        return keys
