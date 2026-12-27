"""事务持续跟进的不可变领域快照与严格检查决定。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal, TypeAlias

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from .models import TaskDeadline


JSONPrimitive: TypeAlias = str | int | float | bool | None
type JSONValue = JSONPrimitive | list[JSONValue] | dict[str, JSONValue]


class FollowupSourceKind(StrEnum):
    """事实来源的受限类型。"""

    ASSISTANT_INPUT = "assistant_input"
    WEB_INPUT = "web_input"
    TASK_CHANGE = "task_change"


class FollowupNodeKind(StrEnum):
    """跟进节点的业务目的。"""

    PROGRESS = "progress"
    PLANNED_RESULT = "planned_result"
    DEADLINE_RISK = "deadline_risk"
    DEADLINE_RESULT = "deadline_result"
    USER_TIME = "user_time"
    REVIEW = "review"


class FollowupMode(StrEnum):
    """跟进模式，区分系统一次关注与用户明确委托。"""

    EXPLICIT = "explicit"
    OBSERVED = "observed"


class FollowupReportKind(StrEnum):
    """用户反馈的事实性质。"""

    UPDATED = "updated"
    NOT_DONE = "not_done"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class FollowupStatus(StrEnum):
    """跟进授权的当前状态。"""

    ACTIVE = "active"
    STOPPED = "stopped"


class FollowupStopReason(StrEnum):
    """跟进停止原因。"""

    USER_STOPPED = "user_stopped"
    TASK_ENDED = "task_ended"


class FollowupWaiting(StrEnum):
    """跟进等待状态。"""

    CHECKPOINT = "checkpoint"
    USER = "user"
    NONE = "none"


class FollowupCheckState(StrEnum):
    """后台检查的持久化状态。"""

    PENDING = "pending"
    RUNNING = "running"
    APPLIED = "applied"
    FAILED = "failed"
    STALE = "stale"


class FollowupAction(StrEnum):
    """一次检查的总决定。"""

    CONTACT = "contact"
    WAIT = "wait"


class FollowupNodeOutcome(StrEnum):
    """逐个到期节点的检查结果。"""

    CONTACT = "contact"
    WAIT = "wait"
    DEFER = "defer"


@dataclass(frozen=True)
class FollowupSource:
    """跟进事实的来源引用。"""

    kind: FollowupSourceKind
    recorded_at: datetime
    session_id: str | None = None
    input_message_id: str | None = None
    run_id: str | None = None
    request_id: str | None = None
    task_version: int | None = None


@dataclass(frozen=True)
class FollowupCheckpoint:
    """由业务服务生成的一个跟进节点。"""

    id: str
    kind: FollowupNodeKind
    at: datetime
    purpose: str
    basis_ref: str
    explicit_time: bool

    def __post_init__(self) -> None:
        if len(self.purpose) > 200:
            raise ValueError("跟进节点 purpose 最多 200 字")


@dataclass(frozen=True)
class FollowupProgress:
    """一次有来源的完整进展快照。"""

    id: str
    sequence: int
    summary: str
    blocker: str | None
    report: FollowupReportKind
    source: FollowupSource
    quote: str
    created_at: datetime
    operation_key: str


@dataclass(frozen=True)
class FollowupTaskSnapshot:
    """检查时事务的完整事实与版本快照。"""

    id: str
    title: str
    description: str
    status: Literal["pending", "in_progress", "completed", "cancelled"]
    deadline_kind: Literal["date", "datetime"] | None
    deadline: str | None
    event_time_kind: Literal["date", "datetime"] | None
    event_time: str | None
    scheduled_time_kind: Literal["date", "datetime"] | None
    scheduled_time: str | None
    time_text: str
    version: int
    end_time_kind: Literal["date", "datetime"] | None = None
    end_time: str | None = None


@dataclass(frozen=True)
class FollowupArrangementSnapshot:
    """检查时当前授权、等待状态及节点快照。"""

    status: FollowupStatus
    stop_reason: FollowupStopReason | None
    agreement: str
    source: FollowupSource
    waiting: FollowupWaiting
    checkpoints: tuple[FollowupCheckpoint, ...]
    next_check_at: datetime | None
    contact_after: datetime | None
    min_contact_interval_minutes: int | None
    consecutive_not_done: int
    version: int
    mode: FollowupMode = FollowupMode.EXPLICIT
    discovery_basis: str | None = None
    next_action_reason: str | None = None
    review_basis: str | None = None
    review_count: int = 0


@dataclass(frozen=True)
class FollowupContactPreferenceSnapshot:
    """检查时联系窗口及其并发版本。"""

    window_start: str
    window_end: str
    version: int


@dataclass(frozen=True)
class FollowupContactSnapshot:
    """最近一次相关联系的可解释摘要。"""

    notification_id: int
    created_at: datetime
    title: str
    body: str
    contact_keys: tuple[tuple[FollowupNodeKind, str], ...]
    read_at: datetime | None


@dataclass(frozen=True)
class FollowupReminderCoverage:
    """窗口内可代替截止风险联系的普通提醒事实。"""

    reminder_id: str
    occurrence_id: str
    task_id: str
    kind: str
    scheduled_at: datetime
    notification_id: int


@dataclass(frozen=True)
class FollowupCheckContext:
    """被冻结供一次后台检查使用的完整有界输入。"""

    check_id: str
    due_checkpoints: tuple[FollowupCheckpoint, ...]
    now: datetime
    timezone: str
    task: FollowupTaskSnapshot
    progress: FollowupProgress | None
    recent_progress: tuple[FollowupProgress, ...]
    arrangement: FollowupArrangementSnapshot
    contact_preferences: FollowupContactPreferenceSnapshot
    recent_contacts: tuple[FollowupContactSnapshot, ...]
    already_contacted: tuple[tuple[FollowupNodeKind, str], ...]
    reminder_coverage: tuple[FollowupReminderCoverage, ...]
    progress_sequence: int
    preference_version: int
    schema_version: Literal[1, 2, 3] = 1
    contact_allowed_at: datetime | None = None


@dataclass(frozen=True)
class ExternalFact:
    """仅向事务判断提供已核准的关联事实，不带来源原文。"""

    attention_id: str
    version: int
    event_id: str | None
    observed_at: str | None
    summary: str | None
    node_bases: tuple[str, ...]
    visible: bool
    coverage: Literal["covered", "unavailable", "unresolved"]


@dataclass(frozen=True, kw_only=True)
class FollowupCheckContextV3(FollowupCheckContext):
    """单独扩展快照，保持历史版本序列化形状。"""

    external_facts: tuple[ExternalFact, ...]


class StrictFollowupModel(BaseModel):
    """禁止额外字段和隐式类型转换的模型边界基类。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class FollowupCheckpointInput(StrictFollowupModel):
    kind: Literal[FollowupNodeKind.PROGRESS, FollowupNodeKind.USER_TIME] = Field(
        description="progress 到时检查进展，按条件决定是否联系，即使指定了检查时刻也适用。"
                    "user_time 仅用于用户约定到时必须联系。"
    )
    at: AwareDatetime = Field(description="带时区的检查时刻。")
    purpose: str
    explicit_time: bool = Field(
        description="只有用户明确给出具体时刻才为 true，仅给日期或由助理自选时刻为 false。"
                    "指定时刻但有联系条件用 progress + true，user_time 必须为 true。"
    )

    @model_validator(mode="after")
    def validate_user_time(self):
        if self.kind == FollowupNodeKind.USER_TIME and not self.explicit_time:
            raise ValueError("user_time 要求 explicit_time=true")
        return self


