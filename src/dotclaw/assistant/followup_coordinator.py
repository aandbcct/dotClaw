"""驱动跟进检查、Runtime 结果恢复及业务提交。"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Callable, TYPE_CHECKING

from ..awareness.review_input import AwarenessCheck
from ..personal_tasks.followup_models import (
    FollowupCheck,
    FollowupCheckState,
    FollowupSkip,
)
from ..personal_tasks.followup_service import FollowupService
from .followup_ports import FollowupBindingMismatch, FollowupRunPort, FollowupRunStatus
from .followup_prompt import parse_followup_decision

if TYPE_CHECKING:
    from ..awareness.review_store import ReviewStore
    from ..operations.signals import Signals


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
        review_store: ReviewStore | None = None,
        task_enabled: bool = True,
        signals: Signals | None = None,
    ) -> None:
        self._service = service
        self._signals = signals
        self._review_store = review_store
        self._task_enabled = task_enabled
        self._runner = runner
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic_clock = monotonic_clock or time.monotonic
        self._started = False
        self._accepting_wakeups = False
        self._driver_task: asyncio.Task[None] | None = None
        self._wake_lock = asyncio.Lock()
        self._startup_recoverable: tuple[FollowupCheck | AwarenessCheck, ...] = ()
        self._last_discovery: float | None = None
        self._prefer_task = False
        self._continue_after_discovery = False

    async def start(self) -> None:
        """先读取持久恢复清单，再启动受跟踪驱动，不在 Host 启动中运行模型。"""
        if self._started:
            return
        recoverable = await self._service.list_recoverable() if self._task_enabled else ()
        if self._review_store is not None:
            pending = await self._review_store.list_recoverable()
            recoverable = tuple(check for check in pending if check.state in (
                FollowupCheckState.RUNNING, FollowupCheckState.PENDING,
            )) + recoverable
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

    async def retry(self, check_id: str) -> FollowupCheck | AwarenessCheck:
        """显式重试失败检查，并在服务已启动时唤醒处理器。"""
        if self._review_store is not None and await self._review_store.owns_check(check_id):
            check = await self._review_store.retry_check(check_id, self._now())
        else:
            check = await self._service.retry_check(check_id, self._now())
        await self.wake()
        return check

    async def _run_cycle(self) -> None:
        current = asyncio.current_task()
        signals = self._signals
        completed = True
        if signals:
            signals.followup_cycle.started = signals.clock()
        try:
            if self._startup_recoverable:
                check = self._startup_recoverable[0]
                self._startup_recoverable = self._startup_recoverable[1:]
                if isinstance(check, FollowupCheck) and check.state is FollowupCheckState.FAILED:
                    await self._prepare_and_process(check.task_id, self._now())
                else:
                    await self._process(check)
                if not self._startup_recoverable:
                    await self._discover_if_due()
                    self._continue_after_discovery = True
                return
            await self._discover_if_due()
            now = self._now()
            recoverable = await self._service.list_recoverable() if self._task_enabled else ()
            for check in recoverable:
                if check.state == FollowupCheckState.PENDING and check.input is None:
                    if await self._prepare_and_process(check.task_id, now):
                        return
                elif check.state in (FollowupCheckState.RUNNING, FollowupCheckState.PENDING):
                    await self._process(check)
                    return
            # 两侧都有积压时交替优先。到期任务若需等待证据，本轮仍可处理该证据。
            prefer_task = self._prefer_task
            if prefer_task and self._review_store is not None:
                # 感知侧由 prepare_next 复核已领取的检查，再领取新工作。
                prefer_task = not any(
                    item.state in (FollowupCheckState.RUNNING, FollowupCheckState.PENDING)
                    for item in await self._review_store.list_recoverable()
                )
            for task_turn in (prefer_task, not prefer_task):
                if task_turn and self._task_enabled:
                    for task_id in await self._service.list_due(now=now, limit=20):
                        if await self._prepare_and_process(task_id, now):
                            self._prefer_task = False
                            return
                elif not task_turn and self._review_store is not None:
                    review = await self._review_store.prepare_next(now)
                    if review is not None:
                        await self._process(review)
                        self._prefer_task = self._task_enabled
                        return
        except asyncio.CancelledError:
            completed = False
            raise
        except Exception:
            completed = False
            if signals:
                signals.followup_cycle.failure = signals.clock()
            logger.exception("事务跟进检查轮次失败")
        finally:
            if signals and completed:
                signals.followup_cycle.success = signals.clock()
            if self._driver_task is current:
                self._driver_task = None
                should_continue = self._startup_recoverable or self._continue_after_discovery
                if should_continue and self._started and self._accepting_wakeups:
                    self._continue_after_discovery = False
                    self._driver_task = asyncio.create_task(self._run_cycle())

    async def _discover_if_due(self) -> None:
        if not self._task_enabled:
            return
        monotonic_now = self._monotonic_clock()
        if self._last_discovery is not None and monotonic_now - self._last_discovery < 60:
            return
        await self._service.discover_observations(now=self._now(), limit=20)
        self._last_discovery = monotonic_now

    async def _prepare_and_process(self, task_id: str, now: datetime) -> bool:
        check = await self._service.prepare_check(task_id, now)
        if isinstance(check, FollowupSkip):
            return False
        await self._process(check)
        return True

    async def _process(self, check: FollowupCheck | AwarenessCheck) -> None:
        awareness = isinstance(check, AwarenessCheck)
        store = self._review_store if awareness else self._service
        assert store is not None
        attempt = {"attempt": check.attempt} if awareness else {}

        async def fail(code: str, message: str) -> None:
            await store.fail_check(check.id, code, message, self._now(), **attempt)
            if self._signals:
                self._signals.followup_decision.failure = self._signals.clock()

        if check.input is None and check.state is FollowupCheckState.PENDING:
            # v10 的人工重试只登记节点，恢复时沿原检查号首次冻结输入。
            await self._prepare_and_process(check.task_id, self._now())
            return
        if check.input is None or check.run_id is None:
            await fail("invalid_check", "检查缺少冻结输入或 Runtime run_id")
            return
        try:
            result = await self._runner.run(check.input, check.run_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error("判断运行失败 check_id=%s type=%s", check.id, type(error).__name__)
            current = await store.load_check(check.id)
            if current.state in (FollowupCheckState.PENDING, FollowupCheckState.RUNNING) and current.attempt == check.attempt:
                code = "binding_mismatch" if isinstance(error, FollowupBindingMismatch) else "runtime_error"
                await fail(code, "判断运行失败")
            return
        if result.status in (FollowupRunStatus.BUSY, FollowupRunStatus.RECOVERABLE):
            return
        current = await store.load_check(check.id)
        if current.state is not FollowupCheckState.RUNNING or current.attempt != check.attempt:
            return
        if result.check_id != check.id or result.run_id != check.run_id:
            await fail("binding_mismatch", "判断结果归属不匹配")
            return
        if result.status is not FollowupRunStatus.COMPLETED:
            await fail(result.error_code or result.status.value, "后台判断未成功完成")
            return
        if current.attempts and current.attempts[-1].outcome == "running":
            await store.mark_run_completed(check.id, check.attempt, self._now())
        assert result.final_text is not None
        try:
            if isinstance(check, AwarenessCheck):
                from ..awareness.review import parse_awareness_decision
                assert self._review_store is not None
                review = parse_awareness_decision(result.final_text, check.input)
                commit = self._review_store.apply_check(check.id, review, self._now(), attempt=check.attempt)
            else:
                decision = parse_followup_decision(result.final_text, check.input)
                commit = self._service.apply_check(check.id, decision, self._now())
        except ValueError:
            await fail("invalid_decision", "判断输出格式或证据无效")
            return
        try:
            await commit
        except ValueError:
            await fail("invalid_decision", "判断不满足提交条件")
        except Exception as error:
            logger.error("判断提交失败 check_id=%s type=%s", check.id, type(error).__name__)
            await fail("apply_failed", "判断提交失败")
        else:
            if self._signals:
                self._signals.followup_decision.success = self._signals.clock()

    def _now(self) -> datetime:
        return self._clock().astimezone(UTC)
