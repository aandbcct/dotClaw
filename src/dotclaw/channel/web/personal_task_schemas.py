"""个人事务 HTTP 请求与响应模型。"""

from datetime import date, datetime
import re
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

from ...personal_tasks.models import (
    PersonalTaskStatus, PersonalTaskView, TaskDeadline, TaskPlanning, PersonalTaskKind, validate_planning_time,
)
from ...personal_tasks.calendar_models import Constraints
from ...personal_tasks.reminder_models import Reminder
from .reminder_schemas import ReminderResponse, ReminderRulePayload


class DateDeadlinePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["date"]
    value: date

    @field_validator("value", mode="before")
    @classmethod
    def parse_date(cls, value):
        if not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None:
            raise ValueError("日期必须为 YYYY-MM-DD")
        return date.fromisoformat(value)


class DateTimeDeadlinePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["datetime"]
    value: datetime

    @field_validator("value", mode="before")
    @classmethod
    def parse_datetime(cls, value):
        if not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value) is None:
            raise ValueError("截止时刻必须为 RFC3339 字符串")
        return datetime.fromisoformat(value)


TaskDeadlinePayload = Annotated[DateDeadlinePayload | DateTimeDeadlinePayload, Field(discriminator="kind")]


class TaskPlanningPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: PersonalTaskKind = PersonalTaskKind.TASK
    event_time: TaskDeadlinePayload | None = None
    scheduled_time: TaskDeadlinePayload | None = None
    time_text: str = ""
    related_task_id: str | None = None
    end_time: TaskDeadlinePayload | None = None
    busy: bool = True
    estimated: bool = False

    @field_validator("kind", mode="before")
    @classmethod
    def parse_kind(cls, value):
        return PersonalTaskKind(value) if isinstance(value, str) else value


class TaskWriteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation_id: str | None = Field(default=None, min_length=1, max_length=128)
    review_id: str | None = None
    review_version: int | None = Field(default=None, ge=1)
    constraints: Constraints | None = None

    @model_validator(mode="after")
    def calendar_reference(self):
        if (self.review_id is None) != (self.review_version is None):
            raise ValueError("待决编号和版本须一并提供")
        if self.operation_id is None and (self.review_id is not None or self.constraints is not None
                or getattr(self, "change_origin", None) == "reported"):
            raise ValueError("提交日程约束、改选或报告时必须提供 operation_id")
        return self


class CreatePersonalTaskRequest(TaskWriteRequest):
    title: str
    description: str = ""
    deadline: TaskDeadlinePayload | None = None
    reminders: list[ReminderRulePayload] = Field(default_factory=list)
    planning: TaskPlanningPayload = Field(default_factory=TaskPlanningPayload)


class UpdatePersonalTaskRequest(TaskWriteRequest):
    change_origin: Literal["requested", "reported"] = "requested"
    title: str
    description: str
    deadline: TaskDeadlinePayload | None
    expected_version: Annotated[int, Field(ge=1, strict=True)]
    planning: TaskPlanningPayload | None = None


class ChangePersonalTaskStatusRequest(TaskWriteRequest):
    status: PersonalTaskStatus = Field(strict=False)
    expected_version: Annotated[int, Field(ge=1, strict=True)]


class PlanningResponse(TaskPlanningPayload):
    # 老五键响应保持原状，完整区间则连同忙闲、估时一起返回。
    @model_serializer(mode="wrap")
    def to_response(self, handler):
        result = handler(self)
        if self.end_time is None and self.busy and not self.estimated:
            for name in ("end_time", "busy", "estimated"):
                result.pop(name, None)
        return result


class PersonalTaskResponse(BaseModel):
    receipt_id: str | None = None
    impacts: list[str] = Field(default_factory=list)
    id: str
    title: str
    description: str
    status: PersonalTaskStatus
    deadline: TaskDeadlinePayload | None
    planning: PlanningResponse
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    version: int
    is_overdue: bool
    reminder_changes: list["ReminderChangeResponse"] = Field(default_factory=list)


class ReminderChangeResponse(BaseModel):
    reminder_id: str
    action: Literal["rescheduled", "paused", "cancelled"]
    reason: str | None
    next_fire_at: datetime | None
    version: int


class PersonalTaskDetailResponse(PersonalTaskResponse):
    reminders: list[ReminderResponse]


class ReminderSummaryResponse(BaseModel):
    active_count: int
    next_fire_at: datetime | None


class PersonalTaskListItemResponse(PersonalTaskResponse):
    reminder_summary: ReminderSummaryResponse


class PersonalTaskListResponse(BaseModel):
    items: list[PersonalTaskListItemResponse]
    timezone: str
    as_of: datetime
    total: int
    offset: int
    limit: int
    has_more: bool


def deadline_to_domain(value: TaskDeadlinePayload | None) -> TaskDeadline | None:
    if value is None:
        return None
    return TaskDeadline(value.kind, value.value)


def planning_to_domain(value: TaskPlanningPayload, zone: ZoneInfo, previous: TaskPlanning | None = None) -> TaskPlanning:
    for item in (value.event_time, value.scheduled_time, value.end_time):
        if item:
            validate_planning_time(item.value, zone)
    return (previous or TaskPlanning()).revised(
        value.model_fields_set, kind=value.kind, event_time=deadline_to_domain(value.event_time),
        scheduled_time=deadline_to_domain(value.scheduled_time), time_text=value.time_text,
        related_task_id=value.related_task_id, end_time=deadline_to_domain(value.end_time),
        busy=value.busy, estimated=value.estimated)


def planning_to_payload(value: TaskPlanning) -> PlanningResponse:
    def convert(item):
        if item is None:
            return None
        cls = DateDeadlinePayload if item.kind == "date" else DateTimeDeadlinePayload
        return cls.model_construct(kind=item.kind, value=item.value)
    return PlanningResponse.model_construct(kind=value.kind, event_time=convert(value.event_time),
        scheduled_time=convert(value.scheduled_time), time_text=value.time_text, related_task_id=value.related_task_id,
        end_time=convert(value.end_time), busy=value.busy, estimated=value.estimated)


def to_task_response(view: PersonalTaskView) -> PersonalTaskResponse:
    task = view.task
    deadline = None
    if task.deadline is not None:
        # 领域层已校验截止值，响应直接序列化，避免再次走请求解析。
        if task.deadline.kind == "date":
            deadline = DateDeadlinePayload.model_construct(kind="date", value=task.deadline.value)
        else:
            deadline = DateTimeDeadlinePayload.model_construct(kind="datetime", value=task.deadline.value)
    return PersonalTaskResponse(id=task.id, title=task.title, description=task.description, status=task.status,
        deadline=deadline, planning=planning_to_payload(task.planning), created_at=task.created_at, updated_at=task.updated_at,
        completed_at=task.completed_at, version=task.version, is_overdue=view.is_overdue,
        reminder_changes=[ReminderChangeResponse(reminder_id=item.reminder_id, action=item.action, reason=item.reason,
            next_fire_at=item.next_fire_at, version=item.version) for item in view.reminder_changes])


def to_reminder_response(reminder: Reminder) -> ReminderResponse:
    return ReminderResponse.model_construct(id=reminder.id, task_id=reminder.task_id, rule=reminder.rule,
        timezone=reminder.timezone, status=reminder.status, reason=reminder.reason,
        next_fire_at=reminder.next_fire_at, version=reminder.version, created_at=reminder.created_at,
        updated_at=reminder.updated_at)
