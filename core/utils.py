import base64
import html
import io
import os
import re
from urllib.parse import urlparse

import qrcode
import qrcode.constants
from astrbot.api import logger
from PIL import Image as PILImage

from .constant import (
    DEFAULT_STARTUP_CATCHUP_MINUTES,
    LEGACY_RECONNECT_SILENT_CATCHUP_MINUTES,
    NATIVE_PUSH_CONFIG_KEY,
    NATIVE_PUSH_DEFAULTS,
)


def image_to_base64(image_source, mime_type: str = "image/png") -> str:
    """
    将图片对象或文件路径转为Base64 Data URI
    :param image_source: PIL Image对象 或 图片文件路径
    :param mime_type: 图片MIME类型，默认image/png
    :return: Base64 Data URI字符串
    """
    buffer = io.BytesIO()

    # 处理PIL Image对象
    if hasattr(image_source, "save"):
        image_source.save(buffer, format=mime_type.split("/")[-1])
    # 处理文件路径
    elif isinstance(image_source, str):
        with open(image_source, "rb") as f:
            buffer.write(f.read())
    else:
        raise ValueError("Unsupported image source type")

    base64_str = base64.b64encode(buffer.getvalue()).decode("utf-8")
    return f"data:{mime_type};base64,{base64_str}"


def create_qrcode(url):
    if not is_valid_url(url):
        return ""
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=10,
        border=1,
    )
    qr.add_data(url)
    qr.make(fit=True)
    qr_image = qr.make_image(fill_color="#fb7299", back_color="white")
    url = image_to_base64(qr_image)
    return url


def is_valid_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return all([parsed.scheme, parsed.netloc])
    except ValueError:
        return False


def is_valid_umo(umo: str) -> bool:
    pattern = r"([^:]+):\s*([^:]+):\s*(.+)"
    return re.match(pattern, umo) is not None


def get_native_push_setting(cfg, key: str, default=None):
    """读取插件自身原生渲染/推送配置，优先读取 native_push_settings，兼容旧版顶层键。"""
    if default is None:
        default = NATIVE_PUSH_DEFAULTS.get(key)
    if not isinstance(cfg, dict):
        return default
    nested = cfg.get(NATIVE_PUSH_CONFIG_KEY)
    if isinstance(nested, dict) and key in nested:
        return nested[key]
    if key in cfg:
        return cfg[key]
    return default


def migrate_native_push_settings(cfg) -> bool:
    """将旧版顶层原生推送配置迁移到 native_push_settings 下，避免升级后丢失配置。"""
    if not isinstance(cfg, dict):
        return False

    legacy_keys = [key for key in NATIVE_PUSH_DEFAULTS if key in cfg]
    if not legacy_keys:
        return False

    nested = cfg.get(NATIVE_PUSH_CONFIG_KEY)
    if not isinstance(nested, dict):
        nested = {}
        cfg[NATIVE_PUSH_CONFIG_KEY] = nested

    for key in legacy_keys:
        legacy_value = cfg.pop(key)
        default_value = NATIVE_PUSH_DEFAULTS[key]
        if key not in nested or nested[key] == default_value:
            nested[key] = legacy_value

    return True


