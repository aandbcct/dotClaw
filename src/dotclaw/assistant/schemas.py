"""助理工具的严格输入结构。"""

from typing import Annotated, Literal
from datetime import date, datetime
from enum import StrEnum
import re

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from ..personal_tasks.followup_models import FollowupFeedbackInput, FollowupNextContact, FollowupReportKind, FollowupSetInput, FollowupStopInput
from ..personal_tasks.models import TaskDeadline
from ..personal_tasks.calendar_models import Constraints
from .models import (AssistantRequestPayload, PlanningDeadline, ReminderRule, RequestCreateIntent, RequestFollowupIntent,
                     RequestStatusIntent, TaskCreateFollowupInput, TaskPlanningInput)


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _parse_task_deadline(value: date | datetime | str | None) -> date | datetime | None:
    if value is None or type(value) in (date, datetime):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return date.fromisoformat(value)
    timestamp_pattern = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
    if isinstance(value, str) and re.fullmatch(timestamp_pattern, value):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed
    raise ValueError("截止时间必须是 YYYY-MM-DD 或带时区的 RFC3339 时刻")


def _parse_query_date(value: date | str | None) -> date | None:
    if value is None or type(value) is date:
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return date.fromisoformat(value)
    raise ValueError("查询日期必须为 YYYY-MM-DD")


class TaskQueryInput(StrictInput):
    filter: Literal["active", "all", "completed", "cancelled"] = "active"
    plan_filter: Literal["all", "unscheduled", "scheduled", "ended"] = "all"
    keyword: str = ""
    deadline_from: date | None = None
    deadline_until: date | None = None
    overdue_only: bool = False
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)

    @field_validator("deadline_from", "deadline_until", mode="before")
    @classmethod
    def parse_query_dates(cls, value):
        return _parse_query_date(value)


class TaskGetInput(StrictInput):
    task_id: str


class CalendarWriteInput(StrictInput):
    constraints: Constraints | None = None
    source_quote: str | None = Field(default=None, description="安排或改期的当前用户原文，不能引用其他轮次。")
    review_id: str | None = None
    review_version: int | None = Field(default=None, ge=1)
    decision: Literal["accept_change", "accept_overlap", "accept_risk"] | None = Field(
        default=None, description="原工具单独审批时，带已展示的待决编号、版本、用户决定和原操作。改选不填。")

    @model_validator(mode="after")
    def paired_review(self):
        if (self.review_id is None) != (self.review_version is None):
            raise ValueError("改选时须提供待决编号及版本")
        if self.decision is not None and (not self.review_id or getattr(self, "mode", "direct") != "direct"):
            raise ValueError("原动作确认需要已展示的同一待决及版本")
        if self.request_id and self.review_id or getattr(self, "undo_of", None) and (self.review_id or self.request_id):
            raise ValueError("改选、原请求和撤销引用不能并用")
        return self


class TaskCreateInput(CalendarWriteInput):
    title: str
    description: str = ""
    deadline: date | datetime | None = None
    reminders: list[ReminderRule] = Field(default_factory=list, description="通知用户的时间和规则，独立于排期和截止时间。")
    planning: TaskPlanningInput | None = Field(default=None, description="实际事件或明确约定的任务开始时间。仅有提醒时省略。")
    followup: TaskCreateFollowupInput | None = None
    request_id: str | None = Field(default=None, description="关联已有请求时必须与 expected_request_version 同时提供。")
    expected_request_version: int | None = Field(default=None, ge=1, description="关联已有请求时必须与 request_id 同时提供；取自 requests.get 返回的 data.request.version。")

    @field_validator("deadline", mode="before")
    @classmethod
    def parse_deadline(cls, value):
        return _parse_task_deadline(value)

    @model_validator(mode="after")
    def request_reference_is_paired(self):
        if (self.request_id is None) != (self.expected_request_version is None):
            raise PydanticCustomError("request_reference_pair", "request_id 与 expected_request_version 必须同时提供")
        return self


class FollowupSetToolInput(FollowupSetInput):
    update_fields: list[Literal["first_checkpoint", "remove_checkpoint_ids", "min_contact_interval_minutes"]] = Field(description="列出本次确实要修改的可选字段；空列表表示保留所有可选设置。清除设置时也必须列出字段并显式传 null 或空数组。")
    request_id: str | None = None
    expected_request_version: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def masked_fields_are_present(self):
        if len(self.update_fields) != len(set(self.update_fields)):
            raise PydanticCustomError("duplicate_update_field", "update_fields 不能重复")
        if any(field not in self.model_fields_set for field in self.update_fields):
            raise PydanticCustomError("missing_masked_field", "update_fields 中的每个字段都必须显式提供")
        return self

    @model_validator(mode="after")
    def request_reference_is_paired(self):
        if (self.request_id is None) != (self.expected_request_version is None):
            raise PydanticCustomError("request_reference_pair", "request_id 与 expected_request_version 必须同时提供")
        return self