class FollowupSetInput(StrictFollowupModel):
    task_id: str
    expected_task_version: int
    expected_followup_version: int | None
    agreement: str
    first_checkpoint: FollowupCheckpointInput | None = None
    remove_checkpoint_ids: tuple[str, ...] = ()
    min_contact_interval_minutes: int | None = None
    source_quote: str


class FollowupStopInput(StrictFollowupModel):
    task_id: str
    expected_task_version: int
    expected_followup_version: int
    source_quote: str


class FollowupNextContact(StrictFollowupModel):
    """用户明确约定的下一次联系时间及目的。"""

    at: datetime
    purpose: str

    @model_validator(mode="after")
    def validate_contact(self) -> "FollowupNextContact":
        if self.at.tzinfo is None or self.at.utcoffset() is None:
            raise ValueError("next_contact.at 必须带时区")
        if not self.purpose or len(self.purpose) > 200:
            raise ValueError("next_contact.purpose 长度必须为 1 至 200 字")
        return self


class FollowupFeedbackInput(StrictFollowupModel):
    task_id: str
    expected_task_version: int
    expected_followup_version: int
    report: FollowupReportKind
    source_quote: str
    summary: str | None = None
    blocker: str | None = None
    contact_after: datetime | None = None
    next_contact: FollowupNextContact | None = None
    scheduled_time: TaskDeadline | None = None
    deadline: TaskDeadline | None = None


class FollowupNodeDecision(StrictFollowupModel):
    """一个到期节点的完整决定。"""

    node_id: str
    outcome: FollowupNodeOutcome
    reason: str
    next_at: datetime | None = None

    @model_validator(mode="after")
    def validate_defer_time(self) -> "FollowupNodeDecision":
        if (self.outcome == FollowupNodeOutcome.DEFER) != (self.next_at is not None):
            raise ValueError("只有 defer 必须且只能提供 next_at")
        if self.next_at is not None and self.next_at.tzinfo is None:
            raise ValueError("next_at 必须带时区")
        return self


