"""个人事务领域模型与时间规则。"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo


class InvalidPersonalTaskInput(ValueError):
    pass


def validate_planning_time(value: date | datetime, zone: ZoneInfo) -> None:
    """保留绝对 UTC 输入。当地时刻须在转为 UTC 前核实原始偏移和墙上时间。"""
    if isinstance(value, datetime) and value.utcoffset() != timedelta():
        if value.astimezone(zone).replace(tzinfo=None) != value.replace(tzinfo=None):
            raise InvalidPersonalTaskInput("当地时刻不存在或偏移与业务时区不符，请选择实际偏移")


class PersonalTaskStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class PersonalTaskFilter(StrEnum):
    ACTIVE = "active"
    ALL = "all"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class PersonalTaskKind(StrEnum):
    TASK = "task"
    EVENT = "event"


class PlanFilter(StrEnum):
    ALL = "all"
    UNSCHEDULED = "unscheduled"
    SCHEDULED = "scheduled"
    ENDED = "ended"


@dataclass(frozen=True)
class TaskDeadline:
    kind: Literal["date", "datetime"]
    value: date | datetime

    def __post_init__(self) -> None:
        if self.kind == "date":
            if not isinstance(self.value, date) or isinstance(self.value, datetime):
                raise ValueError("日期截止值必须是 date")
        elif self.kind == "datetime":
            if not isinstance(self.value, datetime) or self.value.tzinfo is None or self.value.utcoffset() is None:
                raise ValueError("时刻截止值必须带时区")
            object.__setattr__(self, "value", self.value.astimezone(UTC))
        else:
            raise ValueError("不支持的截止类型")


@dataclass(frozen=True)
class TaskPlanning:
    kind: PersonalTaskKind = PersonalTaskKind.TASK
    event_time: TaskDeadline | None = None
    scheduled_time: TaskDeadline | None = None
    time_text: str = ""
    related_task_id: str | None = None
    end_time: TaskDeadline | None = None
    busy: bool = True
    estimated: bool = False

    @property
    def start(self) -> TaskDeadline | None:
        return self.event_time or self.scheduled_time

    def __post_init__(self) -> None:
        if not isinstance(self.kind, PersonalTaskKind) or not isinstance(self.time_text, str):
            raise ValueError("事务安排字段类型无效")
        if self.event_time is not None and not isinstance(self.event_time, TaskDeadline):
            raise ValueError("event_time 必须是 TaskDeadline")
        if self.scheduled_time is not None and not isinstance(self.scheduled_time, TaskDeadline):
            raise ValueError("scheduled_time 必须是 TaskDeadline")
        if self.related_task_id is not None and not isinstance(self.related_task_id, str):
            raise ValueError("related_task_id 必须是字符串或 None")
        if self.kind == PersonalTaskKind.EVENT and self.scheduled_time is not None:
            raise InvalidPersonalTaskInput("事件不能填写任务执行时间")
        if self.kind == PersonalTaskKind.TASK and self.event_time is not None:
            raise InvalidPersonalTaskInput("任务不能填写事件时间")
        if type(self.busy) is not bool or type(self.estimated) is not bool:
            raise InvalidPersonalTaskInput("busy 和 estimated 必须是布尔值")
        if self.end_time is not None:
            if not isinstance(self.end_time, TaskDeadline) or self.start is None or self.start.kind != self.end_time.kind:
                raise InvalidPersonalTaskInput("安排起止须同时为日期或同时为带偏移的时刻")
            if self.end_time.value <= self.start.value:
                raise InvalidPersonalTaskInput("结束须晚于开始")
        if self.estimated and (self.kind != PersonalTaskKind.TASK or self.end_time is None or self.end_time.kind != "datetime"):
            raise InvalidPersonalTaskInput("估时仅适用于起止明确的执行任务")

    def revised(self, supplied: set[str], *, kind: PersonalTaskKind, event_time: TaskDeadline | None,
                scheduled_time: TaskDeadline | None, time_text: str, related_task_id: str | None,
                end_time: TaskDeadline | None, busy: bool, estimated: bool) -> "TaskPlanning":
        """合并旧客户端或局部修改，只移动开始时保留实际时长或全天日数。"""
        if "kind" not in supplied:
            kind = self.kind
        if kind == self.kind:
            if "event_time" not in supplied:
                event_time = self.event_time
            if "scheduled_time" not in supplied:
                scheduled_time = self.scheduled_time
        start = event_time or scheduled_time
        if "end_time" not in supplied and start is not None and self.end_time is not None:
            if start.kind != self.start.kind:
                raise InvalidPersonalTaskInput("改变时间精度时请给出新结束或明确清空结束")
            end_time = TaskDeadline(start.kind, start.value + (self.end_time.value - self.start.value))
        if "estimated" not in supplied:
            estimated = self.estimated and kind == self.kind and end_time is not None and "end_time" not in supplied
        return TaskPlanning(kind, event_time, scheduled_time,
                            time_text if "time_text" in supplied else self.time_text,
                            related_task_id if "related_task_id" in supplied else self.related_task_id,
                            end_time, busy if "busy" in supplied else self.busy, estimated)

    def move_scheduled(self, start: TaskDeadline | None) -> "TaskPlanning":
        return self.revised({"scheduled_time"}, kind=self.kind, event_time=None, scheduled_time=start,
                            time_text=self.time_text, related_task_id=self.related_task_id, end_time=None,
                            busy=self.busy, estimated=False)


@dataclass(frozen=True)
class PersonalTask:
    id: str
    title: str
    description: str
    status: PersonalTaskStatus
    deadline: TaskDeadline | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    version: int
    planning: TaskPlanning = field(default_factory=TaskPlanning)


@dataclass(frozen=True)
class PersonalTaskView:
    task: PersonalTask
    is_overdue: bool
    reminder_changes: tuple["ReminderChange", ...] = ()


@dataclass(frozen=True)
class ReminderChange:
    reminder_id: str
    action: Literal["rescheduled", "paused", "cancelled"]
    reason: str | None
    next_fire_at: datetime | None
    version: int


@dataclass(frozen=True)
class PersonalTaskQuery:
    filter: PersonalTaskFilter = PersonalTaskFilter.ACTIVE
    keyword: str = ""
    deadline_from: date | None = None
    deadline_until: date | None = None
    overdue_only: bool = False
    offset: int = 0
    limit: int = 50
    plan_filter: PlanFilter = PlanFilter.ALL


@dataclass(frozen=True)
class ReminderSummary:
    active_count: int
    next_fire_at: datetime | None


@dataclass(frozen=True)
class PersonalTaskList:
    items: tuple[PersonalTaskView, ...]
    timezone: str
    as_of: datetime
    total: int = 0
    offset: int = 0
    limit: int = 50
    reminder_summaries: tuple[ReminderSummary, ...] = ()


def deadline_sort_at(deadline: TaskDeadline, zone: ZoneInfo) -> datetime:
    if deadline.kind == "datetime":
        return deadline.value  # type: ignore[return-value]
    next_day = deadline.value + timedelta(days=1)
    return datetime.combine(next_day, time.min, tzinfo=zone).astimezone(UTC)


def is_overdue(task: PersonalTask, now: datetime, zone: ZoneInfo) -> bool:
    if task.status not in (PersonalTaskStatus.PENDING, PersonalTaskStatus.IN_PROGRESS) or task.deadline is None:
        return False
    if task.deadline.kind == "date":
        return now.astimezone(zone).date() > task.deadline.value  # type: ignore[operator]
    return now > task.deadline.value  # type: ignore[operator]
