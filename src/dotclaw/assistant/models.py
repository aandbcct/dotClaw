"""助理请求、回执和展示快照的严格数据模型。"""

from datetime import date, datetime
import calendar
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from ..awareness.models import AttentionReceipt
from ..personal_tasks.calendar_models import (
    CalendarCheck, CalendarPreferences, CalendarRange, CalendarReceipt, CalendarReceipts, CalendarReview,
    CalendarSlots, Constraints,
)
from ..personal_tasks.models import PersonalTaskKind, PersonalTaskView, TaskDeadline, TaskPlanning
from ..personal_tasks.followup_models import (
    FollowupCheck, FollowupCheckpointInput, FollowupContactPreferenceSnapshot, FollowupDetail, FollowupFeedbackInput,
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AtReminderRule(StrictModel):
    kind: Literal["at"]
    at: str

    @field_validator("at")
    @classmethod
    def rfc3339_with_timezone(cls, value: str) -> str:
        pattern = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
        if re.fullmatch(pattern, value) is None or datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("at 必须是带时区的 RFC3339 字符串")
        return value


class BeforeDeadlineReminderRule(StrictModel):
    kind: Literal["before_deadline"]
    offset_minutes: int = Field(ge=0)


class BeforeEventReminderRule(StrictModel):
    kind: Literal["before_event", "before_scheduled"]
    offset_minutes: int = Field(ge=0)


class PlanningDeadline(StrictModel):
    kind: Literal["date", "datetime"]
    value: date | datetime = Field(description="日期用 YYYY-MM-DD；时刻用带业务时区显式偏移的 RFC3339，例如 2026-11-26T20:00:00+08:00。")

    @field_validator("value", mode="before")
    @classmethod
    def parse_value(cls, value):
        if value is None or type(value) in (date, datetime):
            return value
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value)
        pattern = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
        if isinstance(value, str) and re.fullmatch(pattern, value):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed
        raise ValueError("planning 时间必须是日期或带时区的 RFC3339 时刻")

    @model_validator(mode="after")
    def kind_matches_value(self):
        if (self.kind == "date") != (type(self.value) is date):
            raise ValueError("planning 时间 kind 与 value 类型不匹配")
        return self


class TaskPlanningInput(StrictModel):
    kind: Literal["task", "event"] = "task"
    event_time: PlanningDeadline | None = Field(default=None, description="事件发生时间；精确时刻使用业务本地 RFC3339 偏移，不转换为 Z；只有日期则传 kind=date。")
    scheduled_time: PlanningDeadline | None = Field(default=None, description="任务安排时间；精确时刻使用业务本地 RFC3339 偏移，不转换为 Z。")
    time_text: str = ""
    related_task_id: str | None = None
    end_time: PlanningDeadline | None = Field(default=None, description="不含结束日期或时刻，须与开始精度一致。未改时长时省略。")
    busy: bool = Field(default=True, description="仅用户明确不占用时设为 false。")
    estimated: bool = Field(default=False, description="仅新委托的执行任务由助理估时才设为 true。")

    def to_domain(self, previous: TaskPlanning | None = None) -> TaskPlanning:
        def deadline(item):
            return TaskDeadline(item.kind, item.value) if item is not None else None
        return (previous or TaskPlanning()).revised(
            self.model_fields_set, kind=PersonalTaskKind(self.kind), event_time=deadline(self.event_time),
            scheduled_time=deadline(self.scheduled_time), time_text=self.time_text,
            related_task_id=self.related_task_id, end_time=deadline(self.end_time), busy=self.busy,
            estimated=self.estimated)

    @classmethod
    def from_domain(cls, plan: TaskPlanning) -> "TaskPlanningInput":
        def value(item):
            return PlanningDeadline(kind=item.kind, value=item.value) if item else None
        return cls(kind=plan.kind.value, event_time=value(plan.event_time), scheduled_time=value(plan.scheduled_time),
                   end_time=value(plan.end_time), busy=plan.busy, estimated=plan.estimated,
                   time_text=plan.time_text, related_task_id=plan.related_task_id)

    @model_validator(mode="after")
    def kind_specific_time(self):
        if self.kind == "task" and self.event_time is not None:
            raise ValueError("任务不能设置 event_time")
        if self.kind == "event" and self.scheduled_time is not None:
            raise ValueError("事件不能设置 scheduled_time")
        return self


class LocalTimeReminderRule(StrictModel):
    local_time: str

    @field_validator("local_time")
    @classmethod
    def hhmm_local_time(cls, value: str) -> str:
        if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) is None:
            raise ValueError("当地时刻必须为 HH:MM")
        return value


