"""调度器与独立周期工作只记录开始和结果。页面和巡检均不能推进业务。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Iterator


class Phase(StrEnum):
    COLLECTOR = "collector"
    REMINDERS = "reminders"
    BACKGROUND = "background"
    FOLLOWUP = "followup"
    ASSISTANT = "assistant"
    HISTORY = "history"


@dataclass
class Pulse:
    """开始与成功分开。上一轮失败不可被仅开始的新一轮覆盖。"""

    started: datetime | None = None
    success: datetime | None = None
    failure: datetime | None = None
    skipped: datetime | None = None


def utc_now() -> datetime:
    return datetime.now(UTC)


class Signals:
    """同一宿主的轻量内存快照，重启后重新计时。"""

    def __init__(self, clock: Callable[[], datetime] = utc_now) -> None:
        self.clock = clock
        self.enabled_at = clock()
        self.pulses = {phase: Pulse() for phase in Phase}
        # 跟进检查是异步工作，唤醒成功不等于本轮检查完成。
        self.followup_cycle = Pulse()
        self.followup_decision = Pulse()

    @contextmanager
    def observe(self, phase: Phase) -> Iterator[None]:
        pulse = self.pulses[phase]
        pulse.started = self.clock()
        finished = False
        try:
            yield
            finished = True
        finally:
            if finished:
                pulse.success = self.clock()
            else:
                pulse.failure = self.clock()

    def skipped(self, phases: tuple[Phase, ...]) -> None:
        """标记串行链里前序异常而没有到达的工作。"""
        now = self.clock()
        for phase in phases:
            self.pulses[phase].skipped = now
