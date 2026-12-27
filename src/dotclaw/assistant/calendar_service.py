"""日程入口。个人事务、跟进、待决和回执共用原助理写事务。"""

import asyncio
from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
from datetime import UTC, datetime
import re
import sqlite3
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from ..personal_tasks.calendar import ACTIVE, find_slots, query_calendar
from ..personal_tasks.calendar_models import (
    CalendarCheck, CalendarPreferencesSet, CalendarQuery, CalendarReceipts, CalendarReview,
    CalendarSnapshot, Constraints,
)
from ..personal_tasks.calendar_store import collect_writes, get_preferences, read_snapshot, set_preferences
from ..personal_tasks.followup_models import FollowupSetInput, FollowupSource, FollowupSourceKind
from ..personal_tasks.models import PersonalTaskKind, TaskDeadline, validate_planning_time
from ..personal_tasks.service import PersonalTaskService
from ..tools.base import ToolExecutionContext
from .calendar_inputs import (
    CalendarCheckInput, CalendarPreferencesGet, CalendarPresentedInput, CalendarReceiptInput, CalendarReselection, CalendarResolveInput,
    CalendarSubmission,
)
from .calendar_planning import PreparedCalendar, check_proposal, combine_constraints, prepare
from .calendar_reviews import (
    CalendarFailure, allocated, batch_proposal, display, inverse, load_review, presented_at, receipts, record_receipt, retire,
    require_independent, same_basis, save_review,
)
from .calendar_text import creation_scope
from .models import (
    AssistantError, AssistantInputRef, AssistantOperationName, AssistantOperationResult, AssistantRequest,
    AssistantSourceRef, CalendarPresented, CalendarReviewState, FollowupDetailData, RequestBatchIntent, RequestCreateIntent,
    RequestFollowupIntent, RequestStatusIntent, RequestUpdateIntent, TaskStatusAction,
)
from .sqlite_repository import AssistantRequestConflict

if TYPE_CHECKING:
    from .service import AssistantService


@dataclass(frozen=True)
class CalendarCaller:
    key: str
    origin: Literal["web", "tool"]
    web_id: str | None = None
    context: ToolExecutionContext | None = None
    current: AssistantInputRef | None = None
    text: str | None = None

    @classmethod
    def web(cls, operation_id: str, *, feedback: bool = False) -> "CalendarCaller":
        namespace = "web-followup" if feedback else "web-calendar"
        return cls(f"{namespace}:{operation_id}", "web", web_id=operation_id)


def _submission(request: AssistantRequest) -> CalendarSubmission:
    state = request.payload.calendar_review
    return CalendarSubmission(intent=request.payload.intent_args, constraints=state.constraints,
                              source_quote=state.source_quote, change_origin=state.change_origin,
                              locked_task_ids=list(state.locked), undo_of=state.undo_of)


def _review_result(operation: AssistantOperationName, request: AssistantRequest,
                   code: str | None = None) -> AssistantOperationResult:
    review = display(request)
    messages = {
        "review_changed": "日程或依据已变化，请查看最新版本后再选择",
        "calendar_conflict": "日程存在重叠，原安排尚未更改",
        "calendar_uncertain": "该时段有待核实事项，原安排尚未更改",
    }
    return AssistantOperationResult(operation=operation, request_id=request.id, calendar_review=review,
        outcome="failed" if code else "succeeded",
        error=AssistantError(code=code, message=messages[code]) if code else None)


def _has_conflict(check: CalendarCheck) -> str | None:
    if check.conflicts:
        return "calendar_conflict"
    if check.risks:
        return "calendar_uncertain"
    return None


