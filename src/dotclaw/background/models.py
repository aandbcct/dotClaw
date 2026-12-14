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
    items: tuple[JobListItem, ...]
    next_before_id: str | None


@dataclass(frozen=True)
class ExecutionSummary:
    id: str
    state: ExecutionState
    outcome: ExecutionOutcome | None
    created_at: datetime


@dataclass(frozen=True)
class JobListItem(BackgroundJob):
    """列表中的任务定义与单次查询取得的最近执行摘要。"""

    latest_execution: ExecutionSummary | None = None


@dataclass(frozen=True)
class JobDetail:
    job: BackgroundJob
    latest_execution: ExecutionSummary | None
    task_title: str | None


@dataclass(frozen=True)
class BackgroundJobSnapshot:
    """领取时冻结的完整任务定义与关联事务标题。"""

    job: BackgroundJob
    task_title: str | None

    def to_dict(self) -> dict:
        job = self.job
        return {
            "schema_version": 1,
            "job": {
                "id": job.id,
                "version": job.version,
                "created_at": job.created_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                "updated_at": job.updated_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                "title": job.title,
                "objective": job.objective,
                "instructions": job.instructions,
                "expected_output": job.expected_output,
                "constraints": list(job.constraints),
                "input_refs": [{"kind": item.kind.value, "value": item.value, "label": item.label} for item in job.input_refs],
                "source": {"entry": job.source.entry.value, "session_id": job.source.session_id, "run_id": job.source.run_id, "call_id": job.source.call_id},
                "task_id": job.task_id,
                "schedule": schedule_to_dict(job.schedule),
                "valid_until": job.valid_until.isoformat(timespec="microseconds").replace("+00:00", "Z") if job.valid_until else None,
                "occurrence_ttl_seconds": job.occurrence_ttl_seconds,
                "continuity": job.continuity.value,
                "context_epoch": job.context_epoch,
                "notification_mode": job.notification_mode.value,
                "lifecycle": job.lifecycle.value,
                "next_fire_at": job.next_fire_at.isoformat(timespec="microseconds").replace("+00:00", "Z") if job.next_fire_at else None,
                "blocked_execution_id": job.blocked_execution_id,
            },
            "task_title": self.task_title,
        }

    @classmethod
    def from_dict(cls, value: dict) -> BackgroundJobSnapshot:
        expected = {"schema_version", "job", "task_title"}
        if not isinstance(value, dict) or set(value) != expected or type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise ValueError("后台任务快照容器字段无效")
        data = value["job"]
        job_keys = {"id", "version", "created_at", "updated_at", "title", "objective", "instructions", "expected_output", "constraints", "input_refs", "source", "task_id", "schedule", "valid_until", "occurrence_ttl_seconds", "continuity", "context_epoch", "notification_mode", "lifecycle", "next_fire_at", "blocked_execution_id"}
        if not isinstance(data, dict) or set(data) != job_keys:
            raise ValueError("后台任务快照字段无效")

        def required_string(name: str) -> str:
            item = data[name]
            if not isinstance(item, str):
                raise ValueError(f"后台任务快照 {name} 必须为字符串")
            return item

        def parse_time(name: str, *, nullable: bool = False) -> datetime | None:
            item = data[name]
            if item is None and nullable:
                return None
            if not isinstance(item, str):
                raise ValueError(f"后台任务快照 {name} 必须为时间字符串")
            parsed = datetime.fromisoformat(item.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError(f"后台任务快照 {name} 缺少时区")
            return parsed.astimezone(UTC)

        if type(data["version"]) is not int or data["version"] < 1 or type(data["context_epoch"]) is not int or data["context_epoch"] < 1:
            raise ValueError("后台任务快照版本字段无效")
        if not isinstance(data["constraints"], list) or len(data["constraints"]) > 32 or any(not isinstance(item, str) or len(item) > 2000 for item in data["constraints"]):
            raise ValueError("后台任务快照 constraints 无效")
        if not isinstance(data["input_refs"], list) or len(data["input_refs"]) > 64:
            raise ValueError("后台任务快照 input_refs 无效")
        refs = []
        for item in data["input_refs"]:
            if not isinstance(item, dict) or set(item) != {"kind", "value", "label"}:
                raise ValueError("后台任务快照 input_ref 字段无效")
            refs.append(InputRef(InputRefKind(item["kind"]), item["value"], item["label"]))
        source_data = data["source"]
        if not isinstance(source_data, dict) or set(source_data) != {"entry", "session_id", "run_id", "call_id"}:
            raise ValueError("后台任务快照 source 字段无效")
        for name, maximum in (("title", 200), ("objective", 4000), ("instructions", 32000), ("expected_output", 8000)):
            item = required_string(name)
            if len(item) > maximum or name != "expected_output" and not item:
                raise ValueError(f"后台任务快照 {name} 长度无效")
        task_id = data["task_id"]
        if task_id is not None and (not isinstance(task_id, str) or not task_id):
            raise ValueError("后台任务快照 task_id 无效")
        if value["task_title"] is not None and (not isinstance(value["task_title"], str) or len(value["task_title"]) > 200):
            raise ValueError("后台任务快照 task_title 无效")
        ttl = data["occurrence_ttl_seconds"]
        if ttl is not None and (type(ttl) is not int or ttl < 1):
            raise ValueError("后台任务快照 occurrence_ttl_seconds 无效")
        blocked = data["blocked_execution_id"]
        if blocked is not None and (not isinstance(blocked, str) or not blocked):
            raise ValueError("后台任务快照 blocked_execution_id 无效")
        if not required_string("id"):
            raise ValueError("后台任务快照 id 不能为空")
        return cls(BackgroundJob(
            required_string("id"), data["version"], parse_time("created_at"), parse_time("updated_at"),
            required_string("title"), required_string("objective"), required_string("instructions"), required_string("expected_output"),
            tuple(data["constraints"]), tuple(refs),
            SourceRef(SourceEntry(source_data["entry"]), source_data["session_id"], source_data["run_id"], source_data["call_id"]),
            task_id, schedule_from_dict(data["schedule"]), parse_time("valid_until", nullable=True), ttl,
            Continuity(data["continuity"]), data["context_epoch"], NotificationMode(data["notification_mode"]),
            JobLifecycle(data["lifecycle"]), parse_time("next_fire_at", nullable=True), blocked,
        ), value["task_title"])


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
    job_snapshot: BackgroundJobSnapshot | None
    previous_execution_id: str | None
    effective_deadline: datetime | None
    timeout_at: datetime | None
    started_at: datetime | None
    settled_at: datetime | None
    outcome: ExecutionOutcome | None
    stop_reason: StopReason | None
    result: ResultEnvelope | None
    error_code: str | None
    error_message: str | None
    cancel_requested_at: datetime | None
    approval_wait_started_at: datetime | None = None
    auto_resume_version: str | None = None


@dataclass(frozen=True)
class ExecutionControl:
    """由当前运行事实生成，完整预览仅供用户详情。"""

    action: str
    run_id: str
    target_version: str
    summary: str
    expires_at: datetime | None
    approval_id: str | None = None
    call_id: str | None = None
    target_path: str | None = None
    preview: str | None = None


@dataclass(frozen=True)
class ControlReceipt:
    request_id: str
    execution_id: str
    status: str
    reason: str | None = None


@dataclass(frozen=True)
class ControlRequest:
    """持久控制记录，运行归属与版本均由服务端核验。"""

    receipt: ControlReceipt
    run_id: str
    action: str
    approval_id: str | None
    target_version: str
    approved: bool | None
    payload_hash: str
    created_at: datetime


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
    result: ResultEnvelope | None
    error_code: str | None
    error_message: str | None
    cancel_requested_at: datetime | None
    artifacts: tuple[BackgroundArtifact, ...] = ()
    controls: tuple[ExecutionControl, ...] = ()
    control_reason: str | None = None
    last_control: ControlReceipt | None = None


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
