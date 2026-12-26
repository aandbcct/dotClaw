"""事务持续跟进的确定性节点规则。"""

from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from .followup_models import FollowupCheckpoint, FollowupCheckContext, FollowupNodeKind, FollowupContactPreferenceSnapshot
from .models import PersonalTask


def _windowed(value: datetime, timezone: ZoneInfo, preferences: FollowupContactPreferenceSnapshot) -> datetime:
    local = value.astimezone(timezone)
    start_h, start_m = map(int, preferences.window_start.split(":"))
    end_h, end_m = map(int, preferences.window_end.split(":"))
    start, end = time(start_h, start_m), time(end_h, end_m)
    if local.timetz().replace(tzinfo=None) < start:
        return datetime.combine(local.date(), start, timezone).astimezone(UTC)
    if local.timetz().replace(tzinfo=None) >= end:
        return datetime.combine(local.date() + timedelta(days=1), start, timezone).astimezone(UTC)
    return value.astimezone(UTC)


def make_checkpoint(kind: FollowupNodeKind, at: datetime, purpose: str, basis_ref: str, explicit_time: bool) -> FollowupCheckpoint:
    return FollowupCheckpoint(str(uuid4()), kind, at.astimezone(UTC), purpose, basis_ref, explicit_time)


def last_event_day(task: PersonalTask, timezone: ZoneInfo) -> date:
    """结束不包含在占用内，零点结束仍属于前一日。"""
    end = task.planning.end_time
    if end is not None:
        if isinstance(end.value, datetime):
            return (end.value - timedelta(microseconds=1)).astimezone(timezone).date()
        return end.value - timedelta(days=1)
    start = task.planning.event_time.value
    return start.astimezone(timezone).date() if isinstance(start, datetime) else start


def task_checkpoints(task: PersonalTask, *, now: datetime, timezone: ZoneInfo,
                     preferences: FollowupContactPreferenceSnapshot) -> tuple[FollowupCheckpoint, ...]:
    nodes: list[FollowupCheckpoint] = []
    plan = task.planning.scheduled_time or task.planning.event_time
    if plan is not None:
        if isinstance(plan.value, datetime):
            at = plan.value + timedelta(hours=1)
        else:
            at = datetime.combine(plan.value, time.fromisoformat(preferences.window_end), timezone) - timedelta(hours=1)
        end = task.planning.end_time
        if end is not None:
            until = end.value if isinstance(end.value, datetime) else datetime.combine(end.value, time.min, timezone)
            at = max(at.astimezone(UTC), until.astimezone(UTC))
        at = _windowed(at, timezone, preferences)
        basis_kind = "scheduled" if task.planning.scheduled_time else "event"
        nodes.append(make_checkpoint(FollowupNodeKind.PLANNED_RESULT, at, "确认计划处理结果", f"task:{task.id}:{basis_kind}:{plan.value.isoformat()}", False))
    if task.deadline is not None:
        if task.deadline.kind == "date":
            due = datetime.combine(task.deadline.value + timedelta(days=1), time.min, timezone)
            basis = task.deadline.value.isoformat()
        else:
            due = task.deadline.value.astimezone(timezone)
            basis = task.deadline.value.isoformat()
        if due <= now.astimezone(timezone):
            nodes.append(make_checkpoint(FollowupNodeKind.DEADLINE_RESULT, now, "确认事务是否完成", f"task:{task.id}:deadline:{basis}", False))
        else:
            risk = due - timedelta(hours=24)
            risk_at = max(risk, now.astimezone(timezone))
            nodes.append(make_checkpoint(FollowupNodeKind.DEADLINE_RISK, _windowed(risk_at, timezone, preferences), "提示截止风险", f"task:{task.id}:deadline:{basis}", False))
            nodes.append(make_checkpoint(FollowupNodeKind.DEADLINE_RESULT, due, "确认截止结果", f"task:{task.id}:deadline:{basis}", False))
    return tuple(sorted(nodes, key=lambda node: (node.at, node.id)))


def recompute_next(nodes: tuple[FollowupCheckpoint, ...]) -> datetime | None:
    return min((node.at for node in nodes), default=None)


def earliest_contact_at(
    now: datetime,
    *,
    timezone: ZoneInfo,
    preferences: FollowupContactPreferenceSnapshot,
    contact_after: datetime | None,
    last_contact: datetime | None,
    min_contact_interval_minutes: int | None,
    explicit_user_time_due: bool,
) -> datetime:
    """计算当前最早可联系时刻；明确 user_time 仅覆盖默认时段。"""
    allowed_at = now.astimezone(UTC)
    if contact_after is not None:
        allowed_at = max(allowed_at, contact_after.astimezone(UTC))
    if last_contact is not None and min_contact_interval_minutes is not None:
        allowed_at = max(allowed_at, last_contact.astimezone(UTC) + timedelta(minutes=min_contact_interval_minutes))
    if explicit_user_time_due:
        return allowed_at
    return _windowed(allowed_at, timezone, preferences)


