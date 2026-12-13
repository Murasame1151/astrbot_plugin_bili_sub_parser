import asyncio
import re
import time
import traceback
from collections import OrderedDict, defaultdict
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from astrbot.api import logger
from astrbot.api.message_components import At, AtAll, File, Image, Plain
from astrbot.core.agent.message import (
    AssistantMessageSegment,
    ImageURLPart,
    TextPart,
    UserMessageSegment,
)
from astrbot.core.star import Context

from ..bili_client import BiliClient
from ..core.constant import (
    BANNER_PATH,
    DEFAULT_PARSER_PUSH_TYPES,
    DEFAULT_STARTUP_CATCHUP_MINUTES,
    LEGACY_RECONNECT_SILENT_CATCHUP_MINUTES,
    LOGO_PATH,
    PARSER_PUSH_TYPE_TO_DYNAMIC_TYPES,
)
from ..core.data_manager import DataManager
from ..core.models import (
    DynamicParseResult,
    LastMatchedMessage,
    RenderPayload,
    SubscriptionRecord,
)
from ..core.utils import (
    create_qrcode,
    get_native_push_setting,
    image_to_base64,
    is_height_valid,
    parse_startup_catchup_minutes,
    render_text_to_plain,
)
from .dispatcher import (
    NotificationCategory,
    SubscriptionNotification,
    SubscriptionNotificationDispatcher,
)
from .parser_bridge import ParserBridge
from .renderer import Renderer

PLAIN_PUSH_ACTIONS = {
    "DYNAMIC_TYPE_AV": "投稿了新视频",
    "DYNAMIC_TYPE_ARTICLE": "发布了新专栏动态",
    "DYNAMIC_TYPE_DRAW": "发布了新图文动态",
    "DYNAMIC_TYPE_FORWARD": "转发了新动态",
    "DYNAMIC_TYPE_WORD": "发布了新动态",
}
VIDEO_BODY_PREFIX = "投稿了新视频"
GROUP_MESSAGE_TYPE = "GroupMessage"
MIN_AT_ALL_REMAINING = 1
SECONDS_PER_MINUTE = 60
SECONDS_PER_HOUR = 3600