class FollowupDecision(StrictFollowupModel):
    """模型输出的严格总决定及逐节点结果。"""

    action: FollowupAction
    reason: str
    evidence_refs: tuple[str, ...]
    message: str | None = None
    node_results: tuple[FollowupNodeDecision, ...]

    @model_validator(mode="after")
    def validate_action_matches_nodes(self) -> "FollowupDecision":
        has_contact = any(node.outcome == FollowupNodeOutcome.CONTACT for node in self.node_results)
        if has_contact != (self.action == FollowupAction.CONTACT):
            raise ValueError("action 必须与逐节点 contact 结果一致")
        if has_contact != (self.message is not None):
            raise ValueError("存在 contact 时必须且只能提供 message")
        if not self.node_results:
            raise ValueError("检查决定必须覆盖至少一个到期节点")
        if len({node.node_id for node in self.node_results}) != len(self.node_results):
            raise ValueError("node_results 不得重复 node_id")
        return self

    def validate_for_context(self, context: FollowupCheckContext) -> "FollowupDecision":
        """核对逐节点决定完整对应被冻结的到期节点。"""
        expected = {node.id: node for node in context.due_checkpoints}
        actual = {node.node_id: node for node in self.node_results}
        if actual.keys() != expected.keys():
            raise ValueError("node_results 必须逐一覆盖且仅覆盖全部到期节点")
        for node_id, result in actual.items():
            checkpoint = expected[node_id]
            if checkpoint.kind == FollowupNodeKind.USER_TIME and result.outcome != FollowupNodeOutcome.CONTACT:
                raise ValueError("未覆盖的 user_time 节点必须联系")
            if result.outcome == FollowupNodeOutcome.DEFER:
                if checkpoint.kind != FollowupNodeKind.PROGRESS or checkpoint.explicit_time:
                    raise ValueError("只有非明确时刻的 progress 节点可以 defer")
                if result.next_at is None or result.next_at <= context.now:
                    raise ValueError("defer 的 next_at 必须晚于快照 now")
        return self


FollowupDecisionV1 = FollowupDecision


class InvalidFollowupDecision(ValueError):
    """检查结果违反跟进业务契约，Runtime 应按 invalid_decision 记录。"""


class FollowupNodeOutcomeV2(StrEnum):
    """v2 决定中允许的节点结果，不含 v1 defer。"""

    CONTACT = "contact"
    WAIT = "wait"


class FollowupNodeDecisionV2(StrictFollowupModel):
    """v2 中一个到期节点的联系或等待决定。"""

    node_id: str
    outcome: FollowupNodeOutcomeV2
    reason: str


class FollowupNextPlan(StrictFollowupModel):
    """模型建议的下一次内部审视时机。"""

    at: datetime
    purpose: str
    basis_ref: str

    @model_validator(mode="after")
    def validate_plan(self) -> "FollowupNextPlan":
        if self.at.tzinfo is None or self.at.utcoffset() is None:
            raise ValueError("next_plan.at 必须带时区")
        if not self.purpose or len(self.purpose) > 200:
            raise ValueError("next_plan.purpose 长度必须为 1 至 200 字")
        if not self.basis_ref:
            raise ValueError("next_plan.basis_ref 不能为空")
        return self


