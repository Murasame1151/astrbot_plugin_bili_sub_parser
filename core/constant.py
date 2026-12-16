from __future__ import annotations

import os
from typing import Dict

PLUGIN_NAME = "astrbot_plugin_bili_sub_parser"
DEFAULT_EXTERNAL_COOKIE_PLUGIN = "astrbot_plugin_parser"

CURRENT_DIR = os.path.dirname(__file__)
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
RESOURCES_DIR = os.path.join(PROJECT_ROOT, "resources")
FONT_PATH = os.path.join(RESOURCES_DIR, "HYSongYunLangHeiW-1.ttf")
MEDIA_BUTTON_PATH = os.path.join(RESOURCES_DIR, "media_button.png")

WEB_BASE_URL = "https://www.bilibili.com"
VIDEO_BASE_URL = f"{WEB_BASE_URL}/video"
LIVE_BASE_URL = "https://live.bilibili.com"

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

COMMON_HEADER: Dict[str, str] = {
    "User-Agent": BROWSER_USER_AGENT,
    "Referer": f"{WEB_BASE_URL}/",
    "Origin": WEB_BASE_URL,
}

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

LIVE_ATALL_OPTION = "live_atall"
AT_ALL_OPTION = "at_all"
VALID_SUB_OPTIONS = {LIVE_ATALL_OPTION, AT_ALL_OPTION}

DEFAULT_CFG = {
    "bili_sub_list": {},  # sub_user -> [{"uid": "uid", "last": "last_dynamic_id", ...}]
    "credential": None,
}

PUSH_SUB_CONFIG_KEY = "push_sub_settings"
BILI_PARSE_CONFIG_KEY = "bilibili_parse_settings"
AUTH_NETWORK_CONFIG_KEY = "auth_network_settings"
AI_SUMMARY_CONFIG_KEY = "ai_summary_settings"

PUSH_SUB_DEFAULTS: Dict[str, object] = {
    "push_header": True,
    "push_preview_card": True,
    "push_parsed_media": True,
    "split_long_images": True,
    "forward_threshold": 3,
    "interval_secs": 300,
    "task_gap_secs": 20,
    "startup_catchup_minutes": 0,
    "dynamic_limit": 5,
    "recent_dynamic_cache": 4,
    "render_cache_limit": 32,
}

BILI_PARSE_DEFAULTS: Dict[str, object] = {
    "video_quality": "720P",
    "video_codec_list": ["AVC", "HEV", "AV1"],
    "block_pcdn": False,
    "source_max_minute": 10,
    "source_max_size": 100,
    "download_timeout": 60,
    "download_retry_times": 2,
}

AUTH_NETWORK_DEFAULTS: Dict[str, object] = {
    "reuse_external_cookie": True,
    "sessdata": "",
    "proxy": "",
}

AI_SUMMARY_DEFAULTS: Dict[str, object] = {
    "enable_ai_summary": False,
    "ai_summary_provider_id": "",
    "ai_summary_prompt": "",
}

CONFIG_GROUPS_DEFAULTS: Dict[str, Dict[str, object]] = {
    PUSH_SUB_CONFIG_KEY: PUSH_SUB_DEFAULTS,
    BILI_PARSE_CONFIG_KEY: BILI_PARSE_DEFAULTS,
    AUTH_NETWORK_CONFIG_KEY: AUTH_NETWORK_DEFAULTS,
    AI_SUMMARY_CONFIG_KEY: AI_SUMMARY_DEFAULTS,
}

DEPRECATED_V1_CONFIG_KEYS = (
    "enable_parser_push",
    "parser_push_types",
    "parser_send_header",
    "parser_fallback_to_native",
    "parser_plugin_name",
    "native_push_settings",
    "rai",
    "renderer_template",
    "node",
    "plain_push_template",
    "plain_push_forward_template",
    "enable_bili_ai_summary",
)

RECENT_DYNAMIC_CACHE = 4
DEFAULT_STARTUP_CATCHUP_MINUTES = 0
LEGACY_RECONNECT_SILENT_CATCHUP_MINUTES = 360
CREDENTIAL_MAINTENANCE_INTERVAL_SECS = 86400
PARSE_CACHE_TTL_SECS = 300
TEMP_FILE_TTL_SECS = 1800

CREDENTIAL_FIELDS = (
    "sessdata",
    "bili_jct",
    "buvid3",
    "buvid4",
    "dedeuserid",
    "ac_time_value",
)
