"""站内通知及浏览器投递认领服务。"""

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Awaitable, Callable, Literal
from uuid import uuid4

from .notification_models import FollowupNotificationPage, Notification, NotificationCapabilities, NotificationChanges, NotificationDelivery, NotificationInputLink, NotificationPage
from .repository import InvalidReminderInput, PersonalTaskRepository


class NotificationService:
    def __init__(self, repository: PersonalTaskRepository, *, clock: Callable[[], datetime] | None = None, native_enabled: bool = False, native_error: str | None = None):
        self._repository = repository
        self._clock = clock or (lambda: datetime.now(UTC))
        self._native_enabled = native_enabled
        self._native_error = native_error
        self._native_retry_handler: Callable[[int], Awaitable[NotificationDelivery]] | None = None

    def bind_native_retry_handler(self, handler: Callable[[int], Awaitable[NotificationDelivery]]) -> None:
        self._native_retry_handler = handler

    def capabilities(self) -> NotificationCapabilities:
        return NotificationCapabilities("windows" if self._native_enabled else "browser", self._native_enabled, self._native_error)

    async def list(self, *, unread_only: bool = False, before_id: int | None = None, limit: int = 50, operations: bool = False) -> NotificationPage:
        return await self._repository.list_notifications(unread_only=unread_only, before_id=before_id, limit=limit, operations=operations)

    async def get(self, notification_id: int, *, operations: bool = False) -> Notification:
        return await self._repository.get_notification(notification_id, operations=operations)

    async def changes(self, *, after_id: int, limit: int = 100, operations: bool = False) -> NotificationChanges:
        return await self._repository.notification_changes(after_id=after_id, limit=limit, operations=operations)

    async def list_background_pending(self, *, limit: int = 100) -> tuple[Notification, ...]:
        if self._native_enabled:
            return ()
        if limit < 1 or limit > 100:
            raise InvalidReminderInput("后台通知 limit 必须在 1..100")
        return await self._repository.list_background_pending(now=self._clock().astimezone(UTC), limit=limit)

    async def list_followup_pending(self, *, limit: int = 100) -> tuple[Notification, ...]:
        if self._native_enabled:
            return ()
        if not 1 <= limit <= 100:
            raise InvalidReminderInput("主动联系 limit 必须在 1..100")
        return await self._repository.list_followup_pending(now=self._clock().astimezone(UTC), limit=limit)

    async def verify_followup_delivery(self, notification_id: int, *, claim_id: str, channel: str) -> bool:
        if channel != self.capabilities().system_channel:
            return False
        return await self._repository.verify_followup_delivery(
            notification_id, channel=channel, claim_id=claim_id, now=self._clock().astimezone(UTC),
        )

    async def mark_read(self, notification_id: int, *, operations: bool = False) -> Notification:
        return await self._repository.mark_notification_read(notification_id, now=self._clock().astimezone(UTC), operations=operations)

    async def claim_delivery(self, notification_id: int, *, channel: str) -> NotificationDelivery | None:
        if channel != "browser":
            raise InvalidReminderInput("仅支持 browser 投递")
        if self._native_enabled:
            raise InvalidReminderInput("Windows 原生投递已启用，浏览器不再认领系统通知")
        return await self._repository.claim_notification_delivery(notification_id, channel=channel, claim_id=str(uuid4()), now=self._clock().astimezone(UTC))

    async def report_delivery(self, notification_id: int, *, claim_id: str, status: Literal["accepted", "failed"], error: str | None = None) -> NotificationDelivery:
        if status == "accepted" and error:
            raise InvalidReminderInput("accepted 不能包含 error")
        return await self._repository.report_notification_delivery(notification_id, claim_id=claim_id, status=status, error=error[:500] if error else None, now=self._clock().astimezone(UTC), expected_channel="browser")

    async def list_native_pending(self, *, limit: int = 10) -> tuple[Notification, ...]:
        if not self._native_enabled:
            return ()
        return await self._repository.list_native_pending(limit=limit, now=self._clock().astimezone(UTC))

    async def reconcile_native_startup(self) -> int:
        if not self._native_enabled:
            return 0
        now = self._clock().astimezone(UTC)
        return await self._repository.reconcile_native_startup(expired_before=now - timedelta(minutes=5), now=now)

    async def claim_native_delivery(self, notification_id: int) -> NotificationDelivery | None:
        if not self._native_enabled:
            raise InvalidReminderInput("Windows 原生投递未启用")
        return await self._repository.claim_native_delivery(notification_id, claim_id=str(uuid4()), now=self._clock().astimezone(UTC))

    async def defer_native_delivery(self, notification_id: int, *, claim_id: str) -> bool:
        if not self._native_enabled:
            raise InvalidReminderInput("Windows 原生投递未启用")
        return await self._repository.defer_native_delivery(notification_id, claim_id=claim_id, now=self._clock().astimezone(UTC))

    async def _report_native_delivery(self, notification_id: int, *, claim_id: str, status: Literal["accepted", "failed", "skipped"], error: str | None = None) -> NotificationDelivery:
        if not self._native_enabled:
            raise InvalidReminderInput("Windows 原生投递未启用")
        return await self._repository.report_notification_delivery(notification_id, claim_id=claim_id, status=status, error=error[:500] if error else None, now=self._clock().astimezone(UTC), expected_channel="windows")

    async def retry_native(self, notification_id: int) -> NotificationDelivery:
        if not self._native_enabled:
            raise InvalidReminderInput("Windows 原生投递未启用")
        if self._native_retry_handler is None:
            raise InvalidReminderInput("原生通知派发器尚未启动，不能重试")
        return await self._native_retry_handler(notification_id)

    async def _retry_native_claim(self, notification_id: int) -> NotificationDelivery:
        return await self._repository.retry_native_delivery(notification_id, claim_id=str(uuid4()), now=self._clock().astimezone(UTC))

    async def bind_input_link(self, input_message_id: str, assistant_id: str, notification_id: int) -> NotificationInputLink:
        return await self._repository.bind_input_link(input_message_id, assistant_id, notification_id, now=self._clock().astimezone(UTC))

    def bind_input_link_in_connection(self, connection: sqlite3.Connection, input_message_id: str, assistant_id: str, notification_id: int, *, now: datetime | None = None) -> NotificationInputLink:
        """使用输入接受事务的连接，确保原文和通知引用原子保存。"""
        return self._repository.bind_input_link_in_connection(
            connection, input_message_id, assistant_id, notification_id,
            now=now if now is not None else self._clock().astimezone(UTC),
        )

    async def get_input_link(self, input_message_id: str, assistant_id: str) -> NotificationInputLink | None:
        return await self._repository.get_input_link(input_message_id, assistant_id)

    async def list_reply_notifications(self, assistant_id: str) -> dict[str, tuple[int, str, str]]:
        return await self._repository.list_reply_notifications(assistant_id)

    async def query_followup_messages(self, *, after_id: int | None = None, before_id: int | None = None, limit: int = 50) -> FollowupNotificationPage:
        if after_id is not None and before_id is not None:
            raise InvalidReminderInput("after_id 与 before_id 不能同时提供")
        if limit < 1 or limit > 50:
            raise InvalidReminderInput("跟进消息 limit 必须在 1..50")
        return await self._repository.query_followup_messages(after_id=after_id, before_id=before_id, limit=limit)

    async def get_followup_message(self, notification_id: int) -> Notification:
        return await self._repository.get_followup_message(notification_id)

    async def list_pending_followup_contacts(self, *, assistant_id: str, created_after: datetime, limit: int = 3) -> tuple[Notification, ...]:
        return await self._repository.list_pending_followup_contacts(
            assistant_id=assistant_id,
            created_after=created_after,
            limit=limit,
        )
