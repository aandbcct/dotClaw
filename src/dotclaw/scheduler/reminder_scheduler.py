"""持久化提醒扫描的 APScheduler 生命周期。"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from ..personal_tasks.reminder_service import ReminderService
from ..personal_tasks.native_notification_dispatcher import NativeNotificationDispatcher
from ..operations.signals import Phase, Signals

if TYPE_CHECKING:
    from ..assistant.followup_coordinator import FollowupCoordinator
    from ..awareness.collector import Collector
    from ..background.coordinator import BackgroundCoordinator

logger = logging.getLogger("dotclaw.scheduler.reminders")


class ReminderScheduler:
    def __init__(self, service: ReminderService, *, followup_coordinator: FollowupCoordinator | None = None,
                 background_coordinator: BackgroundCoordinator | None = None,
                 native_dispatcher: NativeNotificationDispatcher | None = None, followup_enabled: bool = True,
                 collector: Collector | None = None, signals: Signals | None = None) -> None:
        self.signals = signals or Signals()
        self._collector = collector
        self._service = service
        self._followup_coordinator = followup_coordinator
        self._background_coordinator = background_coordinator
        self._native_dispatcher = native_dispatcher
        self._followup_enabled = followup_enabled
        self._scheduler = AsyncIOScheduler()
        self._stopping = False
        self._started = False
        self._tick_lock = asyncio.Lock()
        self._followup_ticks = 0

    async def start(self) -> None:
        if self._started:
            return
        with self.signals.observe(Phase.REMINDERS):
            await self._service.scan(startup=True)
        if self._background_coordinator is not None:
            with self.signals.observe(Phase.BACKGROUND):
                await self._background_coordinator.startup()
        if self._collector is not None:
            with self.signals.observe(Phase.COLLECTOR):
                await self._collector.start()
        if self._followup_enabled and self._followup_coordinator is not None:
            with self.signals.observe(Phase.FOLLOWUP):
                await self._followup_coordinator.start()
        if self._native_dispatcher is not None:
            await self._native_dispatcher.start()
        self._scheduler.add_job(self._tick, "interval", seconds=1, id="personal-reminders", max_instances=1, coalesce=True, misfire_grace_time=None)
        if self._native_dispatcher is not None:
            self._scheduler.add_job(self._wake_native, "interval", seconds=1, id="native-notification-dispatch", max_instances=1, coalesce=True, misfire_grace_time=None)
        self._scheduler.start()
        self._started = True

    async def _tick(self) -> None:
        async with self._tick_lock:
            if self._stopping:
                return
            pending = (Phase.REMINDERS, Phase.BACKGROUND, Phase.FOLLOWUP)
            try:
                if self._collector is not None:
                    with self.signals.observe(Phase.COLLECTOR):
                        await self._collector.wake()
                pending = (Phase.BACKGROUND, Phase.FOLLOWUP)
                with self.signals.observe(Phase.REMINDERS):
                    await self._service.scan()
                pending = (Phase.FOLLOWUP,)
                if self._background_coordinator is not None:
                    with self.signals.observe(Phase.BACKGROUND):
                        await self._background_coordinator.tick()
                pending = ()
                self._followup_ticks += 1
                if self._followup_ticks >= 5:
                    self._followup_ticks = 0
                    if self._followup_enabled and self._followup_coordinator is not None:
                        with self.signals.observe(Phase.FOLLOWUP):
                            await self._followup_coordinator.wake()
            except Exception:
                self.signals.skipped(pending)
                logger.exception("提醒扫描失败；下次 tick 将继续重试")

    async def _wake_native(self) -> None:
        if not self._stopping and self._native_dispatcher is not None:
            await self._native_dispatcher.wake()

    async def stop(self) -> frozenset[str]:
        self._stopping = True
        parked = frozenset()
        shutdown_error: Exception | None = None
        try:
            if self._scheduler.running:
                self._scheduler.pause()
            async with self._tick_lock:
                if self._background_coordinator is not None:
                    parked = await self._background_coordinator.stop()
                if self._scheduler.running:
                    self._scheduler.shutdown(wait=False)
        except Exception as error:
            shutdown_error = error
            logger.exception("调度器暂停失败，继续停止后台工作器")
        if self._followup_coordinator is not None and self._followup_enabled:
            try:
                await self._followup_coordinator.stop()
            except Exception as error:
                shutdown_error = shutdown_error or error
                logger.exception("跟进协调器停止失败")
        if self._collector is not None:
            try:
                await self._collector.stop()
            except Exception as error:
                shutdown_error = shutdown_error or error
                logger.exception("来源采集器停止失败")
        if self._native_dispatcher is not None:
            try:
                await self._native_dispatcher.stop()
            except Exception as error:
                shutdown_error = shutdown_error or error
                logger.exception("原生通知派发器停止失败")
        self._started = False
        if shutdown_error is not None:
            raise RuntimeError("后台调度组件未完整停止") from shutdown_error
        return parked
