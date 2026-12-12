# astrbot_plugin_bili_sub_parser
# Copyright (C) 2026 Murasame1151
#
# Derivative work based on astrbot_plugin_bilibili
# (https://github.com/Soulter/astrbot_plugin_bilibili, by Flartiny & Soulter,
# licensed under GNU AGPL-3.0). Modified in 2026 by Murasame1151. See NOTICE
# and LICENSE for details.
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU Affero General Public License v3.0 or later.

import asyncio
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import AstrBotConfig, logger
from astrbot.api.all import *
from astrbot.api.event import AstrMessageEvent, MessageChain, MessageEventResult
from astrbot.api.event.filter import PermissionType, command, permission_type
from astrbot.api.message_components import Image, Plain
from astrbot.api.web import error_response, json_response, request
from astrbot.core.star.filter.command import GreedyStr

from .bili_client import BiliClient
from .core.bili_login import BiliLoginError, BiliQrLoginClient
from .core.constant import (
    AT_ALL_OPTION,
    AT_SUB_OPTION,
    CARD_TEMPLATES,
    CREDENTIAL_MAINTENANCE_INTERVAL_SECS,
    DEFAULT_TEMPLATE,
    LIVE_ATALL_OPTION,
    LOGO_PATH,
    PLUGIN_NAME,
    RECENT_DYNAMIC_CACHE,
    RECONNECT_SILENT_PADDING_SECS,
    RECONNECT_SILENT_THRESHOLD_SECS,
    UNAT_SUB_OPTION,
    VALID_FILTER_TYPES,
    VALID_SUB_OPTIONS,
    get_template_names,
)
from .core.credential_lifecycle import (
    CredentialLifecycle,
    CredentialRefreshResult,
    CredentialRefreshStatus,
)
from .core.data_manager import DataManager
from .core.models import RenderPayload, SubscriptionRecord
from .core.utils import (
    create_qrcode,
    image_to_base64,
    is_valid_umo,
    parse_bilibili_uid,
)
from .services.dispatcher import SubscriptionNotificationDispatcher
from .services.listener import DynamicListener
from .services.logo_service import LogoService
from .services.parser_bridge import ParserBridge
from .services.renderer import Renderer
from .services.subscription_page_service import SubscriptionPageService
from .services.subscription_service import SubscriptionService


