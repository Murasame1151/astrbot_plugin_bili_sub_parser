from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from astrbot.api import logger
from astrbot.api.event import MessageEventResult
from astrbot.api.message_components import Plain

from ..core.constant import DEFAULT_PARSER_PLUGIN_NAME
from ..core.models import RenderPayload
from .dispatcher import (
    NotificationCategory,
    SubscriptionNotification,
    SubscriptionNotificationDispatcher,
)

PARSE_CACHE_TTL_SECS = 300
_AIOCQHTTP_ADAPTER_CLS: Optional[type] = None
_AIOCQHTTP_ADAPTER_RESOLVED: bool = False


@dataclass(frozen=True)
class ParserPushOutcome:
    """单次通过联动解析插件推送的结果。"""

    handled: bool
    sent: bool = False
    dropped_silent: bool = False
    reason: str = ""


class _ProactivePushEventAdapter:
    """
    将 AstrBot 后台主动推送 (umo + SubscriptionNotificationDispatcher)
    适配为兼容解析插件 MessageSender.send_parse_result 所需的 event 接口。

    MessageSender 在 send_parse_result 链路中仅使用以下成员：
    - isinstance(event, AiocqhttpMessageEvent)（可选，用于 QQ OneBot 合并转发阈值判断）
    - chain_result(segs)
    - plain_result(text)
    - get_self_id()
    - async send(message)
    """

    def __init__(
        self,
        sub_user: str,
        dispatcher: SubscriptionNotificationDispatcher,
        self_id: str = "0",
        category: NotificationCategory = "dynamic",
        dyn_id: Optional[str] = None,
    ) -> None:
        self.unified_msg_origin = sub_user
        self._dispatcher = dispatcher
        self._self_id = str(self_id or "0")
        self._category = category
        self._dyn_id = dyn_id
        self.sent_count: int = 0
        self.dropped_silent: bool = False
        self.last_error: str = ""

    def get_self_id(self) -> str:
        return self._self_id

    @staticmethod
    def chain_result(chain: list[Any]) -> MessageEventResult:
        return MessageEventResult(chain=list(chain)).use_t2i(False)

    @staticmethod
    def plain_result(text: str) -> MessageEventResult:
        return MessageEventResult(chain=[Plain(text)]).use_t2i(False)

    async def send(self, message: MessageEventResult) -> None:
        chain_parts = list(getattr(message, "chain", None) or [])
        if not chain_parts:
            return
        notification = SubscriptionNotification(
            sub_user=self.unified_msg_origin,
            chain_parts=chain_parts,
            send_node=False,
            category=self._category,
            dyn_id=self._dyn_id,
        )
        result = await self._dispatcher.publish(notification)
        if result.sent:
            self.sent_count += 1
        elif result.dropped:
            self.dropped_silent = True
        elif result.reason:
            self.last_error = result.reason


def _get_aiocqhttp_adapter_cls() -> type:
    """
    在 AstrBot 运行环境中动态构建继承自 AiocqhttpMessageEvent 的轻量适配器子类，
    使 MessageSender._merge_chains_if_needed 能够完整保留 QQ 合并转发阈值等原样发送体验。
    """
    global _AIOCQHTTP_ADAPTER_CLS, _AIOCQHTTP_ADAPTER_RESOLVED
    if _AIOCQHTTP_ADAPTER_RESOLVED:
        return _AIOCQHTTP_ADAPTER_CLS or _ProactivePushEventAdapter

    _AIOCQHTTP_ADAPTER_RESOLVED = True
    try:
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
            AiocqhttpMessageEvent,
        )

        if isinstance(AiocqhttpMessageEvent, type):

            class _AiocqhttpProactivePushEventAdapter(
                _ProactivePushEventAdapter, AiocqhttpMessageEvent
            ):
                def __init__(
                    self,
                    sub_user: str,
                    dispatcher: SubscriptionNotificationDispatcher,
                    self_id: str = "0",
                    category: NotificationCategory = "dynamic",
                    dyn_id: Optional[str] = None,
                ) -> None:
                    _ProactivePushEventAdapter.__init__(
                        self,
                        sub_user=sub_user,
                        dispatcher=dispatcher,
                        self_id=self_id,
                        category=category,
                        dyn_id=dyn_id,
                    )

            _AIOCQHTTP_ADAPTER_CLS = _AiocqhttpProactivePushEventAdapter
    except Exception:
        _AIOCQHTTP_ADAPTER_CLS = None

    return _AIOCQHTTP_ADAPTER_CLS or _ProactivePushEventAdapter


