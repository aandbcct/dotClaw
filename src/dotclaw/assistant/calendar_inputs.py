"""日历操作参数。草案内容只在业务层生成，确认入口不接收替换参数。"""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from ..personal_tasks.calendar_models import CalendarPreferencesSet, Constraints, Decision
from .models import (
    AssistantRequestIntent, PlanningDeadline, RequestCreateIntent, RequestStatusIntent, RequestUpdateIntent, StrictModel, TaskPlanningInput,
)
from .schemas import TaskPatch


class CalendarPreferencesGet(StrictModel):
    pass


class CalendarPreferencesUpdate(CalendarPreferencesSet):
    source_quote: str = Field(min_length=1, description="用户要求长期保存或清空可排时间的原文摘录")


class ProposedCreate(StrictModel):
    action: Literal["create"]
    row: int = Field(ge=1, le=20)
    title: str = Field(min_length=1)
    planning: TaskPlanningInput
    deadline: str | None = None
    priority: Literal["high", "normal", "low"] = "normal"
    constraints: Constraints | None = None


class ProposedUpdate(StrictModel):
    action: Literal["update"]
    task_id: str
    expected_version: int = Field(ge=1)
    patch: TaskPatch
    priority: Literal["high", "normal", "low"] = "normal"
    constraints: Constraints | None = None


class ProposedStatus(StrictModel):
    action: Literal["change_status"]
    task_id: str
    expected_version: int = Field(ge=1)
    status: Literal["pending", "completed", "cancelled"]


class CalendarFreebusyInput(Constraints):
    subject: str | None = Field(default=None, min_length=1, max_length=200, description="本轮实际要安排的事项原文。只问空闲时留空。")


class CalendarCheckInput(StrictModel):
    changes: list[Annotated[ProposedCreate | ProposedUpdate | ProposedStatus, Field(discriminator="action")]] = Field(
        min_length=1, max_length=20)
    constraints: Constraints = Field(default_factory=Constraints)
    locked_task_ids: list[str] = Field(default_factory=list, max_length=20)


class CalendarResolveInput(StrictModel):
    request_id: str
    expected_version: int = Field(ge=1)
    decision: Decision
    display_digest: str | None = None


class CalendarReceiptInput(StrictModel):
    receipt_id: str | None = None


class CalendarPresentedInput(StrictModel):
    request_id: str
    version: int = Field(ge=1)
    display_digest: str = Field(min_length=1)


class CalendarReselection(StrictModel):
    """重载后从原写入口只改开始时间，其他字段在锁内从已展示的版本恢复。"""
    task_id: str | None
    review_id: str = Field(min_length=1)
    review_version: int = Field(ge=1)
    display_digest: str = Field(min_length=1)
    start: PlanningDeadline


class CalendarSubmission(StrictModel):
    """入库前的原始动作，Web 与工具均在入口处转换。"""
    intent: AssistantRequestIntent
    constraints: Constraints = Field(default_factory=Constraints)
    source_quote: str | None = None
    change_origin: Literal["reported", "requested"] = "requested"
    review_id: str | None = None
    review_version: int | None = Field(default=None, ge=1)
    associated: bool = False
    selections: list[str] = Field(default_factory=list)
    from_suggestion: bool = Field(default=False, exclude=True)
    mode: Literal["direct", "preview"] = "direct"
    locked_task_ids: list[str] = Field(default_factory=list, max_length=20)
    undo_of: str | None = None

    @model_validator(mode="after")
    def require_pair(self):
        if (self.review_id is None) != (self.review_version is None):
            raise ValueError("待决编号和版本应同时提供")
        return self

    @property
    def operation(self):
        if isinstance(self.intent, RequestCreateIntent):
            return "plans.apply" if self.intent.plan_items else "tasks.create"
        if isinstance(self.intent, RequestUpdateIntent):
            return "tasks.update"
        if isinstance(self.intent, RequestStatusIntent):
            return "tasks.status"
        if self.intent.action == "batch":
            return "batch.apply"
        return "followups.feedback"