class DynamicListener:
    """
    负责后台轮询检查 B站动态和直播：
    - 视频 / 图文 / 专栏（可配置）优先交由已安装的兼容解析插件解析发送
    - 转发动态、直播开播/下播及解析失败兜底沿用 astrbot_plugin_bilibili 原有渲染推送逻辑
    """

    def __init__(
        self,
        context: Context,
        data_manager: DataManager,
        bili_client: BiliClient,
        renderer: Renderer,
        dispatcher: SubscriptionNotificationDispatcher,
        cfg: dict,
        parser_bridge: ParserBridge,
        logo_path_provider=None,
        credential_sync_callback: Optional[Callable[[], Awaitable[None]]] = None,
        startup_ts: Optional[int] = None,
    ):
        self.context = context
        self.data_manager = data_manager
        self.bili_client = bili_client
        self.renderer = renderer
        self.dispatcher = dispatcher
        self.parser_bridge = parser_bridge
        self.logo_path_provider = logo_path_provider or (lambda: LOGO_PATH)
        self.credential_sync_callback = credential_sync_callback
        self.startup_ts = (
            max(0, int(startup_ts)) if startup_ts is not None else int(time.time())
        )
        if "startup_catchup_minutes" in cfg:
            self.startup_catchup_minutes = parse_startup_catchup_minutes(
                cfg.get("startup_catchup_minutes"),
                default=DEFAULT_STARTUP_CATCHUP_MINUTES,
            )
        elif "only_push_after_startup" in cfg:
            if bool(cfg.get("only_push_after_startup", True)):
                self.startup_catchup_minutes = 0
            elif bool(cfg.get("reconnect_silent", False)):
                self.startup_catchup_minutes = LEGACY_RECONNECT_SILENT_CATCHUP_MINUTES
            else:
                self.startup_catchup_minutes = -1
        else:
            self.startup_catchup_minutes = DEFAULT_STARTUP_CATCHUP_MINUTES

        self.interval_secs = max(1, int(cfg.get("interval_secs", 300)))
        self.task_gap_secs = self._parse_float(cfg.get("task_gap_secs"), 20, minimum=0)
        self.rai = bool(get_native_push_setting(cfg, "rai", True))
        self.node = bool(get_native_push_setting(cfg, "node", False))
        self.dynamic_limit = cfg.get("dynamic_limit", 5)
        self.render_cache: OrderedDict[str, Dict[str, Any]] = OrderedDict()
        self.render_cache_limit = int(cfg.get("render_cache_limit", 32))
        self.plain_push_template = (
            str(get_native_push_setting(cfg, "plain_push_template", "") or "").strip()
        )
        self.plain_push_forward_template = (
            str(
                get_native_push_setting(cfg, "plain_push_forward_template", "") or ""
            ).strip()
        )
        self.enable_ai_summary = bool(cfg.get("enable_ai_summary", False))
        self.ai_summary_provider_id = (
            str(cfg.get("ai_summary_provider_id", "") or "").strip()
        )
        self.ai_summary_prompt = (cfg.get("ai_summary_prompt", "") or "").strip()
        self.ai_summary_cache: OrderedDict[str, str] = OrderedDict()
        # 记录本次启动后已完成首次直播状态同步的订阅，避免启动阶段补推离线期间的开播/下播通知
        self._synced_live_keys: Set[Tuple[str, int]] = set()

        # parser 联动推送配置
        self.enable_parser_push = bool(cfg.get("enable_parser_push", True))
        self.parser_send_header = bool(cfg.get("parser_send_header", True))
        self.parser_fallback_to_native = bool(
            cfg.get("parser_fallback_to_native", True)
        )
        raw_push_types = cfg.get("parser_push_types")
        if not isinstance(raw_push_types, list):
            raw_push_types = DEFAULT_PARSER_PUSH_TYPES
        self.parser_push_types: List[str] = []
        self.parser_dynamic_types: Set[str] = set()
        for key in raw_push_types:
            norm_key = str(key).strip()
            dyn_types = PARSER_PUSH_TYPE_TO_DYNAMIC_TYPES.get(norm_key)
            if dyn_types:
                if norm_key not in self.parser_push_types:
                    self.parser_push_types.append(norm_key)
                self.parser_dynamic_types.update(dyn_types)

    def get_min_push_ts(self) -> int:
        """返回本次启动允许推送的最早发布时间戳（0 表示不限制发布时间）。"""
        if self.startup_catchup_minutes < 0:
            return 0
        return max(0, self.startup_ts - self.startup_catchup_minutes * 60)

    def clear_render_cache(self) -> None:
        """清理已渲染消息缓存，使头像等全局视觉设置立即生效。"""
        self.render_cache.clear()
        self.parser_bridge.clear_cache()

    async def _sync_credential_if_needed(self) -> None:
        if self.credential_sync_callback is None:
            return
        try:
            await self.credential_sync_callback()
        except Exception as exc:
            logger.debug(f"同步 Bilibili 凭据失败: {exc}")

    async def start(self):
        """启动后台监听循环（按 UID 任务池调度）。"""
        uid_states: Dict[int, float] = {}
        next_dispatch_at = 0.0
        last_cred_sync_at = 0.0

        while True:
            try:
                now = time.monotonic()
                if (
                    self.bili_client.credential is None
                    or (now - last_cred_sync_at) >= 60.0
                ):
                    await self._sync_credential_if_needed()
                    last_cred_sync_at = time.monotonic()

                if self.bili_client.credential is None:
                    logger.warning(
                        "Bilibili 凭据未设置，无法获取动态。请在 parser 插件中登录 B站，或使用 /bili_login 登录 / 配置 sessdata。"
                    )
                    await asyncio.sleep(min(self.interval_secs, 30))
                    continue

                uid_targets = self._build_uid_targets()
                current_uids = set(uid_targets.keys())
                now = time.monotonic()

                for uid in list(uid_states):
                    if uid not in current_uids:
                        uid_states.pop(uid, None)

                for uid in current_uids:
                    uid_states.setdefault(uid, now)

                if not current_uids:
                    await asyncio.sleep(2)
                    continue

                due_uids = [uid for uid in current_uids if uid_states[uid] <= now]
                if not due_uids:
                    next_due_at = min(uid_states[uid] for uid in current_uids)
                    wait_secs = min(max(next_due_at - now, 0.2), 2.0)
                    await asyncio.sleep(wait_secs)
                    continue

                if now < next_dispatch_at:
                    wait_secs = min(max(next_dispatch_at - now, 0.2), 2.0)
                    await asyncio.sleep(wait_secs)
                    continue

                run_uid = min(due_uids, key=lambda uid: (uid_states[uid], uid))
                await self._run_uid_task(run_uid, uid_targets.get(run_uid, []))

                finished_at = time.monotonic()
                uid_states[run_uid] = finished_at + self.interval_secs
                next_dispatch_at = finished_at + self.task_gap_secs
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"UID任务池调度异常: {e}\n{traceback.format_exc()}")
                await asyncio.sleep(1)

    @staticmethod
    def _parse_float(value: Any, default: float, minimum: float = 0) -> float:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return default
        return max(parsed, minimum)

    def _build_uid_targets(self) -> Dict[int, List[Tuple[str, SubscriptionRecord]]]:
        """构建 UID -> 订阅目标列表 的映射，用于 UID 级去重请求。"""
        uid_targets: Dict[int, List[Tuple[str, SubscriptionRecord]]] = {}
        all_subs = self.data_manager.get_all_subscriptions()

        for sub_user, sub_list in all_subs.items():
            for sub_data in sub_list or []:
                uid = sub_data.uid
                try:
                    uid_int = int(uid)
                except (TypeError, ValueError):
                    continue

                uid_targets.setdefault(uid_int, []).append((sub_user, sub_data))

        return uid_targets

    async def _run_uid_task(
        self, uid: int, targets: List[Tuple[str, SubscriptionRecord]]
    ) -> None:
        """执行单个 UID 的任务：动态/直播仅请求一次，再按订阅分发。"""
        if not targets:
            return

        try:
            dyn = await self.bili_client.get_latest_dynamics(uid)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"拉取 UID={uid} 动态失败: {e}\n{traceback.format_exc()}")
            dyn = None

        should_check_live = any(
            "live" not in sub_data.filter_types for _, sub_data in targets
        )
        live_room = None
        if should_check_live:
            try:
                live_room = await self.bili_client.get_live_info_by_uids([uid])
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(
                    f"拉取 UID={uid} 直播状态失败: {e}\n{traceback.format_exc()}"
                )
                live_room = None

        for sub_user, sub_data in targets:
            try:
                await self._check_single_up(
                    sub_user=sub_user,
                    sub_data=sub_data,
                    dyn=dyn,
                    live_room=live_room,
                    shared_payload=True,
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(
                    f"处理订阅者 {sub_user} 的 UP主 {sub_data.uid} 时发生未知错误: {e}\n{traceback.format_exc()}"
                )

    async def _check_single_up(
        self,
        sub_user: str,
        sub_data: SubscriptionRecord,
        dyn: Optional[Dict[str, Any]] = None,
        live_room: Optional[Dict[str, Any]] = None,
        shared_payload: bool = False,
    ):
        """检查单个订阅的 UP 主是否有更新。"""
        uid = int(sub_data.uid)

        # 检查动态更新
        if dyn is None and not shared_payload:
            dyn = await self.bili_client.get_latest_dynamics(uid)
        if dyn:
            latest_matched = self.find_latest_matched_message(dyn, sub_data)
            if latest_matched:
                await self.data_manager.update_last_matched(
                    sub_user, uid, latest_matched, only_if_newer=True
                )

            min_pub_ts = self.get_min_push_ts()
            result_list = self._parse_and_filter_dynamics(
                dyn, sub_data, min_pub_ts=min_pub_ts
            )
            sent = 0
            for result in reversed(result_list):
                if result.has_payload():
                    if sent < self.dynamic_limit:
                        sent += 1
                        await self._handle_new_dynamic(
                            sub_user, result.payload, result.dyn_id, sub_data
                        )
                    if result.dyn_id:
                        await self.data_manager.update_last_dynamic_id(
                            sub_user, uid, result.dyn_id
                        )
                elif result.dyn_id:
                    await self.data_manager.update_last_dynamic_id(
                        sub_user, uid, result.dyn_id
                    )

        # 检查直播状态
        if "live" in sub_data.filter_types:
            return

        if live_room is None and not shared_payload:
            live_room = await self.bili_client.get_live_info_by_uids([uid])
        if live_room:
            await self._handle_live_status(sub_user, sub_data, live_room)

    def _should_use_parser(self, payload: RenderPayload) -> bool:
        return (
            self.enable_parser_push
            and bool(payload.type)
            and payload.type in self.parser_dynamic_types
        )

    def _build_parser_header_chain(
        self,
        payload: RenderPayload,
        target_url: str,
        sub_data: Optional[SubscriptionRecord],
        permit_atall: bool,
    ) -> Optional[List[Any]]:
        """构建交给 parser 解析发送前的提示头与 @ 提醒消息链。"""
        at_prefix = self._add_at_components([], sub_data, permit_atall=permit_atall)
        if self.parser_send_header:
            header_line = self._build_plain_header(payload, nested=False)
            text = f"{header_line}\n{target_url}" if target_url else header_line
            return at_prefix + [Plain(text)]
        if at_prefix:
            header_line = self._build_plain_header(payload, nested=False)
            return at_prefix + [Plain(header_line)]
        return None

    def _build_plain_header(self, payload: Any, nested: bool) -> str:
        render_type = payload.type
        name = payload.name
        if not isinstance(name, str):
            name = ""
        if not isinstance(render_type, str):
            render_type = ""
        display_name = name.strip() or "未知作者"

        action = PLAIN_PUSH_ACTIONS.get(render_type, "发布了新动态")

        subject = "原动态作者" if nested else "UP 主"
        return f"📣 {subject} 「{display_name}」 {action}:"

    def _build_plain_body(self, payload: Any) -> str:
        summary = (payload.summary or "").strip()
        if summary:
            return summary
        plain_text = render_text_to_plain(payload.text)
        if payload.type == "DYNAMIC_TYPE_AV" and plain_text.startswith(
            VIDEO_BODY_PREFIX
        ):
            return plain_text.removeprefix(VIDEO_BODY_PREFIX).strip()
        return plain_text

    def _compose_plain_push(
        self,
        payload: Any,
        category: NotificationCategory = "dynamic",
        render_fail: bool = False,
        nested: bool = False,
    ) -> list:
        """转换为非图片模式下的消息链。"""
        chain = []
        if render_fail and not nested:
            chain.append(Plain("渲染图片失败了 (´;ω;`)\n"))

        header_item = self._build_plain_header(payload, nested)
        title_item = f"标题: {payload.title}" if payload.title else ""
        body_raw = self._build_plain_body(payload)

        is_live_plain = category == "live" and not self.rai
        if is_live_plain:
            header_item = None
            body_lines = body_raw.split("\n")
            notify_line = body_lines[0]
            tail_lines = body_lines[1:]
            ordering = [notify_line, title_item, *tail_lines]
            lines = list(filter(None, ordering))
        else:
            lines = list(filter(None, [header_item, title_item, body_raw]))
        if lines:
            chain.append(Plain("\n".join(lines)))

        for pic in filter(None, payload.image_urls):
            chain.append(Image.fromURL(pic))

        forward_data = getattr(payload, "forward", None)
        if forward_data:
            chain.append(Plain("\u200b\n转发内容:"))
            chain.extend(self._compose_plain_push(forward_data, nested=True))

        url = payload.url
        if url and not nested:
            chain.append(Plain(f"\n{url}"))
        return chain

    def _compose_template_push(self, payload: Any, render_fail: bool = False) -> list:
        """使用自定义模板构建非图片模式下的消息链。"""
        chain: list = []
        if render_fail:
            chain.append(Plain("渲染图片失败了 (´;ω;`)\n"))

        text = self._format_payload_template(self.plain_push_template, payload)
        if text is None:
            return self._compose_plain_push(payload, render_fail=render_fail)
        if text:
            chain.append(Plain(text))

        for pic in filter(None, payload.image_urls):
            chain.append(Image.fromURL(pic))

        forward_data = getattr(payload, "forward", None)
        if forward_data:
            if self.plain_push_forward_template:
                fwd_text = self._format_payload_template(
                    self.plain_push_forward_template,
                    forward_data,
                    with_action=False,
                )
                if fwd_text is None:
                    chain.extend(self._compose_plain_push(forward_data, nested=True))
                else:
                    chain.append(Plain("\u200b\n转发内容:"))
                    if fwd_text:
                        chain.append(Plain(f"\n{fwd_text}"))
                    for pic in filter(None, forward_data.image_urls):
                        chain.append(Image.fromURL(pic))
            else:
                chain.append(Plain("\u200b\n转发内容:"))
                chain.extend(self._compose_plain_push(forward_data, nested=True))

        return chain

    def _format_payload_template(
        self, template: str, payload: Any, *, with_action: bool = True
    ) -> Optional[str]:
        """用 payload 字段格式化模板，返回去除空行后的文本。格式化失败返回 None。"""
        name = payload.name.strip() if isinstance(payload.name, str) else ""
        render_type = payload.type if isinstance(payload.type, str) else ""
        ctx: Dict[str, str] = {
            "name": name or "未知作者",
            "uid": str(getattr(payload, "uid", "") or ""),
            "title": str(payload.title or ""),
            "text": self._build_plain_body(payload),
            "url": str(payload.url or ""),
        }
        if with_action:
            ctx["action"] = PLAIN_PUSH_ACTIONS.get(render_type, "发布了新动态")

        try:
            formatted = template.format_map(defaultdict(str, ctx))
        except Exception as e:
            logger.warning(f"消息模板格式化失败: {e}，回退到默认格式")
            return None

        lines = [line for line in formatted.split("\n") if line.strip()]
        return "\n".join(lines)

    async def _send_dynamic(
        self,
        sub_user: str,
        chain_parts: list,
        send_node: bool = False,
        category: NotificationCategory = "dynamic",
        dyn_id: Optional[str] = None,
        summary_payload: Optional[Any] = None,
    ):
        notification = SubscriptionNotification(
            sub_user=sub_user,
            chain_parts=chain_parts,
            send_node=self.node or send_node,
            category=category,
            dyn_id=dyn_id,
        )
        dispatch_result = await self.dispatcher.publish(notification)
        if category != "dynamic" or not dispatch_result.sent or summary_payload is None:
            return
        await self._send_ai_summary(sub_user, summary_payload, dyn_id)

    def _build_analysis_lines(self, payload: Any, nested: bool = False) -> List[str]:
        lines = list(
            filter(
                None,
                [
                    f"作者: {getattr(payload, 'name', '') or '未知'}",
                    f"类型: {getattr(payload, 'type', '') or '未知'}",
                    (
                        f"标题: {getattr(payload, 'title', '')}"
                        if getattr(payload, "title", "")
                        else ""
                    ),
                    render_text_to_plain(getattr(payload, "text", "") or ""),
                    (
                        f"链接: {getattr(payload, 'url', '')}"
                        if getattr(payload, "url", "") and not nested
                        else ""
                    ),
                ],
            )
        )
        forward_data = getattr(payload, "forward", None)
        if forward_data:
            lines.append("转发原文:")
            lines.extend(self._build_analysis_lines(forward_data, nested=True))
        return lines

    def _build_ai_summary_prompt(self, payload: Any) -> str:
        content = "\n".join(self._build_analysis_lines(payload))
        if self.ai_summary_prompt:
            return self.ai_summary_prompt.replace("{content}", content)
        return (
            "请根据下面这条 Bilibili 动态生成简洁中文总结。\n"
            "要求：\n"
            "1. 先用 1 句话概括动态在说什么。\n"
            "2. 再列 2 到 4 条要点。\n"
            "3. 如果能明显看出作者语气或目的，用 1 句话补充。\n"
            "4. 不要编造未提供的信息，不要使用 Markdown 标题。\n\n"
            f"{content}"
        )

    async def _get_image_captions(
        self, image_urls: list[str], sub_user: str
    ) -> list[str] | None:
        astrbot_cfg = self.context.get_config(umo=sub_user)
        provider_settings = astrbot_cfg.get("provider_settings", {})
        caption_provider_id = (
            provider_settings.get("default_image_caption_provider_id", "")
        ).strip()
        if not caption_provider_id or not image_urls:
            return None

        caption_prompt = provider_settings.get(
            "image_caption_prompt", "Please describe the image using Chinese."
        )
        provider_mgr = self.context.provider_manager

        caption_provider = await provider_mgr.get_provider_by_id(caption_provider_id)
        if not caption_provider:
            logger.warning(f"图片转述模型 {caption_provider_id} 未找到，跳过转述。")
            return None

        captions = []
        for img_url in image_urls:
            try:
                resp = await caption_provider.text_chat(
                    prompt=caption_prompt,
                    image_urls=[img_url],
                )
                cap = (getattr(resp, "completion_text", "") or "").strip()
                if cap:
                    captions.append(cap)
                    logger.info(f"图片转述成功: {img_url[:60]} -> {cap[:80]}")
            except Exception as e:
                logger.warning(f"图片转述失败 {img_url[:60]}: {e}")
                captions.append("")
        return captions

    async def _resolve_ai_summary_provider_id(self, sub_user: str) -> str:
        if self.ai_summary_provider_id:
            return self.ai_summary_provider_id
        provider_id = await self.context.get_current_chat_provider_id(umo=sub_user)
        return str(provider_id or "").strip()

    async def _generate_ai_summary(
        self, sub_user: str, payload: Any, dyn_id: Optional[str] = None
    ) -> str:
        if not self.enable_ai_summary:
            return ""

        try:
            provider_id = await self._resolve_ai_summary_provider_id(sub_user)
            if not provider_id:
                logger.info(f"会话 {sub_user} 未配置聊天模型，已跳过动态摘要。")
                return ""

            cache_key = f"{provider_id}:{dyn_id}" if dyn_id else None
            if cache_key and cache_key in self.ai_summary_cache:
                logger.debug(
                    f"AI总结命中缓存: dyn_id={dyn_id} provider_id={provider_id}"
                )
                return self.ai_summary_cache[cache_key]

            image_urls = [
                url.strip().replace("http://", "https://")
                for url in getattr(payload, "image_urls", []) or []
                if isinstance(url, str) and url.strip() and not url.startswith("data:")
            ][:8]

            prompt_text = self._build_ai_summary_prompt(payload)

            captions = await self._get_image_captions(image_urls, sub_user)

            if captions:
                caption_lines = "\n".join(
                    f"[图片 {i + 1}]: {c}" for i, c in enumerate(captions) if c
                )
                if caption_lines:
                    prompt_text = (
                        f"{prompt_text}\n\n该动态包含以下图片：\n{caption_lines}"
                    )
                llm_resp = await self.context.llm_generate(
                    chat_provider_id=provider_id,
                    contexts=[UserMessageSegment(content=[TextPart(text=prompt_text)])],
                )
            else:
                user_parts: list = [TextPart(text=prompt_text)]
                for idx, img_url in enumerate(image_urls, start=1):
                    user_parts.append(
                        ImageURLPart(
                            image_url=ImageURLPart.ImageURL(
                                url=img_url, id=f"dynamic-{idx}"
                            )
                        )
                    )
                llm_resp = await self.context.llm_generate(
                    chat_provider_id=provider_id,
                    contexts=[UserMessageSegment(content=user_parts)],
                )

            summary_text = (getattr(llm_resp, "completion_text", "") or "").strip()

            if cache_key and summary_text:
                self.ai_summary_cache[cache_key] = summary_text
                while len(self.ai_summary_cache) > self.render_cache_limit:
                    self.ai_summary_cache.popitem(last=False)

            return summary_text
        except Exception as e:
            logger.error(f"生成动态 AI 摘要失败: {e}\n{traceback.format_exc()}")
            return ""

    async def _persist_ai_summary(
        self, sub_user: str, payload: Any, summary_text: str
    ) -> None:
        conv_mgr = self.context.conversation_manager

        try:
            cid = await conv_mgr.get_curr_conversation_id(sub_user)
            if not cid:
                return

            user_parts: list = [TextPart(text=self._build_ai_summary_prompt(payload))]
            for index, image_url in enumerate(
                [
                    url.strip().replace("http://", "https://")
                    for url in getattr(payload, "image_urls", []) or []
                    if isinstance(url, str)
                    and url.strip()
                    and not url.startswith("data:")
                ][:8],
                start=1,
            ):
                user_parts.append(
                    ImageURLPart(
                        image_url=ImageURLPart.ImageURL(
                            url=image_url, id=f"dynamic-{index}"
                        )
                    )
                )

            await conv_mgr.add_message_pair(
                cid=cid,
                user_message=UserMessageSegment(content=user_parts),
                assistant_message=AssistantMessageSegment(content=summary_text),
            )
        except Exception as e:
            logger.error(f"写入动态摘要到会话历史失败: {e}\n{traceback.format_exc()}")

    async def _send_ai_summary(
        self, sub_user: str, payload: Any, dyn_id: Optional[str] = None
    ) -> None:
        summary_text = await self._generate_ai_summary(sub_user, payload, dyn_id)
        if not summary_text:
            return
        await self._persist_ai_summary(sub_user, payload, summary_text)
        summary_notification = SubscriptionNotification(
            sub_user=sub_user,
            chain_parts=[Plain(f"AI 总结:\n{summary_text}")],
            send_node=False,
            category="dynamic",
            dyn_id=dyn_id,
        )
        await self.dispatcher.publish(summary_notification)

    def _cache_render(self, dyn_id: Optional[str], chain_parts: list, send_node: bool):
        """缓存渲染结果，避免同一动态在不同会话重复渲染。"""
        if not dyn_id:
            return
        self.render_cache[dyn_id] = {"chain": chain_parts, "send_node": send_node}
        while len(self.render_cache) > self.render_cache_limit:
            self.render_cache.popitem(last=False)

    async def _handle_new_dynamic(
        self,
        sub_user: str,
        payload: Optional[RenderPayload],
        dyn_id: Optional[str] = None,
        sub_data: Optional[SubscriptionRecord] = None,
    ):
        """处理并发送新的动态通知。"""
        if not payload:
            return

        permit_atall = await self._check_atall_permission(
            sub_user, bool(sub_data and sub_data.at_all)
        )

        skip_at_in_native = False
        if self._should_use_parser(payload):
            target_url = self.parser_bridge.resolve_target_url(payload, dyn_id)
            if target_url:
                header_chain = self._build_parser_header_chain(
                    payload, target_url, sub_data, permit_atall
                )
                outcome = await self.parser_bridge.send_via_parser(
                    sub_user=sub_user,
                    url=target_url,
                    dispatcher=self.dispatcher,
                    header_chain=header_chain,
                    dyn_id=dyn_id,
                    category="dynamic",
                )
                if outcome.handled:
                    logger.info(
                        f"动态推送完成(parser解析): sub_user={sub_user} "
                        f"dyn_id={dyn_id} type={payload.type}"
                    )
                    if outcome.sent:
                        await self._send_ai_summary(sub_user, payload, dyn_id)
                    return

                if not self.parser_fallback_to_native:
                    logger.warning(
                        f"parser 解析推送未完成且已关闭降级: sub_user={sub_user} "
                        f"dyn_id={dyn_id} reason={outcome.reason}"
                    )
                    return

                logger.warning(
                    f"parser 解析推送未完成({outcome.reason})，降级为原生渲染推送: "
                    f"sub_user={sub_user} dyn_id={dyn_id}"
                )
                skip_at_in_native = outcome.sent and bool(header_chain)

        effective_sub_data = None if skip_at_in_native else sub_data
        effective_permit_atall = False if skip_at_in_native else permit_atall

        cached = self.render_cache.get(dyn_id) if dyn_id else None
        if cached:
            logger.debug(f"动态推送命中缓存: dyn_id={dyn_id} sub_user={sub_user}")
            chain_to_send = self._add_at_components(
                list(cached["chain"]),
                effective_sub_data,
                permit_atall=effective_permit_atall,
            )
            try:
                await self._send_dynamic(
                    sub_user,
                    chain_to_send,
                    send_node=cached["send_node"],
                    category="dynamic",
                    dyn_id=dyn_id,
                    summary_payload=payload,
                )
            except Exception as e:
                logger.error(
                    f"发送缓存动态失败（已忽略）: sub_user={sub_user} "
                    f"dyn_id={dyn_id} error={e}"
                )
            return

        send_node_flag = self.node
        if not self.rai:
            if self.plain_push_template:
                ls = self._compose_template_push(payload)
            else:
                ls = self._compose_plain_push(payload)
            self._cache_render(dyn_id, ls, send_node_flag)
            chain_to_send = self._add_at_components(
                list(ls),
                effective_sub_data,
                permit_atall=effective_permit_atall,
            )
            try:
                await self._send_dynamic(
                    sub_user,
                    chain_to_send,
                    send_node=send_node_flag,
                    category="dynamic",
                    dyn_id=dyn_id,
                    summary_payload=payload,
                )
                logger.info(
                    f"动态推送完成(纯文本): sub_user={sub_user} dyn_id={dyn_id}"
                )
            except Exception as e:
                logger.error(
                    f"动态推送失败（已缓存并忽略）: sub_user={sub_user} "
                    f"dyn_id={dyn_id} error={e}"
                )
            finally:
                self._cache_render(dyn_id, ls, send_node_flag)
            return

        img_path = await self.renderer.render_dynamic(payload)
        if img_path:
            platform_name = self._resolve_platform_name(sub_user)
            url = payload.url
            if is_height_valid(img_path, platform_name):
                ls = [Image.fromFileSystem(img_path)]
            else:
                timestamp = int(time.time())
                filename = f"bilibili_dynamic_{timestamp}.jpg"
                ls = [File(file=img_path, name=filename)]
            ls.append(Plain(f"\n{url}"))
            self._cache_render(dyn_id, ls, send_node_flag)
            chain_to_send = self._add_at_components(
                list(ls),
                effective_sub_data,
                permit_atall=effective_permit_atall,
            )
            try:
                await self._send_dynamic(
                    sub_user,
                    chain_to_send,
                    send_node=send_node_flag,
                    category="dynamic",
                    dyn_id=dyn_id,
                    summary_payload=payload,
                )
                logger.info(f"动态推送完成(图片): sub_user={sub_user} dyn_id={dyn_id}")
            except Exception as e:
                logger.error(
                    f"动态推送失败（已缓存并忽略）: sub_user={sub_user} "
                    f"dyn_id={dyn_id} error={e}"
                )
            return

        logger.warning(
            f"渲染图片失败，降级纯文本推送: sub_user={sub_user} dyn_id={dyn_id}"
        )
        if self.plain_push_template:
            ls = self._compose_template_push(payload, render_fail=True)
        else:
            ls = self._compose_plain_push(payload, render_fail=True)
        chain_to_send = self._add_at_components(
            list(ls),
            effective_sub_data,
            permit_atall=effective_permit_atall,
        )
        try:
            await self._send_dynamic(
                sub_user,
                chain_to_send,
                send_node=send_node_flag,
                category="dynamic",
                dyn_id=dyn_id,
                summary_payload=payload,
            )
            logger.info(
                f"动态推送完成(降级纯文本): sub_user={sub_user} dyn_id={dyn_id}"
            )
        except Exception as e:
            logger.error(
                f"动态推送失败（已忽略）: sub_user={sub_user} dyn_id={dyn_id} error={e}"
            )

    def _resolve_platform_name(self, sub_user: str) -> str:
        """解析 sub_user 所属平台的类型名（如 telegram、aiocqhttp）。"""
        adapter_id = sub_user.split(":", 1)[0] if ":" in sub_user else ""
        if not adapter_id:
            return ""
        platform_inst = self.context.get_platform_inst(adapter_id)
        if platform_inst:
            return platform_inst.meta().name
        return ""

    @staticmethod
    def _extract_group_session(sub_user: str) -> Optional[Tuple[str, str]]:
        try:
            platform_id, message_type, session_id = sub_user.split(":", 2)
        except ValueError:
            return None
        if message_type != GROUP_MESSAGE_TYPE:
            return None
        group_id = session_id.split("_")[-1].strip()
        if not group_id:
            return None
        return platform_id, group_id

    @staticmethod
    def _extract_action_data(action_result: Any) -> Dict[str, Any]:
        if not isinstance(action_result, dict):
            return {}
        payload = action_result.get("data")
        if isinstance(payload, dict):
            return payload
        return action_result

    @staticmethod
    def _prepend_atall(chain_parts: List[Any]) -> List[Any]:
        return [AtAll(), Plain(" ")] + chain_parts

    @staticmethod
    def _add_at_components(
        chain_parts: List[Any],
        sub_data: Optional[SubscriptionRecord],
        is_live: bool = False,
        permit_atall: bool = True,
    ) -> List[Any]:
        if not sub_data:
            return chain_parts
        at_components = []
        should_at_all = (
            sub_data.at_all or (is_live and sub_data.live_atall)
        ) and permit_atall
        if should_at_all:
            at_components.extend([AtAll(), Plain(" ")])
        elif sub_data.at_sub_users:
            for uid in sub_data.at_sub_users:
                at_components.extend([At(qq=uid), Plain(" ")])
        return at_components + chain_parts

    @staticmethod
    def _parse_live_start_timestamp(live_room: Dict[str, Any]) -> int:
        try:
            live_start_ts = int(live_room.get("live_time", 0) or 0)
        except (TypeError, ValueError):
            return 0
        if live_start_ts <= 0:
            return 0
        return live_start_ts

    @staticmethod
    def _calc_live_duration_seconds(current_ts: int, live_start_ts: int) -> int:
        if current_ts <= 0 or live_start_ts <= 0:
            return 0
        if current_ts <= live_start_ts:
            return 0
        return current_ts - live_start_ts

    @staticmethod
    def _format_live_duration_text(duration_seconds: int) -> str:
        if duration_seconds <= 0:
            return ""

        hours = duration_seconds // SECONDS_PER_HOUR
        minutes = (duration_seconds % SECONDS_PER_HOUR) // SECONDS_PER_MINUTE
        seconds = duration_seconds % SECONDS_PER_MINUTE
        if hours > 0:
            return f"{hours}小时{minutes}分钟{seconds}秒"
        if minutes > 0:
            return f"{minutes}分钟{seconds}秒"
        return f"{seconds}秒"

    @staticmethod
    def _evaluate_live_transition(
        sub_data: SubscriptionRecord, live_room: Dict[str, Any]
    ) -> Tuple[bool, bool, bool]:
        is_live_now = live_room.get("live_status", "") == 1
        is_live_started = is_live_now and not sub_data.is_live
        is_live_ended = (not is_live_now) and sub_data.is_live
        return is_live_now, is_live_started, is_live_ended

    def _build_live_payload(
        self, live_room: Dict[str, Any], text: str
    ) -> RenderPayload:
        room_id = int(live_room.get("room_id", 0) or 0)
        link = f"https://live.bilibili.com/{room_id}"
        return RenderPayload(
            banner=image_to_base64(BANNER_PATH),
            name="AstrBot",
            avatar=image_to_base64(self.logo_path_provider()),
            title=str(live_room.get("title", "Unknown") or "Unknown"),
            url=link,
            qrcode=create_qrcode(link),
            image_urls=[str(live_room.get("cover_from_user", "") or "")],
            text=text,
        )

    async def _send_live_payload(
        self,
        sub_user: str,
        payload: RenderPayload,
        sub_data: SubscriptionRecord,
        permit_atall: bool,
        is_offline: bool = False,
    ) -> None:
        if not self.rai:
            ls = self._compose_plain_push(payload, category="live")
            if not is_offline:
                ls = self._add_at_components(
                    list(ls), sub_data, is_live=True, permit_atall=permit_atall
                )
            await self._send_dynamic(sub_user, ls, category="live")
            return
        img_path = await self.renderer.render_dynamic(payload)
        if img_path:
            platform_name = self._resolve_platform_name(sub_user)
            if is_height_valid(img_path, platform_name):
                image_chain = [
                    Image.fromFileSystem(img_path),
                    Plain(f"\n{payload.url}"),
                ]
            else:
                timestamp = int(time.time())
                filename = f"bilibili_live_{timestamp}.jpg"
                image_chain = [
                    File(file=img_path, name=filename),
                    Plain(f"\n{payload.url}"),
                ]
            if not is_offline:
                image_chain = self._add_at_components(
                    image_chain, sub_data, is_live=True, permit_atall=permit_atall
                )
            await self._send_dynamic(sub_user, image_chain, category="live")
            return
        ls = self._compose_plain_push(payload, render_fail=True, category="live")
        if not is_offline:
            ls = self._add_at_components(
                list(ls), sub_data, is_live=True, permit_atall=permit_atall
            )
        await self._send_dynamic(sub_user, ls, category="live")

    async def _check_atall_permission(self, sub_user: str, enabled: bool) -> bool:
        if not enabled:
            return False

        group_ctx = self._extract_group_session(sub_user)
        if not group_ctx:
            logger.info(f"at_all 仅支持群聊会话，当前会话: {sub_user}")
            return False

        platform_id, group_id = group_ctx
        platform_inst = self.context.get_platform_inst(platform_id)
        if not platform_inst:
            logger.warning(f"live_atall 失败：找不到平台实例 {platform_id}")
            return False

        client = platform_inst.get_client()
        if not client or not hasattr(client, "call_action"):
            logger.warning(f"at_all 失败：平台 {platform_id} 不支持 call_action")
            return False

        group_id_param: int | str = int(group_id) if group_id.isdigit() else group_id

        try:
            bot_info_raw = await client.call_action("get_login_info")
            bot_info = self._extract_action_data(bot_info_raw)
            bot_id = bot_info.get("user_id")
            if bot_id:
                member_info_raw = await client.call_action(
                    "get_group_member_info", group_id=group_id_param, user_id=bot_id
                )
                member_info = self._extract_action_data(member_info_raw)
                role = member_info.get("role")
                if role and role not in ["admin", "owner"]:
                    logger.info(
                        f"机器人(UID:{bot_id})在群 {group_id} 角色为 {role}，无 @全体成员 权限"
                    )
                    return False
        except Exception as e:
            logger.debug(
                f"通过 get_group_member_info 检查权限失败，降级使用 get_group_at_all_remain: {e}"
            )

        try:
            remain_raw = await client.call_action(
                "get_group_at_all_remain", group_id=group_id_param
            )
        except Exception as e:
            logger.warning(f"调用 get_group_at_all_remain 失败: {e}")
            return False

        remain_data = self._extract_action_data(remain_raw)
        can_at_all = bool(remain_data.get("can_at_all"))
        group_remain = int(remain_data.get("remain_at_all_count_for_group", 0) or 0)
        self_remain_value = remain_data.get(
            "remain_at_all_count_for_self",
            remain_data.get("remain_at_all_count_for_uin", 0),
        )
        self_remain = int(self_remain_value or 0)

        if not can_at_all:
            logger.info(f"群 {group_id} 当前不允许 @全体成员")
            return False
        if group_remain < MIN_AT_ALL_REMAINING or self_remain < MIN_AT_ALL_REMAINING:
            logger.info(
                f"群 {group_id} @全体次数不足: group={group_remain}, self={self_remain}"
            )
            return False
        return True

    async def _handle_live_status(
        self, sub_user: str, sub_data: SubscriptionRecord, live_room: Dict[str, Any]
    ):
        """处理并发送直播状态变更通知（保留 astrbot_plugin_bilibili 原有渲染推送逻辑）。"""
        live_key = (sub_user, int(sub_data.uid))
        is_first_live_sync = live_key not in self._synced_live_keys
        self._synced_live_keys.add(live_key)

        current_unix_ts = int(time.time())
        is_live_now, is_live_started, is_live_ended = self._evaluate_live_transition(
            sub_data, live_room
        )
        current_live_start_ts = self._parse_live_start_timestamp(live_room)
        if is_live_now and current_live_start_ts > 0:
            sub_data.last_live_start_ts = current_live_start_ts

        user_name = str(live_room.get("uname", "Unknown") or "Unknown")
        text = ""
        if is_live_started:
            if current_live_start_ts > 0:
                sub_data.last_live_start_ts = current_live_start_ts
            await self.data_manager.update_live_status(sub_user, sub_data.uid, True)
            room_id = int(live_room.get("room_id", 0) or 0)
            live_ts = current_live_start_ts or current_unix_ts
            live_matched = LastMatchedMessage(
                dyn_id=f"live:{room_id}:{live_ts}",
                type="LIVE",
                title=self._compact_preview_text(
                    str(live_room.get("title", "") or ""), 120
                ),
                text=f"{user_name} 开播了",
                url=f"https://live.bilibili.com/{room_id}" if room_id else "",
                pub_ts=live_ts,
            )
            await self.data_manager.update_last_matched(
                sub_user, sub_data.uid, live_matched, only_if_newer=True
            )
            started_before_startup = (
                current_live_start_ts > 0 and current_live_start_ts < self.startup_ts
            ) or (is_first_live_sync and current_live_start_ts <= 0)
            if started_before_startup:
                logger.info(
                    f"UP 「{user_name}」 直播开始时间({current_live_start_ts})早于插件启动时间({self.startup_ts})，"
                    "启动离线补推不补推开播通知，仅同步直播状态。"
                )
            else:
                text = f"📣 你订阅的UP 「{user_name}」 开播了！"
        if is_live_ended:
            cached_live_start_ts = int(sub_data.last_live_start_ts or 0)
            live_start_ts = max(current_live_start_ts, cached_live_start_ts)
            sub_data.last_live_start_ts = 0
            await self.data_manager.update_live_status(sub_user, sub_data.uid, False)
            if is_first_live_sync:
                logger.info(
                    f"UP 「{user_name}」 首次状态同步检测到已下播，启动离线补推不补推下播通知，仅同步直播状态。"
                )
                return
            if "live_end" in sub_data.filter_types:
                return
            live_duration_seconds = self._calc_live_duration_seconds(
                current_unix_ts, live_start_ts
            )
            duration_text = self._format_live_duration_text(live_duration_seconds)
            if duration_text:
                text = (
                    f"📣 你订阅的UP 「{user_name}」 下播了！<br>"
                    f"本场直播时长：{duration_text}"
                )
            else:
                text = f"📣 你订阅的UP 「{user_name}」 下播了！"
        if text:
            payload = self._build_live_payload(live_room, text)
            with_atall = await self._check_atall_permission(
                sub_user,
                bool(sub_data.live_atall or sub_data.at_all) and is_live_started,
            )
            await self._send_live_payload(
                sub_user, payload, sub_data, with_atall, is_offline=is_live_ended
            )

    def _get_dynamic_items(self, dyn: Dict[str, Any], data: SubscriptionRecord):
        """获取动态条目列表。"""
        last = data.last
        items = dyn["items"]
        recent_ids = data.recent_ids
        known_ids = {x for x in ([last] + recent_ids) if x}
        new_items = []

        for item in items:
            if "modules" not in item:
                continue
            if (
                item["modules"].get("module_tag")
                and item["modules"]["module_tag"].get("text") == "置顶"
            ):
                continue

            if item["id_str"] in known_ids:
                break
            new_items.append(item)

        return new_items

    @staticmethod
    def _split_regex_scope(pattern: str) -> Tuple[str, str]:
        """解析正则前缀：title: 仅匹配标题，body: 仅匹配正文，无前缀则匹配标题和正文。"""
        raw = (pattern or "").strip()
        lowered = raw.lower()
        if lowered.startswith("title:"):
            return "title", raw[6:]
        if lowered.startswith("body:"):
            return "body", raw[5:]
        return "any", raw

    def _regex_matches(self, pattern: str, title: str, body: str) -> bool:
        scope, expr = self._split_regex_scope(pattern)
        if not expr:
            return False

        if scope == "title":
            targets = [title] if title else []
        elif scope == "body":
            targets = [body] if body else []
        else:
            targets = [text for text in (title, body) if text]

        if not targets:
            return False

        try:
            compiled = re.compile(expr)
        except re.error:
            logger.warning(f"无效的正则表达式: {pattern}")
            return False

        return any(compiled.search(text) for text in targets)

    def _check_regex_rules(
        self,
        *,
        title: str,
        body: str,
        include_regex: List[str],
        filter_regex: List[str],
        dyn_id: str,
        type_label: str,
        log_skips: bool = True,
    ) -> Optional[str]:
        """
        统一校验白名单（include_regex）与黑名单（filter_regex）。
        返回跳过原因字符串；返回 None 表示通过筛选。
        """
        if include_regex:
            matched_include = any(
                self._regex_matches(pattern, title, body) for pattern in include_regex
            )
            if not matched_include:
                if log_skips:
                    logger.info(
                        f"{type_label} {dyn_id} 未命中白名单正则 {include_regex}，已跳过。"
                    )
                return "include_regex"

        if filter_regex:
            for pattern in filter_regex:
                if self._regex_matches(pattern, title, body):
                    if log_skips:
                        logger.info(
                            f"{type_label} {dyn_id} 命中过滤正则 '{pattern}'，已跳过。"
                        )
                    return "regex"

        return None

    @staticmethod
    def _compact_preview_text(text: str, limit: int) -> str:
        collapsed = " ".join((text or "").split()).strip()
        if len(collapsed) <= limit:
            return collapsed
        return f"{collapsed[: max(limit - 1, 1)].rstrip()}…"

    def build_matched_message_from_result(
        self, result: DynamicParseResult
    ) -> Optional[LastMatchedMessage]:
        """将命中的动态解析结果压缩为用于 WebUI 展示的消息摘要。"""
        payload = result.payload
        if payload is None:
            return None

        title = self._compact_preview_text(str(payload.title or ""), 120)
        body = self._compact_preview_text(self._build_plain_body(payload), 220)
        forward_data = getattr(payload, "forward", None)
        if payload.type == "DYNAMIC_TYPE_FORWARD" and forward_data is not None:
            orig_title = self._compact_preview_text(str(forward_data.title or ""), 80)
            orig_body = self._compact_preview_text(
                self._build_plain_body(forward_data), 140
            )
            orig_snippet = orig_title or orig_body
            orig_author = self._compact_preview_text(str(forward_data.name or ""), 40)
            if orig_snippet:
                orig_desc = (
                    f"转发 @{orig_author}: {orig_snippet}"
                    if orig_author
                    else f"转发: {orig_snippet}"
                )
                body = (
                    self._compact_preview_text(f"{body} // {orig_desc}", 220)
                    if body
                    else self._compact_preview_text(orig_desc, 220)
                )

        return LastMatchedMessage(
            dyn_id=str(result.dyn_id or ""),
            type=str(payload.type or ""),
            title=title,
            text=body,
            url=str(payload.url or ""),
            pub_ts=max(0, int(result.pub_ts or 0)),
        )

    def find_latest_matched_dynamic(
        self, dyn: Dict[str, Any], sub_data: SubscriptionRecord
    ) -> Optional[DynamicParseResult]:
        """忽略水位线与启动时间，找出当前动态列表中最新一条符合订阅过滤条件的动态。"""
        if not dyn:
            return None
        eval_record = SubscriptionRecord(
            uid=sub_data.uid,
            filter_types=list(sub_data.filter_types),
            filter_regex=list(sub_data.filter_regex),
            include_regex=list(sub_data.include_regex),
            live_atall=sub_data.live_atall,
            at_all=sub_data.at_all,
            at_sub_users=list(sub_data.at_sub_users),
        )
        results = self._parse_and_filter_dynamics(
            dyn,
            eval_record,
            min_pub_ts=0,
            log_skips=False,
            stop_on_first_match=True,
        )
        for result in results:
            if result.has_payload():
                return result
        return None

    def find_latest_matched_message(
        self, dyn: Dict[str, Any], sub_data: SubscriptionRecord
    ) -> Optional[LastMatchedMessage]:
        """返回最新一条符合订阅条件的动态摘要（无论是否已推送）。"""
        matched_result = self.find_latest_matched_dynamic(dyn, sub_data)
        if matched_result is None:
            return None
        return self.build_matched_message_from_result(matched_result)

    @staticmethod
    def _extract_dynamic_pub_ts(item: Dict[str, Any]) -> int:
        """提取 B站动态条目的发布时间戳（Unix 秒）；缺失或非法时返回 0。"""
        author = item.get("modules", {}).get("module_author") or {}
        raw_ts = author.get("pub_ts")
        if raw_ts is None:
            return 0
        try:
            return max(0, int(float(raw_ts)))
        except (TypeError, ValueError):
            return 0

    def _parse_and_filter_dynamics(
        self,
        dyn: Dict[str, Any],
        data: SubscriptionRecord,
        *,
        min_pub_ts: int = 0,
        log_skips: bool = True,
        stop_on_first_match: bool = False,
    ) -> List[DynamicParseResult]:
        """解析并过滤动态。min_pub_ts > 0 时跳过早于该时间戳的历史动态（仍保留 dyn_id 推进水位线）。"""
        filter_types = data.filter_types
        filter_regex = data.filter_regex
        include_regex = data.include_regex
        uid = str(data.uid)
        items = self._get_dynamic_items(dyn, data)
        result_list: List[DynamicParseResult] = []
        if not items:
            return result_list

        for item in items:
            dyn_id = item["id_str"]
            item_type = item.get("type")
            pub_ts = self._extract_dynamic_pub_ts(item)

            if min_pub_ts > 0 and pub_ts > 0 and pub_ts < min_pub_ts:
                if log_skips:
                    logger.info(
                        f"动态 {dyn_id} 发布时间({pub_ts})早于启动回溯下限({min_pub_ts})，仅更新水位线，跳过推送。"
                    )
                result_list.append(
                    DynamicParseResult.skip(dyn_id, "before_startup", pub_ts=pub_ts)
                )
                continue

            if item_type == "DYNAMIC_TYPE_FORWARD":
                result = self._handle_forward_dynamic(
                    item,
                    dyn_id,
                    uid,
                    filter_types,
                    filter_regex,
                    include_regex,
                    log_skips=log_skips,
                )
            elif item_type in ("DYNAMIC_TYPE_DRAW", "DYNAMIC_TYPE_WORD"):
                result = self._handle_draw_or_word_dynamic(
                    item,
                    dyn_id,
                    uid,
                    filter_types,
                    filter_regex,
                    include_regex,
                    log_skips=log_skips,
                )
            elif item_type == "DYNAMIC_TYPE_AV":
                result = self._handle_video_dynamic(
                    item,
                    dyn_id,
                    uid,
                    filter_types,
                    filter_regex,
                    include_regex,
                    log_skips=log_skips,
                )
            elif item_type == "DYNAMIC_TYPE_ARTICLE":
                result = self._handle_article_dynamic(
                    item,
                    dyn_id,
                    uid,
                    filter_types,
                    filter_regex,
                    include_regex,
                    log_skips=log_skips,
                )
            else:
                result = DynamicParseResult.skip(
                    None, "unsupported type", pub_ts=pub_ts
                )

            result.pub_ts = pub_ts
            result_list.append(result)
            if stop_on_first_match and result.has_payload():
                break

        return result_list

    def _handle_forward_dynamic(
        self,
        item: Dict,
        dyn_id: str,
        uid: str,
        filter_types: List[str],
        filter_regex: List[str],
        include_regex: Optional[List[str]] = None,
        *,
        log_skips: bool = True,
    ) -> DynamicParseResult:
        """处理转发动态的过滤与渲染数据准备（保留 astrbot_plugin_bilibili 原生推送）。"""
        try:
            is_forward_lottery = (
                item["orig"]["modules"]["module_dynamic"]["major"]["opus"]["summary"][
                    "rich_text_nodes"
                ][0].get("text")
                == "互动抽奖"
            )
        except (KeyError, TypeError, IndexError):
            is_forward_lottery = False

        if "forward_lottery" in filter_types and is_forward_lottery:
            if log_skips:
                logger.info(f"转发互动抽奖在过滤列表 {filter_types} 中。")
            return DynamicParseResult.skip(dyn_id, "forward_lottery")

        if "forward" in filter_types:
            if log_skips:
                logger.info(f"转发类型在过滤列表 {filter_types} 中。")
            return DynamicParseResult.skip(dyn_id, "forward")

        try:
            content_text = item["modules"]["module_dynamic"]["desc"]["text"] or ""
        except (TypeError, KeyError):
            content_text = ""

        if "lottery" in filter_types and re.search(
            r"恭喜.*等\d+位同学中奖，已私信通知，详情请点击抽奖查看。",
            content_text,
        ):
            if log_skips:
                logger.info(f"转发内容为抽奖在过滤列表 {filter_types} 中。")
            return DynamicParseResult.skip(dyn_id, "lottery")

        skip_reason = self._check_regex_rules(
            title="",
            body=content_text,
            include_regex=include_regex or [],
            filter_regex=filter_regex,
            dyn_id=dyn_id,
            type_label="转发动态",
            log_skips=log_skips,
        )
        if skip_reason:
            return DynamicParseResult.skip(dyn_id, skip_reason)

        render_data = self.renderer.build_render_data(item)
        render_data.uid = uid
        render_data.url = f"https://t.bilibili.com/{dyn_id}"
        render_data.qrcode = create_qrcode(render_data.url)

        render_forward = self.renderer.build_render_data(
            item.get("orig", {}), is_forward=True
        )
        if render_forward.image_urls:
            render_forward.image_urls = [render_forward.image_urls[0]]
        render_data.forward = render_forward.to_forward_payload()
        return DynamicParseResult.deliver(render_data, dyn_id)

    def _handle_draw_or_word_dynamic(
        self,
        item: Dict,
        dyn_id: str,
        uid: str,
        filter_types: List[str],
        filter_regex: List[str],
        include_regex: Optional[List[str]] = None,
        *,
        log_skips: bool = True,
    ) -> DynamicParseResult:
        """处理图文/文字动态。"""
        if "draw" in filter_types:
            if log_skips:
                logger.info(f"图文类型在过滤列表 {filter_types} 中。")
            return DynamicParseResult.skip(dyn_id, "draw")

        module_dynamic = item.get("modules", {}).get("module_dynamic") or {}
        major = module_dynamic.get("major") or {}
        if major.get("type") == "MAJOR_TYPE_BLOCKED":
            if log_skips:
                logger.info(f"图文动态 {dyn_id} 为充电专属。")
            return DynamicParseResult.skip(dyn_id, "major_blocked")

        opus = major.get("opus") or {}
        summary = opus.get("summary") or module_dynamic.get("desc") or {}
        title_text = str(opus.get("title") or "")
        summary_text = str(summary.get("text") or "")
        rich_nodes = summary.get("rich_text_nodes") or []
        first_node_text = rich_nodes[0].get("text") if rich_nodes else ""

        if first_node_text == "互动抽奖" and "lottery" in filter_types:
            if log_skips:
                logger.info(f"互动抽奖在过滤列表 {filter_types} 中。")
            return DynamicParseResult.skip(dyn_id, "lottery")

        skip_reason = self._check_regex_rules(
            title=title_text,
            body=summary_text,
            include_regex=include_regex or [],
            filter_regex=filter_regex,
            dyn_id=dyn_id,
            type_label="图文动态",
            log_skips=log_skips,
        )
        if skip_reason:
            return DynamicParseResult.skip(dyn_id, skip_reason)

        render_data = self.renderer.build_render_data(item)
        render_data.uid = uid
        if not render_data.url:
            render_data.url = f"https://t.bilibili.com/{dyn_id}"
            render_data.qrcode = create_qrcode(render_data.url)
        return DynamicParseResult.deliver(render_data, dyn_id)

    def _handle_video_dynamic(
        self,
        item: Dict,
        dyn_id: str,
        uid: str,
        filter_types: List[str],
        filter_regex: Optional[List[str]] = None,
        include_regex: Optional[List[str]] = None,
        *,
        log_skips: bool = True,
    ) -> DynamicParseResult:
        """处理视频动态。"""
        if "video" in filter_types:
            if log_skips:
                logger.info(f"视频类型在过滤列表 {filter_types} 中。")
            return DynamicParseResult.skip(dyn_id, "video")

        module_dynamic = item.get("modules", {}).get("module_dynamic") or {}
        major = module_dynamic.get("major") or {}
        archive = major.get("archive") or {}
        title_text = str(archive.get("title") or "")
        body_parts = [
            str((module_dynamic.get("desc") or {}).get("text") or "").strip(),
            str(archive.get("desc") or "").strip(),
        ]
        body_text = "\n".join(part for part in body_parts if part)

        skip_reason = self._check_regex_rules(
            title=title_text,
            body=body_text,
            include_regex=include_regex or [],
            filter_regex=filter_regex or [],
            dyn_id=dyn_id,
            type_label="视频动态",
            log_skips=log_skips,
        )
        if skip_reason:
            return DynamicParseResult.skip(dyn_id, skip_reason)

        render_data = self.renderer.build_render_data(item)
        render_data.uid = uid
        return DynamicParseResult.deliver(render_data, dyn_id)

    def _handle_article_dynamic(
        self,
        item: Dict,
        dyn_id: str,
        uid: str,
        filter_types: List[str],
        filter_regex: Optional[List[str]] = None,
        include_regex: Optional[List[str]] = None,
        *,
        log_skips: bool = True,
    ) -> DynamicParseResult:
        """处理专栏文章动态。"""
        if "article" in filter_types:
            if log_skips:
                logger.info(f"文章类型在过滤列表 {filter_types} 中。")
            return DynamicParseResult.skip(dyn_id, "article")

        module_dynamic = item.get("modules", {}).get("module_dynamic") or {}
        major = module_dynamic.get("major") or {}
        if major.get("type") == "MAJOR_TYPE_BLOCKED":
            if log_skips:
                logger.info(f"文章 {dyn_id} 为充电专属。")
            return DynamicParseResult.skip(dyn_id, "major_blocked")

        opus = major.get("opus") or {}
        article = major.get("article") or {}
        title_text = str(opus.get("title") or article.get("title") or "")
        summary = opus.get("summary") or {}
        body_text = str(summary.get("text") or article.get("desc") or "")

        skip_reason = self._check_regex_rules(
            title=title_text,
            body=body_text,
            include_regex=include_regex or [],
            filter_regex=filter_regex or [],
            dyn_id=dyn_id,
            type_label="专栏动态",
            log_skips=log_skips,
        )
        if skip_reason:
            return DynamicParseResult.skip(dyn_id, skip_reason)

        render_data = self.renderer.build_render_data(item)
        render_data.uid = uid
        if not render_data.url:
            basic = item.get("basic") or {}
            rid_str = str(basic.get("rid_str") or "")
            if rid_str.isdigit():
                render_data.url = f"https://www.bilibili.com/read/cv{rid_str}"
            else:
                render_data.url = f"https://t.bilibili.com/{dyn_id}"
            render_data.qrcode = create_qrcode(render_data.url)
        return DynamicParseResult.deliver(render_data, dyn_id)