class BeforeDateReminderRule(LocalTimeReminderRule):
    kind: Literal["before_date"]
    days_before: int = Field(ge=0)


class DailyReminderRule(LocalTimeReminderRule):
    kind: Literal["daily"]


class WeeklyReminderRule(LocalTimeReminderRule):
    kind: Literal["weekly"]
    weekdays: list[int]

    @field_validator("weekdays")
    @classmethod
    def ordered_weekdays(cls, value: list[int]) -> list[int]:
        if not value or value != sorted(set(value)) or any(day not in range(7) for day in value):
            raise ValueError("weekly weekdays 必须是去重升序的 0..6")
        return value


class MonthlyReminderRule(LocalTimeReminderRule):
    kind: Literal["monthly"]
    day: int = Field(ge=1, le=31)


class YearlyReminderRule(LocalTimeReminderRule):
    kind: Literal["yearly"]
    month: int = Field(ge=1, le=12)
    day: int

    @model_validator(mode="after")
    def valid_calendar_day(self):
        if self.day < 1 or self.day > calendar.monthrange(2000, self.month)[1]:
            raise ValueError("yearly 月日无效")
        return self


ReminderRule = Annotated[
    AtReminderRule | BeforeDeadlineReminderRule | BeforeEventReminderRule | BeforeDateReminderRule | DailyReminderRule |
    WeeklyReminderRule | MonthlyReminderRule | YearlyReminderRule,
    Field(discriminator="kind"),
]


class TaskPatch(StrictModel):
    title: str | None = None
    description: str | None = None
    deadline: str | None = None
    planning: TaskPlanningInput | None = None


class TaskUpdateAction(StrictModel):
    priority: Literal["high", "normal", "low"] = "normal"
    constraints: Constraints | None = None
    action: Literal["update_task"]
    task_id: str
    expected_version: int = Field(ge=1)
    patch: TaskPatch


class TaskStatusAction(StrictModel):
    action: Literal["change_status"]
    task_id: str
    expected_version: int = Field(ge=1)
    status: Literal["completed", "cancelled"]


class ReminderUpdateAction(StrictModel):
    action: Literal["update_reminder"]
    task_id: str
    reminder_id: str
    expected_task_version: int = Field(ge=1)
    expected_version: int = Field(ge=1)
    rule: ReminderRule


class ReminderStatusAction(StrictModel):
    action: Literal["change_reminder_status"]
    task_id: str
    reminder_id: str
    expected_task_version: int = Field(ge=1)
    expected_version: int = Field(ge=1)
    status: Literal["pause", "resume", "cancel"]


AssistantBatchCommand = Annotated[
    TaskUpdateAction | TaskStatusAction | ReminderUpdateAction | ReminderStatusAction,
    Field(discriminator="action"),
]


class PlanItem(StrictModel):
    priority: Literal["high", "normal", "low"] = "normal"
    constraints: Constraints | None = None
    title: str
    description: str = ""
    deadline: str | None = None
    planning: TaskPlanningInput | None = None
    reminders: list[ReminderRule] = Field(default_factory=list)


class TaskCreateFollowupInput(StrictModel):
    agreement: str
    first_checkpoint: FollowupCheckpointInput | None = None
    min_contact_interval_minutes: int | None = Field(default=None, ge=1)
    source_quote: str


class RequestCreateIntent(StrictModel):
    action: Literal["create_task"]
    title: str | None = None
    description: str | None = None
    deadline: str | None = None
    reminders: list[ReminderRule] = Field(default_factory=list)
    planning: TaskPlanningInput | None = None
    plan_items: list[PlanItem] | None = Field(default=None, max_length=20)
    initial_followup: SkipJsonSchema[TaskCreateFollowupInput | None] = None


class RequestUpdateIntent(StrictModel):
    action: Literal["update_task"]
    task_id: str | None = None
    expected_version: int | None = Field(default=None, ge=1)
    patch: TaskPatch | None = None


class RequestStatusIntent(StrictModel):
    action: Literal["change_status"]
    task_id: str | None = None
    expected_version: int | None = Field(default=None, ge=1)
    status: Literal["completed", "cancelled", "pending", "in_progress"] | None = None
    origin: SkipJsonSchema[Literal["web_reopen"] | None] = None

    @model_validator(mode="after")
    def web_only(self):
        if (self.status in ("pending", "in_progress")) != (self.origin == "web_reopen"):
            raise ValueError("仅允许受信 Web 入口设置进行中或重新开启")
        return self


