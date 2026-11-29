"""事务持续跟进的确定性节点规则。"""

from datetime import UTC, datetime, time, timedelta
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


def task_checkpoints(task: PersonalTask, *, now: datetime, timezone: ZoneInfo,
                     preferences: FollowupContactPreferenceSnapshot) -> tuple[FollowupCheckpoint, ...]:
    nodes: list[FollowupCheckpoint] = []
    plan = task.planning.scheduled_time or task.planning.event_time
    if plan is not None:
        plan_at = datetime.combine(plan.value, time(17), timezone) if plan.kind == "date" else plan.value.astimezone(timezone)
        at = plan_at + timedelta(hours=1) if plan.kind == "datetime" else datetime.combine(plan_at.date(), time(int(preferences.window_end[:2]), int(preferences.window_end[3:])), timezone) - timedelta(hours=1)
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


def followup_evidence_ids(context: FollowupCheckContext) -> set[str]:
    """返回模型可引用的冻结依据标识白名单。"""
    values = {context.check_id, context.task.id}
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