class CalendarService:
    """复用助理的幂等、事务和版本规则，不建立独立的日程存储。"""

    def __init__(self, assistant: "AssistantService"):
        self.assistant = assistant
        self.repo = assistant._repository
        self.zone = assistant._timezone

    def snapshot(self) -> CalendarSnapshot:
        with closing(self.repo._connect()) as db:
            db.execute("BEGIN")
            return read_snapshot(db, self.zone, self.assistant._clock())

    def _read(self, query, origin: str):
        with closing(self.repo._connect()) as db:
            db.execute("BEGIN")
            if isinstance(query, CalendarPreferencesGet):
                return get_preferences(db)
            if isinstance(query, CalendarReceiptInput):
                return CalendarReceipts(items=receipts(db, origin, query.receipt_id))
            snapshot = read_snapshot(db, self.zone, self.assistant._clock())
            if isinstance(query, CalendarQuery):
                return query_calendar(snapshot, query)
            if isinstance(query, Constraints):
                return find_slots(snapshot, query)
            return check_proposal(snapshot, query, db)

    async def read(self, query: CalendarQuery | Constraints | CalendarCheckInput | CalendarPreferencesGet |
                   CalendarReceiptInput, origin: str = "web"):
        return await asyncio.to_thread(self._read, query, origin)

    async def _execute(self, operation: AssistantOperationName, caller: CalendarCaller,
                       arguments: BaseModel, action) -> AssistantOperationResult:
        tool_name = "builtin.assistant." + operation if caller.context else "web." + operation
        async def execute(db, tasks, reminders, now):
            # 外层结果必须标识实际调用，否则执行器会把冲突详情包成通用错误。业务动作保留在回执内。
            result = await action(db, tasks, reminders, now)
            return result.model_copy(update={"operation": operation})

        return await self.assistant._execute_once(caller.key, tool_name, arguments, caller.context, execute,
                                                 web_request_id=caller.web_id, error_operation=operation, bind_caller=True)

    async def preferences(self, value: CalendarPreferencesSet, caller: CalendarCaller) -> AssistantOperationResult:
        async def action(db, task_service, reminder_service, now):
            settings = await asyncio.to_thread(set_preferences, db, value)
            return self.assistant._result("calendar.preferences.set", data=settings)

        return await self._execute("calendar.preferences.set", caller, value, action)

    def _refresh_report(self, db: sqlite3.Connection, request: AssistantRequest, snapshot: CalendarSnapshot,
                        now: datetime) -> AssistantRequest:
        state = request.payload.calendar_review
        if state.change_origin != "reported":
            return request
        submission = _submission(request)
        intent = submission.intent
        latest = next((t for t in snapshot.tasks if t.id == intent.task_id), None)
        if not latest or latest.status not in ACTIVE or latest.planning.kind != PersonalTaskKind.EVENT:
            raise AssistantRequestConflict("已报告事件不再有效")
        intent = intent.model_copy(update={"expected_version": latest.version})
        prepared = prepare(snapshot, submission.model_copy(update={"intent": intent}), [], db)
        if same_basis(state.check, prepared.check) and state.preference_version == snapshot.preferences.version:
            return request
        updated = state.model_copy(update={"check": prepared.check, "preference_version": snapshot.preferences.version})
        return save_review(db, self.repo, prepared, updated, now, existing=request, current=None)

    def _listed_report(self, db: sqlite3.Connection, request: AssistantRequest,
                       snapshot: CalendarSnapshot) -> CalendarReview:
        try:
            return display(self._refresh_report(db, request, snapshot, snapshot.as_of))
        except CalendarFailure as error:
            if error.code != "review_too_large":
                raise
            # 旧凭据和报告风险均保留。只为展示和放弃生成受限摘要，不能拿它接受改期。
            return display(request, too_large=True)

    async def reviews(self, origin: str | None, request_id: str | None = None) -> list[CalendarReview]:
        async def action(db, task_service, reminder_service, now):
            if request_id:
                requests = [load_review(db, request_id, origin)]
            else:
                rows = db.execute("""SELECT * FROM assistant_requests WHERE assistant_id='personal'
                    AND status IN ('awaiting_input','awaiting_confirmation')
                    AND json_extract(payload_json,'$.calendar_review.origin')=?
                    ORDER BY updated_at DESC,id""", (origin or "web",)).fetchall()
                requests = [self.repo._request(row) for row in rows]
            snapshot = None
            result = []
            for request in requests:
                if request.payload.calendar_review.change_origin == "reported":
                    if snapshot is None:
                        snapshot = await asyncio.to_thread(read_snapshot, db, self.zone, now)
                    result.append(self._listed_report(db, request, snapshot))
                else:
                    result.append(display(request))
            return result

        return await self.assistant._in_transaction(action)

    async def presented(self, value: CalendarPresentedInput, caller: CalendarCaller) -> AssistantOperationResult:
        async def action(db, task_service, reminder_service, now):
            if value.request_id.startswith("slots-"):
                row = db.execute("""SELECT o.run_id FROM assistant_operations o JOIN assistant_turns t
                    ON t.run_id=o.run_id AND t.assistant_id=o.assistant_id
                    WHERE o.assistant_id='personal' AND o.origin='tool'
                    AND json_extract(o.result_json,'$.calendar_suggestion.request_id')=?
                    AND json_extract(o.result_json,'$.calendar_suggestion.version')=?
                    AND json_extract(o.result_json,'$.calendar_suggestion.display_digest')=?""",
                    (value.request_id, value.version, value.display_digest)).fetchone()
                if not row:
                    raise CalendarFailure("review_changed", "候选不属于这次前台查询")
                return self.assistant._result("calendar.presented", data=CalendarPresented(**value.model_dump()))
            request = load_review(db, value.request_id, None, value.version)
            state = request.payload.calendar_review
            if state.origin == "tool" and not db.execute("""SELECT 1 FROM assistant_turns
                    WHERE assistant_id='personal' AND run_id=? AND user_message_id=?""",
                    (state.run_id, state.input_id)).fetchone():
                raise CalendarFailure("forbidden", "这不是当前用户的前台回复")
            review = display(request)
            if state.change_origin == "reported" and review.display_digest != value.display_digest:
                snapshot = await asyncio.to_thread(read_snapshot, db, self.zone, now)
                review = self._listed_report(db, request, snapshot)
            if review.version != value.version or review.display_digest != value.display_digest:
                raise CalendarFailure("review_changed", "展示内容已变化，请刷新")
            return self.assistant._result("calendar.presented", data=CalendarPresented(**value.model_dump()))

        return await self._execute("calendar.presented", caller, value, action)

    @staticmethod
    def _check_creations(prepared: PreparedCalendar, snapshot: CalendarSnapshot, quote: str) -> None:
        """本人要求给待办排期时复用原 ID。展示后新增的同名待办也要在提交前核对。"""
        if not isinstance(prepared.intent, RequestCreateIntent):
            return
        pending = {t.title for t in snapshot.tasks if t.status in ACTIVE and not t.planning.start}
        for task in prepared.targets:
            if not task.planning.start or task.title not in pending:
                continue
            if (len(prepared.targets) == 1 and task.title in quote
                    and re.search(r"另(?:外)?(?:新建|建|创建|新增)|再(?:新建|创建|建|加|记)一", quote)):
                continue
            raise CalendarFailure("needs_confirmation", f"已有未排的“{task.title}”，请用原事务及版本安排，或明确另建")

    def _state(self, submission: CalendarSubmission, prepared: PreparedCalendar, snapshot: CalendarSnapshot,
               caller: CalendarCaller, ids: list[str]) -> CalendarReviewState:
        if caller.origin == "tool":
            self._check_creations(prepared, snapshot, submission.source_quote or "")
        if submission.undo_of:
            reason = "undo"
        elif submission.mode == "preview":
            reason = "replan"
        else:
            reason = "conflict" if prepared.check.conflicts else "uncertain"
        return CalendarReviewState(origin=caller.origin, operation=submission.operation, reason=reason,
            operation_key=caller.key, run_id=caller.current.run_id if caller.current else None,
            input_id=caller.current.message_id if caller.current else None,
            session_id=caller.context.session_id if caller.context else None,
            web_id=caller.web_id, source_quote=submission.source_quote, allocated_ids=ids,
            constraints=submission.constraints, preference_version=snapshot.preferences.version,
            check=prepared.check, change_origin=submission.change_origin, locked=prepared.locked,
            unplaced=prepared.unplaced, undo_of=submission.undo_of)

    def _previous(self, db: sqlite3.Connection, submission: CalendarSubmission,
                  caller: CalendarCaller) -> AssistantRequest | None:
        if submission.review_id is None:
            return None
        previous = load_review(db, submission.review_id, caller.origin, submission.review_version,
                               associated=caller.origin == "tool" and submission.associated)
        state = previous.payload.calendar_review
        old, new = previous.payload.intent_args, submission.intent
        if state is None:
            if old.action != new.action or getattr(old, "task_id", None) not in (None, getattr(new, "task_id", None)):
                raise AssistantRequestConflict("请接续同一事务的原始请求")
            return previous
        if state.change_origin == "reported" and submission.change_origin != "reported":
            raise AssistantRequestConflict("普通改期不能覆盖待核实的报告，请先处理原报告")
        if state.operation != submission.operation or getattr(old, "task_id", None) != getattr(new, "task_id", None):
            raise CalendarFailure("forbidden", "改选须保留原动作和同一目标")
        if caller.origin == "web":
            review = display(previous)
            presented_at(db, review)
            if review.reselect in ("tasks.create", "tasks.update"):
                planning = (new.planning if isinstance(new, RequestCreateIntent) else
                            new.patch.planning if isinstance(new, RequestUpdateIntent) else None)
                if not planning or not (planning.event_time or planning.scheduled_time):
                    raise CalendarFailure("invalid_time", "改选需要新的开始时刻。如需保留为未安排，请先放弃本次请求")
        if isinstance(new, RequestCreateIntent) and new.title != old.title:
            raise CalendarFailure("forbidden", "改选不能替换为其他事项")
        if state.undo_of or state.reason in ("plan", "batch", "rejected"):
            raise AssistantRequestConflict("应在原日程或草案入口重新准备")
        if state.reason == "replan" and submission.mode != "preview":
            raise AssistantRequestConflict("重排修订后须重新展示")
        return previous

    @staticmethod
    def reselect_feedback(previous: RequestFollowupIntent, revised: RequestFollowupIntent) -> RequestFollowupIntent:
        """改选轮只提供新的执行时刻。第一次报告的进展、字段掩码、版本和约定仍是一份事实。"""
        before, after = previous.feedback, revised.feedback
        fields = after.model_fields_set - {"source_quote", "scheduled_time"}
        if (after.scheduled_time is None or not fields <= before.model_fields_set
                or any(getattr(after, field) != getattr(before, field) for field in fields)):
            raise CalendarFailure("forbidden", "改选不能替换原反馈内容、版本或联系约定")
        feedback = before.model_copy(update={"scheduled_time": after.scheduled_time})
        return previous.model_copy(update={"feedback": feedback})

    async def reselect_web(self, value: CalendarReselection, operation: AssistantOperationName,
                           caller: CalendarCaller) -> AssistantOperationResult:
        async def action(db, tasks, reminders, now):
            previous = load_review(db, value.review_id, "web", value.review_version)
            review = display(previous)
            intent = previous.payload.intent_args
            if review.reselect != operation or getattr(intent, "task_id", None) != value.task_id:
                raise CalendarFailure("forbidden", "请从当前事项的原入口改选")
            if review.display_digest != value.display_digest:
                raise CalendarFailure("review_changed", "原展示已失效，请重新查看")
            presented_at(db, review)
            if value.start.kind != "datetime":
                raise CalendarFailure("invalid_time", "改选需要明确的开始时刻")
            validate_planning_time(value.start.value, self.zone)
            start = value.start.value.astimezone(UTC)
            period = review.changes[0].after
            if start <= now or start == period.start:
                raise CalendarFailure("invalid_time", "请选择不同的未来开始时刻")
            if isinstance(intent, RequestFollowupIntent):
                feedback = intent.feedback.model_copy(update={"scheduled_time": TaskDeadline("datetime", start)})
                intent = intent.model_copy(update={"feedback": feedback})
            else:
                create = isinstance(intent, RequestCreateIntent)
                plan = intent.planning if create else intent.patch.planning
                end = value.start.model_copy(update={"value": start + (period.end - period.start)})
                plan = plan.model_copy(update={
                    "event_time" if plan.kind == "event" else "scheduled_time": value.start, "end_time": end})
                intent = intent.model_copy(update={"planning": plan} if create else {
                    "patch": intent.patch.model_copy(update={"planning": plan})})
            command = _submission(previous).model_copy(update={"intent": intent,
                "review_id": previous.id, "review_version": previous.version})
            return await self._submit_locked(db, tasks, now, caller, command, previous)

        return await self._execute(operation, caller, value, action)

    async def submit(self, submission: CalendarSubmission, caller: CalendarCaller,
                     *, arguments: BaseModel | None = None) -> AssistantOperationResult:
        async def action(db, task_service, reminder_service, now):
            previous = self._previous(db, submission, caller)
            return await self._submit_locked(db, task_service, now, caller, submission, previous)

        return await self._execute(submission.operation, caller, arguments or submission, action)

    async def _submit_locked(self, db, task_service, now, caller: CalendarCaller, submission: CalendarSubmission,
                             previous: AssistantRequest | None) -> AssistantOperationResult:
        snapshot = await asyncio.to_thread(read_snapshot, db, self.zone, now)
        prior = previous.payload.calendar_review if previous else None
        if prior:
            if isinstance(submission.intent, RequestFollowupIntent):
                restored = self.reselect_feedback(previous.payload.intent_args, submission.intent)
                submission = submission.model_copy(update={"intent": restored})
            # 入锁后按原版本取交集，网页漏传或工具显式传空都不能放宽第一次的约束。
            submission = submission.model_copy(update={
                "constraints": combine_constraints(prior.constraints, submission.constraints, reselect=True)})
        if caller.origin == "tool" and not submission.undo_of:
            require_independent(db, title=submission.intent.title if isinstance(submission.intent, RequestCreateIntent) else None,
                                task_id=getattr(submission.intent, "task_id", None), current=previous.id if previous else None)
        ids = []
        if isinstance(submission.intent, RequestCreateIntent):
            ids = (prior.allocated_ids if prior else
                   allocated(caller.key, len(submission.intent.plan_items or [submission.intent])))
        prepared = prepare(snapshot, submission, ids, db)
        if prior or submission.from_suggestion or submission.selections or prepared.selections:
            self._check_pending_times(prepared, snapshot)
        if prepared.unplaced and submission.mode != "preview":
            raise CalendarFailure("no_slot", "；".join(prepared.unplaced))
        if prepared.check.violations and not prepared.unplaced:
            raise CalendarFailure("invalid_time", "；".join(prepared.check.violations))
        if caller.origin == "tool" and not prior and isinstance(prepared.intent, RequestCreateIntent):
            # 原文预检后同名事件可能已新增或改名，提交时按最新快照复核关联。
            creation_scope(caller, prepared, snapshot)
        state = self._state(submission, prepared, snapshot, caller, ids)
        if prior and caller.origin == "web" and isinstance(prepared.intent, RequestFollowupIntent):
            state.web_id = prior.web_id
        if prior and caller.current and (isinstance(prepared.intent, RequestFollowupIntent)
                or isinstance(prepared.intent, RequestCreateIntent) and prepared.intent.initial_followup):
            state.initial_source = prior.initial_source or AssistantSourceRef(run_id=prior.run_id, message_id=prior.input_id)
            state.session_id = prior.session_id
        conflict = _has_conflict(prepared.check)
        if prior:
            # 改选会改变时间和相交集合，不能用新空档替代对原关联和联动依据的确认。
            original = previous.payload.intent_args
            old_plan = (original.planning if isinstance(original, RequestCreateIntent) else
                        original.patch.planning if isinstance(original, RequestUpdateIntent) else None)
            link = prepared.targets[0].planning.related_task_id
            if (old_plan and old_plan.related_task_id != link
                    or link and prior.check.versions.get(link) != prepared.check.versions.get(link)
                    or prior.preference_version != state.preference_version or prior.locked != state.locked
                    or prior.check.source_versions != state.check.source_versions
                    or prior.check.linked_versions != state.check.linked_versions):
                conflict = "review_changed"
        if conflict or submission.mode == "preview":
            saved = save_review(db, self.repo, prepared, state, now, existing=previous, current=caller.current)
            return _review_result(submission.operation, saved, conflict)
        return await self._apply(db, task_service, snapshot, prepared, state, caller, previous)

    async def resolve(self, value: CalendarResolveInput, caller: CalendarCaller, *,
                      operation: AssistantOperationName = "calendar.resolve",
                      arguments: BaseModel | None = None) -> AssistantOperationResult:
        async def action(db, task_service, reminder_service, now):
            request = load_review(db, value.request_id, caller.origin, value.expected_version)
            review = display(request)
            state = request.payload.calendar_review
            if state.change_origin == "reported" and value.decision == "abandon":
                snapshot = await asyncio.to_thread(read_snapshot, db, self.zone, now)
                review = self._listed_report(db, request, snapshot)
            if review.version != request.version or ((caller.origin == "web" or value.display_digest is not None)
                    and value.display_digest != review.display_digest):
                raise CalendarFailure("review_changed", "原展示已失效，请重新查看")
            if value.decision == "accept_change" and state.operation in ("plans.apply", "batch.apply"):
                raise CalendarFailure("invalid_decision", "无冲突整组请用原计划或批量应用入口")
            if value.decision not in review.decisions:
                raise CalendarFailure("invalid_decision", "请选择当前版本允许的处理方式")
            published = presented_at(db, review)
            if caller.current and (caller.current.created_at <= published or caller.current.run_id == state.run_id
                                   or caller.current.message_id == state.input_id):
                raise CalendarFailure("forbidden", "需要展示这版内容后的新用户输入")
            if value.decision == "abandon":
                retire(db, self.repo, request, now)
                return self.assistant._result("calendar.resolve", request_id=request.id)
            snapshot = await asyncio.to_thread(read_snapshot, db, self.zone, now)
            if state.change_origin == "reported":
                latest = self._refresh_report(db, request, snapshot, now)
                if latest.version != request.version:
                    return _review_result("calendar.resolve", latest, "review_changed")
            if state.undo_of:
                inverse(db, caller.origin, state.undo_of)
            return await self._accept(db, task_service, snapshot, caller, request)

        return await self._execute(operation, caller, arguments or value, action)

    @staticmethod
    def _check_pending_times(prepared: PreparedCalendar, snapshot: CalendarSnapshot) -> None:
        """候选、自动选时、确认和改选都在获得写锁后核时，保留直接补录历史事实的能力。"""
        for target in prepared.targets:
            start = target.planning.start
            if target.status not in ACTIVE or not start:
                continue
            if (start.kind == "datetime" and start.value <= snapshot.as_of
                    or start.kind == "date" and start.value < snapshot.as_of.astimezone(snapshot.timezone).date()):
                raise CalendarFailure("invalid_time", "原安排开始时间已过，请改选")

    async def _accept(self, db, task_service, snapshot: CalendarSnapshot, caller: CalendarCaller,
                      request: AssistantRequest) -> AssistantOperationResult:
        state = request.payload.calendar_review
        if state.unplaced or state.reason == "rejected":
            raise AssistantRequestConflict("存在未安排事项或已拒绝的申请，请重新准备")
        prepared = prepare(snapshot, _submission(request), state.allocated_ids, db)
        if state.origin == "tool":
            self._check_creations(prepared, snapshot, state.source_quote or "")
        self._check_pending_times(prepared, snapshot)
        if (not same_basis(state.check, prepared.check) or state.preference_version != snapshot.preferences.version
                or prepared.locked != state.locked):
            updated = state.model_copy(update={"check": prepared.check, "direct": False,
                "preference_version": snapshot.preferences.version, "locked": prepared.locked})
            proposal = None
            if not state.undo_of and state.reason != "replan":
                if prepared.check.conflicts or prepared.check.risks:
                    updated.reason = "conflict" if prepared.check.conflicts else "uncertain"
                elif state.operation in ("plans.apply", "batch.apply"):
                    updated.reason = "plan" if state.operation == "plans.apply" else "batch"
            if state.operation == "batch.apply":
                proposal = await batch_proposal(self.assistant, task_service, prepared, _submission(request))
                updated.group_digest = sha256(proposal.canonical_json().encode("utf-8")).hexdigest()
                if _has_conflict(prepared.check) or prepared.check.violations:
                    proposal = None
            refreshed = save_review(db, self.repo, prepared, updated, snapshot.as_of, existing=request, current=None,
                                    summary=request.summary, proposal=proposal)
            return _review_result(state.operation, refreshed, "review_changed")
        if prepared.check.violations:
            raise CalendarFailure("invalid_time", "；".join(prepared.check.violations))
        # 已展示版本中的选时理由与未办理项属于本次决定。锁内只复核实际变更与联动。
        prepared.check.impacts = list(dict.fromkeys([*state.check.impacts, *prepared.check.impacts]))
        return await self._apply(db, task_service, snapshot, prepared, state, caller, request)

    async def undo(self, value: CalendarReceiptInput, caller: CalendarCaller) -> AssistantOperationResult:
        async def action(db, task_service, reminder_service, now):
            submission = inverse(db, caller.origin, value.receipt_id)
            return await self._submit_locked(db, task_service, now, caller, submission, None)

        return await self._execute("calendar.undo", caller, value, action)

    async def _apply(self, db: sqlite3.Connection, tasks: PersonalTaskService, snapshot: CalendarSnapshot,
                     prepared: PreparedCalendar, state: CalendarReviewState, caller: CalendarCaller,
                     request: AssistantRequest | None) -> AssistantOperationResult:
        intent = prepared.intent
        now = snapshot.as_of
        key = state.operation_key
        source = (FollowupSource(FollowupSourceKind.WEB_INPUT, request.created_at if request else now,
                                 request_id=state.web_id) if state.origin == "web" else
                  FollowupSource(FollowupSourceKind.ASSISTANT_INPUT, request.created_at if request else now,
                                 session_id=state.session_id,
                                 run_id=state.initial_source.run_id if state.initial_source else state.run_id,
                                 input_message_id=state.initial_source.message_id if state.initial_source else state.input_id,
                                 request_id=request.id if request else None))
        detail = None
        changes, refs, reminders = [], [], []
        web_task = None
        if isinstance(intent, RequestBatchIntent):
            commands = intent.items
        elif isinstance(intent, RequestCreateIntent):
            commands = intent.plan_items or [intent]
        else:
            commands = [intent]
        with collect_writes(db, prepared.targets, request.id if request else None):
            for target, command in zip(prepared.targets, commands, strict=True):
                if isinstance(intent, RequestCreateIntent):
                    view = await tasks.create(task_id=target.id, title=target.title, description=target.description,
                                              deadline=target.deadline, planning=target.planning,
                                              reminders=tuple(self.assistant._rule_dict(r) for r in command.reminders))
                    if intent.initial_followup is not None:
                        initial = intent.initial_followup
                        value = FollowupSetInput(task_id=target.id, expected_task_version=1, expected_followup_version=None,
                            agreement=initial.agreement, source_quote=initial.source_quote,
                            first_checkpoint=initial.first_checkpoint, min_contact_interval_minutes=initial.min_contact_interval_minutes)
                        detail = await self.assistant._followup_service(db, now, "personal-assistant").set(value, source, key)
                elif isinstance(command, (RequestStatusIntent, TaskStatusAction)):
                    view = await tasks.change_status(target.id, expected_version=command.expected_version, status=target.status)
                elif isinstance(command, RequestFollowupIntent):
                    service = self.assistant._followup_service(db, now, "personal-assistant")
                    detail, adjusted = await service.record_feedback_with_changes(command.feedback, source, key)
                    if state.origin == "tool":
                        db.execute("INSERT INTO attention_inputs(attention_id,input_message_id,operation_key) VALUES(?,?,?)",
                                   (f"task:{target.id}", source.input_message_id, key))
                    view = replace(await tasks.get(target.id), reminder_changes=adjusted)
                else:
                    view = await tasks.update(target.id, expected_version=command.expected_version,
                                              title=target.title, description=target.description,
                                              deadline=target.deadline, planning=target.planning)
                _, saved_reminders = await tasks.get_detail(target.id)
                refs.append(self.assistant._task_ref(view))
                reminders.extend(self.assistant._reminder_ref(r) for r in saved_reminders)
                changes.extend(self.assistant._changes(view.reminder_changes))
                if caller.origin == "web" and len(prepared.targets) == 1:
                    web_task = view
        if request:
            retire(db, self.repo, request, now, prepared.targets, caller.current)
        result = AssistantOperationResult(operation=state.operation, outcome="succeeded",
            task_refs=refs, reminder_refs=reminders, request_id=request.id if request else None,
            changes=changes, web_task=web_task, data=FollowupDetailData(kind="followup_detail", detail=detail) if detail else None)
        return record_receipt(db, result, snapshot, prepared, caller.key, bool(state.undo_of))