class RequestReminderIntent(StrictModel):
    action: Literal["reminder"]
    task_id: str | None = None
    reminder_id: str | None = None
    rule: ReminderRule | None = None
    expected_task_version: int | None = Field(default=None, ge=1)
    expected_version: int | None = Field(default=None, ge=1)


class RequestBatchIntent(StrictModel):
    action: Literal["batch"]
    summary: str | None = None
    items: list[AssistantBatchCommand] | None = Field(default=None, min_length=2, max_length=20)


class RequestFollowupIntent(StrictModel):
    action: Literal["followup"]
    task_id: str | None = None
    feedback: SkipJsonSchema[FollowupFeedbackInput | None] = None


AssistantRequestIntent = Annotated[
    RequestCreateIntent | RequestUpdateIntent | RequestStatusIntent | RequestReminderIntent | RequestBatchIntent | RequestFollowupIntent,
    Field(discriminator="action"),
]


class AssistantSourceRef(StrictModel):
    run_id: str
    message_id: str


class TemporalValue(StrictModel):
    field: str
    original_text: str
    source_ref: AssistantSourceRef
    resolved_value: str | None
    timezone: str


class CalendarReviewState(StrictModel):
    """只由服务端构造，完整操作仅保存在 intent_args 中。"""
    origin: Literal["web", "tool"]
    operation: Literal["tasks.create", "tasks.update", "tasks.status", "followups.feedback", "plans.apply", "batch.apply"]
    reason: Literal["conflict", "uncertain", "replan", "plan", "batch", "undo", "rejected"]
    operation_key: str
    run_id: str | None = None
    input_id: str | None = None
    initial_source: AssistantSourceRef | None = None
    session_id: str | None = None
    source_quote: str | None = None
    web_id: str | None = None
    allocated_ids: list[str] = Field(default_factory=list, max_length=20)
    constraints: Constraints = Field(default_factory=Constraints)
    preference_version: int = Field(ge=1)
    check: CalendarCheck
    change_origin: Literal["reported", "requested"] = "requested"
    # 早期 v12 曾用此键要求刷新。现在每次重读都按最新记录核对，不再写回该键。
    refresh: bool = Field(default=False, exclude=True)
    direct: bool = False
    locked: dict[str, int] = Field(default_factory=dict)
    unplaced: list[str] = Field(default_factory=list)
    previous_id: str | None = None
    undo_of: str | None = None
    group_digest: str | None = None


