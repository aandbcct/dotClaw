"""原生系统通知的有限批次派发。"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from .notification_service import NotificationService

if TYPE_CHECKING:
    from ..assistant.followup_ports import NativeNotificationPort
    from .notification_models import NotificationDelivery

logger = logging.getLogger("dotclaw.personal_tasks.native_notifications")


class NativeNotificationDispatcher:
    """通过内部 windows 渠道派发通知，并持久化每次结果。"""

    def __init__(self, service: NotificationService, delivery: NativeNotificationPort, web_origin: str) -> None:
        self._service = service
        self._delivery = delivery
        self._web_origin = web_origin.rstrip("/")
        self._accepting = False
        self._task: asyncio.Task[None] | None = None
        self._retry_tasks: set[asyncio.Task[None]] = set()
        self._dispatch_errors: list[BaseException] = []
        self._retry_errors: list[BaseException] = []
        self._retry_lock = asyncio.Lock()
        self._service.bind_native_retry_handler(self._retry_native)

    async def start(self) -> None:
        if self._accepting:
            return
        await self._service.reconcile_native_startup()
        self._accepting = True
        await self.wake()

    async def wake(self) -> None:
        if not self._accepting or (self._task is not None and not self._task.done()):
            return
        self._task = asyncio.create_task(self._dispatch_batch())
        self._task.add_done_callback(self._batch_done)

    async def stop(self) -> None:
        async with self._retry_lock:
            self._accepting = False
        task = self._task
        if task is not None:
            results = await asyncio.gather(task, return_exceptions=True)
        else:
            results = []
        if self._retry_tasks:
            results.extend(await asyncio.gather(*tuple(self._retry_tasks), return_exceptions=True))
        self._task = None
        errors = [*self._dispatch_errors, *self._retry_errors, *(result for result in results if isinstance(result, BaseException))]
        self._dispatch_errors.clear()
        self._retry_errors.clear()
        if errors:
            raise RuntimeError("原生通知派发收尾存在未完成错误") from errors[0]

    def _batch_done(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            self._dispatch_errors.append(error)
            logger.error("原生通知批次任务失败", exc_info=(type(error), error, error.__traceback__))

    async def _retry_native(self, notification_id: int) -> NotificationDelivery:
        async with self._retry_lock:
            if not self._accepting:
                from .repository import InvalidReminderInput

                raise InvalidReminderInput("原生通知派发器未运行，不能重试")
            delivery = await self._service._retry_native_claim(notification_id)
            if delivery.status == "attempted":
                task = asyncio.create_task(self._deliver_claim(notification_id, delivery.claim_id))
                self._retry_tasks.add(task)
                task.add_done_callback(self._retry_done)
            return delivery

    def _retry_done(self, task: asyncio.Task[None]) -> None:
        self._retry_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            self._retry_errors.append(error)
            logger.error("人工重试的原生通知派发失败", exc_info=(type(error), error, error.__traceback__))

    async def _dispatch_batch(self) -> None:
        current = asyncio.current_task()
        try:
            for notification in await self._service.list_native_pending(limit=10):
                if not self._accepting:
                    return
                claim = await self._service.claim_native_delivery(notification.id)
                if claim is None or claim.status != "attempted":
                    continue
                await self._deliver_claim(notification.id, claim.claim_id)
        except Exception:
            logger.exception("原生通知批次派发失败")
            raise
        finally:
            if self._task is current:
                self._task = None

    async def _deliver_claim(self, notification_id: int, claim_id: str) -> None:
        notification = await self._service.get(notification_id)
        delivery = next((item for item in notification.deliveries if item.channel == "windows" and item.claim_id == claim_id), None)
        if delivery is None or delivery.status != "attempted":
            return
        reason = "read" if notification.read_at is not None else "superseded" if notification.superseded_at is not None else None
        if reason is None and notification.kind == "followup" and any(member.current_status not in ("pending", "in_progress") for member in notification.members):
            reason = "superseded"
        if reason is not None:
            await self._service._report_native_delivery(notification_id, claim_id=claim_id, status="skipped", error=reason)
            return
        if notification.kind == "background" and await self._service.defer_native_delivery(notification_id, claim_id=claim_id):
            return
        if notification.kind == "background":
            url = f"{self._web_origin}/?workspace=background&job={notification.background_job_id}&execution={notification.background_execution_id}"
        else:
            url = f"{self._web_origin}/?workspace=assistant&notification={notification_id}"
        try:
            await asyncio.to_thread(self._delivery.deliver, notification.id, notification.title, notification.body, url)
        except Exception as error:
            logger.exception("Windows 通知投递失败 notification_id=%s claim_id=%s", notification.id, claim_id)
            await self._service._report_native_delivery(notification.id, claim_id=claim_id, status="failed", error=str(error))
        else:
            await self._service._report_native_delivery(notification.id, claim_id=claim_id, status="accepted")

    def close(self) -> None:
        self._delivery.close()