@register(
    PLUGIN_NAME,
    "Murasame1151",
    "B站 UP 主动态/直播订阅监控，支持联动兼容解析插件发送，转发与直播保留原生卡片推送",
    "1.0.0",
    "https://github.com/Murasame1151/astrbot_plugin_bili_sub_parser",
)
class Main(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.cfg = config
        self.context = context

        self.rai = self.cfg.get("rai", True)
        self.proxy = (self.cfg.get("proxy", "") or "").strip()
        self.style = self.cfg.get("renderer_template", DEFAULT_TEMPLATE)
        self.reuse_parser_credential = bool(
            self.cfg.get("reuse_parser_credential", True)
        )
        self.parser_plugin_name = str(
            self.cfg.get("parser_plugin_name", "") or ""
        ).strip()

        self.data_manager = DataManager(
            recent_dynamic_cache=self.cfg.get(
                "recent_dynamic_cache", RECENT_DYNAMIC_CACHE
            )
        )
        self.logo_service = LogoService(
            default_path=LOGO_PATH,
            data_dir=Path(self.data_manager.path).parent,
        )
        self.renderer = Renderer(self, self.rai, self.style)
        self._last_notify_write_ts = self.data_manager.get_last_success_sub_notify_ts()
        self.notification_dispatcher = SubscriptionNotificationDispatcher(
            context=self.context,
            on_sent=self._on_subscription_notification_sent,
        )

        self.parser_bridge = ParserBridge(
            context=self.context,
            parser_plugin_name=self.parser_plugin_name,
            cache_limit=int(self.cfg.get("render_cache_limit", 32)),
        )

        self._credential_source: str = "none"
        self._active_credential_snapshot: Optional[Dict[str, Any]] = None
        self._last_credential_check: Optional[Dict[str, Any]] = None
        self.bili_client = BiliClient(proxy=self.proxy)
        self._sync_credential_sync()

        self.credential_lifecycle = CredentialLifecycle(
            client_supplier=lambda: self.bili_client,
            credential_saver=self.data_manager.set_credential,
            # 仅在当前实际使用本插件独立扫码凭据时，才由本插件执行刷新维护，
            # 避免与外部联动解析插件重复刷新同一套 Cookie。
            has_managed_credential=lambda: self._credential_source == "local_qr"
            and self.data_manager.get_credential() is not None,
        )

        self.dynamic_listener = DynamicListener(
            context=self.context,
            data_manager=self.data_manager,
            bili_client=self.bili_client,
            renderer=self.renderer,
            dispatcher=self.notification_dispatcher,
            cfg=self.cfg,
            parser_bridge=self.parser_bridge,
            logo_path_provider=self.logo_service.get_active_path,
            credential_sync_callback=self._sync_credential_async,
        )
        self.subscription_service = SubscriptionService(
            data_manager=self.data_manager,
            bili_client=self.bili_client,
            parse_dynamics=self.dynamic_listener._parse_and_filter_dynamics,
        )
        self.subscription_page_service = SubscriptionPageService(
            data_manager=self.data_manager,
            subscription_service=self.subscription_service,
        )
        self._register_subscription_page_apis()
        self._configure_reconnect_silent()
        self._start_tasks()

    def _apply_resolved_credential(
        self, cred_dict: Optional[Dict[str, Any]], source: str
    ) -> None:
        if (
            source == self._credential_source
            and cred_dict == self._active_credential_snapshot
        ):
            return
        self._credential_source = source
        self._active_credential_snapshot = dict(cred_dict) if cred_dict else None
        self.bili_client.set_credential(cred_dict)
        if source != "none":
            logger.info(f"Bilibili 订阅凭据已更新，来源: {source}")

    def _resolve_local_fallback_credential(
        self,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        saved_credential = self.data_manager.get_credential()
        if saved_credential and saved_credential.get("sessdata"):
            return saved_credential, "local_qr"
        sessdata = (self.cfg.get("sessdata") or "").strip()
        if sessdata:
            return {"sessdata": sessdata}, "local_sessdata"
        return None, "none"

    def _sync_credential_sync(self) -> None:
        """同步解析当前有效凭据（优先复用 parser，回退本插件凭据与 sessdata）。"""
        if self.reuse_parser_credential:
            parser_cred = self.parser_bridge.get_parser_credential_dict_sync()
            if parser_cred:
                self._apply_resolved_credential(parser_cred, "parser")
                return
        cred, source = self._resolve_local_fallback_credential()
        self._apply_resolved_credential(cred, source)

    async def _sync_credential_async(self) -> None:
        """异步解析当前有效凭据，支持触发 parser 延迟初始化的 B站凭据。"""
        if self.reuse_parser_credential:
            parser_cred = await self.parser_bridge.get_parser_credential_dict(
                allow_async_init=True
            )
            if parser_cred:
                self._apply_resolved_credential(parser_cred, "parser")
                return
        cred, source = self._resolve_local_fallback_credential()
        self._apply_resolved_credential(cred, source)

    def _register_subscription_page_apis(self) -> None:
        """注册由订阅管理 Plugin Page 调用的受保护 API。"""
        plugin_name = PLUGIN_NAME
        self.context.register_web_api(
            f"/{plugin_name}/subscriptions",
            self.page_list_subscriptions,
            ["GET"],
            "List Bilibili subscriptions for Plugin Page",
        )
        self.context.register_web_api(
            f"/{plugin_name}/status",
            self.page_subscription_status,
            ["GET"],
            "Get Bilibili subscription listener status for Plugin Page",
        )
        self.context.register_web_api(
            f"/{plugin_name}/diagnostics/check",
            self.page_check_diagnostics,
            ["POST"],
            "Run live parser linkage and Bilibili credential check for Plugin Page",
        )
        self.context.register_web_api(
            f"/{plugin_name}/up/<uid>",
            self.page_up_info,
            ["GET"],
            "Get Bilibili uploader information for Plugin Page",
        )
        self.context.register_web_api(
            f"/{plugin_name}/logo",
            self.page_logo,
            ["GET"],
            "Get Bilibili render logo for Plugin Page",
        )
        self.context.register_web_api(
            f"/{plugin_name}/logo/upload",
            self.page_logo_upload,
            ["POST"],
            "Upload Bilibili render logo from Plugin Page",
        )
        self.context.register_web_api(
            f"/{plugin_name}/logo/reset",
            self.page_logo_reset,
            ["POST"],
            "Reset Bilibili render logo from Plugin Page",
        )
        for action in ("create", "update"):
            self.context.register_web_api(
                f"/{plugin_name}/subscriptions/{action}",
                self.page_save_subscription,
                ["POST"],
                f"{action.title()} Bilibili subscription from Plugin Page",
            )
        self.context.register_web_api(
            f"/{plugin_name}/subscriptions/delete",
            self.page_delete_subscription,
            ["POST"],
            "Delete Bilibili subscription from Plugin Page",
        )
        self.context.register_web_api(
            f"/{plugin_name}/sessions/delete-all",
            self.page_delete_subscription_session,
            ["POST"],
            "Delete Bilibili subscription session from Plugin Page",
        )

    async def page_list_subscriptions(self):
        """返回订阅管理页面所需的会话与订阅数据。"""
        keyword = request.query.get("keyword", "")
        if len(keyword) > 100:
            return error_response("搜索关键词过长。")
        return json_response(self.subscription_page_service.list_subscriptions(keyword))

    def _build_page_status_payload(
        self, *, parser_credential_detected: Optional[bool] = None
    ) -> Dict[str, Any]:
        """组装订阅管理页面所需的监听器、联动解析与凭据状态（不含敏感明文）。"""
        task = getattr(self, "dynamic_listener_task", None)
        parser_status = self.parser_bridge.get_status()
        if parser_credential_detected is None:
            parser_credential_detected = (
                self.parser_bridge.get_parser_credential_dict_sync() is not None
            )
        return {
            "listener_running": bool(task and not task.done()),
            "last_success_sub_notify_ts": self.data_manager.get_last_success_sub_notify_ts(),
            "credential_configured": self.bili_client.credential is not None,
            "credential_source": self._credential_source,
            "reuse_parser_credential": self.reuse_parser_credential,
            "parser_credential_detected": bool(parser_credential_detected),
            "enable_parser_push": self.dynamic_listener.enable_parser_push,
            "parser_push_types": list(self.dynamic_listener.parser_push_types),
            "parser_fallback_to_native": self.dynamic_listener.parser_fallback_to_native,
            "only_push_after_startup": self.dynamic_listener.only_push_after_startup,
            "startup_ts": self.dynamic_listener.startup_ts,
            "last_credential_check": self._last_credential_check,
            **parser_status,
        }

    async def page_subscription_status(self):
        """返回不包含任何凭据的监听器与 parser 联动状态。"""
        await self._sync_credential_async()
        return json_response(self._build_page_status_payload())

    async def page_check_diagnostics(self):
        """执行联动解析插件重新探测，并按需联网校验 parser 及当前生效的 B站登录态。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            payload = {}
        check_login = bool(payload.get("check_login", True))

        await self._sync_credential_async()
        parser_cred = await self.parser_bridge.get_parser_credential_dict()
        parser_cred_detected = parser_cred is not None

        if check_login:
            parser_check = await self.bili_client.verify_credential(parser_cred)
            if self._credential_source == "parser" and parser_cred_detected:
                active_check = dict(parser_check)
            else:
                active_check = await self.bili_client.verify_credential()
            self._last_credential_check = {
                "checked_at": int(time.time()),
                "parser": parser_check,
                "active": active_check,
            }

        return json_response(
            self._build_page_status_payload(
                parser_credential_detected=parser_cred_detected
            )
        )

    async def page_logo(self):
        """返回当前渲染头像的预览和自定义状态。"""
        return json_response(self.logo_service.get_status())

    async def page_logo_upload(self):
        """接收并校验 Plugin Page 上传的渲染头像。"""
        try:
            files = await request.files()
            upload = files.get("file")
            result = await self.logo_service.save_upload(upload)
        except (TypeError, ValueError) as exc:
            return error_response(str(exc))
        except Exception as exc:
            logger.exception("订阅管理页面上传渲染头像失败")
            return error_response(
                f"上传渲染头像失败：{type(exc).__name__}", status_code=500
            )
        self.dynamic_listener.clear_render_cache()
        return json_response(result)

    async def page_logo_reset(self):
        """删除自定义渲染头像并恢复默认图片。"""
        try:
            result = await self.logo_service.reset()
        except Exception as exc:
            logger.exception("订阅管理页面恢复默认渲染头像失败")
            return error_response(
                f"恢复默认头像失败：{type(exc).__name__}", status_code=500
            )
        self.dynamic_listener.clear_render_cache()
        return json_response(result)

    async def page_up_info(self, uid: str):
        """按需查询 UP 主公开资料，供页面新增/编辑订阅时预览。"""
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
        """创建或完整覆盖更新一条订阅。"""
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
        """删除单条订阅。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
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
        """精确删除一个 UMO 下的全部订阅。"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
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

    def _start_tasks(self):
        """启动或重启后台任务。"""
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
        """低频维护本插件独立扫码登录后保存的 Bilibili 凭据。"""
        while True:
            try:
                await self._sync_credential_async()
                result = await self.credential_lifecycle.refresh_if_required()
                self._log_credential_refresh_result(result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    f"Bilibili 凭据维护发生未预期错误: {type(exc).__name__}"
                )
            await asyncio.sleep(CREDENTIAL_MAINTENANCE_INTERVAL_SECS)

    @staticmethod
    def _log_credential_refresh_result(result: CredentialRefreshResult) -> None:
        if result.status == CredentialRefreshStatus.REFRESHED:
            logger.info("Bilibili 登录凭据已按服务端要求刷新。")
        elif result.status == CredentialRefreshStatus.RELOGIN_REQUIRED:
            logger.warning(
                "Bilibili 登录凭据无法自动刷新，请管理员使用 /bili_login 重新登录。"
            )
        elif result.status == CredentialRefreshStatus.FAILED:
            logger.warning(
                "Bilibili 登录凭据维护失败，将在下个维护周期重试。"
                f"原因类型: {result.reason}"
            )

    def _compute_reconnect_silent_duration(self) -> int:
        uid_count = len(self.dynamic_listener._build_uid_targets())
        interval_secs = max(float(self.cfg.get("interval_secs", 300)), 0.0)
        task_gap_secs = max(float(self.cfg.get("task_gap_secs", 20)), 0.0)
        duration = (
            interval_secs + task_gap_secs * uid_count + RECONNECT_SILENT_PADDING_SECS
        )
        return max(int(duration), 1)

    def _configure_reconnect_silent(self) -> None:
        if not bool(self.cfg.get("reconnect_silent", False)):
            self.notification_dispatcher.set_silent_until_ts(0)
            return

        last_success_ts = self.data_manager.get_last_success_sub_notify_ts()
        if last_success_ts <= 0:
            logger.info("重连静默未触发：缺少历史推送成功时间。")
            return

        now_ts = int(time.time())
        idle_secs = now_ts - last_success_ts
        if idle_secs <= RECONNECT_SILENT_THRESHOLD_SECS:
            logger.info(
                f"重连静默未触发：距上次成功推送仅 {idle_secs} 秒（阈值 {RECONNECT_SILENT_THRESHOLD_SECS} 秒）。"
            )
            return

        silent_duration = self._compute_reconnect_silent_duration()
        silent_until_ts = now_ts + silent_duration
        self.notification_dispatcher.set_silent_until_ts(silent_until_ts)
        logger.warning(
            f"检测到长时间未成功推送订阅通知（{idle_secs} 秒），进入静默模式 {silent_duration} 秒。"
        )

    async def _on_subscription_notification_sent(self, _notification: object) -> None:
        now_ts = int(time.time())
        if now_ts == self._last_notify_write_ts:
            return
        self._last_notify_write_ts = now_ts
        await self.data_manager.set_last_success_sub_notify_ts(now_ts)

    @staticmethod
    def _parse_sub_args(
        input_text: GreedyStr,
    ) -> tuple[List[str], List[str], List[str], bool, bool, bool, bool]:
        args = input_text.strip().split(" ") if input_text.strip() else []
        filter_types: List[str] = []
        filter_regex: List[str] = []
        include_regex: List[str] = []
        live_atall = False
        at_all = False
        at_sub = False
        unat_sub = False

        for arg in args:
            if not arg:
                continue
            if arg in VALID_SUB_OPTIONS:
                if arg == LIVE_ATALL_OPTION:
                    live_atall = True
                elif arg == AT_ALL_OPTION:
                    at_all = True
                elif arg == AT_SUB_OPTION:
                    at_sub = True
                elif arg == UNAT_SUB_OPTION:
                    unat_sub = True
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
            at_sub,
            unat_sub,
        )

    @staticmethod
    def _build_filter_desc(
        filter_types: List[str],
        filter_regex: List[str],
        live_atall: bool,
        at_all: bool = False,
        at_sub_users_len: int = 0,
        include_regex: Optional[List[str]] = None,
    ) -> str:
        filter_desc = ""
        if filter_types:
            filter_desc += f"<br>过滤类型: {', '.join(filter_types)}"
        if include_regex:
            filter_desc += f"<br>白名单正则: {include_regex}"
        if filter_regex:
            filter_desc += f"<br>过滤正则: {filter_regex}"
        if live_atall:
            filter_desc += "<br>直播开播@全体: 开启"
        else:
            filter_desc += "<br>直播开播@全体: 关闭"
        if at_all:
            filter_desc += "<br>@全体成员: 开启"
        else:
            filter_desc += "<br>@全体成员: 关闭"
        filter_desc += f"<br>@特定订阅者人数: {at_sub_users_len}"
        return filter_desc

    def _build_subscription_payload(
        self,
        uid: int,
        name: str,
        sex: str,
        avatar: str,
        mid: int,
        filter_desc: str,
    ) -> RenderPayload:
        link = f"https://space.bilibili.com/{mid}"
        return RenderPayload(
            uid=str(uid),
            name="AstrBot",
            avatar=image_to_base64(self.logo_service.get_active_path()),
            text=f"📣 订阅成功！<br>UP 主: {name} | 性别: {sex}{filter_desc}",
            image_urls=[avatar] if avatar else [],
            url=link,
            qrcode=create_qrcode(link),
        )

    async def _send_subscription_result(
        self, event: AstrMessageEvent, payload: RenderPayload, avatar: str
    ) -> MessageEventResult | None:
        text = "\n".join(filter(None, payload.text.split("<br>")))
        if self.rai:
            img_path = await self.renderer.render_dynamic(payload)
            if img_path:
                await event.send(
                    MessageChain().file_image(img_path).message(payload.url)
                )
                return None
            msg = "渲染图片失败了 (´;ω;`)"
            chain = MessageChain().message(msg).message(text)
            if avatar:
                chain = chain.url_image(avatar)
            await event.send(chain)
            return None
        chain = [Plain(text)]
        if avatar:
            chain.append(Image.fromURL(avatar))
        return MessageEventResult(chain=chain, use_t2i_=False)

    async def _apply_subscription(
        self,
        sub_user: str,
        uid_int: int,
        filter_types: List[str],
        filter_regex: List[str],
        live_atall: bool,
        at_all: bool | None = None,
        add_sub_users: List[str] | None = None,
        rm_sub_users: List[str] | None = None,
        inherit_filters: bool = False,
        include_regex: Optional[List[str]] = None,
    ) -> Tuple[bool, str]:
        result = await self.subscription_service.add_or_update(
            sub_user,
            uid_int,
            filter_types,
            filter_regex,
            live_atall,
            at_all=at_all,
            add_sub_users=add_sub_users,
            rm_sub_users=rm_sub_users,
            inherit_filters=inherit_filters,
            include_regex=include_regex,
        )
        if result.updated:
            option_desc = "开启" if live_atall else "关闭"
            return True, f"该动态已订阅，已更新过滤条件。直播@全体: {option_desc}"
        return False, ""

    @command("bili_login")
    @permission_type(PermissionType.ADMIN)
    async def bili_login(self, event: AstrMessageEvent):
        """扫码登录 Bilibili（作为本插件独立凭据或 parser 凭据兜底）。"""
        if event.get_group_id():
            return MessageEventResult().message(
                "仅支持管理员在私聊中使用'/bili_login'指令。"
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
                    if self._credential_source == "parser":
                        tip = (
                            "\nℹ️ 当前已开启「优先复用 parser 凭据」且 parser 中已有有效登录态，"
                            "本次扫码凭据已保存为兜底；如需优先使用本插件登录态，请在配置中关闭 reuse_parser_credential。"
                        )
                    await event.send(MessageChain().message(f"✅ 登录成功！{tip}"))
                    break
                if result.is_timeout:
                    await event.send(
                        MessageChain().message("❌ 登录超时，请重新执行 /bili_login。")
                    )
                    break

                await asyncio.sleep(2)
        except BiliLoginError as e:
            logger.error(f"登录过程中发生错误: {e}")
            await event.send(MessageChain().message(f"❌ 登录失败: {str(e)}"))
        except Exception as e:
            logger.error(f"登录过程中发生错误: {e}")
            await event.send(MessageChain().message(f"❌ 登录失败: {str(e)}"))

    @command("bili_logout")
    @permission_type(PermissionType.ADMIN)
    async def bili_logout(self, event: AstrMessageEvent):
        """登出本插件独立保存的 Bilibili 凭据（不影响 parser 插件自身的凭据）。"""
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
                "（当前正在复用 parser 插件的 B站凭据。）"
                if self._credential_source == "parser"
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

    @command("bili_sub_status", alias={"订阅状态"})
    @permission_type(PermissionType.ADMIN)
    async def bili_sub_status(self, event: AstrMessageEvent):
        """查看订阅监听器、凭据来源与 parser 联动状态。"""
        await self._sync_credential_async()
        task = getattr(self, "dynamic_listener_task", None)
        listener_running = bool(task and not task.done())
        parser_status = self.parser_bridge.get_status()
        active_parser_name = parser_status["parser_plugin_name"]
        api_mode = parser_status.get("parser_api_mode", "none")
        mode_labels = {
            "v2_service": "v2 service",
            "v1_legacy": "v1",
        }
        mode_suffix = f" / {mode_labels[api_mode]}" if api_mode in mode_labels else ""
        source_labels = {
            "parser": f"复用 {active_parser_name}",
            "local_qr": "本插件独立扫码 (/bili_login)",
            "local_sessdata": "本插件配置 sessdata",
            "none": "未配置",
        }
        startup_time_str = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(self.dynamic_listener.startup_ts)
        )
        lines = [
            "📊 BiliBili 订阅解析状态",
            f"- 监听任务: {'运行中' if listener_running else '未运行'}",
            f"- 登录凭据: {source_labels.get(self._credential_source, self._credential_source)}",
            f"- 仅推送启用后更新: {'开启' if self.dynamic_listener.only_push_after_startup else '关闭'}（基线: {startup_time_str}）",
            f"- 联动解析开关: {'开启' if self.dynamic_listener.enable_parser_push else '关闭'}",
            f"- 解析插件 ({active_parser_name}{mode_suffix}): "
            f"{'已就绪' if parser_status['bilibili_parser_ready'] else ('已发现但B站解析器未就绪' if parser_status['parser_plugin_found'] else '未检测到（将使用原生推送）')}",
            f"- 交由 parser 的类型: {', '.join(sorted(self.dynamic_listener.parser_dynamic_types)) or '无'}",
            f"- 解析失败降级原生推送: {'开启' if self.dynamic_listener.parser_fallback_to_native else '关闭'}",
        ]
        return MessageEventResult().message("\n".join(lines))

    @command("bili_card_style", alias={"卡片样式"})
    @permission_type(PermissionType.ADMIN)
    async def switch_style(self, event: AstrMessageEvent, style: str | None = None):
        """切换原生动态/直播卡片样式。不带参数可查看可用样式列表。"""
        available = get_template_names()

        if not style:
            lines = ["📋 可用的卡片样式："]
            for tid in available:
                info = CARD_TEMPLATES[tid]
                current = " ← 当前" if tid == self.style else ""
                lines.append(f"  • {tid}: {info['name']}{current}")
                lines.append(f"    {info['description']}")
            lines.append("\n使用 /卡片样式 <样式名> 切换")
            return MessageEventResult().message("\n".join(lines))

        if style not in available:
            return MessageEventResult().message(
                f"样式 '{style}' 不存在。可用样式：{', '.join(available)}"
            )

        self.style = style
        self.renderer.style = style

        info = CARD_TEMPLATES[style]
        self.cfg["renderer_template"] = style
        self.cfg.save_config()
        return MessageEventResult().message(
            f"✅ 已切换样式为：{info['name']} ({style})"
        )

    @command("bili_sub", alias={"订阅动态"})
    async def dynamic_sub(self, event: AstrMessageEvent, uid: str, input: GreedyStr):
        await self._sync_credential_async()
        (
            filter_types,
            filter_regex,
            include_regex,
            live_atall,
            at_all,
            at_sub,
            unat_sub,
        ) = self._parse_sub_args(input)

        if (at_all or live_atall) and not event.is_admin():
            if event.role not in ("admin", "owner", "founder"):
                return MessageEventResult().message(
                    "权限不足：只有管理员可以设置 @全体成员 相关选项。"
                )

        sub_user = event.unified_msg_origin
        if not uid.isdigit():
            return MessageEventResult().message("UID 格式错误")
        uid_int = int(uid)

        inherit_filters = False
        if (
            not filter_types
            and not filter_regex
            and not include_regex
            and (at_all or at_sub or unat_sub)
        ):
            inherit_filters = True

        add_sub_users = [event.get_sender_id()] if at_sub else None
        rm_sub_users = [event.get_sender_id()] if unat_sub else None

        warning = ""
        if (at_all or live_atall) and getattr(event, "get_group_id", lambda: None)():
            permit_atall = await self.dynamic_listener._check_atall_permission(
                sub_user, True
            )
            if not permit_atall:
                warning = "\n⚠️ 注意：机器人目前在本会话无 @全体成员 的权限，此项设置可能不会生效（请给予机器人管理员权限）。"

        updated, update_msg = await self._apply_subscription(
            sub_user,
            uid_int,
            filter_types,
            filter_regex,
            live_atall,
            at_all=at_all if at_all else None,
            add_sub_users=add_sub_users,
            rm_sub_users=rm_sub_users,
            inherit_filters=inherit_filters,
            include_regex=include_regex,
        )
        if updated:
            if warning:
                update_msg += warning
            return MessageEventResult().message(update_msg)

        try:
            usr_info, msg = await self.bili_client.get_user_info(int(uid))
        except Exception as e:
            logger.error(f"获取用户信息失败: {e}")
            return MessageEventResult().message("订阅成功，但获取 UP 主信息失败。")
        if not usr_info:
            return MessageEventResult().message(
                f"订阅成功，但获取 UP 主信息失败: {msg}"
            )

        filter_desc = self._build_filter_desc(
            filter_types,
            filter_regex,
            live_atall,
            at_all=at_all,
            at_sub_users_len=len(add_sub_users or []),
            include_regex=include_regex,
        )
        if warning:
            filter_desc += warning.replace("\n", "<br>")

        payload = self._build_subscription_payload(
            uid_int,
            str(usr_info.get("name", "Unknown")),
            str(usr_info.get("sex", "保密")),
            str(usr_info.get("face", "")),
            int(usr_info.get("mid", uid_int)),
            filter_desc,
        )
        return await self._send_subscription_result(
            event, payload, str(usr_info.get("face", ""))
        )

    @command("bili_sub_list", alias={"订阅列表"})
    async def sub_list(self, event: AstrMessageEvent):
        """查看 bilibili 动态监控列表"""
        await self._sync_credential_async()
        sub_user = event.unified_msg_origin
        ret = """订阅列表：\n"""
        subs = self.data_manager.get_subscriptions_by_user(sub_user)

        if not subs:
            return MessageEventResult().message("无订阅")

        for idx, uid_sub_data in enumerate(subs):
            uid = uid_sub_data.uid
            info, _ = await self.bili_client.get_user_info(int(uid))
            if not info:
                ret += f"{idx + 1}. {uid} - 无法获取 UP 主信息\n"
            else:
                name = info["name"]
                ret += f"{idx + 1}. {uid} - {name}\n"
            filters = []
            if uid_sub_data.filter_types:
                filters.append(f"过滤类型: {', '.join(uid_sub_data.filter_types)}")
            if uid_sub_data.include_regex:
                filters.append(f"白名单正则: {uid_sub_data.include_regex}")
            if uid_sub_data.filter_regex:
                filters.append(f"过滤正则: {uid_sub_data.filter_regex}")
            if uid_sub_data.live_atall:
                filters.append("直播@全体: 开启")
            else:
                filters.append("直播@全体: 关闭")
            if uid_sub_data.at_all:
                filters.append("@全体成员: 开启")
            else:
                filters.append("@全体成员: 关闭")
            if uid_sub_data.at_sub_users:
                filters.append(f"@订阅者: [{', '.join(uid_sub_data.at_sub_users)}]")
            if filters:
                ret += f"   {'｜'.join(filters)}\n"
        return MessageEventResult().message(ret)

    @command("bili_sub_del", alias={"订阅删除"})
    async def sub_del(self, event: AstrMessageEvent, uid: str):
        """删除 bilibili 动态监控"""
        sub_user = event.unified_msg_origin
        if not uid or not uid.isdigit():
            return MessageEventResult().message("参数错误，请提供正确的UID。")

        uid2del = int(uid)

        if await self.subscription_service.remove(sub_user, uid2del):
            return MessageEventResult().message("删除成功")
        return MessageEventResult().message("未找到指定的订阅")

    @permission_type(PermissionType.ADMIN)
    @command("bili_global_del", alias={"全局删除"})
    async def global_sub_del(self, event: AstrMessageEvent, raw_args: GreedyStr):
        """管理员指令。通过 UMO 删除某一个群聊或者私聊的所有订阅。"""
        raw = raw_args.strip()
        if not raw:
            return MessageEventResult().message(
                "请提供正确的UMO。使用 /sid 指令查看当前会话的 UMO 或参考 WebUI-自定义规则。"
            )

        umo = None
        if raw.startswith("「"):
            end_idx = raw.find("」")
            if end_idx == -1:
                return MessageEventResult().message(
                    "UMO 格式错误：请使用「」包裹 UMO，例如: 「QQ 12345:GroupMessage:67890」"
                )
            umo = raw[1:end_idx]
        else:
            parts = raw.split()
            if parts:
                umo = parts[0]

        if not umo or not is_valid_umo(umo):
            return MessageEventResult().message(
                "请提供正确的UMO。使用 /sid 指令查看当前会话的 UMO 或参考 WebUI-自定义规则。"
            )

        msg = await self.data_manager.remove_all_for_user(umo)
        return MessageEventResult().message(msg)

    @permission_type(PermissionType.ADMIN)
    @command("bili_global_sub", alias={"全局订阅"})
    async def global_sub_add(self, event: AstrMessageEvent, raw_args: GreedyStr):
        """管理员指令。通过 UMO 和 UID 添加某一个会话的订阅。"""
        await self._sync_credential_async()
        raw = raw_args.strip()
        if not raw:
            return MessageEventResult().message(
                "请提供正确的UMO与UID。使用 /sid 指令查看当前会话的 UMO 或参考 WebUI-自定义规则。"
            )

        umo = None
        uid = None
        input_str = ""

        if raw.startswith("「"):
            end_idx = raw.find("」")
            if end_idx == -1:
                return MessageEventResult().message(
                    "UMO 格式错误：请使用「」包裹 UMO，例如: 「QQ 12345:GroupMessage:67890」"
                )
            umo = raw[1:end_idx]
            rest = raw[end_idx + 1 :].strip().split()
            if rest:
                uid = rest[0]
                input_str = " ".join(rest[1:])
        else:
            parts = raw.split()
            if len(parts) >= 2:
                umo = parts[0]
                uid = parts[1]
                input_str = " ".join(parts[2:])

        if not umo or not uid or not is_valid_umo(umo) or not uid.isdigit():
            return MessageEventResult().message(
                "请提供正确的UMO与UID。使用 /sid 指令查看当前会话的 UMO 或参考 WebUI-自定义规则。"
            )
        (
            filter_types,
            filter_regex,
            include_regex,
            live_atall,
            at_all,
            at_sub,
            unat_sub,
        ) = self._parse_sub_args(input_str)
        uid_int = int(uid)

        inherit_filters = False
        if (
            not filter_types
            and not filter_regex
            and not include_regex
            and (at_all or at_sub or unat_sub)
        ):
            inherit_filters = True

        warning = ""
        if at_all or live_atall:
            permit_atall = await self.dynamic_listener._check_atall_permission(
                umo, True
            )
            if not permit_atall:
                warning = "\n⚠️ 注意：机器人目前在目标会话无 @全体成员 的权限，此项设置可能不会生效（请检查机器人权限）。"

        updated, update_msg = await self._apply_subscription(
            umo,
            uid_int,
            filter_types,
            filter_regex,
            live_atall,
            at_all=True if at_all else None,
            add_sub_users=None,
            rm_sub_users=None,
            inherit_filters=inherit_filters,
            include_regex=include_regex,
        )
        if updated:
            if warning:
                update_msg += warning
            return MessageEventResult().message(update_msg)
        return MessageEventResult().message(
            f"订阅完成，已为「{umo}」添加订阅{uid_int}，详情见日志。{warning}"
        )

    @permission_type(PermissionType.ADMIN)
    @command("bili_global_list", alias={"全局列表"})
    async def global_list(self, event: AstrMessageEvent):
        """管理员指令。查看所有订阅者"""
        ret = "订阅会话列表：\n"
        all_subs = self.data_manager.get_all_subscriptions()
        if not all_subs:
            return MessageEventResult().message("没有任何会话订阅过。")

        for sub_user in all_subs:
            ret += f"- {sub_user}\n"
            for sub in all_subs[sub_user]:
                uid = sub.uid
                ret += f"  - {uid}\n"
        return MessageEventResult().message(ret)

    @command("bili_sub_test", alias={"订阅测试"})
    async def sub_test(self, event: AstrMessageEvent, uid: str):
        """测试订阅功能：拉取最新动态并走完整 parser 联动 / 原生推送流程（不保存订阅）。"""
        await self._sync_credential_async()
        sub_user = event.unified_msg_origin
        try:
            uid_int = int(uid)
        except (TypeError, ValueError):
            return MessageEventResult().message("UID 必须是数字。")

        dyn = await self.bili_client.get_latest_dynamics(uid_int)
        if not dyn:
            return MessageEventResult().message("未获取到动态数据，请稍后重试。")

        sub_data = self.data_manager.get_subscription(sub_user, uid_int)
        if not sub_data:
            sub_data = SubscriptionRecord(uid=uid_int)

        # 测试时忽略 last / recent_ids，确保能抓到最新一条可推送动态进行验证
        test_record = SubscriptionRecord(
            uid=uid_int,
            filter_types=list(sub_data.filter_types),
            filter_regex=list(sub_data.filter_regex),
            include_regex=list(sub_data.include_regex),
            live_atall=sub_data.live_atall,
            at_all=sub_data.at_all,
            at_sub_users=list(sub_data.at_sub_users),
        )

        result_list = self.dynamic_listener._parse_and_filter_dynamics(
            dyn,
            test_record,
        )

        render_data: RenderPayload | None = None
        for result in result_list or []:
            if result.has_payload():
                render_data = result.payload
                break

        if not render_data:
            return MessageEventResult().message(
                "没有可用于测试推送的动态（可能都被过滤掉，或动态类型暂不支持）。"
            )

        await self.dynamic_listener._handle_new_dynamic(
            sub_user, render_data, None, sub_data=test_record
        )
        event.stop_event()

    async def terminate(self):
        if (
            hasattr(self, "dynamic_listener_task")
            and self.dynamic_listener_task
            and not self.dynamic_listener_task.done()
        ):
            self.dynamic_listener_task.cancel()
            try:
                await self.dynamic_listener_task
            except asyncio.CancelledError:
                logger.info(
                    "bili_sub_parser dynamic_listener task was successfully cancelled during terminate."
                )
            except Exception as e:
                logger.error(
                    f"Error awaiting cancellation of dynamic_listener task: {e}"
                )

        if (
            hasattr(self, "credential_maintenance_task")
            and self.credential_maintenance_task
            and not self.credential_maintenance_task.done()
        ):
            self.credential_maintenance_task.cancel()
            try:
                await self.credential_maintenance_task
            except asyncio.CancelledError:
                logger.info(
                    "bili_sub_parser credential maintenance task was successfully cancelled during terminate."
                )
            except Exception as e:
                logger.error(
                    "Error awaiting cancellation of Bilibili credential maintenance "
                    f"task: {e}"
                )
