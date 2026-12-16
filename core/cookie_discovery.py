from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from astrbot.api import logger

from .constant import (
    CREDENTIAL_FIELDS,
    DEFAULT_EXTERNAL_COOKIE_PLUGIN,
    PLUGIN_NAME,
)


def _normalize_credential(source: Any) -> Optional[Dict[str, Any]]:
    if source is None:
        return None
    if isinstance(source, dict):
        lower = {str(k).strip().lower(): v for k, v in source.items()}
        getter = lower.get
    else:
        getter = lambda key: getattr(source, key, None)  # noqa: E731
    sessdata = str(getter("sessdata") or "").strip()
    if not sessdata:
        return None
    cred = {key: str(getter(key) or "") for key in CREDENTIAL_FIELDS}
    cred["sessdata"] = sessdata
    return cred


def parse_cookie_header(raw: Any) -> Optional[Dict[str, Any]]:
    """解析标准 Cookie 请求头字符串，提取 B站凭据字段。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text[:7].casefold() == "cookie:":
        text = text[7:].strip()
    parsed: Dict[str, str] = {}
    for chunk in text.split(";"):
        name, sep, value = chunk.partition("=")
        if sep and name.strip() and value.strip():
            parsed[name.strip()] = value.strip()
    return _normalize_credential(parsed)


def _extract_bili_login(plugin: Any) -> Any | None:
    service = getattr(plugin, "service", None)
    for container in (
        getattr(service, "_parsers", None) if service is not None else None,
        getattr(service, "_parser_map", None) if service is not None else None,
        getattr(plugin, "parser_map", None),
    ):
        if not isinstance(container, dict):
            continue
        bili = container.get("bilibili")
        if bili is not None and getattr(bili, "login", None) is not None:
            return getattr(bili, "login", None)
        for parser in container.values():
            platform = getattr(parser, "platform", None)
            if getattr(platform, "name", None) == "bilibili":
                login = getattr(parser, "login", None)
                if login is not None:
                    return login
    return None


def _iter_external_plugins(context: Any) -> list[Tuple[str, Any]]:
    get_all_stars = getattr(context, "get_all_stars", None)
    if not callable(get_all_stars):
        return []
    try:
        stars = get_all_stars() or []
    except Exception as exc:
        logger.debug(f"只读探测其他插件 Cookie 时获取插件列表失败: {exc}")
        return []

    items: list[Tuple[int, str, Any]] = []
    for star in stars:
        if not getattr(star, "activated", True):
            continue
        name = str(getattr(star, "name", "") or "").strip()
        if not name or name == PLUGIN_NAME:
            continue
        inst = getattr(star, "star_cls", None)
        if inst is None:
            continue
        priority = 2 if name == DEFAULT_EXTERNAL_COOKIE_PLUGIN else 1
        items.append((priority, name, inst))
    items.sort(key=lambda item: item[0], reverse=True)
    return [(name, inst) for _, name, inst in items]


def _read_plugin_cookie_sync(plugin: Any) -> Optional[Dict[str, Any]]:
    login = _extract_bili_login(plugin)
    if login is not None:
        cred = _normalize_credential(getattr(login, "_credential", None))
        if cred:
            return cred
    cfg = getattr(plugin, "cfg", None)
    get_cookies = getattr(cfg, "get_cookies", None) if cfg is not None else None
    if callable(get_cookies):
        try:
            cred = parse_cookie_header(get_cookies("bilibili"))
            if cred:
                return cred
        except Exception:
            pass
    # 兼容其他插件（如原版 bilibili 插件）的 data_manager.get_credential()
    dm = getattr(plugin, "data_manager", None)
    get_cred = getattr(dm, "get_credential", None) if dm is not None else None
    if callable(get_cred):
        try:
            cred = _normalize_credential(get_cred())
            if cred:
                return cred
        except Exception:
            pass
    return None


def _read_cookie_files(plugins: list[Tuple[str, Any]]) -> Tuple[Optional[Dict[str, Any]], str]:
    candidate_dirs: list[Tuple[Path, str]] = []
    for name, plugin in plugins:
        cfg = getattr(plugin, "cfg", None)
        data_dir = getattr(cfg, "data_dir", None) if cfg is not None else None
        if data_dir:
            candidate_dirs.append((Path(data_dir) / "cookies", name))
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        base_data = Path(get_astrbot_plugin_data_path())
        for name in dict.fromkeys([DEFAULT_EXTERNAL_COOKIE_PLUGIN, *(n for n, _ in plugins)]):
            candidate_dirs.append((base_data / name / "cookies", name))
    except Exception:
        pass

    seen: set[Path] = set()
    for cookie_dir, owner in candidate_dirs:
        if cookie_dir in seen or not cookie_dir.is_dir():
            continue
        seen.add(cookie_dir)
        for filename in ("bilibili_qr.json", "bilibili_credential.json"):
            path = cookie_dir / filename
            if not path.is_file():
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            cred = _normalize_credential(raw)
            if cred:
                return cred, owner
    return None, ""


class ExternalCookieDiscovery:
    """只读探测其他已安装插件的 B站 Cookie，不调用其任何解析或发送接口。"""

    def __init__(self, context: Any) -> None:
        self.context = context
        self.last_source_plugin: str = ""

    def _finish_from_files(
        self, plugins: list[Tuple[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        file_cred, owner = _read_cookie_files(plugins)
        if file_cred:
            self.last_source_plugin = owner or DEFAULT_EXTERNAL_COOKIE_PLUGIN
            return file_cred
        self.last_source_plugin = ""
        return None

    def discover_sync(self) -> Optional[Dict[str, Any]]:
        plugins = _iter_external_plugins(self.context)
        for name, plugin in plugins:
            cred = _read_plugin_cookie_sync(plugin)
            if cred:
                self.last_source_plugin = name
                return cred
        return self._finish_from_files(plugins)

    async def discover(self, *, allow_async_init: bool = True) -> Optional[Dict[str, Any]]:
        plugins = _iter_external_plugins(self.context)
        for name, plugin in plugins:
            cred = _read_plugin_cookie_sync(plugin)
            if cred:
                self.last_source_plugin = name
                return cred
            if allow_async_init:
                login = _extract_bili_login(plugin)
                if login is not None:
                    try:
                        cred_attr = getattr(login, "credential", None)
                        cred_obj = (
                            await cred_attr
                            if inspect.isawaitable(cred_attr)
                            else cred_attr
                        )
                        cred = _normalize_credential(cred_obj)
                        if cred:
                            self.last_source_plugin = name
                            return cred
                    except Exception as exc:
                        logger.debug(f"从外部插件 {name} 读取 B站凭据失败: {exc}")
        return self._finish_from_files(plugins)