class AssistantRequestPayload(StrictModel):
    intent_args: AssistantRequestIntent
    missing_fields: list[str] = Field(max_length=20)
    candidate_task_ids: list[str] = Field(max_length=50)
    selected_task_ids: list[str] = Field(max_length=50)
    temporal_values: list[TemporalValue]
    last_error: str | None = None
    planning_stage: Literal["needs_input", "drafting", "proposed"] | None = None
    calendar_review: SkipJsonSchema[CalendarReviewState | None] = None

    @field_validator("candidate_task_ids")
    @classmethod
    def unique_candidates(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("candidate_task_ids 必须按顺序去重")
        return value

    @model_validator(mode="after")
    def valid_planning_stage(self):
        if self.planning_stage == "proposed":
            if not isinstance(self.intent_args, RequestCreateIntent) or not self.intent_args.plan_items or self.missing_fields:
                raise ValueError("proposed 计划必须包含任务且没有缺失字段")
            event_ids = set(self.selected_task_ids)
            for item in self.intent_args.plan_items:
                related_id = item.planning.related_task_id if item.planning is not None else None
                if event_ids and related_id not in event_ids:
                    raise ValueError("proposed 计划任务必须关联已选择事件")
                if related_id is not None and related_id not in event_ids:
                    raise ValueError("计划任务关联必须来自已选择事件")
        return self


class AssistantInputRef(StrictModel):
    run_id: str
    message_id: str
    created_at: datetime


class AssistantTaskRef(StrictModel):
    id: str
    title: str
    status: Literal["pending", "in_progress", "completed", "cancelled"]
    version: int = Field(ge=1)
    description: str = ""
    deadline: PlanningDeadline | None = None
    planning: TaskPlanningInput = Field(default_factory=TaskPlanningInput)


class AssistantReminderRef(StrictModel):
    id: str
    task_id: str
    status: Literal["active", "paused", "cancelled", "fired", "missed"]
    version: int = Field(ge=1)
    next_fire_at: datetime | None


class AssistantChange(StrictModel):
    id: str
    action: Literal["cancelled", "rescheduled", "paused"]
    reason: str | None
    next_fire_at: datetime | None
    version: int = Field(ge=1)


class AssistantProposalValues(StrictModel):
    title: str | None = None
    description: str | None = None
    status: Literal["pending", "in_progress", "completed", "cancelled", "active", "paused", "fired", "missed"] | None = None
    version: int | None = Field(default=None, ge=1)
    deadline: str | None = None
    planning: TaskPlanningInput | None = None
    reminder_summary: str | None = None
    reminder_rule: ReminderRule | None = None


class AssistantProposalItem(StrictModel):
    target: AssistantTaskRef | AssistantReminderRef
    before: AssistantProposalValues
    after: AssistantProposalValues
    command: AssistantBatchCommand

    @model_validator(mode="after")
    def proposal_command_has_change(self):
        if isinstance(self.command, TaskUpdateAction) and not self.command.patch.model_fields_set:
            raise ValueError("批量更新提案至少要包含一个修改字段")
        return self


class AssistantProposal(StrictModel):
    summary: str = Field(max_length=200)
    mode: Literal["calendar"] | None = None
    constraints: Constraints | None = None
    locked: dict[str, int] | None = None
    undo_of: str | None = None
    items: list[AssistantProposalItem] = Field(min_length=2, max_length=20)

    def canonical_json(self) -> str:
        return json.dumps(self.model_dump(mode="json", exclude_unset=True), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class AssistantRequest(StrictModel):
    id: str
    assistant_id: str
    kind: Literal["create_task", "update_task", "change_status", "reminder", "batch", "followup"]
    summary: str = Field(max_length=200)
    status: Literal["awaiting_input", "awaiting_confirmation", "resolved", "abandoned"]
    payload: AssistantRequestPayload
    source_refs: list[AssistantInputRef] = Field(max_length=20)
    proposal: AssistantProposal | None = None
    proposal_hash: str | None = None
    proposal_run_id: str | None = None
    result_refs: list[str]
    version: int = Field(ge=1)
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def kind_matches_payload(self):
        action_kind = {"create_task": "create_task", "update_task": "update_task", "change_status": "change_status", "reminder": "reminder", "batch": "batch", "followup": "followup"}
        if action_kind[self.kind] != self.payload.intent_args.action:
            raise ValueError("请求kind与草案动作不匹配")
        if self.status == "awaiting_input" and any(value is not None for value in (self.proposal, self.proposal_hash, self.proposal_run_id)):
            raise ValueError("等待用户输入的请求不能保留可执行提案")
        if self.status == "awaiting_confirmation" and (self.kind != "batch" or self.proposal is None or self.proposal_hash is None or self.proposal_run_id is None):
            raise ValueError("等待批量确认的请求必须保存提案、摘要和来源运行")
        return self


class TaskPageData(StrictModel):
    kind: Literal["task_page"]
    items: list[AssistantTaskRef] = Field(max_length=50)
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=50)
    timezone: str
    as_of: datetime


class TaskDetailData(StrictModel):
    kind: Literal["task_detail"]
    task: AssistantTaskRef
    reminders: list[AssistantReminderRef]


class RequestPageData(StrictModel):
    kind: Literal["request_page"]
    items: list["AssistantRequest"]
    total: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=50)


class RequestDetailData(StrictModel):
    kind: Literal["request_detail"]
    request: "AssistantRequest"


class ResultSetData(StrictModel):
    kind: Literal["result_set"]
    result_set: "AssistantResultSet"


class FollowupDetailData(StrictModel):
    kind: Literal["followup_detail"]
    detail: FollowupDetail


class FollowupPreferencesData(StrictModel):
    kind: Literal["followup_preferences"]
    preferences: FollowupContactPreferenceSnapshot


class FollowupCheckData(StrictModel):
    kind: Literal["followup_check"]
    check: FollowupCheck


class SourceReceipt(StrictModel):
    """只保存来源操作结果，不把试读样本、令牌或固定参数写入工具回执。"""

    kind: Literal["source"] = "source"
    actor: str
    grant_id: str
    id: str | None = None
    version: int | None = None
    status: Literal["baselining", "active", "blocked", "stopped"] | None = None
    reused: bool = False
    preview_ref: str | None = None
    count: int | None = None
    error_code: str | None = None
    summary: str


class WorkReceipt(StrictModel):
    """只保留本次操作的作用范围，不保存可变的来源内容。"""

    kind: Literal["work"] = "work"
    id: str
    action: Literal["stop", "retry", "close"]
    status: str
    affected_ids: list[str]
    new_check_id: str | None = None


class CalendarPresented(StrictModel):
    kind: Literal["calendar_presented"] = "calendar_presented"
    request_id: str
    version: int
    display_digest: str
    presented: Literal[True] = True


class CalendarWriteGuard(StrictModel):
    task_id: str
    version: int
    reminder_versions: dict[str, int]
    followup_version: int | None
    progress_sequence: int
    original_planning: TaskPlanningInput | None