class FollowupFeedbackToolInput(FollowupFeedbackInput):
    update_fields: list[Literal["summary", "blocker", "scheduled_time", "deadline", "contact_after", "next_contact"]] = Field(description="列出本次确实要修改的可选事实；空列表表示保留所有可选事实。清除时须列出字段并显式传 null。next_contact 是明确的下一次联系时间和目的，不是最早联系时间下限。")
    report: FollowupReportKind = Field(description="not_done 仅用于用户确认事务尚未完成；新增进展或阻碍通常使用 updated。")
    next_contact: FollowupNextContact | None = Field(default=None, description="用户明确约定的下一次联系时刻与目的；仅在 update_fields 列入 next_contact 时修改，null 表示明确撤销约定。")
    summary: str | None = Field(default=None, description="摘要不可通过 null 清除；不修改时不要将 summary 列入 update_fields，修改时提供非空摘要。")
    blocker: str | None = Field(default=None, description="未修改时省略；只有用户明确要求清除阻碍时才传 null。")
    contact_after: AwareDatetime | None = Field(default=None, description="未修改联系时间时省略；只有用户明确要求清除时才传 null。")
    scheduled_time: PlanningDeadline | None = Field(default=None, description="未修改计划时间时省略；只有用户明确要求清除时才传 null。")
    deadline: TaskDeadline | None = Field(default=None, description="未修改截止时间时省略；只有用户明确要求清除时才传 null。")
    request_id: str | None = None
    expected_request_version: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def masked_fields_are_present(self):
        if len(self.update_fields) != len(set(self.update_fields)):
            raise PydanticCustomError("duplicate_update_field", "update_fields 不能重复")
        if any(field not in self.model_fields_set for field in self.update_fields):
            raise PydanticCustomError("missing_masked_field", "update_fields 中的每个字段都必须显式提供")
        return self

    @model_validator(mode="after")
    def request_reference_is_paired(self):
        if (self.request_id is None) != (self.expected_request_version is None):
            raise PydanticCustomError("request_reference_pair", "request_id 与 expected_request_version 必须同时提供")
        return self


class FollowupStopToolInput(FollowupStopInput):
    request_id: str | None = None
    expected_request_version: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def request_reference_is_paired(self):
        if (self.request_id is None) != (self.expected_request_version is None):
            raise PydanticCustomError("request_reference_pair", "request_id 与 expected_request_version 必须同时提供")
        return self


class FollowupGetInput(StrictInput):
    task_id: str


class FollowupPreferencesGetInput(StrictInput):
    pass


class FollowupPreferencesUpdateInput(StrictInput):
    window_start: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    window_end: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    expected_version: int = Field(ge=1)


class FollowupWebOperation(StrEnum):
    """AssistantService 网页写操作的受限操作类型。"""

    SET = "set"
    FEEDBACK = "feedback"
    STOP = "stop"
    RETRY = "retry"
    PREFERENCES_UPDATE = "preferences_update"


class FollowupRetryInput(StrictInput):
    task_id: str
    expected_task_version: int = Field(ge=1)
    expected_followup_version: int = Field(ge=1)


class TaskPatch(StrictInput):
    title: str | None = None
    description: str | None = None
    deadline: date | datetime | None = None
    planning: TaskPlanningInput | None = None

    @field_validator("deadline", mode="before")
    @classmethod
    def parse_deadline(cls, value):
        return _parse_task_deadline(value)

    @model_validator(mode="after")
    def patch_has_fields(self):
        if not self.model_fields_set:
            raise ValueError("patch 至少包含一个字段")
        return self


class TaskUpdateInput(CalendarWriteInput):
    change_origin: Literal["requested", "reported"] = "requested"
    mode: Literal["direct", "preview"] = "direct"
    undo_of: str | None = None
    locked_task_ids: list[str] = Field(default_factory=list, max_length=20)
    task_id: str
    expected_version: int = Field(ge=1)
    patch: TaskPatch
    request_id: str | None = Field(default=None, description="关联已有请求时必须与 expected_request_version 同时提供。")
    expected_request_version: int | None = Field(default=None, ge=1, description="关联已有请求时必须与 request_id 同时提供；取自 requests.get 返回的 data.request.version。")

    @model_validator(mode="after")
    def request_reference_is_paired(self):
        if (self.request_id is None) != (self.expected_request_version is None):
            raise PydanticCustomError("request_reference_pair", "request_id 与 expected_request_version 必须同时提供")
        return self


