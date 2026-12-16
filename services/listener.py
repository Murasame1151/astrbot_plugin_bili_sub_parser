from __future__ import annotations

import asyncio
import re
import time
import traceback
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from astrbot.api import logger
from astrbot.core.star import Context

from ..bilibili.client import BiliClient
from ..bilibili.parser import BiliParser
from ..core.constant import PUSH_SUB_CONFIG_KEY
from ..core.data_manager import DataManager
from ..core.models import (
    Author,
    DynamicCandidate,
    LastMatchedMessage,
    ParseResult,
    SubscriptionRecord,
)
from ..core.utils import (
    get_settings,
    normalize_http_url,
    parse_startup_catchup_minutes,
    split_regex_scope,
)
from .ai_summary import AiSummaryService
from .sender import ThreeStageSender

GROUP_MESSAGE_TYPE = "GroupMessage"
MIN_AT_ALL_REMAINING = 1


class DynamicListener:
    """
    后台轮询检查 UP 主动态与直播状态，过滤命中后交给自包含 BiliParser + ThreeStageSender 推送。
    """

    def __init__(
        self,
        context: Context,
        data_manager: DataManager,
        bili_client: BiliClient,
        parser: BiliParser,
        sender: ThreeStageSender,
        ai_summary: AiSummaryService,
        cfg: dict,
        credential_sync_callback: Optional[Callable[[], Awaitable[None]]] = None,
        startup_ts: Optional[int] = None,
    ) -> None:
        self.context = context
        self.data_manager = data_manager
        self.bili_client = bili_client
        self.parser = parser
        self.sender = sender
        self.ai_summary = ai_summary
        self.credential_sync_callback = credential_sync_callback

        self.startup_ts = (
            max(0, int(startup_ts)) if startup_ts is not None else int(time.time())
        )
        push = get_settings(cfg, PUSH_SUB_CONFIG_KEY)
        self.startup_catchup_minutes = parse_startup_catchup_minutes(push["startup_catchup_minutes"])
        self._failures: Dict[Tuple[str, int], Tuple[str, int]] = {}
        self._live_failures: Dict[Tuple[str, int], Tuple[str, int]] = {}
        self.interval_secs = max(1, int(push["interval_secs"]))
        self.task_gap_secs = self._parse_float(push["task_gap_secs"], 20)
        self.dynamic_limit = max(1, int(push["dynamic_limit"]))
        # 本次启动后已完成首次直播状态同步的订阅，确保离线补推永不补推直播开播/下播
        self._synced_live_keys: Set[Tuple[str, int]] = set()

    def get_min_push_ts(self) -> int:
        if self.startup_catchup_minutes < 0:
            return 0
        return max(0, self.startup_ts - self.startup_catchup_minutes * 60)

    async def _sync_credential_if_needed(self) -> None:
        if self.credential_sync_callback is None:
            return
        try:
            await self.credential_sync_callback()
        except Exception as exc:
            logger.debug(f"同步 Bilibili 凭据失败: {exc}")

    async def start(self) -> None:
        """启动后台 UID 级任务池轮询循环。"""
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
                        "Bilibili Cookie / 凭据未配置，无法获取动态。"
                        "可在本插件使用 /bili_login 扫码登录、配置 sessdata，或由已安装的其他 B站插件自动复用 Cookie。"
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
                    await asyncio.sleep(min(max(next_due_at - now, 0.2), 2.0))
                    continue

                if now < next_dispatch_at:
                    await asyncio.sleep(min(max(next_dispatch_at - now, 0.2), 2.0))
                    continue

                run_uid = min(due_uids, key=lambda uid: (uid_states[uid], uid))
                await self._run_uid_task(run_uid, uid_targets.get(run_uid, []))

                finished_at = time.monotonic()
                uid_states[run_uid] = finished_at + self.interval_secs
                next_dispatch_at = finished_at + self.task_gap_secs
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"UID任务池调度异常: {exc}\n{traceback.format_exc()}")
                await asyncio.sleep(1)

    @staticmethod
    def _parse_float(value: Any, default: float, minimum: float = 0) -> float:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return default
        return max(parsed, minimum)

    def _build_uid_targets(self) -> Dict[int, List[Tuple[str, SubscriptionRecord]]]:
        uid_targets: Dict[int, List[Tuple[str, SubscriptionRecord]]] = {}
        for sub_user, sub_list in self.data_manager.get_all_subscriptions().items():
            for sub_data in sub_list or []:
                try:
                    uid_int = int(sub_data.uid)
                except (TypeError, ValueError):
                    continue
                uid_targets.setdefault(uid_int, []).append((sub_user, sub_data))
        active = {(user, uid) for uid, targets in uid_targets.items() for user, _ in targets}
        self._synced_live_keys.intersection_update(active)
        for key in self._failures.keys() - active:
            del self._failures[key]
        for key in self._live_failures.keys() - active:
            del self._live_failures[key]
        return uid_targets

    async def _run_uid_task(
        self, uid: int, targets: List[Tuple[str, SubscriptionRecord]]
    ) -> None:
        if not targets:
            return

        try:
            dyn = await self.bili_client.get_latest_dynamics(uid)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"拉取 UID={uid} 动态失败: {exc}\n{traceback.format_exc()}")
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
            except Exception as exc:
                logger.error(f"拉取 UID={uid} 直播状态失败: {exc}")
                live_room = None

        # 本轮对同一条动态 / 直播事件的 ParseResult 内存共享，避免同 UID 多群重复请求 API
        parsed_dyn_cache: Dict[str, ParseResult] = {}
        parsed_live_box: List[Optional[ParseResult]] = [None]

        basics = {}
        for sub_user, sub_data in targets:
            try:
                await self._check_single_up(
                    sub_user=sub_user,
                    sub_data=sub_data,
                    dyn=dyn,
                    live_room=live_room,
                    shared_payload=True,
                    basics=basics,
                    parsed_dyn_cache=parsed_dyn_cache,
                    parsed_live_box=parsed_live_box,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    f"处理订阅者 {sub_user} 的 UP主 {sub_data.uid} 异常: {exc}\n"
                    f"{traceback.format_exc()}"
                )

    async def _check_single_up(
        self,
        sub_user: str,
        sub_data: SubscriptionRecord,
        dyn: Optional[Dict[str, Any]] = None,
        live_room: Optional[Dict[str, Any]] = None,
        shared_payload: bool = False,
        basics: Optional[dict] = None,
        parsed_dyn_cache: Optional[Dict[str, ParseResult]] = None,
        parsed_live_box: Optional[List[Optional[ParseResult]]] = None,
    ) -> None:
        uid = int(sub_data.uid)

        if dyn is None and not shared_payload:
            dyn = await self.bili_client.get_latest_dynamics(uid)
        if dyn:
            basics = {} if basics is None else basics
            latest_matched = self.find_latest_matched_message(dyn, sub_data, basics=basics)
            if latest_matched:
                await self.data_manager.update_last_matched(
                    sub_user, uid, latest_matched, only_if_newer=True
                )

            min_pub_ts = self.get_min_push_ts()
            candidates = self._parse_and_filter_dynamics(
                dyn, sub_data, min_pub_ts=min_pub_ts, basics=basics
            )
            key = (sub_user, uid)
            attempts = 0
            processed = []
            for cand in reversed(candidates):
                should_send = cand.has_item() and self.sender.enabled
                if should_send:
                    if attempts >= self.dynamic_limit:
                        break
                    attempts += 1
                    try:
                        success = await self.deliver_dynamic_candidate(
                            sub_user=sub_user, candidate=cand, sub_data=sub_data,
                            parsed_dyn_cache=parsed_dyn_cache,
                            skip_noop_as_done=True,
                        )
                    except Exception as exc:
                        logger.error(f"{key} 动态 {cand.dyn_id} 发送异常: {exc}")
                        success = False
                    if not success:
                        if not self._consume_retry_or_skip(
                            self._failures, key, cand.dyn_id or "", f"{key} 动态 {cand.dyn_id}"
                        ):
                            break  # 不能让更新的动态覆盖待重试的 ID
                    else:
                        self._failures.pop(key, None)
                if cand.dyn_id:
                    processed.append(cand.dyn_id)
                # 发送成功后立即保存，连续过滤掉的记录只写一次。
                if processed and should_send:
                    await self.data_manager.record_dynamics(sub_user, uid, processed)
                    processed.clear()
            if processed:
                await self.data_manager.record_dynamics(sub_user, uid, processed)

        if "live" in sub_data.filter_types:
            return

        if live_room is None and not shared_payload:
            live_room = await self.bili_client.get_live_info_by_uids([uid])
        if live_room:
            await self._handle_live_status(
                sub_user, sub_data, live_room, parsed_live_box=parsed_live_box
            )

    @staticmethod
    def _outcome_should_retry(outcome: Any) -> bool:
        if hasattr(outcome, "should_retry"):
            return bool(outcome.should_retry)
        return not bool(getattr(outcome, "any_sent", False))

    @staticmethod
    def _consume_retry_or_skip(
        store: Dict[Tuple[str, int], Tuple[str, int]],
        key: Tuple[str, int],
        token: str,
        label: str,
        limit: int = 3,
    ) -> bool:
        """记录失败次数；未达上限返回 False（保留重试），达到上限清除记录并返回 True（放弃重试）。"""
        previous, count = store.get(key, ("", 0))
        count = count + 1 if previous == token else 1
        if count < limit:
            store[key] = (token, count)
            return False
        store.pop(key, None)
        logger.warning(f"{label} 连续 {limit} 轮未发出，跳过")
        return True

    def _header_only_result(self, candidate: DynamicCandidate) -> Optional[ParseResult]:
        if (not self.sender.push_header or self.sender.push_preview_card
                or self.sender.push_parsed_media or self.ai_summary.enabled
                or not candidate.author_name):
            return None
        module = (candidate.raw_item.get("modules") or {}).get("module_dynamic") or {}
        major = module.get("major") or {}
        if candidate.dyn_type == "DYNAMIC_TYPE_AV" and (major.get("archive") or {}).get("bvid"):
            kind = "video"
        elif candidate.dyn_type == "DYNAMIC_TYPE_FORWARD" and not major:
            kind = "forward"
        elif candidate.dyn_type == "DYNAMIC_TYPE_ARTICLE" and candidate.url:
            kind = "article"
        else:
            return None
        return ParseResult(kind=kind, url=candidate.url, dyn_id=candidate.dyn_id or "",
                           author=Author(name=candidate.author_name))

    async def deliver_dynamic_candidate(
        self,
        *,
        sub_user: str,
        candidate: DynamicCandidate,
        sub_data: Optional[SubscriptionRecord] = None,
        parsed_dyn_cache: Optional[Dict[str, ParseResult]] = None,
        use_cache: bool = True,
        skip_noop_as_done: bool = False,
    ) -> bool:
        """深度解析单条动态候选并通过三段式管线发送（含可选 LLM AI 摘要）。"""
        if not candidate.raw_item:
            return False

        dyn_id = candidate.dyn_id or ""
        parse_result: Optional[ParseResult] = (
            parsed_dyn_cache.get(dyn_id)
            if (parsed_dyn_cache is not None and dyn_id)
            else None
        )
        if parse_result is None:
            try:
                parse_result = self._header_only_result(candidate)
                if parse_result is None:
                    parse_result = await self.parser.parse_dynamic_item(candidate.raw_item)
            except Exception as exc:
                logger.error(
                    f"解析动态失败 dyn_id={dyn_id}: {exc}\n{traceback.format_exc()}"
                )
                return False
            if parsed_dyn_cache is not None and dyn_id:
                parsed_dyn_cache[dyn_id] = parse_result

        permit_atall = await self._check_atall_permission(
            sub_user, bool(sub_data and sub_data.at_all)
        )
        cache_key = f"dyn:{dyn_id}" if (use_cache and dyn_id) else None
        outcome = await self.sender.deliver(
            sub_user=sub_user,
            parse_result=parse_result,
            sub_data=sub_data,
            permit_atall=permit_atall,
            cache_key=cache_key,
        )
        if outcome.any_sent:
            logger.info(
                f"动态三段式推送完成: sub_user={sub_user} dyn_id={dyn_id} "
                f"kind={parse_result.kind} header={outcome.header_sent} "
                f"preview={outcome.preview_sent} media={outcome.media_sent}"
            )
            try:
                await self.ai_summary.send_summary_if_enabled(
                    sub_user, parse_result, dyn_id=dyn_id or None
                )
            except Exception as exc:
                logger.warning(f"动态 {dyn_id} 已推送，摘要失败: {exc}")
            return True
        if skip_noop_as_done and not self._outcome_should_retry(outcome):
            return True
        return False

    # ==================== Live Status Machine ====================

    @staticmethod
    def _parse_live_start_timestamp(live_room: Dict[str, Any]) -> int:
        try:
            val = int(live_room.get("live_time", 0) or 0)
            return val if val > 0 else 0
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _evaluate_live_transition(
        sub_data: SubscriptionRecord, live_room: Dict[str, Any]
    ) -> Tuple[bool, bool, bool]:
        is_live_now = live_room.get("live_status", "") == 1
        is_live_started = is_live_now and not sub_data.is_live
        is_live_ended = (not is_live_now) and sub_data.is_live
        return is_live_now, is_live_started, is_live_ended

    async def _finish_live_transition(
        self,
        sub_user: str,
        sub_data: SubscriptionRecord,
        outcome: Any,
        *,
        target_live: bool,
        token: str,
        label: str,
    ) -> None:
        uid = int(sub_data.uid)
        live_key = (sub_user, uid)
        if not self._outcome_should_retry(outcome):
            self._live_failures.pop(live_key, None)
        elif not self._consume_retry_or_skip(self._live_failures, live_key, token, label):
            return
        if not target_live:
            sub_data.last_live_start_ts = 0
        await self.data_manager.update_live_status(sub_user, uid, target_live)

    async def _handle_live_status(
        self,
        sub_user: str,
        sub_data: SubscriptionRecord,
        live_room: Dict[str, Any],
        *,
        parsed_live_box: Optional[List[Optional[ParseResult]]] = None,
    ) -> None:
        uid = int(sub_data.uid)
        live_key = (sub_user, uid)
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

        if is_live_started:
            room_id = int(live_room.get("room_id", 0) or 0)
            live_ts = current_live_start_ts or current_unix_ts
            live_matched = LastMatchedMessage(
                dyn_id=f"live:{room_id}:{live_ts}",
                type="LIVE",
                title=self._compact_preview_text(
                    str(live_room.get("title", "") or ""), 120
                ),
                text=f"{user_name} 开播了",
                url=f"https://live.bilibili.com/{room_id}" if room_id > 0 else "",
                pub_ts=live_ts,
            )
            await self.data_manager.update_last_matched(
                sub_user, uid, live_matched, only_if_newer=True
            )
            started_before_startup = (
                current_live_start_ts > 0 and current_live_start_ts < self.startup_ts
            ) or (is_first_live_sync and current_live_start_ts <= 0)
            if started_before_startup or not self.sender.enabled:
                await self.data_manager.update_live_status(sub_user, uid, True)
            if started_before_startup:
                logger.info(
                    f"UP 「{user_name}」 直播开始时间({current_live_start_ts})早于启动时间({self.startup_ts})，"
                    "启动不补推开播通知，仅同步状态。"
                )
                return

            if not self.sender.enabled:
                return
            parse_result = parsed_live_box[0] if parsed_live_box else None
            if parse_result is None:
                parse_result = await self.parser.parse_live_start(live_room, uid)
                if parsed_live_box is not None:
                    parsed_live_box[0] = parse_result

            permit_atall = await self._check_atall_permission(
                sub_user, bool(sub_data.live_atall or sub_data.at_all)
            )
            outcome = await self.sender.deliver(
                sub_user=sub_user,
                parse_result=parse_result,
                sub_data=sub_data,
                permit_atall=permit_atall,
                cache_key=parse_result.dyn_id,
            )
            await self._finish_live_transition(
                sub_user,
                sub_data,
                outcome,
                target_live=True,
                token=f"start:{parse_result.dyn_id}",
                label=f"{live_key} 开播通知",
            )
            return

        if is_live_ended:
            cached_start = int(sub_data.last_live_start_ts or 0)
            live_start_ts = max(current_live_start_ts, cached_start)
            if (is_first_live_sync or "live_end" in sub_data.filter_types
                    or not (self.sender.push_header or self.sender.push_preview_card)):
                self._live_failures.pop(live_key, None)
                sub_data.last_live_start_ts = 0
                await self.data_manager.update_live_status(sub_user, uid, False)
                return

            duration_secs = (
                current_unix_ts - live_start_ts
                if (live_start_ts > 0 and current_unix_ts > live_start_ts)
                else 0
            )
            parse_result = self.parser.parse_live_end(
                live_room, uid, duration_secs=duration_secs
            )
            outcome = await self.sender.deliver(
                sub_user=sub_user,
                parse_result=parse_result,
                sub_data=sub_data,
                permit_atall=False,
                cache_key=f"{parse_result.dyn_id}:{current_unix_ts // 60}",
            )
            await self._finish_live_transition(
                sub_user,
                sub_data,
                outcome,
                target_live=False,
                token=f"end:{live_start_ts}",
                label=f"{live_key} 下播通知",
            )

    # ==================== Group @All Permission Check ====================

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
        return payload if isinstance(payload, dict) else action_result

    async def _check_atall_permission(self, sub_user: str, enabled: bool) -> bool:
        if not enabled:
            return False
        group_ctx = self._extract_group_session(sub_user)
        if not group_ctx:
            return False

        platform_id, group_id = group_ctx
        platform_inst = self.context.get_platform_inst(platform_id)
        if not platform_inst:
            return False
        get_client = getattr(platform_inst, "get_client", None)
        client = get_client() if callable(get_client) else None
        if not client or not hasattr(client, "call_action"):
            return False

        group_id_param: int | str = int(group_id) if group_id.isdigit() else group_id
        try:
            bot_info = self._extract_action_data(
                await client.call_action("get_login_info")
            )
            bot_id = bot_info.get("user_id")
            if bot_id:
                member_info = self._extract_action_data(
                    await client.call_action(
                        "get_group_member_info",
                        group_id=group_id_param,
                        user_id=bot_id,
                    )
                )
                role = member_info.get("role")
                if role and role not in ("admin", "owner"):
                    return False
        except Exception:
            pass

        try:
            remain_data = self._extract_action_data(
                await client.call_action(
                    "get_group_at_all_remain", group_id=group_id_param
                )
            )
        except Exception:
            return False

        if not bool(remain_data.get("can_at_all")):
            return False
        group_remain = int(remain_data.get("remain_at_all_count_for_group", 0) or 0)
        self_remain_val = remain_data.get(
            "remain_at_all_count_for_self",
            remain_data.get("remain_at_all_count_for_uin", 0),
        )
        self_remain = int(self_remain_val or 0)
        return (
            group_remain >= MIN_AT_ALL_REMAINING
            and self_remain >= MIN_AT_ALL_REMAINING
        )

    # ==================== Filtering & Last-Matched Extraction ====================

    @staticmethod
    def _get_dynamic_items(
        dyn: Dict[str, Any], data: SubscriptionRecord
    ) -> List[Dict[str, Any]]:
        items = dyn.get("items") or []
        known_ids = {x for x in ([data.last] + list(data.recent_ids)) if x}
        new_items: List[Dict[str, Any]] = []
        for item in items:
            if "modules" not in item:
                continue
            tag = item["modules"].get("module_tag")
            if isinstance(tag, dict) and tag.get("text") == "置顶":
                continue
            if item.get("id_str") in known_ids:
                break
            new_items.append(item)
        return new_items

    @staticmethod
    def _extract_author_name(item: Dict[str, Any]) -> str:
        return str((item.get("modules", {}).get("module_author") or {}).get("name") or "")

    def _regex_matches(self, pattern: str, title: str, body: str) -> bool:
        scope, expr = split_regex_scope(pattern)
        if not expr:
            return False
        if scope == "title":
            targets = [title] if title else []
        elif scope == "body":
            targets = [body] if body else []
        else:
            targets = [t for t in (title, body) if t]
        if not targets:
            return False
        try:
            compiled = re.compile(expr)
        except re.error:
            logger.warning(f"无效的正则表达式: {pattern}")
            return False
        return any(compiled.search(t) for t in targets)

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
        if include_regex:
            if not any(
                self._regex_matches(p, title, body) for p in include_regex
            ):
                if log_skips:
                    logger.info(
                        f"{type_label} {dyn_id} 未命中白名单正则 {include_regex}，已跳过。"
                    )
                return "include_regex"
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

    @staticmethod
    def _extract_dynamic_pub_ts(item: Dict[str, Any]) -> int:
        author = item.get("modules", {}).get("module_author") or {}
        raw_ts = author.get("pub_ts")
        if raw_ts is None:
            return 0
        try:
            return max(0, int(float(raw_ts)))
        except (TypeError, ValueError):
            return 0

    def build_matched_message_from_candidate(
        self, cand: DynamicCandidate
    ) -> Optional[LastMatchedMessage]:
        if not cand.has_item():
            return None
        return LastMatchedMessage(
            dyn_id=str(cand.dyn_id or ""),
            type=str(cand.dyn_type or ""),
            title=self._compact_preview_text(cand.title, 120),
            text=self._compact_preview_text(cand.text, 220),
            url=str(cand.url or ""),
            pub_ts=max(0, int(cand.pub_ts or 0)),
        )

    def find_latest_matched_dynamic(
        self, dyn: Dict[str, Any], sub_data: SubscriptionRecord, *, basics: Optional[dict] = None
    ) -> Optional[DynamicCandidate]:
        if not dyn:
            return None
        results = self._parse_and_filter_dynamics(
            dyn,
            sub_data.copy_filter_only(),
            min_pub_ts=0,
            log_skips=False,
            stop_on_first_match=True, basics=basics,
        )
        for cand in results:
            if cand.has_item():
                return cand
        return None

    def find_latest_matched_message(
        self, dyn: Dict[str, Any], sub_data: SubscriptionRecord, *, basics: Optional[dict] = None
    ) -> Optional[LastMatchedMessage]:
        cand = self.find_latest_matched_dynamic(dyn, sub_data, basics=basics)
        if cand is None:
            return None
        return self.build_matched_message_from_candidate(cand)

    def _parse_and_filter_dynamics(
        self,
        dyn: Dict[str, Any],
        data: SubscriptionRecord,
        *,
        min_pub_ts: int = 0,
        log_skips: bool = True,
        stop_on_first_match: bool = False,
        basics: Optional[dict] = None,
    ) -> List[DynamicCandidate]:
        items = self._get_dynamic_items(dyn, data)
        result_list: List[DynamicCandidate] = []
        if not items:
            return result_list

        filter_types = data.filter_types
        filter_regex = data.filter_regex
        include_regex = data.include_regex

        for item in items:
            dyn_id = str(item.get("id_str") or "")
            pub_ts = self._extract_dynamic_pub_ts(item)

            if min_pub_ts > 0 and pub_ts > 0 and pub_ts < min_pub_ts:
                if log_skips:
                    logger.info(
                        f"动态 {dyn_id} 发布时间({pub_ts})早于启动回溯下限({min_pub_ts})，仅推进水位线。"
                    )
                result_list.append(
                    DynamicCandidate.skip(dyn_id, "before_startup", pub_ts=pub_ts)
                )
                continue

            key = id(item)
            if basics is None or key not in basics:
                info = self._extract_candidate(item, dyn_id, pub_ts)
                if basics is not None:
                    basics[key] = info
            else:
                info = basics[key]
            cand, label, body, flags = info
            reason = next((f for f in flags if f == "major_blocked" or f in filter_types), None)
            if cand.has_item() and not reason:
                reason = self._check_regex_rules(
                    title=cand.title, body=body, include_regex=include_regex,
                    filter_regex=filter_regex, dyn_id=dyn_id, type_label=label,
                    log_skips=log_skips,
                )
            if reason:
                cand = DynamicCandidate.skip(dyn_id, reason, pub_ts=pub_ts)
            result_list.append(cand)
            if stop_on_first_match and cand.has_item():
                break
        return result_list

    @staticmethod
    def _forward_preview(item: dict, content_text: str) -> str:
        # 为 WebUI 最近一条匹配摘要拼入原动态摘要
        preview_text = content_text
        orig = item.get("orig") or {}
        if isinstance(orig, dict):
            orig_author = str(
                ((orig.get("modules") or {}).get("module_author") or {}).get("name")
                or ""
            )
            orig_dyn = (orig.get("modules") or {}).get("module_dynamic") or {}
            orig_major = orig_dyn.get("major") or {}
            orig_snippet = str(
                (orig_major.get("archive") or {}).get("title")
                or (orig_major.get("opus") or {}).get("title")
                or ((orig_major.get("opus") or {}).get("summary") or {}).get("text")
                or (orig_dyn.get("desc") or {}).get("text")
                or ""
            ).strip()
            if orig_snippet:
                orig_desc = (
                    f"转发 @{orig_author}: {orig_snippet}"
                    if orig_author
                    else f"转发: {orig_snippet}"
                )
                preview_text = (
                    f"{preview_text} // {orig_desc}" if preview_text else orig_desc
                )

        return preview_text

    @staticmethod
    def _is_lottery(summary: dict) -> bool:
        nodes = summary.get("rich_text_nodes") or []
        return bool(nodes and isinstance(nodes[0], dict) and nodes[0].get("text") == "互动抽奖")

    def _extract_candidate(self, item: dict, dyn_id: str, pub_ts: int):
        """只提取与会话无关的信息；转发摘要不参与正文正则。"""
        kind = item.get("type")
        module = (item.get("modules") or {}).get("module_dynamic") or {}
        major = module.get("major") or {}
        opus = major.get("opus") or {}
        desc = module.get("desc") or {}
        title, body, url = "", "", ""
        if kind == "DYNAMIC_TYPE_FORWARD":
            label, flags = "转发动态", ["forward"]
            orig = item.get("orig") or {}
            if isinstance(orig, dict):
                source = (orig.get("modules") or {}).get("module_dynamic") or {}
                original = (source.get("major") or {}).get("opus") or {}
                if self._is_lottery(original.get("summary") or {}):
                    flags.insert(0, "forward_lottery")
            body = str(desc.get("text") or "")
            if re.search(r"恭喜.*等\d+位同学中奖，已私信通知，详情请点击抽奖查看。", body):
                flags.append("lottery")
        elif kind in ("DYNAMIC_TYPE_DRAW", "DYNAMIC_TYPE_WORD"):
            label, flags = "图文动态", ["draw"]
            summary = opus.get("summary") or desc
            title = str(opus.get("title") or "")
            body = str(summary.get("text") or "")
            url = normalize_http_url(opus.get("jump_url") or "")
            if self._is_lottery(summary):
                flags.append("lottery")
        elif kind == "DYNAMIC_TYPE_AV":
            label, flags = "视频动态", ["video"]
            archive = major.get("archive") or {}
            title = str(archive.get("title") or "")
            parts = (desc.get("text"), archive.get("desc"))
            body = "\n".join(str(part).strip() for part in parts if part and str(part).strip())
            if archive.get("bvid"):
                url = f"https://www.bilibili.com/video/{archive['bvid']}"
        elif kind == "DYNAMIC_TYPE_ARTICLE":
            label, flags = "专栏动态", ["article"]
            article = major.get("article") or {}
            title = str(opus.get("title") or article.get("title") or "")
            body = str((opus.get("summary") or {}).get("text") or article.get("desc") or "")
            url = normalize_http_url(opus.get("jump_url") or article.get("jump_url") or "")
            if not url:
                rid = str((item.get("basic") or {}).get("rid_str") or "")
                path = f"read/cv{rid}" if rid.isdigit() else f"opus/{dyn_id}"
                url = f"https://www.bilibili.com/{path}"
        else:
            return DynamicCandidate.skip(None, "unsupported_type", pub_ts), "", "", ()

        if flags[0] in ("draw", "article") and major.get("type") == "MAJOR_TYPE_BLOCKED":
            flags.insert(1, "major_blocked")
        cand = DynamicCandidate(
            dyn_id=dyn_id, raw_item=item, dyn_type=kind, title=title, pub_ts=pub_ts,
            text=self._forward_preview(item, body) if kind == "DYNAMIC_TYPE_FORWARD" else body,
            url=url or f"https://t.bilibili.com/{dyn_id}", author_name=self._extract_author_name(item),
        )
        return cand, label, body, flags
