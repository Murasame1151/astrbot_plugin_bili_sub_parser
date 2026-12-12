import os
from typing import Dict

PLUGIN_NAME = "astrbot_plugin_bili_sub_parser"
DEFAULT_PARSER_PLUGIN_NAME = "astrbot_plugin_parser"

CURRENT_DIR = os.path.dirname(__file__)
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
ASSETS_DIR = os.path.join(PROJECT_ROOT, "assets")


def _asset_path(*parts: str) -> str:
    return os.path.join(ASSETS_DIR, *parts)


LOGO_PATH = _asset_path("Astrbot.png")
BANNER_PATH = _asset_path("banner.png")

VALID_FILTER_TYPES = {
    "forward",
    "lottery",
    "video",
    "article",
    "draw",
    "live",
    "live_end",
    "forward_lottery",
}

PARSER_PUSH_TYPE_TO_DYNAMIC_TYPES: Dict[str, tuple[str, ...]] = {
    "video": ("DYNAMIC_TYPE_AV",),
    "draw": ("DYNAMIC_TYPE_DRAW", "DYNAMIC_TYPE_WORD"),
    "article": ("DYNAMIC_TYPE_ARTICLE",),
}
DEFAULT_PARSER_PUSH_TYPES = ["video", "draw", "article"]

LIVE_ATALL_OPTION = "live_atall"
AT_ALL_OPTION = "at_all"
AT_SUB_OPTION = "at_sub"
UNAT_SUB_OPTION = "unat_sub"
VALID_SUB_OPTIONS = {LIVE_ATALL_OPTION, AT_ALL_OPTION, AT_SUB_OPTION, UNAT_SUB_OPTION}

DEFAULT_CFG = {
    "bili_sub_list": {},  # sub_user -> [{"uid": "uid", "last": "last_dynamic_id", ...}]
    "credential": None,
    "last_success_sub_notify_ts": 0,
}

# ==================== 模板注册表 ====================
CARD_TEMPLATES: Dict[str, dict] = {
    "template_1": {
        "name": "经典风格",
        "description": "原版设计",
        "file": "template_1.html",
        "path": _asset_path("template_1.html"),
    },
    "template_2": {
        "name": "B站粉风格",
        "description": "B站风格设计",
        "file": "template_2.html",
        "path": _asset_path("template_2.html"),
    },
    "simple": {
        "name": "简约风格",
        "description": "简洁现代的设计",
        "file": "template_simple.html",
        "path": _asset_path("template_simple.html"),
    },
}

DEFAULT_TEMPLATE = "template_2"


def get_template_path(style: str) -> str:
    """获取指定样式的模板路径"""
    template = CARD_TEMPLATES.get(style, CARD_TEMPLATES[DEFAULT_TEMPLATE])
    return template["path"]


def get_template_names() -> list:
    """获取所有模板的 ID 列表"""
    return list(CARD_TEMPLATES.keys())


MAX_ATTEMPTS = 3
RETRY_DELAY = 2
RECENT_DYNAMIC_CACHE = 4
RECONNECT_SILENT_THRESHOLD_SECS = 21600
RECONNECT_SILENT_PADDING_SECS = 60
CREDENTIAL_MAINTENANCE_INTERVAL_SECS = 86400