class TaskStatusInput(StrictInput):
    undo_of: str | None = None
    source_quote: str | None = None
    task_id: str
    expected_version: int = Field(ge=1)
    status: Literal["completed", "cancelled"]
    request_id: str | None = Field(default=None, description="关联已有请求时必须与 expected_request_version 同时提供。")
    expected_request_version: int | None = Field(default=None, ge=1, description="关联已有请求时必须与 request_id 同时提供；取自 requests.get 返回的 data.request.version。")

    @model_validator(mode="after")
    def request_reference_is_paired(self):
        if (self.request_id is None) != (self.expected_request_version is None):
            raise PydanticCustomError("request_reference_pair", "request_id 与 expected_request_version 必须同时提供")
        return self


class ReminderCreateInput(StrictInput):
    task_id: str
    rule: ReminderRule
    expected_task_version: int = Field(ge=1)
    request_id: str | None = Field(default=None, description="关联已有请求时必须与 expected_request_version 同时提供。")
    expected_request_version: int | None = Field(default=None, ge=1, description="关联已有请求时必须与 request_id 同时提供；取自 requests.get 返回的 data.request.version。")

    @model_validator(mode="after")
    def request_reference_is_paired(self):
        if (self.request_id is None) != (self.expected_request_version is None):
            raise PydanticCustomError("request_reference_pair", "request_id 与 expected_request_version 必须同时提供")
        return self


class ReminderUpdateInput(StrictInput):
    task_id: str
    reminder_id: str
    expected_task_version: int = Field(ge=1)
    expected_version: int = Field(ge=1)
    rule: ReminderRule
    request_id: str | None = Field(default=None, description="关联已有请求时必须与 expected_request_version 同时提供。")
    expected_request_version: int | None = Field(default=None, ge=1, description="关联已有请求时必须与 request_id 同时提供；取自 requests.get 返回的 data.request.version。")

    @model_validator(mode="after")
    def request_reference_is_paired(self):
        if (self.request_id is None) != (self.expected_request_version is None):
            raise PydanticCustomError("request_reference_pair", "request_id 与 expected_request_version 必须同时提供")
        return self


class ReminderStatusInput(StrictInput):
    task_id: str
    reminder_id: str
    expected_task_version: int = Field(ge=1)
    expected_version: int = Field(ge=1)
    action: Literal["pause", "resume", "cancel"]
    request_id: str | None = Field(default=None, description="关联已有请求时必须与 expected_request_version 同时提供。")
    expected_request_version: int | None = Field(default=None, ge=1, description="关联已有请求时必须与 request_id 同时提供；取自 requests.get 返回的 data.request.version。")

    @model_validator(mode="after")
    def request_reference_is_paired(self):
        if (self.request_id is None) != (self.expected_request_version is None):
            raise PydanticCustomError("request_reference_pair", "request_id 与 expected_request_version 必须同时提供")
        return self


class RequestListInput(StrictInput):
    keyword: str = ""
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)


class RequestGetInput(StrictInput):
    id: str


class ResultSetGetInput(StrictInput):
    result_set_id: str


class RequestSourceInput(StrictInput):
    run_id: str
    message_id: str


class RequestSaveInput(StrictInput):
    id: str | None = Field(default=None, description="更新已有请求时必须与 expected_version 同时提供。")
    expected_version: int | None = Field(default=None, ge=1, description="更新已有请求时必须与 id 同时提供；取自 requests.get 返回的 data.request.version。")
    kind: Literal["create_task", "update_task", "change_status", "reminder", "batch", "followup"]
    summary: str = Field(max_length=200)
    payload: AssistantRequestPayload
    source_refs: list[RequestSourceInput] = Field(max_length=20)

    @model_validator(mode="after")
    def request_version_is_paired(self):
        intent = self.payload.intent_args
        if (self.payload.calendar_review is not None
                or isinstance(intent, RequestStatusIntent) and intent.origin is not None
                or isinstance(intent, RequestCreateIntent) and intent.initial_followup is not None
                or isinstance(intent, RequestFollowupIntent) and intent.feedback is not None):
            raise ValueError("日程待决只能由原业务动作生成")
        if (self.id is None) != (self.expected_version is None):
            raise PydanticCustomError("request_version_pair", "id 与 expected_version 必须同时提供")
        return self


class PlanSaveItem(StrictInput):
    priority: Literal["high", "normal", "low"] = "normal"
    constraints: Constraints | None = None
    title: str
    description: str = ""
    deadline: str | None = None
    planning: TaskPlanningInput = Field(description="必填结构化安排；已排期时写 scheduled_time，确未安排时显式设 scheduled_time=null。关联事件时写 related_task_id。")
    reminders: list[ReminderRule] = Field(default_factory=list)


