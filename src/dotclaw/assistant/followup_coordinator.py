"""驱动跟进检查、Runtime 结果恢复及业务提交。"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Callable

from ..personal_tasks.followup_models import (
    FollowupCheck,
    FollowupCheckState,
    InvalidFollowupDecision,
    FollowupSkip,
)
from ..personal_tasks.followup_service import FollowupService
from .followup_ports import FollowupRunPort, FollowupRunStatus
from .followup_prompt import parse_followup_decision


logger = logging.getLogger(__name__)


class FollowupCoordinator:
    """串行推进持久化检查，并将 Runtime 输出交回跟进业务服务。"""

    def __init__(
        self,
        service: FollowupService,
        runner: FollowupRunPort,
        *,
        clock: Callable[[], datetime] | None = None,
        monotonic_clock: Callable[[], float] | None = None,
    ) -> None:
        self._service = service
        self._runner = runner
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic_clock = monotonic_clock or time.monotonic
        self._started = False
        self._accepting_wakeups = False
        self._driver_task: asyncio.Task[None] | None = None
        self._wake_lock = asyncio.Lock()
        self._startup_recoverable: tuple[FollowupCheck, ...] = ()
        self._last_discovery: float | None = None
        self._continue_after_discovery = False

    async def start(self) -> None:
        """先读取持久恢复清单，再启动受跟踪驱动，不在 Host 启动中运行模型。"""
        if self._started:
            return
        recoverable = await self._service.list_recoverable()
        now = self._now()
        self._startup_recoverable = tuple(
            check
            for check in recoverable
            if check.state in (FollowupCheckState.PENDING, FollowupCheckState.RUNNING)
            or (
                check.state is FollowupCheckState.FAILED
                and check.retry_at is not None
                and check.retry_at <= now
                and check.attempt < 3
            )
        )
        self._started = True
        self._accepting_wakeups = True
        self._continue_after_discovery = False
        async with self._wake_lock:
            self._driver_task = asyncio.create_task(self._run_cycle())

    async def wake(self) -> None:
        """有活动驱动时忽略唤醒；否则启动一个受跟踪检查任务。"""
        if not self._started or not self._accepting_wakeups:
            return
        async with self._wake_lock:
            if self._driver_task is not None and not self._driver_task.done():
                return
            self._driver_task = asyncio.create_task(self._run_cycle())

    async def stop(self) -> None:
        """停止领取检查并等待被取消的后台 Runtime 完成收尾。"""
        self._accepting_wakeups = False
        self._started = False
        self._continue_after_discovery = False
        task = self._driver_task
        if task is not None:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._driver_task = None

    async def retry(self, check_id: str) -> FollowupCheck:
        """显式重试失败检查，并在服务已启动时唤醒处理器。"""
        check = await self._service.retry_check(check_id, self._now())
        await self.wake()
        return check

    async def _run_cycle(self) -> None:
        current = asyncio.current_task()
        try:
            if self._startup_recoverable:
                check = self._startup_recoverable[0]
                self._startup_recoverable = self._startup_recoverable[1:]
                if check.state is FollowupCheckState.FAILED:
                    await self._prepare_and_process(check.task_id, self._now())
                else:
                    await self._process(check)
                if not self._startup_recoverable:
                    await self._discover_if_due()
                    self._continue_after_discovery = True
                return
            await self._discover_if_due()
            now = self._now()
            recoverable = await self._service.list_recoverable()
            for check in recoverable:
                if check.state in (FollowupCheckState.RUNNING, FollowupCheckState.PENDING):
                    await self._process(check)
                    return
            for check in recoverable:
                if check.state is FollowupCheckState.FAILED and check.retry_at is not None and check.retry_at <= now and check.attempt < 3:
                    await self._prepare_and_process(check.task_id, now)
                    return
            task_ids = await self._service.list_due(now=now, limit=1)
            if task_ids:
                await self._prepare_and_process(task_ids[0], now)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("事务跟进检查轮次失败")
        finally:
            if self._driver_task is current:
                self._driver_task = None
                should_continue = self._startup_recoverable or self._continue_after_discovery
                if should_continue and self._started and self._accepting_wakeups:
                    self._continue_after_discovery = False
                    self._driver_task = asyncio.create_task(self._run_cycle())

    async def _discover_if_due(self) -> None:
        monotonic_now = self._monotonic_clock()
        if self._last_discovery is not None and monotonic_now - self._last_discovery < 60:
            return
        await self._service.discover_observations(now=self._now(), limit=20)
        self._last_discovery = monotonic_now

    async def _prepare_and_process(self, task_id: str, now: datetime) -> None:
        check = await self._service.prepare_check(task_id, now)
        if isinstance(check, FollowupSkip):
            return
        await self._process(check)

    async def _process(self, check: FollowupCheck) -> None:
        if check.state is FollowupCheckState.PENDING and check.input is None:
            # v10 的人工重试只登记节点，恢复时沿原检查号首次冻结输入。
            await self._prepare_and_process(check.task_id, self._now())
            return
        if check.input is None or check.run_id is None:
            await self._service.fail_check(check.id, "invalid_check", "检查缺少冻结输入或 Runtime run_id", self._now())
            return
        try:
            result = await self._runner.run(check.input, check.run_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.exception("跟进 Runtime 运行失败 check_id=%s run_id=%s", check.id, check.run_id)
            await self._service.fail_check(check.id, "runtime_error", str(error), self._now())
            return
        if result.status in (FollowupRunStatus.BUSY, FollowupRunStatus.RECOVERABLE):
            return
        if result.status is FollowupRunStatus.COMPLETED:
            current = await self._service.load_check(check.id)
            if current.attempts and current.attempts[-1].outcome == "running":
                await self._service.mark_run_completed(check.id, check.attempt, self._now())
            try:
                decision = parse_followup_decision(result.final_text, check.input)
            except Exception as error:
                logger.warning("跟进检查决定无效 check_id=%s run_id=%s: %s", check.id, check.run_id, error)
                await self._service.fail_check(check.id, "invalid_decision", str(error), self._now())
                return
            try:
                await self._service.apply_check(check.id, decision, self._now())
            except InvalidFollowupDecision as error:
                logger.warning("跟进检查决定提交时违反业务契约 check_id=%s: %s", check.id, error)
                await self._service.fail_check(check.id, "invalid_decision", str(error), self._now())
            except Exception as error:
                logger.exception("跟进检查提交失败 check_id=%s run_id=%s", check.id, check.run_id)
                await self._service.fail_check(check.id, "apply_failed", str(error), self._now())
            return
        await self._service.fail_check(
            check.id,
            result.error_code or result.status.value,
            result.error_message or "后台跟进检查未成功完成",
            self._now(),
        )

    def _now(self) -> datetime:
        return self._clock().astimezone(UTC)
