"""后台任务领域值对象。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum


class JobLifecycle(StrEnum):
    ACTIVE = "active"
    STOPPED = "stopped"
    FINISHED = "finished"
    EXPIRED = "expired"
    ARCHIVED = "archived"


class ScheduleKind(StrEnum):
    IMMEDIATE = "immediate"
    AT = "at"
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    YEARLY = "yearly"


class Continuity(StrEnum):
    INDEPENDENT = "independent"
    CONTINUE = "continue"


class NotificationMode(StrEnum):
    EACH = "each"
    SILENT = "silent"


class ResultCompletion(StrEnum):
    COMPLETED = "completed"
    PARTIAL = "partial"
    BLOCKED = "blocked"


class SourceEntry(StrEnum):
    WORKBENCH = "workbench"
    ASSISTANT = "assistant"
    WEB = "web"


class InputRefKind(StrEnum):
    URL = "url"
    FILE = "file"
    ARTIFACT = "artifact"


class TriggerKind(StrEnum):
    IMMEDIATE = "immediate"
    SCHEDULED = "scheduled"
    CATCHUP = "catchup"
    COALESCED = "coalesced"


class ExecutionState(StrEnum):
    QUEUED = "queued"
    PREPARING = "preparing"
    DISPATCHED = "dispatched"
    SETTLED = "settled"


class ExecutionOutcome(StrEnum):
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    INTERRUPTED = "interrupted"
    SUPERSEDED = "superseded"
    NEEDS_ATTENTION = "needs_attention"


class StopReason(StrEnum):
    USER = "user"
    EXPIRED = "expired"
    TIMEOUT = "timeout"
    HOST_SHUTDOWN = "host_shutdown"


class CancelStatus(StrEnum):
    REQUESTED = "requested"
    ALREADY_TERMINAL = "already_terminal"


@dataclass(frozen=True)
class ImmediateSchedule:
    kind: ScheduleKind = ScheduleKind.IMMEDIATE


@dataclass(frozen=True)
class AtSchedule:
    at: datetime
    kind: ScheduleKind = ScheduleKind.AT


@dataclass(frozen=True)
class DailySchedule:
    local_time: str
    timezone: str
    kind: ScheduleKind = ScheduleKind.DAILY


@dataclass(frozen=True)
class WeeklySchedule:
    local_time: str
    timezone: str
    weekdays: tuple[int, ...]
    kind: ScheduleKind = ScheduleKind.WEEKLY


@dataclass(frozen=True)
class MonthlySchedule:
    local_time: str
    timezone: str
    day: int
    kind: ScheduleKind = ScheduleKind.MONTHLY


@dataclass(frozen=True)
class YearlySchedule:
    local_time: str
    timezone: str
    month: int
    day: int
    kind: ScheduleKind = ScheduleKind.YEARLY


Schedule = ImmediateSchedule | AtSchedule | DailySchedule | WeeklySchedule | MonthlySchedule | YearlySchedule


def schedule_to_dict(schedule: Schedule) -> dict:
    if isinstance(schedule, ImmediateSchedule):
        return {"kind": schedule.kind.value}
    if isinstance(schedule, AtSchedule):
        return {"kind": schedule.kind.value, "at": schedule.at.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")}
    if isinstance(schedule, DailySchedule):
        return {"kind": schedule.kind.value, "local_time": schedule.local_time, "timezone": schedule.timezone}
    if isinstance(schedule, WeeklySchedule):
        return {"kind": schedule.kind.value, "local_time": schedule.local_time, "timezone": schedule.timezone, "weekdays": list(schedule.weekdays)}
    if isinstance(schedule, MonthlySchedule):
        return {"kind": schedule.kind.value, "local_time": schedule.local_time, "timezone": schedule.timezone, "day": schedule.day}
    return {"kind": schedule.kind.value, "local_time": schedule.local_time, "timezone": schedule.timezone, "month": schedule.month, "day": schedule.day}


def schedule_from_dict(value: dict) -> Schedule:
    kind = value.get("kind") if isinstance(value, dict) else None
    expected = {
        "immediate": {"kind"}, "at": {"kind", "at"}, "daily": {"kind", "local_time", "timezone"},
        "weekly": {"kind", "local_time", "timezone", "weekdays"},
        "monthly": {"kind", "local_time", "timezone", "day"},
        "yearly": {"kind", "local_time", "timezone", "month", "day"},
    }
    if kind not in expected or set(value) != expected[kind]:
        raise ValueError("安排存储字段无效")
    if kind == "immediate":
        return ImmediateSchedule()
    if kind == "at":
        at = value["at"]
        if not isinstance(at, str):
            raise ValueError("at 存储字段必须为字符串")
        parsed = datetime.fromisoformat(at.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("at 存储字段必须含时区")
        return AtSchedule(parsed.astimezone(UTC))
    if kind == "daily":
        return DailySchedule(value["local_time"], value["timezone"])
    if kind == "weekly":
        if not isinstance(value["weekdays"], list):
            raise ValueError("weekdays 存储字段必须为列表")
        return WeeklySchedule(value["local_time"], value["timezone"], tuple(value["weekdays"]))
    if kind == "monthly":
        return MonthlySchedule(value["local_time"], value["timezone"], value["day"])
    return YearlySchedule(value["local_time"], value["timezone"], value["month"], value["day"])


@dataclass(frozen=True)
class InputRef:
    kind: InputRefKind
    value: str
    label: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, InputRefKind) or not isinstance(self.value, str) or not self.value:
            raise ValueError("输入资料字段无效")
        if self.label is not None and (not isinstance(self.label, str) or len(self.label) > 200):
            raise ValueError("输入资料标签无效")


@dataclass(frozen=True)
class SourceRef:
    entry: SourceEntry
    session_id: str | None = None
    run_id: str | None = None
    call_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.entry, SourceEntry):
            raise ValueError("source.entry 必须是 SourceEntry")
        if any(value is not None and (not isinstance(value, str) or not value) for value in (self.session_id, self.run_id, self.call_id)):
            raise ValueError("来源引用必须是非空字符串或 null")
        if self.entry is SourceEntry.WEB and any(value is not None for value in (self.session_id, self.run_id, self.call_id)):
            raise ValueError("网页来源不能包含会话或运行引用")
        if (self.run_id is None) != (self.call_id is None):
            raise ValueError("run_id 和 call_id 必须同时存在")
        if self.entry is not SourceEntry.WEB and self.run_id is None:
            raise ValueError("工具来源必须绑定真实 run_id 和 call_id")


@dataclass(frozen=True)
class BackgroundJob:
    id: str
    version: int
    created_at: datetime
    updated_at: datetime
    title: str
    objective: str
    instructions: str
    expected_output: str
    constraints: tuple[str, ...]
    input_refs: tuple[InputRef, ...]
    source: SourceRef
    task_id: str | None
    schedule: Schedule
    valid_until: datetime | None
    occurrence_ttl_seconds: int | None
    continuity: Continuity
    context_epoch: int
    notification_mode: NotificationMode
    lifecycle: JobLifecycle
    next_fire_at: datetime | None
    blocked_execution_id: str | None = None


@dataclass(frozen=True)
class JobReceipt:
    id: str
    version: int
    lifecycle: JobLifecycle
    next_fire_at: datetime | None
    href: str


@dataclass(frozen=True)
class JobQuery:
    lifecycle: JobLifecycle | None = None
    task_id: str | None = None
    before_id: str | None = None
    limit: int = 30


@dataclass(frozen=True)
class JobPage:
    items: tuple[BackgroundJob, ...]
    next_before_id: str | None


@dataclass(frozen=True)
class ExecutionSummary:
    id: str
    state: ExecutionState
    outcome: ExecutionOutcome | None
    created_at: datetime


@dataclass(frozen=True)
class JobDetail:
    job: BackgroundJob
    latest_execution: ExecutionSummary | None
    task_title: str | None


@dataclass(frozen=True)
class BackgroundExecution:
    id: str
    job_id: str
    job_version: int
    context_epoch: int
    created_at: datetime
    updated_at: datetime
    trigger_kind: TriggerKind
    scheduled_first_at: datetime
    scheduled_last_at: datetime
    state: ExecutionState
    run_id: str
    request_json: str | None
    request_hash: str | None
    job_snapshot: dict | None
    previous_execution_id: str | None
    effective_deadline: datetime | None
    timeout_at: datetime | None
    started_at: datetime | None
    settled_at: datetime | None
    outcome: ExecutionOutcome | None
    stop_reason: StopReason | None
    result: ResultEnvelope | str | None
    error_code: str | None
    error_message: str | None
    cancel_requested_at: datetime | None


@dataclass(frozen=True)
class ExecutionDetail:
    id: str
    job_id: str
    job_version: int
    context_epoch: int
    created_at: datetime
    updated_at: datetime
    trigger_kind: TriggerKind
    scheduled_first_at: datetime
    scheduled_last_at: datetime
    state: ExecutionState
    run_id: str
    previous_execution_id: str | None
    effective_deadline: datetime | None
    timeout_at: datetime | None
    started_at: datetime | None
    settled_at: datetime | None
    outcome: ExecutionOutcome | None
    stop_reason: StopReason | None
    result: ResultEnvelope | str | None
    error_code: str | None
    error_message: str | None
    cancel_requested_at: datetime | None
    artifacts: tuple[BackgroundArtifact, ...] = ()


@dataclass(frozen=True)
class ExecutionPage:
    items: tuple[ExecutionDetail, ...]
    next_before_id: str | None


@dataclass(frozen=True)
class BackgroundArtifact:
    id: str
    execution_id: str
    relative_path: str
    display_name: str
    mime_type: str
    size_bytes: int
    sha256: str
    created_at: datetime


@dataclass(frozen=True)
class ResultEnvelope:
    completion: ResultCompletion
    answer: str
    completed_items: tuple[str, ...]
    remaining_items: tuple[str, ...]
    conclusions: tuple[str, ...]
    artifact_ids: tuple[str, ...]
    made_progress: bool
    schema_version: int = 1


@dataclass(frozen=True)
class CancelExecutionReceipt:
    execution_id: str
    run_id: str
    status: CancelStatus
    outcome: ExecutionOutcome | None = None


class BackgroundConflict(Exception):
    """幂等键冲突或版本冲突。"""


class BackgroundNotFound(Exception):
    """任务或执行记录不存在。"""


class BackgroundInvalidTransition(Exception):
    """当前状态不允许该业务操作。"""
