"""日程待决的展示、版本和成功回执。仅复用助理请求与操作账本。"""

from datetime import datetime
from hashlib import sha256
import json
import sqlite3
from uuid import NAMESPACE_URL, uuid5

from ..personal_tasks.calendar_models import CalendarCheck, CalendarReceipt, CalendarReview, CalendarSnapshot, Decision
from ..personal_tasks.calendar_store import release_report
from ..personal_tasks.models import InvalidPersonalTaskInput, PersonalTask
from ..personal_tasks.repository import PersonalTaskVersionConflict
from .calendar_inputs import CalendarSubmission
from .calendar_planning import PreparedCalendar
from .models import (
    AssistantInputRef, AssistantOperationResult, AssistantProposal, AssistantProposalItem, AssistantProposalValues,
    AssistantRequest, AssistantRequestPayload, CalendarReviewState,
    CalendarWriteGuard, RequestBatchIntent, RequestCreateIntent, RequestFollowupIntent, RequestStatusIntent, RequestUpdateIntent,
    TaskPlanningInput, TaskStatusAction, TaskUpdateAction, TaskPatch,
)
from .sqlite_repository import AssistantRequestConflict, SqliteAssistantRepository


class CalendarFailure(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def allocated(operation_key: str, count: int) -> list[str]:
    return [str(uuid5(NAMESPACE_URL, f"dotclaw:calendar:{operation_key}:{index}")) for index in range(count)]


def check_size(payload: AssistantRequestPayload, refs: list[AssistantInputRef]) -> None:
    if len(refs) > 20 or len(payload.model_dump_json(exclude_unset=True).encode("utf-8")) > 16 * 1024:
        raise CalendarFailure("review_too_large", "完整待决超过 16 KiB 或 20 条来源，请缩小范围后重试")


def merge_refs(refs: list[AssistantInputRef], current: AssistantInputRef | None) -> list[AssistantInputRef]:
    if current and not any((r.run_id, r.message_id) == (current.run_id, current.message_id) for r in refs):
        return [*refs, current]
    return refs


def display(request: AssistantRequest, *, too_large: bool = False) -> CalendarReview:
    state = request.payload.calendar_review
    check = state.check
    decisions: list[Decision] = []
    risks = [*check.risks, *check.violations, *state.unplaced]
    if state.change_origin == "reported":
        risks.append("已报告改期，仍按原安排和原提醒执行，待明确处理")
    if state.reason == "rejected":
        risks.append("本次审批已拒绝或取消，需重新准备")
    if too_large:
        risks.insert(0, "刷新后完整待决超过 16 KiB。这里只列原记录，请缩小范围重试或明确放弃")
    elif not check.violations and not state.unplaced and state.reason != "rejected":
        if check.conflicts:
            decisions.append("accept_overlap")
        elif check.risks:
            decisions.append("accept_risk")
        else:
            decisions.append("accept_change")
    reselect = None
    if (state.origin == "web" and not too_large and not state.undo_of
            and state.reason in ("conflict", "uncertain") and len(check.changes) == 1 and check.changes[0].after):
        intent = request.payload.intent_args
        if isinstance(intent, RequestFollowupIntent):
            start = intent.feedback.scheduled_time
        else:
            planning = (intent.planning if isinstance(intent, RequestCreateIntent) else
                        intent.patch.planning if isinstance(intent, RequestUpdateIntent) else None)
            start = (planning.event_time or planning.scheduled_time) if planning else None
        if start and start.kind == "datetime":
            reselect = state.operation
    decisions.append("abandon")
    review = CalendarReview(request_id=request.id, version=request.version, display_digest="", origin=state.origin,
                            timezone=check.timezone,
                            run_id=state.run_id, summary=request.summary, changes=check.changes,
                            conflicts=check.conflicts, risks=risks, impacts=check.impacts,
                            alternatives=[] if too_large else check.alternatives, decisions=decisions, reselect=reselect)
    canonical = json.dumps(review.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return review.model_copy(update={"display_digest": sha256(canonical.encode()).hexdigest()})


def presented_at(db: sqlite3.Connection, review: CalendarReview) -> datetime:
    row = db.execute("""SELECT created_at FROM assistant_operations WHERE origin='web' AND assistant_id='personal'
        AND tool_name='web.calendar.presented' AND json_extract(result_json,'$.data.request_id')=?
        AND json_extract(result_json,'$.data.version')=? AND json_extract(result_json,'$.data.display_digest')=?
        AND json_extract(result_json,'$.data.presented')=1 ORDER BY created_at LIMIT 1""",
        (review.request_id, review.version, review.display_digest)).fetchone()
    if row is None:
        raise CalendarFailure("review_not_presented", "请先展示这版完整的安排、冲突与影响，再作选择")
    return datetime.fromisoformat(row[0])


def require_independent(db: sqlite3.Connection, *, task_id: str | None = None, title: str | None = None,
                        current: str | None = None) -> None:
    """不能将待审的计划、重排或整组撤销拆开或另组后直接执行。"""
    found = db.execute("""SELECT 1 FROM assistant_requests r,
            json_each(r.payload_json,'$.calendar_review.check.changes') c
        WHERE r.assistant_id='personal' AND r.status IN ('awaiting_input','awaiting_confirmation')
          AND r.id IS NOT ? AND json_extract(r.payload_json,'$.calendar_review.origin')='tool'
          AND (json_extract(r.payload_json,'$.calendar_review.operation') IN ('plans.apply','batch.apply')
               OR json_extract(r.payload_json,'$.calendar_review.reason')='replan')
          AND (json_extract(c.value,'$.task_id')=? OR (r.kind='create_task' AND json_extract(c.value,'$.title')=?))
        LIMIT 1""", (current, task_id, title)).fetchone()
    if found:
        raise AssistantRequestConflict("该事项已有待审方案，请接受、修订或放弃原方案后再办理")


def load_review(db: sqlite3.Connection, request_id: str, origin: str | None,
                version: int | None = None, *, associated: bool = False) -> AssistantRequest:
    row = db.execute("SELECT * FROM assistant_requests WHERE assistant_id='personal' AND id=?", (request_id,)).fetchone()
    if not row:
        raise CalendarFailure("not_found", "日程待决不存在")
    request = SqliteAssistantRepository._request(row)
    state = request.payload.calendar_review
    if associated and request.payload.planning_stage:
        raise InvalidPersonalTaskInput("单项更新不要传规划 request_id，请单独更新事件，规划用 plans.save")
    if (associated and not state and request.status == "awaiting_input" and request.version == version
            and not request.payload.planning_stage and request.kind != "batch"):
        return request
    if not state or (origin and state.origin != origin):
        raise CalendarFailure("forbidden", "请从原入口办理")
    if request.status not in ("awaiting_input", "awaiting_confirmation") or (
            version is not None and version != request.version):
        raise AssistantRequestConflict("该版本已变更或已处理")
    return request


def same_basis(before: CalendarCheck, after: CalendarCheck) -> bool:
    # 备选可能随当前时间变化，接受的对象仅限原安排、关联依据及列出的全部冲突。
    return all(getattr(before, field) == getattr(after, field)
               for field in ("changes", "conflicts", "risks", "violations", "versions", "source_versions", "linked_versions", "timezone"))


async def batch_proposal(assistant, tasks, prepared: PreparedCalendar,
                    submission: CalendarSubmission) -> AssistantProposal:
    intent = prepared.intent
    items = []
    for command, target in zip(intent.items, prepared.targets, strict=True):
        original = assistant._task_ref(await tasks.get(target.id))
        before = AssistantProposalValues(status=original.status, version=original.version)
        after = AssistantProposalValues(status=target.status.value, version=target.version)
        if isinstance(command, TaskUpdateAction):
            before.planning = original.planning
            after.planning = command.patch.planning
        items.append(AssistantProposalItem(target=original, before=before, after=after, command=command))
    return AssistantProposal(mode="calendar", summary=intent.summary, items=items,
        constraints=submission.constraints, locked=prepared.locked, undo_of=submission.undo_of)


def save_review(db: sqlite3.Connection, repository: SqliteAssistantRepository, prepared: PreparedCalendar,
                state: CalendarReviewState, now: datetime, *, existing: AssistantRequest | None,
                current: AssistantInputRef | None, summary: str | None = None,
                replace_kind: bool = False, proposal: AssistantProposal | None = None,
                event_ids: list[str] | None = None) -> AssistantRequest:
    intent = prepared.intent
    refs = merge_refs(existing.source_refs if existing else [], current)
    previous = existing if existing and not replace_kind else None
    if replace_kind:
        retire(db, repository, existing, now)
        state = state.model_copy(update={"previous_id": existing.id})
    if proposal and previous and previous.status == "awaiting_confirmation":
        # 旧提案先失效，再按原仓储允许的路径生成新提案。两步均在同一保存点内。
        previous = clear_proposal(db, repository, previous, now)
    if event_ids is not None or not previous:
        payload = AssistantRequestPayload(intent_args=intent, missing_fields=[], candidate_task_ids=event_ids or [],
            selected_task_ids=event_ids or [], temporal_values=[], calendar_review=state,
            planning_stage="proposed" if event_ids is not None else None)
    else:
        payload = previous.payload.model_copy(update={"intent_args": intent, "calendar_review": state})
    if isinstance(intent, RequestBatchIntent):
        payload = payload.model_copy(update={"selected_task_ids": [command.task_id for command in intent.items]})
    check_size(payload, refs)
    if summary is None:
        summary = "、".join(t.title for t in prepared.targets)
        if len(summary) > 200:
            summary = f"{len(prepared.targets)} 项日程变更"
    request = AssistantRequest(id=previous.id if previous else allocated(state.operation_key + ":review", 1)[0],
        assistant_id="personal", kind=intent.action, summary=summary,
        status="awaiting_confirmation" if proposal else "awaiting_input",
        proposal=proposal, proposal_hash=state.group_digest if proposal else None,
        proposal_run_id=state.run_id if proposal else None,
        payload=payload, source_refs=refs, result_refs=previous.result_refs if previous else [],
        version=previous.version + 1 if previous else 1, created_at=previous.created_at if previous else now,
        updated_at=now)
    if state.change_origin == "reported":
        release_report(db, intent.task_id, now, keep=request.id)
    return repository._save_request_sync(request, previous.version if previous else None, db)


def clear_proposal(db: sqlite3.Connection, repo: SqliteAssistantRepository, request: AssistantRequest,
                   now: datetime, *, rejected: bool = False) -> AssistantRequest:
    state = request.payload.calendar_review
    changes = {"direct": False, "group_digest": None}
    if rejected:
        changes["reason"] = "rejected"
    payload = request.payload.model_copy(update={"calendar_review": state.model_copy(update=changes)})
    revised = request.model_copy(update={
        "status": "awaiting_input", "payload": payload, "version": request.version + 1, "updated_at": now,
        "proposal": None, "proposal_hash": None, "proposal_run_id": None,
    })
    check_size(payload, request.source_refs)
    return repo._save_request_sync(revised, request.version, db)


def retire(db: sqlite3.Connection, repo: SqliteAssistantRepository, request: AssistantRequest, now: datetime,
           targets: list[PersonalTask] | None = None, current: AssistantInputRef | None = None) -> None:
    refs = request.source_refs if targets is None else merge_refs(request.source_refs, current)
    if targets is not None:
        check_size(request.payload, refs)
    done = request.model_copy(update={
        "status": "resolved" if targets is not None else "abandoned", "version": request.version + 1,
        "updated_at": now, "source_refs": refs, "proposal": None, "proposal_run_id": None, "proposal_hash": None,
        "result_refs": list(dict.fromkeys([*request.result_refs, *(t.id for t in targets or [])])),
    })
    repo._save_request_sync(done, request.version, db)


def _guard(db: sqlite3.Connection, task_id: str, original: TaskPlanningInput | None) -> CalendarWriteGuard:
    task = db.execute("SELECT version FROM personal_tasks WHERE id=?", (task_id,)).fetchone()
    if not task:
        raise PersonalTaskVersionConflict(task_id)
    reminders = dict(db.execute("SELECT id,version FROM task_reminders WHERE task_id=?", (task_id,)).fetchall())
    followup = db.execute("SELECT version FROM attentions WHERE kind='task_progress' AND task_id=?", (task_id,)).fetchone()
    seq = db.execute("SELECT coalesce(max(sequence),0) FROM task_progress WHERE task_id=?", (task_id,)).fetchone()[0]
    return CalendarWriteGuard(task_id=task_id, version=task[0], original_planning=original,
                              reminder_versions=reminders, followup_version=followup[0] if followup else None,
                              progress_sequence=seq)


def record_receipt(db: sqlite3.Connection, result: AssistantOperationResult, snapshot: CalendarSnapshot,
                   prepared: PreparedCalendar, operation_key: str, undo: bool) -> AssistantOperationResult:
    original = {item.id: item for item in snapshot.tasks}
    guards = []
    reversible = not undo and prepared.intent.action in ("create_task", "update_task", "batch")
    for task in prepared.targets:
        before = original.get(task.id)
        if before and (before.status != task.status or before.planning == task.planning):
            reversible = False
        guards.append(_guard(db, task.id, TaskPlanningInput.from_domain(before.planning) if before else None))
    receipt_id = str(uuid5(NAMESPACE_URL, f"dotclaw:calendar-receipt:{operation_key}"))
    summary = "已保存" + "、".join(f"“{t.title}”" for t in prepared.targets)
    receipt = CalendarReceipt(operation=result.operation, receipt_id=receipt_id, summary=summary,
                              timezone=snapshot.timezone.key,
                              impacts=prepared.check.impacts,
                              changes=prepared.check.changes, can_undo=reversible)
    return result.model_copy(update={"receipt_id": receipt_id, "calendar_receipt": receipt,
        "calendar_guards": guards, "impacts": prepared.check.impacts})


def _unchanged(db: sqlite3.Connection, result: AssistantOperationResult) -> bool:
    try:
        return all(_guard(db, g.task_id, g.original_planning) == g for g in result.calendar_guards)
    except PersonalTaskVersionConflict:
        return False


def receipts(db: sqlite3.Connection, origin: str, receipt_id: str | None) -> list[CalendarReceipt]:
    sql = """SELECT * FROM assistant_operations WHERE assistant_id='personal' AND origin=?
        AND json_extract(result_json,'$.receipt_id') IS NOT NULL"""
    args = [origin]
    if receipt_id:
        sql += " AND json_extract(result_json,'$.receipt_id')=?"
        args.append(receipt_id)
    values = []
    for row in db.execute(sql + " ORDER BY created_at DESC,rowid DESC LIMIT 20", args):
        result = SqliteAssistantRepository._operation(row).result
        receipt = result.calendar_receipt
        values.append(receipt.model_copy(update={"can_undo": receipt.can_undo and _unchanged(db, result)}))
    if receipt_id and not values:
        raise CalendarFailure("not_found", "当前入口没有该成功回执")
    return values


def inverse(db: sqlite3.Connection, origin: str, receipt_id: str) -> CalendarSubmission:
    row = db.execute("""SELECT * FROM assistant_operations WHERE assistant_id='personal' AND origin=?
        AND json_extract(result_json,'$.receipt_id')=?""", (origin, receipt_id)).fetchone()
    if not row:
        raise CalendarFailure("not_found", "当前入口没有该成功回执")
    result = SqliteAssistantRepository._operation(row).result
    if not result.calendar_receipt.can_undo:
        raise CalendarFailure("invalid_arguments", "原操作不支持撤销")
    if not _unchanged(db, result):
        raise CalendarFailure("version_conflict", "事务、提醒或跟进已有变化，不能覆盖后续修改")
    actions = []
    for guard in result.calendar_guards:
        if guard.original_planning is None:
            actions.append(TaskStatusAction(action="change_status", task_id=guard.task_id,
                           expected_version=guard.version, status="cancelled"))
        else:
            actions.append(TaskUpdateAction(action="update_task", task_id=guard.task_id,
                           expected_version=guard.version, patch=TaskPatch(planning=guard.original_planning)))
    if len(actions) > 1:
        intent = RequestBatchIntent(action="batch", summary="整组撤销", items=actions)
    elif isinstance(actions[0], TaskStatusAction):
        intent = RequestStatusIntent.model_validate(actions[0].model_dump())
    else:
        intent = RequestUpdateIntent.model_validate(actions[0].model_dump(exclude_unset=True))
    return CalendarSubmission(intent=intent, undo_of=receipt_id, mode="preview" if len(actions) > 1 else "direct")