def parse_startup_catchup_minutes(
    value, default: int = DEFAULT_STARTUP_CATCHUP_MINUTES
) -> int:
    """解析启动回溯补推分钟数：0=仅推送启动后新内容，>0=回溯 N 分钟，<0=不限制。"""
    if isinstance(value, bool):
        return 0 if value else -1
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def migrate_startup_catchup_settings(cfg) -> bool:
    """将旧版 only_push_after_startup / reconnect_silent 迁移为 startup_catchup_minutes。"""
    if not isinstance(cfg, dict):
        return False

    has_only_after = "only_push_after_startup" in cfg
    has_reconnect = "reconnect_silent" in cfg
    if not has_only_after and not has_reconnect:
        return False

    legacy_only_after = cfg.pop("only_push_after_startup", None)
    legacy_reconnect = cfg.pop("reconnect_silent", None)

    current_val = cfg.get("startup_catchup_minutes", DEFAULT_STARTUP_CATCHUP_MINUTES)
    if (
        "startup_catchup_minutes" not in cfg
        or parse_startup_catchup_minutes(current_val) == DEFAULT_STARTUP_CATCHUP_MINUTES
    ):
        if legacy_only_after is False:
            cfg["startup_catchup_minutes"] = (
                LEGACY_RECONNECT_SILENT_CATCHUP_MINUTES
                if bool(legacy_reconnect)
                else -1
            )
        else:
            cfg["startup_catchup_minutes"] = DEFAULT_STARTUP_CATCHUP_MINUTES

    return True


def parse_bilibili_uid(value) -> int:
    """解析 Bilibili UID，并将无法转换的超长输入转为可控错误。"""
    if isinstance(value, bool):
        raise TypeError("UID 必须是正整数。")
    text = str(value).strip()
    if not text.isdigit():
        raise ValueError("UID 必须是正整数。")
    try:
        uid = int(text)
    except ValueError as exc:
        raise ValueError("UID 数字过长，无法解析。") from exc
    if uid <= 0:
        raise ValueError("UID 必须是正整数。")
    return uid


def render_text_to_plain(text: str) -> str:
    """将渲染用的 HTML 片段转换为纯文本。"""
    if not text:
        return ""

    plain = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    plain = re.sub(r"<a [^>]*>(.*?)</a>", r"\1", plain, flags=re.IGNORECASE)
    plain = re.sub(r"<img [^>]*>", "", plain, flags=re.IGNORECASE)
    plain = re.sub(r"</?[^>]+>", "", plain)
    plain = html.unescape(plain)
    lines = [line.strip() for line in plain.splitlines()]
    return "\n".join(line for line in lines if line)


def parse_rich_text(summary, topic):
    text = "<br>".join(filter(None, summary["text"].split("\n")))
    # 真正的话题
    if topic:
        topic_link = f"<a href='{topic['jump_url']}'># {topic['name']}</a>"
        text = f"# {topic_link}<br>" + text
    # 获取富文本节点
    rich_text_nodes = summary["rich_text_nodes"]
    for node in rich_text_nodes:
        # 表情包
        if node["type"] == "RICH_TEXT_NODE_TYPE_EMOJI":
            emoji_info = node["emoji"]
            placeholder = emoji_info["text"]  # 例如 "[脱单doge]"
            img_tag = f"<img src='{emoji_info['icon_url']}'>"
            # 替换文本中的占位符
            text = text.replace(placeholder, img_tag)
        # 话题形如"#一个话题#"，实际是跳转搜索
        elif node["type"] == "RICH_TEXT_NODE_TYPE_TOPIC":
            topic_info = node["text"]
            topic_url = node["jump_url"]
            topic_tag = f"<a href='https:{topic_url}'>{topic_info}</a>"
            # 替换文本中的占位符
            text = text.replace(topic_info, topic_tag)

    return text


def is_height_valid(
    img_path: str, platform_id: str = "", max_height: int = 25000
) -> bool:
    """
    检查图片是否可以作为 Image 发送（而非 File）。
    不同平台对图片尺寸有不同限制。
    """
    try:
        file_size = os.path.getsize(img_path)
        if file_size > 10 * 1024 * 1024:
            return False

        with PILImage.open(img_path) as img:
            width, height = img.size

            if platform_id == "telegram":
                if (width + height) > 10000:
                    return False
                longer = max(width, height)
                shorter = min(width, height)
                if shorter > 0 and (longer / shorter) > 20:
                    return False
                return True

            return height <= max_height
    except Exception as e:
        logger.error(f"无法打开图片 {img_path} 进行尺寸检查: {e}")
        return False