def followup_evidence_ids(context: FollowupCheckContext) -> set[str]:
    """返回模型可引用的冻结依据标识白名单。"""
    from .followup_models import FollowupCheckContextV3
    values = {context.check_id, context.task.id}
    if isinstance(context, FollowupCheckContextV3):
        values.update(fact.event_id for fact in context.external_facts if fact.visible and fact.event_id)
    values.update(value for value in (context.arrangement.discovery_basis, context.arrangement.review_basis) if value is not None)
    for node in (*context.due_checkpoints, *context.arrangement.checkpoints):
        values.update((node.id, node.basis_ref))
    progress_records = (*context.recent_progress, *((context.progress,) if context.progress else ()))
    for progress in progress_records:
        values.update((progress.id, f"progress:{progress.id}"))
        for value in (progress.source.session_id, progress.source.input_message_id, progress.source.run_id, progress.source.request_id):
            if value is not None:
                values.add(value)
    for contact in context.recent_contacts:
        values.add(str(contact.notification_id))
        values.update(basis_ref for _, basis_ref in contact.contact_keys)
    for coverage in context.reminder_coverage:
        values.update((coverage.reminder_id, coverage.occurrence_id, coverage.task_id))
    return values


def followup_next_plan_basis_ids(context: FollowupCheckContext) -> set[str]:
    """返回可用于新审视安排的当前事实依据。"""
    values = {context.arrangement.discovery_basis, context.arrangement.review_basis}
    values.update(
        node.basis_ref
        for node in (*context.due_checkpoints, *context.arrangement.checkpoints)
        if node.kind in (
            FollowupNodeKind.REVIEW,
            FollowupNodeKind.PLANNED_RESULT,
            FollowupNodeKind.DEADLINE_RISK,
            FollowupNodeKind.DEADLINE_RESULT,
        )
    )
    progress = context.progress
    if progress is not None:
        values.update((progress.id, f"progress:{progress.id}"))
    return {value for value in values if value is not None}


def event_basis_ref(task_id: str, event_time_kind: str, event_time: str | date | datetime) -> str:
    """构造带规范化事件时间的联系依据键。"""
    if event_time_kind not in ("date", "datetime"):
        raise ValueError("事件时间类型无效")
    if event_time_kind == "date":
        normalized = date.fromisoformat(event_time) if isinstance(event_time, str) else event_time
        if not isinstance(normalized, date) or isinstance(normalized, datetime):
            raise ValueError("事件日期类型无效")
        value = normalized.isoformat()
    else:
        value = datetime.fromisoformat(event_time.replace("Z", "+00:00")) if isinstance(event_time, str) else event_time
        if not isinstance(value, datetime):
            raise ValueError("事件时刻类型无效")
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("事件时刻必须带时区")
        value = value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return f"event:{task_id}:{event_time_kind}:{value}"


def normalize_event_contact_key(kind: str, basis_ref: str, task_id: str) -> tuple[str, str]:
    """将同一事件的 planned_result 和 review 联系键归一化。"""
    canonical = _canonical_event_basis(basis_ref, task_id)
    if canonical is not None and kind in (FollowupNodeKind.PLANNED_RESULT.value, FollowupNodeKind.REVIEW.value):
        return FollowupNodeKind.REVIEW.value, canonical
    return kind, basis_ref


def normalize_progress_basis_ref(basis_ref: str, progress_ids: set[str]) -> str:
    """统一当前快照中同一进展的裸 ID 与带前缀 ID。"""
    if basis_ref.startswith("progress:"):
        progress_id = basis_ref.removeprefix("progress:")
        if progress_id in progress_ids:
            return f"progress:{progress_id}"
    if basis_ref in progress_ids:
        return f"progress:{basis_ref}"
    return basis_ref


def normalize_followup_contact_key(kind: str, basis_ref: str, task_id: str, progress_ids: set[str]) -> tuple[str, str]:
    """将已知进展依据和旧事件依据映射为稳定联系键。"""
    normalized_kind, normalized_basis = normalize_event_contact_key(kind, basis_ref, task_id)
    progress_basis = normalize_progress_basis_ref(normalized_basis, progress_ids)
    if progress_basis != normalized_basis or progress_basis.startswith("progress:"):
        return FollowupNodeKind.REVIEW.value, progress_basis
    return normalized_kind, normalized_basis


def _canonical_event_basis(basis_ref: str, task_id: str) -> str | None:
    prefix = f"event:{task_id}:"
    if basis_ref.startswith(prefix):
        kind, separator, value = basis_ref[len(prefix):].partition(":")
        if not separator or kind not in ("date", "datetime"):
            return None
    else:
        prefix = f"task:{task_id}:event:"
        if not basis_ref.startswith(prefix):
            return None
        value = basis_ref[len(prefix):]
        kind = "datetime" if "T" in value else "date"
    try:
        return event_basis_ref(task_id, kind, value)
    except ValueError:
        return None
