# astrbot_plugin_bili_sub_parser
# Copyright (C) 2026 Murasame1151
#
# Derivative work based on:
# - astrbot_plugin_bilibili (https://github.com/Soulter/astrbot_plugin_bilibili, GNU AGPL-3.0)
# - astrbot_plugin_parser (https://github.com/Zhalstar/astrbot_plugin_parser, GNU AGPL-3.0)
# Modified in 2026 by Murasame1151. See NOTICE and LICENSE for details.
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU Affero General Public License v3.0 or later.

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, MessageEventResult
from astrbot.api.event.filter import PermissionType, command, permission_type
from astrbot.api.star import Context, Star
from astrbot.api.web import error_response, json_response, request
from astrbot.core.star.filter.command import GreedyStr

from .bilibili.card_renderer import BiliCardRenderer
from .bilibili.client import BiliClient
from .bilibili.downloader import BiliDownloader
from .bilibili.parser import BiliParser
from .core.bili_login import BiliLoginError, BiliQrLoginClient
from .core.constant import (
    AI_SUMMARY_CONFIG_KEY,
    AT_ALL_OPTION,
    AUTH_NETWORK_CONFIG_KEY,
    BILI_PARSE_CONFIG_KEY,
    CREDENTIAL_MAINTENANCE_INTERVAL_SECS,
    LIVE_ATALL_OPTION,
    PLUGIN_NAME,
    PUSH_SUB_CONFIG_KEY,
    VALID_FILTER_TYPES,
    VALID_SUB_OPTIONS,
)
from .core.cookie_discovery import ExternalCookieDiscovery
from .core.credential_lifecycle import (
    CredentialLifecycle,
    CredentialRefreshResult,
    CredentialRefreshStatus,
)
from .core.data_manager import DataManager
from .core.models import LastMatchedMessage, SubscriptionRecord
from .core.utils import (
    get_settings,
    get_grouped_setting,
    is_valid_umo,
    migrate_v2_config,
    parse_bilibili_uid,
)
from .services.ai_summary import AiSummaryService
from .services.listener import DynamicListener
from .services.sender import ThreeStageSender
from .services.subscription_page_service import SubscriptionPageService
from .services.subscription_service import SubscriptionService


