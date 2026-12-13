from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Callable, List, Optional

from astrbot.api import logger

from ..bili_client import BiliClient
from ..core.data_manager import DataManager
from ..core.models import DynamicParseResult, LastMatchedMessage, SubscriptionRecord

ParseDynamicsFn = Callable[[dict, SubscriptionRecord], List[DynamicParseResult]]
ExtractLastMatchedFn = Callable[[dict, SubscriptionRecord], Optional[LastMatchedMessage]]


@dataclass
class SubscriptionApplyResult:
    record: SubscriptionRecord
    updated: bool
    initialized: bool


class SubscriptionService:
    def __init__(
        self,
        data_manager: DataManager,
        bili_client: BiliClient,
        parse_dynamics: ParseDynamicsFn,
        extract_last_matched: Optional[ExtractLastMatchedFn] = None,
    ) -> None:
        self.data_manager = data_manager
        self.bili_client = bili_client
        self.parse_dynamics = parse_dynamics
        self.extract_last_matched = extract_last_matched
        self._mutation_lock = asyncio.Lock()

    @staticmethod
    def _create_record(
        uid: int,
        filter_types: List[str],
        filter_regex: List[str],
        live_atall: bool,
        at_all: bool = False,
        at_sub_users: Optional[List[str]] = None,
        include_regex: Optional[List[str]] = None,
    ) -> SubscriptionRecord:
        return SubscriptionRecord(
            uid=uid,
            filter_types=list(filter_types),
            filter_regex=list(filter_regex),
            include_regex=list(include_regex) if include_regex else [],
            live_atall=live_atall,
            at_all=at_all,
            at_sub_users=list(set(at_sub_users)) if at_sub_users else [],
        )

    async def _init_last_dynamic(
        self, sub_user: str, uid: int, record: SubscriptionRecord
    ) -> bool:
        dyn = await self.bili_client.get_latest_dynamics(uid)
        if not dyn:
            return False
        if self.extract_last_matched is not None:
            matched = self.extract_last_matched(dyn, record)
            await self.data_manager.update_last_matched(
                sub_user, uid, matched, only_if_newer=False
            )
        result_list = self.parse_dynamics(dyn, record)
        for result in reversed(result_list):
            if result.dyn_id:
                await self.data_manager.update_last_dynamic_id(
                    sub_user, uid, result.dyn_id
                )
        return True

    async def _refresh_last_matched(
        self, sub_user: str, uid: int, record: SubscriptionRecord
    ) -> None:
        if self.extract_last_matched is None:
            return
        try:
            dyn = await self.bili_client.get_latest_dynamics(uid)
            matched = self.extract_last_matched(dyn, record) if dyn else None
        except Exception as exc:
            logger.warning(f"刷新最近匹配动态失败 UID={uid}: {exc}")
            matched = None
        await self.data_manager.update_last_matched(
            sub_user, uid, matched, only_if_newer=False
        )

    async def add_or_update(
        self,
        sub_user: str,
        uid: int,
        filter_types: List[str],
        filter_regex: List[str],
        live_atall: bool,
        at_all: Optional[bool] = None,
        add_sub_users: Optional[List[str]] = None,
        rm_sub_users: Optional[List[str]] = None,
        inherit_filters: bool = False,
        include_regex: Optional[List[str]] = None,
    ) -> SubscriptionApplyResult:
        """串行化检查/写入过程，避免指令与 Page 同时创建重复订阅。"""
        async with self._mutation_lock:
            existing_before = self.data_manager.get_subscription(sub_user, uid)
            prev_filter_snapshot = (
                (
                    list(existing_before.filter_types),
                    list(existing_before.filter_regex),
                    list(existing_before.include_regex),
                )
                if existing_before
                else None
            )
            updated = await self.data_manager.update_subscription(
                sub_user,
                uid,
                filter_types,
                filter_regex,
                live_atall,
                at_all=at_all,
                add_sub_users=add_sub_users,
                rm_sub_users=rm_sub_users,
                inherit_filters=inherit_filters,
                include_regex=include_regex,
            )
            if updated:
                record = self.data_manager.get_subscription(sub_user, uid)
                if not record:
                    raise RuntimeError("subscription missing after update")
                curr_filter_snapshot = (
                    list(record.filter_types),
                    list(record.filter_regex),
                    list(record.include_regex),
                )
                if (
                    prev_filter_snapshot is not None
                    and curr_filter_snapshot != prev_filter_snapshot
                ):
                    await self._refresh_last_matched(sub_user, uid, record)
                return SubscriptionApplyResult(
                    record=record, updated=True, initialized=False
                )

            record = self._create_record(
                uid,
                filter_types,
                filter_regex,
                live_atall,
                at_all=bool(at_all),
                at_sub_users=add_sub_users,
                include_regex=include_regex,
            )
            await self.data_manager.add_subscription(sub_user, record)
            initialized = False
            try:
                initialized = await self._init_last_dynamic(sub_user, uid, record)
            except Exception as exc:
                logger.error(f"初始化订阅失败 UID={uid}: {exc}")
            return SubscriptionApplyResult(
                record=record, updated=False, initialized=initialized
            )

    async def remove(self, sub_user: str, uid: int) -> bool:
        """串行化删除操作，避免与同一订阅的创建/更新交叉。"""
        async with self._mutation_lock:
            return await self.data_manager.remove_subscription(sub_user, uid)

    async def remove_all_for_session(self, sub_user: str) -> bool:
        """串行化清空会话操作，避免与同一会话的订阅写入交叉。"""
        async with self._mutation_lock:
            return await self.data_manager.remove_all_exact(sub_user)
