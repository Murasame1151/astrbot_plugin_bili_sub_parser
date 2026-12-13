from __future__ import annotations

from dataclasses import dataclass, field
from inspect import isawaitable
from typing import Any, Awaitable, Callable, Literal, Optional

from astrbot.api import logger
from astrbot.api.event import MessageEventResult
from astrbot.api.message_components import Node

NotificationCategory = Literal["dynamic", "live"]
SentHook = Callable[["SubscriptionNotification"], None | Awaitable[None]]


@dataclass(frozen=True)
class SubscriptionNotification:
    sub_user: str
    chain_parts: list[Any]
    send_node: bool = False
    category: NotificationCategory = "dynamic"
    dyn_id: Optional[str] = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DispatchResult:
    sent: bool
    dropped: bool = False
    reason: str = ""


class SubscriptionNotificationDispatcher:
    def __init__(
        self,
        context: Any,
        on_sent: Optional[SentHook] = None,
    ):
        self.context = context
        self.on_sent = on_sent

    async def publish(self, notification: SubscriptionNotification) -> DispatchResult:
        result = self._build_event_result(notification)
        try:
            await self.context.send_message(notification.sub_user, result)
        except Exception as e:
            logger.error(
                f"发送订阅通知失败: sub_user={notification.sub_user} "
                f"category={notification.category} dyn_id={notification.dyn_id} "
                f"error={e}"
            )
            return DispatchResult(sent=False, reason=str(e))
        await self._on_sent(notification)
        return DispatchResult(sent=True)

    async def _on_sent(self, notification: SubscriptionNotification) -> None:
        hook = self.on_sent
        if hook is None:
            return
        result = hook(notification)
        if isawaitable(result):
            await result

    @staticmethod
    def _build_event_result(
        notification: SubscriptionNotification,
    ) -> MessageEventResult:
        if notification.send_node:
            qq_node = Node(
                uin=0,
                name="AstrBot",
                content=notification.chain_parts,
            )
            return MessageEventResult(chain=[qq_node])
        return MessageEventResult(chain=notification.chain_parts).use_t2i(False)