class Main(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.cfg = config
        self.context = context

        if migrate_v2_config(self.cfg) and hasattr(self.cfg, "save_config"):
            self.cfg.save_config()

        auth = get_settings(self.cfg, AUTH_NETWORK_CONFIG_KEY)
        push = get_settings(self.cfg, PUSH_SUB_CONFIG_KEY)
        media = get_settings(self.cfg, BILI_PARSE_CONFIG_KEY)
        ai = get_settings(self.cfg, AI_SUMMARY_CONFIG_KEY)
        self.proxy = str(auth["proxy"] or "").strip()
        self.reuse_external_cookie = bool(auth["reuse_external_cookie"])

        self.data_manager = DataManager(
            recent_dynamic_cache=int(push["recent_dynamic_cache"])
        )
        self.temp_dir = Path(self.data_manager.path).parent / "temp"
        self.temp_dir.mkdir(parents=True, exist_ok=True)

        self.cookie_discovery = ExternalCookieDiscovery(self.context)
        self._credential_source: str = "none"
        self._external_cookie_plugin: str = ""
        self._active_credential_snapshot: Optional[Dict[str, Any]] = None
        self._last_credential_check: Optional[Dict[str, Any]] = None
        self._preview_dyn_cache: Dict[int, Tuple[float, Optional[Dict[str, Any]]]] = {}
        self._preview_fetch_sem = asyncio.Semaphore(4)

        self.bili_client = BiliClient(proxy=self.proxy)
        self._sync_credential_sync()

        self.downloader = BiliDownloader(
            temp_dir=self.temp_dir,
            max_size_mb=int(media["source_max_size"]),
            timeout_secs=int(media["download_timeout"]),
            retry_times=int(media["download_retry_times"]),
            proxy=self.proxy,
        )
        self.bili_parser = BiliParser(
            bili_client=self.bili_client,
            downloader=self.downloader,
            video_quality=str(media["video_quality"]),
            video_codec_list=list(media["video_codec_list"] or []),
            block_pcdn=bool(media["block_pcdn"]),
            source_max_minute=int(media["source_max_minute"]),
        )
        self.card_renderer = BiliCardRenderer(temp_dir=self.temp_dir)
        render_cache_limit = int(push["render_cache_limit"])
        self.sender = ThreeStageSender(
            context=self.context,
            renderer=self.card_renderer,
            temp_dir=self.temp_dir,
            push_header=bool(push["push_header"]),
            push_preview_card=bool(push["push_preview_card"]),
            push_parsed_media=bool(push["push_parsed_media"]),
            split_long_images=bool(push["split_long_images"]),
            forward_threshold=int(push["forward_threshold"]),
            cache_limit=render_cache_limit,
        )
        self.ai_summary = AiSummaryService(
            context=self.context,
            enabled=bool(ai["enable_ai_summary"]),
            provider_id=str(
                ai["ai_summary_provider_id"]
                or ""
            ).strip(),
            prompt_template=str(
                ai["ai_summary_prompt"]
                or ""
            ).strip(),
            cache_limit=render_cache_limit,
        )

        self.credential_lifecycle = CredentialLifecycle(
            client_supplier=lambda: self.bili_client,
            credential_saver=self.data_manager.set_credential,
            # 仅在当前使用本插件独立扫码凭据时自动刷新，避免与外部插件重复刷新同一 Cookie
            has_managed_credential=lambda: self._credential_source == "local_qr"
            and self.data_manager.get_credential() is not None,
        )

        self.dynamic_listener = DynamicListener(
            context=self.context,
            data_manager=self.data_manager,
            bili_client=self.bili_client,
            parser=self.bili_parser,
            sender=self.sender,
            ai_summary=self.ai_summary,
            cfg=self.cfg,
            credential_sync_callback=self._sync_credential_async,
        )
        self.subscription_service = SubscriptionService(
            data_manager=self.data_manager,
            bili_client=self.bili_client,
            parse_dynamics=self.dynamic_listener._parse_and_filter_dynamics,
            extract_last_matched=self.dynamic_listener.find_latest_matched_message,
        )
        self.subscription_page_service = SubscriptionPageService(
            data_manager=self.data_manager,
            subscription_service=self.subscription_service,
        )
        self._register_subscription_page_apis()
        self._start_tasks()

    # ==================== Credential Resolution (Read-Only Reuse + Local) ====================

    def _apply_resolved_credential(
        self,
        cred_dict: Optional[Dict[str, Any]],
        source: str,
        *,
        external_plugin: str = "",
    ) -> None:
        if (
            source == self._credential_source
            and external_plugin == self._external_cookie_plugin
            and cred_dict == self._active_credential_snapshot
        ):
            return
        self._credential_source = source
        self._external_cookie_plugin = external_plugin
        self._active_credential_snapshot = dict(cred_dict) if cred_dict else None
        self.bili_client.set_credential(cred_dict)
        if source != "none":
            extra = f" ({external_plugin})" if external_plugin else ""
            logger.info(f"Bilibili Cookie 凭据已更新，来源: {source}{extra}")

    def _resolve_local_fallback_credential(
        self,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        saved_credential = self.data_manager.get_credential()
        if saved_credential and saved_credential.get("sessdata"):
            return saved_credential, "local_qr"
        sessdata = str(
            get_grouped_setting(self.cfg, AUTH_NETWORK_CONFIG_KEY, "sessdata", "") or ""
        ).strip()
        if sessdata:
            return {"sessdata": sessdata}, "local_sessdata"
        return None, "none"

    def _apply_credential_or_fallback(self, ext_cred: Optional[Dict[str, Any]]) -> None:
        if ext_cred:
            self._apply_resolved_credential(
                ext_cred,
                "external_cookie",
                external_plugin=self.cookie_discovery.last_source_plugin,
            )
            return
        cred, source = self._resolve_local_fallback_credential()
        self._apply_resolved_credential(cred, source)

    def _sync_credential_sync(self) -> None:
        ext_cred = (
            self.cookie_discovery.discover_sync()
            if self.reuse_external_cookie
            else None
        )
        self._apply_credential_or_fallback(ext_cred)

    async def _sync_credential_async(self) -> None:
        ext_cred = (
            await self.cookie_discovery.discover(allow_async_init=True)
            if self.reuse_external_cookie
            else None
        )
        self._apply_credential_or_fallback(ext_cred)

    # ==================== Plugin Page Web APIs ====================

    def _register_subscription_page_apis(self) -> None:
        routes = (
            ("subscriptions", self.page_list_subscriptions, ["GET"], "List Bilibili subscriptions"),
            ("status", self.page_subscription_status, ["GET"], "Get Bilibili listener & cookie status"),
            ("diagnostics/check", self.page_check_diagnostics, ["POST"], "Run live Bilibili cookie check"),
            ("up/<uid>", self.page_up_info, ["GET"], "Get Bilibili uploader info"),
            ("subscriptions/create", self.page_save_subscription, ["POST"], "Create Bilibili subscription"),
            ("subscriptions/update", self.page_save_subscription, ["POST"], "Update Bilibili subscription"),
            ("subscriptions/delete", self.page_delete_subscription, ["POST"], "Delete Bilibili subscription"),
            ("subscriptions/previews", self.page_fetch_subscription_previews, ["POST"], "Fetch subscription previews"),
            ("subscriptions/test", self.page_test_subscription, ["POST"], "Trigger three-stage test push"),
            ("sessions/delete-all", self.page_delete_subscription_session, ["POST"], "Delete subscription session"),
        )
        for path, handler, methods, desc in routes:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/{path}", handler, methods, f"{desc} for Plugin Page"
            )

    @staticmethod
    async def _read_json_dict() -> Optional[Dict[str, Any]]:
        payload = await request.json(default={})
        return payload if isinstance(payload, dict) else None

    async def page_list_subscriptions(self):
        keyword = request.query.get("keyword", "")
        if len(keyword) > 100:
            return error_response("搜索关键词过长。")
        return json_response(self.subscription_page_service.list_subscriptions(keyword))

    def _build_page_status_payload(
        self, *, external_cookie_detected: Optional[bool] = None
    ) -> Dict[str, Any]:
        task = getattr(self, "dynamic_listener_task", None)
        if external_cookie_detected is None:
            external_cookie_detected = (
                self.cookie_discovery.discover_sync() is not None
            )
        return {
            "listener_running": bool(task and not task.done()),
            "credential_configured": self.bili_client.credential is not None,
            "credential_source": self._credential_source,
            "reuse_external_cookie": self.reuse_external_cookie,
            "external_cookie_detected": bool(external_cookie_detected),
            "external_cookie_plugin": self._external_cookie_plugin
            or self.cookie_discovery.last_source_plugin,
            "push_header": self.sender.push_header,
            "push_preview_card": self.sender.push_preview_card,
            "push_parsed_media": self.sender.push_parsed_media,
            "startup_catchup_minutes": self.dynamic_listener.startup_catchup_minutes,
            "startup_ts": self.dynamic_listener.startup_ts,
            "startup_min_push_ts": self.dynamic_listener.get_min_push_ts(),
            "last_credential_check": self._last_credential_check,
        }

    async def page_subscription_status(self):
        await self._sync_credential_async()
        return json_response(self._build_page_status_payload())

    async def page_check_diagnostics(self):
        payload = await self._read_json_dict() or {}
        check_login = bool(payload.get("check_login", True))

        await self._sync_credential_async()
        ext_cred = await self.cookie_discovery.discover(allow_async_init=True)
        ext_detected = ext_cred is not None

        if check_login:
            active_check = await self.bili_client.verify_credential()
            if self._credential_source == "external_cookie" and ext_detected:
                ext_check = dict(active_check)
            else:
                ext_check = await self.bili_client.verify_credential(ext_cred)
            self._last_credential_check = {
                "checked_at": int(time.time()),
                "active": active_check,
                "external": ext_check,
            }

        return json_response(
            self._build_page_status_payload(external_cookie_detected=ext_detected)
        )

    async def page_up_info(self, uid: str):
        await self._sync_credential_async()
        try:
            uid_int = parse_bilibili_uid(uid)
        except (TypeError, ValueError) as exc:
            return error_response(str(exc))
        info, message = await self.bili_client.get_user_info(uid_int)
        if not info:
            return error_response(message or "未找到该 UP 主。", status_code=404)
        resolved_uid = str(info.get("mid") or uid_int)
        return json_response(
            {
                "uid": resolved_uid,
                "name": str(info.get("name", "Unknown")),
                "avatar": str(info.get("face", "")),
                "sex": str(info.get("sex", "保密")),
                "profile_url": f"https://space.bilibili.com/{resolved_uid}",
            }
        )

    async def page_save_subscription(self):
        await self._sync_credential_async()
        payload = await request.json(default={})
        try:
            result, existed = await self.subscription_page_service.save(payload)
        except (TypeError, ValueError) as exc:
            return error_response(str(exc))
        except Exception as exc:
            logger.exception("订阅管理页面保存订阅失败")
            return error_response(
                f"保存订阅失败：{type(exc).__name__}", status_code=500
            )
        record = self.subscription_page_service.serialize_record(result.record)
        return json_response(
            {
                "subscription": record,
                "updated": existed,
                "initialized": result.initialized,
            }
        )

    async def page_delete_subscription(self):
        payload = await self._read_json_dict()
        if payload is None:
            return error_response("请求体必须是 JSON 对象。")
        try:
            deleted = await self.subscription_page_service.delete_subscription(
                payload.get("umo"), payload.get("uid")
            )
        except (TypeError, ValueError) as exc:
            return error_response(str(exc))
        if not deleted:
            return error_response("未找到指定订阅。", status_code=404)
        return json_response({"deleted": True})

    async def page_delete_subscription_session(self):
        payload = await self._read_json_dict()
        if payload is None:
            return error_response("请求体必须是 JSON 对象。")
        try:
            deleted = await self.subscription_page_service.delete_session(
                payload.get("umo")
            )
        except (TypeError, ValueError) as exc:
            return error_response(str(exc))
        if not deleted:
            return error_response("未找到指定会话。", status_code=404)
        return json_response({"deleted": True})

    async def _fetch_dynamics_for_preview(
        self, uid: int, *, force: bool = False, ttl_secs: float = 60.0
    ) -> Optional[Dict[str, Any]]:
        now = time.monotonic()
        if not force:
            cached = self._preview_dyn_cache.get(uid)
            if cached is not None and (now - cached[0]) < ttl_secs and cached[1]:
                return cached[1]
        async with self._preview_fetch_sem:
            dyn = await self.bili_client.get_latest_dynamics(uid)
        if dyn:
            self._preview_dyn_cache[uid] = (time.monotonic(), dyn)
            if len(self._preview_dyn_cache) > 128:
                oldest_uid = min(
                    self._preview_dyn_cache,
                    key=lambda key: self._preview_dyn_cache[key][0],
                )
                self._preview_dyn_cache.pop(oldest_uid, None)
        return dyn

    async def page_fetch_subscription_previews(self):
        payload = await self._read_json_dict()
        if payload is None:
            return error_response("请求体必须是 JSON 对象。")

        try:
            raw_umo = self.subscription_page_service.validate_umo(payload.get("umo"))
        except ValueError as exc:
            return error_response(str(exc))

        force = bool(payload.get("force", False))
        raw_uid = payload.get("uid")
        target_uid: Optional[int] = None
        if raw_uid is not None and str(raw_uid).strip():
            try:
                target_uid = parse_bilibili_uid(raw_uid)
            except (TypeError, ValueError) as exc:
                return error_response(str(exc))

        await self._sync_credential_async()
        records = list(self.data_manager.get_subscriptions_by_user(raw_umo) or [])
        if target_uid is not None:
            records = [rec for rec in records if rec.uid == target_uid]

        unique_uids = list(dict.fromkeys(rec.uid for rec in records))
        dyn_map: Dict[int, Optional[Dict[str, Any]]] = {}
        if unique_uids:
            fetched_list = await asyncio.gather(
                *(
                    self._fetch_dynamics_for_preview(uid, force=force)
                    for uid in unique_uids
                ),
                return_exceptions=True,
            )
            for uid, result in zip(unique_uids, fetched_list):
                if isinstance(result, Exception):
                    logger.warning(f"拉取 UP 主 {uid} 预览动态失败: {result}")
                    dyn_map[uid] = None
                else:
                    dyn_map[uid] = result

        previews: Dict[str, Dict[str, Any]] = {}
        for rec in records:
            dyn = dyn_map.get(rec.uid)
            fetched = bool(dyn)
            if dyn:
                matched = self.dynamic_listener.find_latest_matched_message(dyn, rec)
                if matched:
                    await self.data_manager.update_last_matched(
                        raw_umo, rec.uid, matched, only_if_newer=True
                    )
            latest_rec = self.data_manager.get_subscription(raw_umo, rec.uid) or rec
            previews[str(rec.uid)] = {
                "fetched": fetched,
                "last_matched": (
                    latest_rec.last_matched.to_dict()
                    if latest_rec.last_matched
                    else None
                ),
            }

        return json_response({"umo": raw_umo, "previews": previews})

    async def _run_subscription_test(
        self, sub_user: str, uid_int: int
    ) -> Tuple[bool, str, Optional[LastMatchedMessage]]:
        """拉取指定 UP 主最新符合条件动态，走完整新版三段式推送管线（不推进水位线）。"""
        await self._sync_credential_async()
        dyn = await self._fetch_dynamics_for_preview(uid_int, force=True)
        if not dyn:
            return False, "未获取到动态数据，请稍后重试。", None

        existing = self.data_manager.get_subscription(sub_user, uid_int)
        sub_data = existing or SubscriptionRecord(uid=uid_int)
        matched_cand = self.dynamic_listener.find_latest_matched_dynamic(dyn, sub_data)
        if not matched_cand or not matched_cand.has_item():
            return (
                False,
                "没有可用于测试推送的动态（可能都被过滤掉，或动态类型暂不支持）。",
                None,
            )

        matched_msg = self.dynamic_listener.build_matched_message_from_candidate(
            matched_cand
        )
        if existing and matched_msg:
            await self.data_manager.update_last_matched(
                sub_user, uid_int, matched_msg, only_if_newer=True
            )

        sent = await self.dynamic_listener.deliver_dynamic_candidate(
            sub_user=sub_user,
            candidate=matched_cand,
            sub_data=sub_data.copy_filter_only(),
            use_cache=False,
        )
        if not sent:
            return False, "测试推送未能发出消息，请检查推送开关配置或日志。", matched_msg
        return True, "测试推送已发送到目标会话。", matched_msg

    async def page_test_subscription(self):
        payload = await self._read_json_dict()
        if payload is None:
            return error_response("请求体必须是 JSON 对象。")
        try:
            valid_umo, valid_uid = self.subscription_page_service.parse_identifier(
                payload.get("umo"), payload.get("uid")
            )
        except (TypeError, ValueError) as exc:
            return error_response(str(exc))

        try:
            ok, message, matched = await self._run_subscription_test(
                valid_umo, valid_uid
            )
        except Exception as exc:
            logger.exception("订阅管理页面执行测试推送失败")
            return error_response(
                f"测试推送失败：{type(exc).__name__}", status_code=500
            )
        if not ok:
            return error_response(message)
        return json_response(
            {
                "sent": True,
                "message": message,
                "last_matched": matched.to_dict() if matched else None,
            }
        )

    # ==================== Background Tasks ====================

    def _start_tasks(self) -> None:
        if hasattr(self, "dynamic_listener_task") and self.dynamic_listener_task:
            self.dynamic_listener_task.cancel()
        if (
            hasattr(self, "credential_maintenance_task")
            and self.credential_maintenance_task
        ):
            self.credential_maintenance_task.cancel()

        self.dynamic_listener_task = asyncio.create_task(self.dynamic_listener.start())
        self.credential_maintenance_task = asyncio.create_task(
            self._credential_maintenance_loop()
        )

    async def _credential_maintenance_loop(self) -> None:
        while True:
            try:
                await self._sync_credential_async()
                result = await self.credential_lifecycle.refresh_if_required()
                self._log_credential_refresh_result(result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"Bilibili 凭据维护异常: {type(exc).__name__}")
            await asyncio.sleep(CREDENTIAL_MAINTENANCE_INTERVAL_SECS)

    @staticmethod
    def _log_credential_refresh_result(result: CredentialRefreshResult) -> None:
        if result.status == CredentialRefreshStatus.REFRESHED:
            logger.info("Bilibili 登录凭据已按服务端要求自动刷新。")
        elif result.status == CredentialRefreshStatus.RELOGIN_REQUIRED:
            logger.warning(
                "Bilibili 登录凭据无法自动刷新，请管理员使用 /bili_login 重新登录。"
            )
        elif result.status == CredentialRefreshStatus.FAILED:
            logger.warning(
                f"Bilibili 登录凭据维护失败，将在下个周期重试。原因: {result.reason}"
            )

    # ==================== Commands ====================

    @staticmethod
    def _extract_umo_and_rest(raw: str) -> Tuple[Optional[str], str, Optional[str]]:
        """解析管理员指令前缀 UMO（支持「UMO」包裹含空格会话标识），返回 (umo, rest, error_msg)。"""
        text = raw.strip()
        if not text:
            return None, "", None
        if text.startswith("「"):
            end_idx = text.find("」")
            if end_idx == -1:
                return (
                    None,
                    "",
                    "UMO 格式错误：请使用「」包裹 UMO，例如: 「QQ 12345:GroupMessage:67890」",
                )
            return text[1:end_idx], text[end_idx + 1 :].strip(), None
        parts = text.split(None, 1)
        return parts[0], (parts[1].strip() if len(parts) > 1 else ""), None

    @staticmethod
    def _parse_sub_args(
        input_text: str,
    ) -> tuple[List[str], List[str], List[str], bool, bool]:
        args = input_text.strip().split() if input_text.strip() else []
        filter_types: List[str] = []
        filter_regex: List[str] = []
        include_regex: List[str] = []
        live_atall = False
        at_all = False

        for arg in args:
            if arg in VALID_SUB_OPTIONS:
                if arg == LIVE_ATALL_OPTION:
                    live_atall = True
                elif arg == AT_ALL_OPTION:
                    at_all = True
                continue
            if arg in VALID_FILTER_TYPES:
                filter_types.append(arg)
            elif arg.startswith("+") and len(arg) > 1:
                include_regex.append(arg[1:])
            else:
                filter_regex.append(arg)

        return (
            filter_types,
            filter_regex,
            include_regex,
            live_atall,
            at_all,
        )

    @command("bili_login")
    @permission_type(PermissionType.ADMIN)
    async def bili_login(self, event: AstrMessageEvent):
        """扫码登录 Bilibili（作为本插件独立凭据或外部 Cookie 复用兜底）。"""
        if event.get_group_id():
            return MessageEventResult().message(
                "仅支持管理员在私聊中使用 '/bili_login' 指令。"
            )
        try:
            login_client = BiliQrLoginClient(proxy=self.proxy)
            qrcode_info = await login_client.generate_qrcode()

            await event.send(
                MessageChain()
                .message("请使用 Bilibili App 扫描下方二维码登录：")
                .file_image(qrcode_info.image_path)
            )

            while True:
                result = await login_client.poll()
                if result.is_done:
                    await self.data_manager.set_credential(result.credential)
                    await self._sync_credential_async()
                    self._start_tasks()
                    tip = ""
                    if self._credential_source == "external_cookie":
                        tip = (
                            f"\nℹ️ 当前已开启「凭据与网络 → 优先复用其他插件的 B站 Cookie」且检测到 {self._external_cookie_plugin or '外部插件'} 的有效 Cookie，"
                            "本次扫码凭据已保存为兜底；如需优先使用本插件登录态，请在插件配置「凭据与网络」中关闭 reuse_external_cookie。"
                        )
                    await event.send(MessageChain().message(f"✅ 登录成功！{tip}"))
                    break
                if result.is_timeout:
                    await event.send(
                        MessageChain().message("❌ 登录超时，请重新执行 /bili_login。")
                    )
                    break
                await asyncio.sleep(2)
        except (BiliLoginError, Exception) as exc:
            logger.error(f"登录过程中发生错误: {exc}")
            await event.send(MessageChain().message(f"❌ 登录失败: {str(exc)}"))

    @command("bili_logout")
    @permission_type(PermissionType.ADMIN)
    async def bili_logout(self, event: AstrMessageEvent):
        """登出本插件独立保存的 Bilibili 凭据（不影响其他插件的 Cookie）。"""
        local_cred = self.data_manager.get_credential()
        has_local_credential = bool(local_cred)
        server_logout = False
        if has_local_credential:
            temp_client = BiliClient(credential_dict=local_cred, proxy=self.proxy)
            server_logout = await temp_client.logout()

        await self.data_manager.clear_credential()
        await self._sync_credential_async()
        self._start_tasks()

        if not has_local_credential:
            suffix = (
                f"（当前正在复用外部插件 {self._external_cookie_plugin} 的 B站 Cookie。）"
                if self._credential_source == "external_cookie"
                else ""
            )
            return MessageEventResult().message(
                f"本插件当前没有独立保存的登录凭据，本地状态已刷新。{suffix}"
            )
        if server_logout:
            return MessageEventResult().message(
                "✅ 已登出本插件独立保存的 Bilibili 凭据：服务端登录态已注销，本地凭据已清除。"
            )
        return MessageEventResult().message(
            "⚠️ 服务端注销未成功（凭据可能已失效），已清除本插件本地保存的凭据。"
        )

    @command("bili_sub_list", alias={"订阅列表"})
    async def sub_list(self, event: AstrMessageEvent):
        """查看当前会话的 Bilibili 动态监控列表。"""
        await self._sync_credential_async()
        sub_user = event.unified_msg_origin
        subs = self.data_manager.get_subscriptions_by_user(sub_user)
        if not subs:
            return MessageEventResult().message("无订阅")

        lines = ["订阅列表："]
        for idx, sub in enumerate(subs, start=1):
            info, _ = await self.bili_client.get_user_info(int(sub.uid))
            name = info["name"] if info else "无法获取 UP 主信息"
            lines.append(f"{idx}. {sub.uid} - {name}")
            filters = []
            if sub.filter_types:
                filters.append(f"过滤类型: {', '.join(sub.filter_types)}")
            if sub.include_regex:
                filters.append(f"白名单正则: {sub.include_regex}")
            if sub.filter_regex:
                filters.append(f"过滤正则: {sub.filter_regex}")
            filters.append(f"直播@全体: {'开启' if sub.live_atall else '关闭'}")
            filters.append(f"@全体成员: {'开启' if sub.at_all else '关闭'}")
            if sub.at_sub_users:
                filters.append(f"@订阅者: [{', '.join(sub.at_sub_users)}]")
            lines.append(f"   {'｜'.join(filters)}")
        return MessageEventResult().message("\n".join(lines))

    @command("bili_sub_del", alias={"订阅删除"})
    async def sub_del(self, event: AstrMessageEvent, uid: str):
        """删除当前会话对指定 UP 主的订阅。"""
        sub_user = event.unified_msg_origin
        try:
            uid_int = parse_bilibili_uid(uid)
        except (TypeError, ValueError):
            return MessageEventResult().message("参数错误，请提供正确的UID。")
        if await self.subscription_service.remove(sub_user, uid_int):
            return MessageEventResult().message("删除成功")
        return MessageEventResult().message("未找到指定的订阅")

    @permission_type(PermissionType.ADMIN)
    @command("bili_global_del", alias={"全局删除"})
    async def global_sub_del(self, event: AstrMessageEvent, raw_args: GreedyStr):
        """管理员指令。通过 UMO 删除某一个群聊或者私聊的所有订阅。"""
        umo, _, err = self._extract_umo_and_rest(raw_args)
        if err:
            return MessageEventResult().message(err)
        if not umo or not is_valid_umo(umo):
            return MessageEventResult().message(
                "请提供正确的UMO。使用 /sid 指令查看当前会话的 UMO 或参考 WebUI 订阅管理页面。"
            )
        msg = await self.data_manager.remove_all_for_user(umo)
        return MessageEventResult().message(msg)

    @permission_type(PermissionType.ADMIN)
    @command("bili_global_sub", alias={"全局订阅"})
    async def global_sub_add(self, event: AstrMessageEvent, raw_args: GreedyStr):
        """管理员指令。通过 UMO 和 UID 添加某一个会话的订阅。"""
        await self._sync_credential_async()
        umo, rest, err = self._extract_umo_and_rest(raw_args)
        if err:
            return MessageEventResult().message(err)
        rest_parts = rest.split()
        uid = rest_parts[0] if rest_parts else None
        input_str = " ".join(rest_parts[1:]) if len(rest_parts) > 1 else ""

        if not umo or not uid or not is_valid_umo(umo):
            return MessageEventResult().message(
                "请提供正确的UMO与UID。使用 /sid 指令查看当前会话的 UMO 或参考 WebUI 订阅管理页面。"
            )
        try:
            uid_int = parse_bilibili_uid(uid)
        except (TypeError, ValueError):
            return MessageEventResult().message(
                "请提供正确的UMO与UID。使用 /sid 指令查看当前会话的 UMO 或参考 WebUI 订阅管理页面。"
            )

        filter_types, filter_regex, include_regex, live_atall, at_all = (
            self._parse_sub_args(input_str)
        )
        inherit_filters = (
            not filter_types and not filter_regex and not include_regex and at_all
        )

        warning = ""
        if at_all or live_atall:
            permit_atall = await self.dynamic_listener._check_atall_permission(
                umo, True
            )
            if not permit_atall:
                warning = "\n⚠️ 注意：机器人目前在目标会话无 @全体成员 的权限，此项设置可能不会生效。"

        result = await self.subscription_service.add_or_update(
            umo,
            uid_int,
            filter_types,
            filter_regex,
            live_atall,
            at_all=True if at_all else None,
            inherit_filters=inherit_filters,
            include_regex=include_regex,
        )
        if result.updated:
            option_desc = "开启" if live_atall else "关闭"
            return MessageEventResult().message(
                f"该动态已订阅，已更新过滤条件。直播@全体: {option_desc}{warning}"
            )
        return MessageEventResult().message(
            f"订阅完成，已为「{umo}」添加订阅 {uid_int}。{warning}"
        )

    @permission_type(PermissionType.ADMIN)
    @command("bili_global_list", alias={"全局列表"})
    async def global_list(self, event: AstrMessageEvent):
        """管理员指令。查看所有订阅会话与 UP 主。"""
        all_subs = self.data_manager.get_all_subscriptions()
        if not all_subs:
            return MessageEventResult().message("没有任何会话订阅过。")
        lines = ["订阅会话列表："]
        for sub_user, subs in all_subs.items():
            lines.append(f"- {sub_user}")
            for sub in subs:
                lines.append(f"  - {sub.uid}")
        return MessageEventResult().message("\n".join(lines))

    @command("bili_sub_test", alias={"订阅测试"})
    async def sub_test(self, event: AstrMessageEvent, uid: str):
        """测试订阅功能：拉取最新动态并走完整三段式推送管线（不保存订阅）。"""
        sub_user = event.unified_msg_origin
        try:
            uid_int = parse_bilibili_uid(uid)
        except (TypeError, ValueError):
            return MessageEventResult().message("UID 必须是正整数。")

        ok, message, _ = await self._run_subscription_test(sub_user, uid_int)
        if not ok:
            return MessageEventResult().message(message)
        event.stop_event()

    async def terminate(self) -> None:
        for attr in ("dynamic_listener_task", "credential_maintenance_task"):
            task = getattr(self, attr, None)
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.error(f"关闭后台任务 {attr} 异常: {exc}")
        try:
            await self.downloader.close()
        except Exception as exc:
            logger.debug(f"关闭下载器 HTTP 会话失败: {exc}")