AssistantOperationData = Annotated[
    CalendarRange | CalendarSlots | CalendarCheck | CalendarPreferences | CalendarPresented | CalendarReceipts |
    TaskPageData | TaskDetailData | RequestPageData | RequestDetailData | ResultSetData | FollowupDetailData | FollowupPreferencesData | FollowupCheckData | AttentionReceipt | SourceReceipt | WorkReceipt,
    Field(discriminator="kind"),
]


class AssistantError(StrictModel):
    code: str
    message: str


class AssistantBatchItemResult(StrictModel):
    index: int = Field(ge=0)
    outcome: Literal["succeeded", "failed"]
    task_refs: list[AssistantTaskRef] = Field(default_factory=list)
    reminder_refs: list[AssistantReminderRef] = Field(default_factory=list)
    error: AssistantError | None = None


AssistantOperationName = Literal[
    "calendar.query", "calendar.freebusy", "calendar.check", "calendar.preferences.get", "calendar.preferences.set",
    "calendar.resolve", "calendar.receipt", "calendar.presented", "calendar.undo",
    "tasks.query", "tasks.get", "tasks.create", "tasks.update", "tasks.status",
    "reminders.create", "reminders.update", "reminders.status", "requests.list",
    "requests.get", "requests.save", "requests.abandon", "results.get",
    "batch.prepare", "batch.apply", "plans.save", "plans.apply",
    "followups.get", "followups.set", "followups.feedback", "followups.stop",
    "followups.preferences.get", "followups.preferences.update", "followups.retry",
    "attention.create", "attention.update", "attention.close",
    "sources.preview", "sources.create", "sources.update", "sources.stop",
    "sources.retry", "checks.retry",
]


class AssistantOperationResult(StrictModel):
    schema_version: Literal[1] = 1
    operation: AssistantOperationName
    outcome: Literal["succeeded", "failed", "partial"]
    data: AssistantOperationData | None = None
    task_refs: list[AssistantTaskRef] = Field(default_factory=list)
    reminder_refs: list[AssistantReminderRef] = Field(default_factory=list)
    changes: list[AssistantChange] = Field(default_factory=list)
    error: AssistantError | None = None
    result_set_id: str | None = None
    request_id: str | None = None
    calendar_review: CalendarReview | None = None
    calendar_suggestion: CalendarReview | None = None
    receipt_id: str | None = None
    calendar_receipt: CalendarReceipt | None = None
    calendar_guards: list[CalendarWriteGuard] = Field(default_factory=list)
    impacts: list[str] = Field(default_factory=list)
    web_task: PersonalTaskView | None = None
    items: list[AssistantBatchItemResult] = Field(default_factory=list, max_length=20)


class AssistantOperation(StrictModel):
    operation_key: str
    assistant_id: str
    origin: Literal["tool", "web"] = "tool"
    run_id: str | None
    call_id: str | None
    tool_name: str
    arguments_hash: str
    request_id: str | None
    result: AssistantOperationResult
    created_at: datetime

    @model_validator(mode="after")
    def validate_origin(self) -> "AssistantOperation":
        if self.origin == "tool" and (self.run_id is None or self.call_id is None):
            raise ValueError("工具回执必须包含 Runtime 运行和调用标识")
        if self.origin == "web" and (self.request_id is None or self.run_id is not None or self.call_id is not None):
            raise ValueError("Web 回执必须关联请求且不能包含 Runtime 标识")
        return self


class AssistantResultItem(StrictModel):
    id: str
    title: str
    status: Literal["pending", "in_progress", "completed", "cancelled"]
    version: int = Field(ge=1)
    deadline: str | None = None
    description: str = ""
    planning: TaskPlanningInput = Field(default_factory=TaskPlanningInput)
    reminder_summary: str | None = None


class AssistantResultSet(StrictModel):
    id: str
    assistant_id: str
    run_id: str
    call_id: str
    items: list[AssistantResultItem] = Field(max_length=50)
    created_at: datetime


class AssistantRunResults(StrictModel):
    schema_version: Literal[1] = 1
    run_id: str
    result_sets: list[AssistantResultSet]
    operations: list[AssistantOperation]


class AssistantProposalPreview(StrictModel):
    request_id: str
    version: int = Field(ge=1)
    hash: str
    items: list[AssistantProposalItem] = Field(min_length=2, max_length=20)


RequestPageData.model_rebuild()
RequestDetailData.model_rebuild()
ResultSetData.model_rebuild()
AssistantOperationResult.model_rebuild()
AssistantOperation.model_rebuild()