class PlanSaveInput(StrictInput):
    mode: Literal["preview", "direct"] = "preview"
    source_quote: str | None = None
    constraints: Constraints = Field(default_factory=Constraints)
    locked_task_ids: list[str] = Field(default_factory=list, max_length=20)
    request_id: str | None = Field(default=None, description="更新计划草案时填写 data.request.id，并同时提供 expected_version；只能使用规划请求 ID，不能用事务 ID。")
    expected_version: int | None = Field(default=None, ge=1, description="计划请求版本；更新前从 requests.get 的 data.request.version 读取最新值，不要用事务 version。")
    summary: str = Field(max_length=200)
    stage: Literal["needs_input", "drafting", "proposed"]
    event_ids: list[str] = Field(default_factory=list, max_length=50)
    missing_fields: list[str] = Field(default_factory=list, max_length=20)
    items: list[PlanSaveItem] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def version_pair(self):
        if (self.request_id is None) != (self.expected_version is None):
            raise PydanticCustomError("plan_request_version_pair", "计划更新必须同时提供 data.request.id 与 data.request.version")
        if self.stage == "proposed" and (not self.items or self.missing_fields):
            raise ValueError("proposed 草案必须包含任务且没有缺失字段")
        if self.stage == "proposed":
            event_ids = set(self.event_ids)
            for item in self.items:
                related_id = item.planning.related_task_id
                if event_ids and related_id not in event_ids:
                    raise ValueError("proposed 计划的每个任务都必须关联一个 event_ids 中的事件")
                if related_id is not None and related_id not in event_ids:
                    raise ValueError("related_task_id 必须包含在 event_ids 中")
        return self


class PlanApplyInput(StrictInput):
    request_id: str
    expected_version: int = Field(ge=1)


class RequestAbandonInput(StrictInput):
    id: str
    expected_version: int = Field(ge=1)


class BatchUpdateItem(StrictInput):
    priority: Literal["high", "normal", "low"] = "normal"
    constraints: Constraints | None = None
    action: Literal["update"]
    task_id: str
    expected_version: int = Field(ge=1)
    patch: TaskPatch


class BatchStatusItem(StrictInput):
    action: Literal["status"]
    task_id: str
    expected_version: int = Field(ge=1)
    status: Literal["completed", "cancelled"]


class BatchReminderUpdateItem(StrictInput):
    action: Literal["reminder_update"]
    task_id: str
    reminder_id: str
    expected_task_version: int = Field(ge=1)
    expected_version: int = Field(ge=1)
    rule: ReminderRule


class BatchReminderStatusItem(StrictInput):
    action: Literal["change_reminder_status"]
    task_id: str
    reminder_id: str
    expected_task_version: int = Field(ge=1)
    expected_version: int = Field(ge=1)
    status: Literal["pause", "resume", "cancel"]


BatchItem = Annotated[BatchUpdateItem | BatchStatusItem | BatchReminderUpdateItem | BatchReminderStatusItem, Field(discriminator="action")]


class BatchPrepareInput(StrictInput):
    mode: Literal["ordinary", "calendar"] = "ordinary"
    direct: bool = Field(default=False, description="仅本轮明确委托的首次排期或逐项指定改期。重新优化必须预览。")
    source_quote: str | None = None
    constraints: Constraints = Field(default_factory=Constraints)
    locked_task_ids: list[str] = Field(default_factory=list, max_length=20)
    undo_of: str | None = None
    request_id: str | None = Field(default=None, description="关联已有请求时必须与 expected_request_version 同时提供。")
    expected_request_version: int | None = Field(default=None, ge=1, description="关联已有请求时必须与 request_id 同时提供；取自 requests.get 返回的 data.request.version。")
    summary: str = Field(max_length=200)
    items: list[BatchItem] = Field(min_length=2, max_length=20)

    @model_validator(mode="after")
    def request_reference_is_paired(self):
        if self.mode == "calendar":
            for item in self.items:
                if isinstance(item, BatchUpdateItem) and item.patch.model_fields_set == {"planning"} and item.patch.planning:
                    continue
                if not isinstance(item, BatchStatusItem) or item.status != "cancelled":
                    raise ValueError("日程批量仅支持安排修改和明确取消")
        elif (self.direct or self.locked_task_ids or self.undo_of or self.constraints.model_fields_set
              or any(isinstance(item, BatchUpdateItem) and (item.constraints or item.priority != "normal")
                     for item in self.items)):
            raise ValueError("日程约束或整组撤销须使用 mode=calendar")
        if (self.request_id is None) != (self.expected_request_version is None):
            raise PydanticCustomError("request_reference_pair", "request_id 与 expected_request_version 必须同时提供")
        return self


class BatchApplyInput(StrictInput):
    request_id: str
    expected_version: int = Field(ge=1)
    proposal_hash: str