class FollowupDecisionV2(StrictFollowupModel):
    """新快照使用的严格 v2 检查决定。"""

    action: FollowupAction
    reason: str
    evidence_refs: tuple[str, ...]
    message: str | None = None
    node_results: tuple[FollowupNodeDecisionV2, ...]
    next_plan: FollowupNextPlan | None
    waiting_reason: str

    @model_validator(mode="after")
    def validate_decision(self) -> "FollowupDecisionV2":
        has_contact = any(node.outcome == FollowupNodeOutcomeV2.CONTACT for node in self.node_results)
        if has_contact != (self.action == FollowupAction.CONTACT) or has_contact != (self.message is not None):
            raise ValueError("action、node_results 与 message 不一致")
        if not self.node_results or len({node.node_id for node in self.node_results}) != len(self.node_results):
            raise ValueError("node_results 必须非空且 node_id 不得重复")
        if not self.waiting_reason or len(self.waiting_reason) > 500:
            raise ValueError("waiting_reason 长度必须为 1 至 500 字")
        return self

    def validate_for_context(self, context: FollowupCheckContext) -> "FollowupDecisionV2":
        expected = {node.id: node for node in context.due_checkpoints}
        actual = {node.node_id: node for node in self.node_results}
        if actual.keys() != expected.keys():
            raise ValueError("node_results 必须逐一覆盖且仅覆盖全部到期节点")
        for node_id, result in actual.items():
            if expected[node_id].kind == FollowupNodeKind.USER_TIME and result.outcome != FollowupNodeOutcomeV2.CONTACT:
                raise ValueError("未覆盖的 user_time 节点必须联系")
        if isinstance(context, FollowupCheckContextV3) and any(
            node.kind == FollowupNodeKind.USER_TIME for node in context.due_checkpoints
        ):
            required = {fact.event_id for fact in context.external_facts if fact.visible}
            if not required.issubset(self.evidence_refs):
                raise ValueError("约定汇报必须引用已知的最新外部事实")
            if not self.message or any(mark in self.message for mark in ("?", "？")):
                raise ValueError("有外部依据的约定汇报不能重复询问")
            if not required and not any(word in self.message for word in ("未核实", "无法核实", "冲突")):
                raise ValueError("依据不可用时必须明确未核实或存在冲突")
        explicit_contacts = [
            node for node in context.arrangement.checkpoints
            if node.kind == FollowupNodeKind.USER_TIME and node.basis_ref.startswith("next-contact:")
        ]
        if explicit_contacts and context.now < min(node.at for node in explicit_contacts):
            if any(
                result.outcome == FollowupNodeOutcomeV2.CONTACT
                and expected[result.node_id].kind in (FollowupNodeKind.PROGRESS, FollowupNodeKind.REVIEW)
                for result in self.node_results
            ):
                raise ValueError("明确联系时间前不得重复联系进展")
        if self.next_plan is not None:
            if self.next_plan.at < context.now + timedelta(seconds=60):
                raise ValueError("next_plan.at 必须至少晚于快照 now 60 秒")
            from .followup_rules import followup_next_plan_basis_ids, normalize_progress_basis_ref
            progress_ids = {progress.id for progress in context.recent_progress}
            if context.progress is not None:
                progress_ids.add(context.progress.id)
            if context.arrangement.review_basis:
                review_id = context.arrangement.review_basis.removeprefix("progress:")
                if ":" not in review_id:
                    progress_ids.add(review_id)
            plan_basis = normalize_progress_basis_ref(self.next_plan.basis_ref, progress_ids)
            allowed_bases = {normalize_progress_basis_ref(value, progress_ids)
                for value in followup_next_plan_basis_ids(context)}
            if plan_basis not in allowed_bases:
                raise ValueError("next_plan.basis_ref 不在当前检查快照的允许依据中")
            contacted_bases = {
                normalize_progress_basis_ref(expected[node_id].basis_ref, progress_ids)
                for node_id, result in actual.items()
                if result.outcome == FollowupNodeOutcomeV2.CONTACT
            }
            if plan_basis in contacted_bases:
                raise ValueError("联系后不得为同一依据安排再次审视")
            deadline_bases = {
                node.basis_ref for node in (*context.due_checkpoints, *context.arrangement.checkpoints)
                if node.kind in (FollowupNodeKind.DEADLINE_RISK, FollowupNodeKind.DEADLINE_RESULT)
            }
            if explicit_contacts and self.next_plan.at < min(node.at for node in explicit_contacts) and self.next_plan.basis_ref not in deadline_bases:
                raise ValueError("next_plan 不得早于明确联系时间重复安排进展询问")
        return self

@dataclass(frozen=True)
class FollowupCheckAttempt:
    """检查运行的一次技术尝试记录。"""

    attempt: int
    run_id: str
    outcome: Literal["running", "completed", "failed", "cancelled"]
    error_code: str | None = None


@dataclass(frozen=True)
class FollowupCheck:
    """一次检查的持久化业务状态与冻结输入索引。"""

    id: str
    task_id: str
    node_id: str
    due_node_ids: tuple[str, ...]
    scheduled_at: datetime
    task_version: int
    followup_version: int
    progress_sequence: int
    state: FollowupCheckState
    attempt: int
    run_id: str | None
    input: FollowupCheckContext | None
    request: dict[str, JSONValue] | None
    attempts: tuple[FollowupCheckAttempt, ...]
    decision: FollowupDecision | FollowupDecisionV2 | None
    notification_id: int | None
    retry_at: datetime | None
    error_code: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class FollowupDetail:
    task: FollowupTaskSnapshot
    progress: FollowupProgress | None
    arrangement: FollowupArrangementSnapshot | None
    recent_contacts: tuple[FollowupContactSnapshot, ...]
    recent_error: tuple[str, str] | None


@dataclass(frozen=True)
class FollowupSkip:
    reason: Literal["not_due", "already_running", "inactive", "not_found", "covered", "stale", "awaiting_evidence"]
    due_at: datetime | None = None


@dataclass(frozen=True)
class AppliedFollowupCheck:
    check: FollowupCheck
    notification_id: int | None
    consumed_node_ids: tuple[str, ...]
