from __future__ import annotations

import re
from typing import Any, Tuple
from urllib.parse import urlparse

from .constant import (
    AI_SUMMARY_CONFIG_KEY,
    AUTH_NETWORK_CONFIG_KEY,
    CONFIG_GROUPS_DEFAULTS,
    DEFAULT_STARTUP_CATCHUP_MINUTES,
    DEPRECATED_V1_CONFIG_KEYS,
    LEGACY_RECONNECT_SILENT_CATCHUP_MINUTES,
    PUSH_SUB_CONFIG_KEY,
)


def is_valid_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return all([parsed.scheme in {"http", "https"}, parsed.netloc])
    except ValueError:
        return False


def normalize_http_url(url: Any) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        return f"https:{raw}"
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    return f"https://{raw}"


def is_valid_umo(umo: str) -> bool:
    pattern = r"([^:]+):\s*([^:]+):\s*(.+)"
    return re.match(pattern, umo) is not None


def parse_bilibili_uid(value: Any) -> int:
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


def parse_startup_catchup_minutes(
    value: Any, default: int = DEFAULT_STARTUP_CATCHUP_MINUTES
) -> int:
    """解析启动回溯补推分钟数：0=仅推送启动后新内容，>0=回溯 N 分钟，<0=不限制。"""
    if isinstance(value, bool):
        return 0 if value else -1
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def get_grouped_setting(cfg: Any, group_key: str, key: str, default: Any = None) -> Any:
    """读取折叠分组下的配置项，优先读取分组内键，兼容回退顶层键与默认值。"""
    group_defaults = CONFIG_GROUPS_DEFAULTS.get(group_key, {})
    if default is None and key in group_defaults:
        default = group_defaults[key]
    if not isinstance(cfg, dict):
        return default
    nested = cfg.get(group_key)
    if isinstance(nested, dict) and key in nested:
        return nested[key]
    if key in cfg:
        return cfg[key]
    return default


def get_settings(cfg: Any, group: str) -> dict[str, Any]:
    return {
        key: get_grouped_setting(cfg, group, key, default)
        for key, default in CONFIG_GROUPS_DEFAULTS[group].items()
    }


def _ensure_group_dict(cfg: dict, group_key: str) -> dict:
    nested = cfg.get(group_key)
    if not isinstance(nested, dict):
        nested = {}
        cfg[group_key] = nested
    return nested


def migrate_v2_config(cfg: Any) -> bool:
    """
    平滑迁移旧版顶层配置到 v2.0.0 四大折叠分组：
    1. only_push_after_startup / reconnect_silent -> push_sub_settings.startup_catchup_minutes
    2. reuse_parser_credential -> auth_network_settings.reuse_external_cookie
    3. 将四大分组内原顶层键迁移至对应分组（仅当分组内尚未修改、仍等于默认值时覆盖，避免覆盖新设置）
    4. 清理已废弃的跨插件联动与 HTML 模板旧键
    """
    if not isinstance(cfg, dict):
        return False

    changed = False

    # 1. 启动回溯窗口旧键迁移
    has_only_after = "only_push_after_startup" in cfg
    has_reconnect = "reconnect_silent" in cfg
    if has_only_after or has_reconnect:
        legacy_only_after = cfg.pop("only_push_after_startup", None)
        legacy_reconnect = cfg.pop("reconnect_silent", None)
        push_group = _ensure_group_dict(cfg, PUSH_SUB_CONFIG_KEY)
        current_val = push_group.get(
            "startup_catchup_minutes",
            cfg.get("startup_catchup_minutes", DEFAULT_STARTUP_CATCHUP_MINUTES),
        )
        if (
            parse_startup_catchup_minutes(current_val)
            == DEFAULT_STARTUP_CATCHUP_MINUTES
        ):
            if legacy_only_after is False:
                push_group["startup_catchup_minutes"] = (
                    LEGACY_RECONNECT_SILENT_CATCHUP_MINUTES
                    if bool(legacy_reconnect)
                    else -1
                )
            else:
                push_group["startup_catchup_minutes"] = DEFAULT_STARTUP_CATCHUP_MINUTES
        changed = True

    # 2. reuse_parser_credential -> auth_network_settings.reuse_external_cookie
    if "reuse_parser_credential" in cfg:
        legacy_reuse = bool(cfg.pop("reuse_parser_credential"))
        auth_group = _ensure_group_dict(cfg, AUTH_NETWORK_CONFIG_KEY)
        if (
            "reuse_external_cookie" not in auth_group
            or auth_group.get("reuse_external_cookie") is True
        ):
            auth_group["reuse_external_cookie"] = legacy_reuse
        changed = True

    # 3. 迁移四大分组的原顶层键到对应分组
    for group_key, defaults in CONFIG_GROUPS_DEFAULTS.items():
        legacy_keys = [key for key in defaults if key in cfg]
        if not legacy_keys:
            continue
        nested = _ensure_group_dict(cfg, group_key)
        for key in legacy_keys:
            legacy_val = cfg.pop(key)
            default_val = defaults[key]
            if key not in nested or nested[key] == default_val:
                nested[key] = legacy_val
        changed = True

    # 4. 清理已废弃键（含旧版顶层键及分组内已移除键）
    for old_key in DEPRECATED_V1_CONFIG_KEYS:
        if old_key in cfg:
            cfg.pop(old_key, None)
            changed = True

    ai_group = cfg.get(AI_SUMMARY_CONFIG_KEY)
    if isinstance(ai_group, dict) and "enable_bili_ai_summary" in ai_group:
        ai_group.pop("enable_bili_ai_summary", None)
        changed = True

    return changed


def format_duration(seconds: int) -> str:
    """将秒数格式化为友好时长文案（如 1小时23分 / 03:45）。"""
    total = max(0, int(seconds or 0))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}小时{minutes}分" if minutes > 0 else f"{hours}小时"
    if minutes > 0:
        return f"{minutes}分{secs}秒" if secs > 0 else f"{minutes}分钟"
    return f"{secs}秒"


def split_regex_scope(pattern: str) -> Tuple[str, str]:
    """解析正则前缀作用域：title: / body: / any。"""
    raw = (pattern or "").strip()
    lowered = raw.lower()
    if lowered.startswith("title:"):
        return "title", raw[6:]
    if lowered.startswith("body:"):
        return "body", raw[5:]
    return "any", raw


def format_video_duration(seconds: int) -> str:
    total = max(0, int(seconds or 0))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"