class ParserBridge:
    """
    负责自动发现并联动已安装的兼容解析插件（兼容 v2.x / v1.x 接口）：
    - 同时兼容新版 service 架构（plugin.service.parse_url + plugin.sender）与旧版顶层架构（plugin.parse_url + plugin.sender）
    - 复用其 B站登录凭据（v2.x cfg.get_cookies / BilibiliLogin + v1.x 运行时对象与 Cookie 文件）
    - 完整保留其 MessageSender + Renderer 原样发送体验（预览卡片、专栏长图分页、音视频转码、QQ 合并转发阈值）
    - 对同一动态多群推送缓存 ParseResult，避免重复下载和转码冲突
    """

    def __init__(
        self,
        context: Any,
        parser_plugin_name: str = "",
        cache_limit: int = 32,
        cache_ttl_secs: int = PARSE_CACHE_TTL_SECS,
    ) -> None:
        self.context = context
        self.parser_plugin_name = str(parser_plugin_name or "").strip()
        self.cache_limit = max(1, int(cache_limit or 32))
        self.cache_ttl_secs = max(10, int(cache_ttl_secs or PARSE_CACHE_TTL_SECS))
        self._parse_cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._parse_locks: Dict[str, asyncio.Lock] = {}
        self._send_locks: Dict[str, asyncio.Lock] = {}
        self._self_id_cache: Dict[str, str] = {}

    def clear_cache(self) -> None:
        self._parse_cache.clear()

    @staticmethod
    def _detect_api_mode(plugin: Any) -> str:
        """识别解析插件接口版本：'v2_service'、'v1_legacy' 或 'none'。"""
        if plugin is None:
            return "none"
        sender = getattr(plugin, "sender", None)
        if sender is None or not callable(getattr(sender, "send_parse_result", None)):
            return "none"

        service = getattr(plugin, "service", None)
        if service is not None and callable(getattr(service, "parse_url", None)):
            return "v2_service"

        if callable(getattr(plugin, "parse_url", None)) and isinstance(
            getattr(plugin, "parser_map", None), dict
        ):
            return "v1_legacy"

        return "none"

    @classmethod
    def _is_compatible_parser_instance(cls, inst: Any) -> bool:
        return cls._detect_api_mode(inst) != "none"

    @classmethod
    def _get_parse_url_callable(cls, plugin: Any) -> Optional[Callable[..., Any]]:
        mode = cls._detect_api_mode(plugin)
        if mode == "v2_service":
            return getattr(getattr(plugin, "service", None), "parse_url", None)
        if mode == "v1_legacy":
            return getattr(plugin, "parse_url", None)
        return None

    @staticmethod
    def _extract_bilibili_parser(plugin: Any) -> Any | None:
        if plugin is None:
            return None

        # 1) v2.x ParserService: service._parsers["bilibili"] / service._parser_map
        service = getattr(plugin, "service", None)
        if service is not None:
            parsers_by_name = getattr(service, "_parsers", None)
            if isinstance(parsers_by_name, dict):
                bili = parsers_by_name.get("bilibili")
                if bili is not None:
                    return bili
                for parser in parsers_by_name.values():
                    platform = getattr(parser, "platform", None)
                    if getattr(platform, "name", None) == "bilibili":
                        return parser

            service_map = getattr(service, "_parser_map", None)
            if isinstance(service_map, dict):
                for parser in service_map.values():
                    platform = getattr(parser, "platform", None)
                    if getattr(platform, "name", None) == "bilibili":
                        return parser

        # 2) v1.x 顶层 parser_map
        parser_map = getattr(plugin, "parser_map", None)
        if isinstance(parser_map, dict):
            for parser in parser_map.values():
                platform = getattr(parser, "platform", None)
                if getattr(platform, "name", None) == "bilibili":
                    return parser

        return None

    @classmethod
    def _has_initialized_patterns(cls, plugin: Any) -> bool:
        mode = cls._detect_api_mode(plugin)
        if mode == "v2_service":
            service = getattr(plugin, "service", None)
            if service is None:
                return False
            return bool(
                getattr(service, "_key_patterns", None)
                or getattr(service, "_parsers", None)
                or getattr(service, "_parser_map", None)
            )
        if mode == "v1_legacy":
            return bool(getattr(plugin, "key_pattern_list", None))
        return False

    def get_parser_plugin_entry(self) -> Optional[tuple[str, Any]]:
        """
        动态查找已激活的兼容解析插件，返回 (plugin_name, plugin_instance)。
        若配置了 parser_plugin_name 则优先精确匹配；留空或未命中时自动探测兼容接口插件。
        """
        get_all_stars = getattr(self.context, "get_all_stars", None)
        if not callable(get_all_stars):
            return None
        try:
            stars = get_all_stars() or []
        except Exception as exc:
            logger.debug(f"获取插件列表失败: {exc}")
            return None

        candidates: list[tuple[int, str, Any]] = []
        for star in stars:
            if not getattr(star, "activated", True):
                continue
            inst = getattr(star, "star_cls", None)
            if inst is None:
                continue
            name = str(getattr(star, "name", "") or "")
            if self.parser_plugin_name and name == self.parser_plugin_name:
                return (name, inst)
            if self._is_compatible_parser_instance(inst):
                has_bili = self._extract_bilibili_parser(inst) is not None
                is_recommended = name == DEFAULT_PARSER_PLUGIN_NAME
                priority = (2 if has_bili else 0) + (1 if is_recommended else 0)
                candidates.append((priority, name, inst))

        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        _, chosen_name, chosen_inst = candidates[0]
        return (chosen_name, chosen_inst)

    def get_parser_plugin(self) -> Any | None:
        """动态查找已激活的兼容解析插件实例。"""
        entry = self.get_parser_plugin_entry()
        return entry[1] if entry is not None else None

    def get_active_parser_plugin_name(self) -> str:
        """返回当前实际发现的解析插件名称；未发现时返回配置名或空字符串。"""
        entry = self.get_parser_plugin_entry()
        if entry is not None and entry[0]:
            return entry[0]
        return self.parser_plugin_name

    def get_bilibili_parser(self) -> Any | None:
        """从已安装的兼容解析插件中获取 BilibiliParser 实例。"""
        plugin = self.get_parser_plugin()
        if plugin is None:
            return None
        return self._extract_bilibili_parser(plugin)

    def is_ready(self) -> bool:
        """检查解析插件及其 B站解析器、发送器是否均已就绪。"""
        plugin = self.get_parser_plugin()
        if plugin is None:
            return False
        if self._get_parse_url_callable(plugin) is None:
            return False
        if not self._has_initialized_patterns(plugin):
            return False
        return self._extract_bilibili_parser(plugin) is not None

    def get_status(self) -> dict[str, Any]:
        entry = self.get_parser_plugin_entry()
        plugin = entry[1] if entry is not None else None
        active_name = (
            entry[0]
            if entry is not None and entry[0]
            else (self.parser_plugin_name or "自动探测")
        )
        api_mode = self._detect_api_mode(plugin) if plugin is not None else "none"
        bili_parser = (
            self._extract_bilibili_parser(plugin) if plugin is not None else None
        )
        return {
            "parser_plugin_found": plugin is not None,
            "bilibili_parser_ready": bili_parser is not None and self.is_ready(),
            "parser_plugin_name": active_name,
            "configured_parser_plugin_name": self.parser_plugin_name,
            "parser_api_mode": api_mode,
        }

    @staticmethod
    def _credential_obj_to_dict(credential: Any) -> Optional[Dict[str, Any]]:
        if credential is None:
            return None
        sessdata = str(getattr(credential, "sessdata", "") or "").strip()
        if not sessdata:
            return None
        return {
            "sessdata": sessdata,
            "bili_jct": str(getattr(credential, "bili_jct", "") or ""),
            "buvid3": getattr(credential, "buvid3", None) or "",
            "buvid4": getattr(credential, "buvid4", None) or "",
            "dedeuserid": str(getattr(credential, "dedeuserid", "") or ""),
            "ac_time_value": str(getattr(credential, "ac_time_value", "") or ""),
        }

    @staticmethod
    def _cookies_dict_to_credential_dict(
        cookies: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(cookies, dict):
            return None
        lower_map = {str(k).strip().lower(): v for k, v in cookies.items()}
        sessdata = str(lower_map.get("sessdata") or "").strip()
        if not sessdata:
            return None
        return {
            "sessdata": sessdata,
            "bili_jct": str(lower_map.get("bili_jct") or ""),
            "buvid3": str(lower_map.get("buvid3") or ""),
            "buvid4": str(lower_map.get("buvid4") or ""),
            "dedeuserid": str(lower_map.get("dedeuserid") or ""),
            "ac_time_value": str(lower_map.get("ac_time_value") or ""),
        }

    @classmethod
    def _cookie_header_to_credential_dict(cls, raw: Any) -> Optional[Dict[str, Any]]:
        """解析标准 Cookie 文本（如 v2.x PluginConfig.get_cookies('bilibili') 返回值）。"""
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
        return cls._cookies_dict_to_credential_dict(parsed)

    @classmethod
    def _read_parser_config_cookies(cls, plugin: Any) -> Optional[Dict[str, Any]]:
        """读取 v2.x 解析插件配置中保存的 B站 Cookie 文本（同步可用）。"""
        if plugin is None:
            return None
        cfg = getattr(plugin, "cfg", None)
        if cfg is None:
            return None
        get_cookies = getattr(cfg, "get_cookies", None)
        if callable(get_cookies):
            try:
                raw = get_cookies("bilibili")
                cred = cls._cookie_header_to_credential_dict(raw)
                if cred:
                    return cred
            except Exception as exc:
                logger.debug(f"读取解析插件配置 B站 Cookie 失败: {exc}")
        return None

    def _read_parser_cookie_files(self) -> Optional[Dict[str, Any]]:
        """兜底读取 v1.x 兼容解析插件持久化的 B站登录凭据文件。"""
        candidate_dirs: list[Path] = []
        entry = self.get_parser_plugin_entry()
        active_name = entry[0] if entry is not None else ""
        plugin = entry[1] if entry is not None else None
        cfg = getattr(plugin, "cfg", None) if plugin is not None else None
        data_dir = getattr(cfg, "data_dir", None) if cfg is not None else None
        if data_dir:
            candidate_dirs.append(Path(data_dir) / "cookies")

        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

            base_data = Path(get_astrbot_plugin_data_path())
            for name in dict.fromkeys(
                n
                for n in (
                    active_name,
                    self.parser_plugin_name,
                    DEFAULT_PARSER_PLUGIN_NAME,
                )
                if n
            ):
                candidate_dirs.append(base_data / name / "cookies")
        except Exception:
            pass

        seen: set[Path] = set()
        for cookie_dir in candidate_dirs:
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
                cred = self._cookies_dict_to_credential_dict(raw)
                if cred:
                    return cred
        return None

    async def get_parser_credential_dict(
        self, *, allow_async_init: bool = True
    ) -> Optional[Dict[str, Any]]:
        """
        获取已联动解析插件中的 B站登录凭据：
        1. v1.x 运行时 _credential 对象
        2. v2.x / v1.x 异步 login.credential（v2.x 同时可触发其内置刷新检查）
        3. v2.x cfg.get_cookies("bilibili") 配置文本
        4. v1.x 持久化 cookies JSON 文件兜底
        """
        plugin = self.get_parser_plugin()
        bili_parser = self._extract_bilibili_parser(plugin) if plugin is not None else None
        if bili_parser is not None:
            login = getattr(bili_parser, "login", None)
            if login is not None:
                cred_dict = self._credential_obj_to_dict(
                    getattr(login, "_credential", None)
                )
                if cred_dict:
                    return cred_dict
                if allow_async_init:
                    try:
                        cred_attr = getattr(login, "credential", None)
                        cred_obj = (
                            await cred_attr
                            if inspect.isawaitable(cred_attr)
                            else cred_attr
                        )
                        cred_dict = self._credential_obj_to_dict(cred_obj)
                        if cred_dict:
                            return cred_dict
                    except Exception as exc:
                        logger.debug(f"从 parser 初始化 B站凭据失败: {exc}")

        cfg_cred = self._read_parser_config_cookies(plugin)
        if cfg_cred:
            return cfg_cred

        return self._read_parser_cookie_files()

    def get_parser_credential_dict_sync(self) -> Optional[Dict[str, Any]]:
        """同步版本，供 __init__ 阶段初始化使用。"""
        plugin = self.get_parser_plugin()
        bili_parser = self._extract_bilibili_parser(plugin) if plugin is not None else None
        if bili_parser is not None:
            login = getattr(bili_parser, "login", None)
            if login is not None:
                cred_dict = self._credential_obj_to_dict(
                    getattr(login, "_credential", None)
                )
                if cred_dict:
                    return cred_dict

        cfg_cred = self._read_parser_config_cookies(plugin)
        if cfg_cred:
            return cfg_cred

        return self._read_parser_cookie_files()

    @staticmethod
    def normalize_url(url: str) -> str:
        raw = (url or "").strip()
        if not raw:
            return ""
        if raw.startswith("//"):
            return f"https:{raw}"
        if not raw.startswith(("http://", "https://")):
            return f"https://{raw}"
        return raw

    @classmethod
    def resolve_target_url(
        cls, payload: RenderPayload, dyn_id: Optional[str] = None
    ) -> str:
        """为解析插件构造最合适的标准 B站链接。"""
        url = cls.normalize_url(payload.url)
        if url:
            return url
        if dyn_id:
            return f"https://t.bilibili.com/{dyn_id}"
        return ""

    @staticmethod
    def _is_cached_result_usable(parse_res: Any) -> bool:
        """检查缓存的 ParseResult 中已落盘的媒体文件是否仍然存在（兼容 v2.x 与 v1.x）。"""
        # v2.x: MediaSource via iter_media_sources()
        iter_sources = getattr(parse_res, "iter_media_sources", None)
        if callable(iter_sources):
            try:
                for source in iter_sources():
                    origin = getattr(source, "origin", source)
                    local_path = getattr(origin, "_path", None)
                    if isinstance(local_path, Path) and not local_path.exists():
                        return False
            except Exception:
                return False
            render_image = getattr(parse_res, "render_image", None)
            if isinstance(render_image, Path) and not render_image.exists():
                return False
            return True

        # v1.x: path_task / cover / avatar
        contents = list(getattr(parse_res, "contents", None) or [])
        for group in getattr(parse_res, "send_groups", None) or []:
            contents.extend(getattr(group, "contents", None) or [])
        for cont in contents:
            path_task = getattr(cont, "path_task", None)
            if isinstance(path_task, Path) and path_task != Path("."):
                if not path_task.exists():
                    return False
            cover = getattr(cont, "cover", None)
            if isinstance(cover, Path) and not cover.exists():
                return False
        author = getattr(parse_res, "author", None)
        avatar = getattr(author, "avatar", None) if author is not None else None
        if isinstance(avatar, Path) and not avatar.exists():
            return False
        return True

    @staticmethod
    def _repair_transcoded_paths(parse_res: Any) -> None:
        """
        部分解析插件（如 astrbot_plugin_parser）的转码流程会在转码完成后删除原视频
        并生成 *_lc.mp4；此处同步更新缓存对象里的本地路径（兼容 v2.x MediaSource._path 与 v1.x path_task），
        避免多群推送时第 2 个群找不到文件。
        """
        # v2.x: MediaSource._path
        iter_sources = getattr(parse_res, "iter_media_sources", None)
        if callable(iter_sources):
            try:
                for source in iter_sources():
                    origin = getattr(source, "origin", source)
                    local_path = getattr(origin, "_path", None)
                    if isinstance(local_path, Path) and not local_path.exists():
                        lc_path = local_path.with_name(f"{local_path.stem}_lc.mp4")
                        if lc_path.exists():
                            origin._path = lc_path
            except Exception:
                pass
            return

        # v1.x: path_task
        contents = list(getattr(parse_res, "contents", None) or [])
        for group in getattr(parse_res, "send_groups", None) or []:
            contents.extend(getattr(group, "contents", None) or [])
        for cont in contents:
            path_task = getattr(cont, "path_task", None)
            if isinstance(path_task, Path) and path_task != Path("."):
                if not path_task.exists():
                    lc_path = path_task.with_name(f"{path_task.stem}_lc.mp4")
                    if lc_path.exists():
                        cont.path_task = lc_path

    def _get_cached_parse_result(self, cache_key: str) -> Any | None:
        entry = self._parse_cache.get(cache_key)
        if entry is None:
            return None
        cached_at, parse_res = entry
        if (time.monotonic() - cached_at) > self.cache_ttl_secs:
            self._parse_cache.pop(cache_key, None)
            return None
        self._repair_transcoded_paths(parse_res)
        if not self._is_cached_result_usable(parse_res):
            self._parse_cache.pop(cache_key, None)
            return None
        self._parse_cache.move_to_end(cache_key)
        return parse_res

    def _put_cached_parse_result(self, cache_key: str, parse_res: Any) -> None:
        self._parse_cache[cache_key] = (time.monotonic(), parse_res)
        self._parse_cache.move_to_end(cache_key)
        while len(self._parse_cache) > self.cache_limit:
            self._parse_cache.popitem(last=False)

    def _is_aiocqhttp_session(self, sub_user: str) -> bool:
        platform_id = sub_user.split(":", 1)[0] if ":" in sub_user else ""
        if not platform_id:
            return False
        if platform_id.lower() == "aiocqhttp":
            return True
        try:
            platform_inst = self.context.get_platform_inst(platform_id)
            if platform_inst is None:
                return False
            meta_fn = getattr(platform_inst, "meta", None)
            if callable(meta_fn):
                meta = meta_fn()
                if str(getattr(meta, "name", "") or "").lower() == "aiocqhttp":
                    return True
            if "aiocqhttp" in type(platform_inst).__name__.lower():
                return True
        except Exception:
            pass
        return False

    def _create_push_event_adapter(
        self,
        *,
        sub_user: str,
        dispatcher: SubscriptionNotificationDispatcher,
        self_id: str,
        category: NotificationCategory,
        dyn_id: Optional[str],
    ) -> _ProactivePushEventAdapter:
        adapter_cls = (
            _get_aiocqhttp_adapter_cls()
            if self._is_aiocqhttp_session(sub_user)
            else _ProactivePushEventAdapter
        )
        return adapter_cls(
            sub_user=sub_user,
            dispatcher=dispatcher,
            self_id=self_id,
            category=category,
            dyn_id=dyn_id,
        )

    async def _resolve_self_id(self, sub_user: str) -> str:
        """解析会话对应机器人的账号 ID，用于合并转发节点 (Node.uin)。"""
        platform_id = sub_user.split(":", 1)[0] if ":" in sub_user else ""
        if not platform_id:
            return "0"
        if platform_id in self._self_id_cache:
            return self._self_id_cache[platform_id]

        resolved = "0"
        try:
            platform_inst = self.context.get_platform_inst(platform_id)
            if platform_inst is not None:
                client = (
                    platform_inst.get_client()
                    if callable(getattr(platform_inst, "get_client", None))
                    else None
                )
                if client is not None and hasattr(client, "call_action"):
                    raw = await client.call_action("get_login_info")
                    data = (
                        raw.get("data")
                        if isinstance(raw, dict) and isinstance(raw.get("data"), dict)
                        else raw
                    )
                    if isinstance(data, dict) and data.get("user_id"):
                        resolved = str(data["user_id"])
        except Exception as exc:
            logger.debug(f"获取平台 {platform_id} 的 self_id 失败，回退为 0: {exc}")

        self._self_id_cache[platform_id] = resolved
        return resolved

    async def parse_url(
        self, url: str, *, cache_key: Optional[str] = None
    ) -> tuple[Any, Any]:
        """
        调用已安装的兼容解析插件解析链接（自动适配 v2.x service.parse_url 与 v1.x parse_url），
        返回 (parser_plugin, parse_res)。若提供 cache_key，则对同一动态多群推送启用短期复用缓存。
        """
        parser_plugin = self.get_parser_plugin()
        parse_fn = self._get_parse_url_callable(parser_plugin)
        if parser_plugin is None or parse_fn is None or not self.is_ready():
            target_label = self.parser_plugin_name or "兼容解析插件"
            raise RuntimeError(f"未检测到已启用 B站解析的 {target_label}")

        if not cache_key:
            return parser_plugin, await parse_fn(url)

        cached = self._get_cached_parse_result(cache_key)
        if cached is not None:
            logger.debug(f"parser 解析结果命中缓存: key={cache_key}")
            return parser_plugin, cached

        lock = self._parse_locks.setdefault(cache_key, asyncio.Lock())
        try:
            async with lock:
                cached = self._get_cached_parse_result(cache_key)
                if cached is not None:
                    return parser_plugin, cached
                parse_res = await parse_fn(url)
                self._put_cached_parse_result(cache_key, parse_res)
                return parser_plugin, parse_res
        finally:
            if not lock.locked() and self._parse_locks.get(cache_key) is lock:
                self._parse_locks.pop(cache_key, None)

    async def send_via_parser(
        self,
        *,
        sub_user: str,
        url: str,
        dispatcher: SubscriptionNotificationDispatcher,
        header_chain: Optional[list[Any]] = None,
        dyn_id: Optional[str] = None,
        category: NotificationCategory = "dynamic",
    ) -> ParserPushOutcome:
        """
        先调用已联动的兼容解析插件解析链接，解析成功后按顺序发送：
        1. 可选的更新提示头 / @提醒消息（保证 QQ @全体/@订阅者 有效）
        2. 通过 parser.sender.send_parse_result(adapter, parse_res) 原样发送完整解析结果
        """
        if dispatcher.is_silent_now(category):
            logger.info(
                f"静默模式生效，跳过 parser 解析与推送: sub_user={sub_user} dyn_id={dyn_id}"
            )
            return ParserPushOutcome(
                handled=True, sent=False, dropped_silent=True, reason="silent_mode"
            )

        active_parser_label = self.get_active_parser_plugin_name() or "兼容解析插件"
        cache_key = f"{dyn_id}:{url}" if dyn_id else None
        try:
            parser_plugin, parse_res = await self.parse_url(url, cache_key=cache_key)
        except Exception as exc:
            logger.warning(
                f"调用 {active_parser_label} 解析失败: url={url}, dyn_id={dyn_id}, error={exc}"
            )
            return ParserPushOutcome(handled=False, sent=False, reason=str(exc))

        header_sent = False
        if header_chain:
            header_res = await dispatcher.publish(
                SubscriptionNotification(
                    sub_user=sub_user,
                    chain_parts=list(header_chain),
                    send_node=False,
                    category=category,
                    dyn_id=dyn_id,
                )
            )
            if header_res.dropped:
                return ParserPushOutcome(
                    handled=True, sent=False, dropped_silent=True, reason="silent_mode"
                )
            header_sent = header_res.sent

        self_id = await self._resolve_self_id(sub_user)
        adapter = self._create_push_event_adapter(
            sub_user=sub_user,
            dispatcher=dispatcher,
            self_id=self_id,
            category=category,
            dyn_id=dyn_id,
        )

        async def _deliver() -> Any:
            self._repair_transcoded_paths(parse_res)
            send_res = await parser_plugin.sender.send_parse_result(adapter, parse_res)
            self._repair_transcoded_paths(parse_res)
            return send_res

        try:
            if cache_key:
                send_lock = self._send_locks.setdefault(cache_key, asyncio.Lock())
                try:
                    async with send_lock:
                        await _deliver()
                finally:
                    if (
                        not send_lock.locked()
                        and self._send_locks.get(cache_key) is send_lock
                    ):
                        self._send_locks.pop(cache_key, None)
            else:
                await _deliver()
        except Exception as exc:
            logger.error(
                f"通过 {active_parser_label} 发送解析结果异常: "
                f"sub_user={sub_user} dyn_id={dyn_id} error={exc}"
            )
            return ParserPushOutcome(
                handled=header_sent,
                sent=header_sent,
                reason=f"send_error:{exc}",
            )

        if adapter.dropped_silent:
            return ParserPushOutcome(
                handled=True, sent=False, dropped_silent=True, reason="silent_mode"
            )

        if adapter.sent_count > 0:
            return ParserPushOutcome(handled=True, sent=True)

        return ParserPushOutcome(
            handled=False,
            sent=header_sent,
            reason=adapter.last_error or "parser_sent_empty",
        )
