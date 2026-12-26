"""个人助理日程工具适配。锁外核对前台输入及原动作权限，锁内重读事实。"""

import asyncio
from contextlib import closing
from hashlib import sha256
import json
import re
from typing import TYPE_CHECKING

from pydantic import BaseModel

from ..personal_tasks.calendar import find_slots, query_calendar
from ..personal_tasks.calendar_models import CalendarQuery, CalendarReceipts, CalendarReview, Constraints, Interval
from ..personal_tasks.calendar_store import get_preferences, read_snapshot
from ..personal_tasks.followup_models import FollowupFeedbackInput
from ..personal_tasks.models import InvalidPersonalTaskInput
from ..personal_tasks.repository import PersonalTaskNotFound, PersonalTaskVersionConflict
from ..tools.base import ToolExecutionContext
from .calendar_access import (
    decision_matches, preflight, require_direct, tool_caller, verify_input, verify_quote,
)
from .calendar_inputs import (
    CalendarCheckInput, CalendarFreebusyInput, CalendarPreferencesGet, CalendarPreferencesUpdate,
    CalendarReceiptInput, CalendarResolveInput, CalendarSubmission,
)
from .calendar_approvals import reconcile
from .calendar_groups import save_group
from .calendar_planning import PreparedCalendar, check_proposal, prepare
from .calendar_reviews import CalendarFailure, allocated, display, inverse, load_review, presented_at, receipts
from .calendar_service import CalendarCaller
from .models import (
    AssistantOperationName, AssistantOperationResult, AssistantRequest, RequestCreateIntent, RequestFollowupIntent,
    RequestStatusIntent, RequestUpdateIntent, TaskPatch,
)
from .schemas import FollowupFeedbackToolInput, TaskCreateInput, TaskStatusInput, TaskUpdateInput
from .sqlite_repository import AssistantRequestConflict, project_operation_result

if TYPE_CHECKING:
    from ..tools.executor import ToolExecutor
    from .service import AssistantService


def _suggestion(caller: CalendarCaller, subject: str, candidates) -> CalendarReview:
    intervals = [Interval(start=c.start, end=c.end) for c in candidates]
    digest = sha256(json.dumps([caller.key, subject, [i.model_dump(mode="json") for i in intervals]],
                               sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return CalendarReview(request_id="slots-" + allocated(caller.key, 1)[0], version=1, display_digest=digest,
        origin="tool", run_id=caller.current.run_id, summary=f"“{subject}”可选时段，尚未安排",
        changes=[], conflicts=[], risks=[], alternatives=intervals, decisions=[])


class CalendarTools:
    def __init__(self, assistant: "AssistantService"):
        self.assistant = assistant
        self.calendar = assistant.calendar
        self.repo = assistant._repository
        self.executor: "ToolExecutor | None" = None

    async def invoke(self, operation: AssistantOperationName, value: BaseModel, context: ToolExecutionContext,
                     run) -> AssistantOperationResult:
        tool_name = "builtin.assistant." + operation
        try:
            caller = await tool_caller(self.assistant, context)
            previous = await self.repo.get_operation(caller.key)
            if previous is not None:
                digest = self.assistant._arguments_hash(tool_name, "personal", value)
                if ((previous.origin, previous.run_id, previous.call_id, previous.arguments_hash) !=
                        ("tool", context.agentrun_id, context.tool_call_id, digest)):
                    raise CalendarFailure("key_conflict", "同一日程操作键已用于不同参数或来源")
                with closing(self.repo._connect()) as db:
                    return project_operation_result(db, previous.result, self.assistant._visibility(context.agent_id))
            return await run(caller)
        except (CalendarFailure, InvalidPersonalTaskInput, AssistantRequestConflict,
                PersonalTaskNotFound, PersonalTaskVersionConflict) as error:
            return self.assistant._domain_error_result(tool_name, error, operation=operation)

    async def read(self, value: CalendarQuery | CalendarFreebusyInput | CalendarCheckInput |
                   CalendarPreferencesGet | CalendarReceiptInput, context: ToolExecutionContext):
        operation = {CalendarQuery: "calendar.query", CalendarFreebusyInput: "calendar.freebusy",
                     CalendarCheckInput: "calendar.check", CalendarPreferencesGet: "calendar.preferences.get",
                     CalendarReceiptInput: "calendar.receipt"}[type(value)]

        async def run(caller):
            async def action(db, tasks, reminders, now):
                suggestion = None
                if isinstance(value, CalendarPreferencesGet):
                    data = get_preferences(db)
                elif isinstance(value, CalendarReceiptInput):
                    data = CalendarReceipts(items=receipts(db, caller.origin, value.receipt_id))
                else:
                    snapshot = await asyncio.to_thread(read_snapshot, db, self.calendar.zone, now)
                    if isinstance(value, CalendarQuery):
                        data = query_calendar(snapshot, value)
                    elif isinstance(value, CalendarFreebusyInput):
                        data = find_slots(snapshot, value)
                        if value.subject:
                            verify_quote(caller.text, value.subject)
                            data.subject = value.subject
                            if data.candidates:
                                suggestion = _suggestion(caller, value.subject, data.candidates)
                    else:
                        data = check_proposal(snapshot, value)
                return AssistantOperationResult(operation=operation, outcome="succeeded", data=data,
                                                calendar_suggestion=suggestion)
            return await self.calendar._execute(operation, caller, value, action)

        return await self.invoke(operation, value, context, run)

    async def preferences(self, value: CalendarPreferencesUpdate, context: ToolExecutionContext):
        async def run(caller):
            verify_quote(caller.text, value.source_quote)
            if (not re.search(r"以后|每周|长期|从今|默认|始终|记住|清空|恢复默认", caller.text)
                    or re.search(r"不保存|不要|这次|临时|只限|如果|[?？]", caller.text)):
                raise CalendarFailure("forbidden", "长期调整可排时间需要本人明确委托")
            return await self.calendar.preferences(value, caller)

        return await self.invoke("calendar.preferences.set", value, context, run)

    def _candidate(self, db, caller: CalendarCaller, prepared: PreparedCalendar) -> bool:
        if len(prepared.targets) != 1 or not re.search(r"就|选|去|这个|第一|第二|第三", caller.text):
            return False
        row = db.execute("""SELECT o.* FROM assistant_operations o JOIN assistant_turns t ON t.run_id=o.run_id
            WHERE o.assistant_id='personal' AND o.origin='tool' AND o.tool_name='builtin.assistant.calendar.freebusy'
            AND t.seq=(SELECT max(seq) FROM assistant_turns WHERE assistant_id='personal'
                AND seq<(SELECT seq FROM assistant_turns WHERE run_id=?))
            ORDER BY o.rowid DESC LIMIT 1""", (caller.current.run_id,)).fetchone()
        if not row:
            return False
        result = self.repo._operation(row).result
        suggestion = result.calendar_suggestion
        target = prepared.targets[0]
        if not suggestion or result.data.subject != target.title or caller.current.created_at <= presented_at(db, suggestion):
            return False
        choice = prepared.check.changes[0].after
        if choice not in suggestion.alternatives:
            return False
        for index, label in enumerate(("第一", "第二", "第三")):
            if label in caller.text:
                return suggestion.alternatives.index(choice) == index
        hour = choice.start.astimezone(self.calendar.zone).hour
        chinese = ("十二", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一")[hour % 12]
        return len(suggestion.alternatives) == 1 or bool(re.search(f"{hour}[:：点]|{chinese}点", caller.text))

    async def _validate_origin(self, request: AssistantRequest) -> None:
        state = request.payload.calendar_review
        _, text = await verify_input(self.assistant, state.run_id, state.input_id)
        verify_quote(text, state.source_quote)
        intent = request.payload.intent_args
        if isinstance(intent, RequestCreateIntent) and intent.initial_followup:
            verify_quote(text, intent.initial_followup.source_quote)
        if isinstance(intent, RequestFollowupIntent):
            verify_quote(text, intent.feedback.source_quote)

    def _decision(self, db, caller: CalendarCaller, request: AssistantRequest, decision: str) -> None:
        count = db.execute("""SELECT count(*) FROM assistant_requests WHERE assistant_id='personal'
            AND status IN ('awaiting_input','awaiting_confirmation')
            AND json_extract(payload_json,'$.calendar_review.origin')='tool'""").fetchone()[0]
        decision_matches(caller.text, decision, request, ambiguous=count > 1)

    async def resolve(self, value: CalendarResolveInput, context: ToolExecutionContext):
        async def run(caller):
            with closing(self.repo._connect()) as db:
                request = load_review(db, value.request_id, "tool", value.expected_version)
                self._decision(db, caller, request, value.decision)
            await reconcile(self.assistant, [request], context)
            if value.decision != "abandon":
                await self._validate_origin(request)
                state = request.payload.calendar_review
                await preflight(self.executor, caller, request.payload.intent_args, state.allocated_ids,
                                include_original=True, group=request)
            return await self.calendar.resolve(value, caller)

        return await self.invoke("calendar.resolve", value, context, run)

    def _command(self, value) -> CalendarSubmission:
        if isinstance(value, TaskCreateInput):
            intent = RequestCreateIntent(action="create_task", title=value.title, description=value.description,
                deadline=value.deadline.isoformat() if value.deadline else None, planning=value.planning,
                reminders=value.reminders, initial_followup=value.followup)
        elif isinstance(value, TaskUpdateInput):
            intent = RequestUpdateIntent(action="update_task", task_id=value.task_id, expected_version=value.expected_version,
                patch=TaskPatch.model_validate(value.patch.model_dump(mode="json", exclude_unset=True)))
        elif isinstance(value, TaskStatusInput):
            intent = RequestStatusIntent(action="change_status", task_id=value.task_id,
                                         expected_version=value.expected_version, status=value.status)
        else:
            fields = {"task_id", "expected_task_version", "expected_followup_version", "report", "source_quote",
                      *value.update_fields}
            feedback = FollowupFeedbackInput.model_validate_json(value.model_dump_json(include=fields, exclude_unset=True))
            intent = RequestFollowupIntent(action="followup", task_id=value.task_id, feedback=feedback)
        return CalendarSubmission(intent=intent, source_quote=value.source_quote,
            constraints=getattr(value, "constraints", None) or Constraints(),
            mode=getattr(value, "mode", "direct"), change_origin=getattr(value, "change_origin", "requested"),
            review_id=getattr(value, "review_id", None) or value.request_id,
            review_version=getattr(value, "review_version", None) or value.expected_request_version,
            locked_task_ids=getattr(value, "locked_task_ids", []), undo_of=getattr(value, "undo_of", None))

    async def single(self, value: TaskCreateInput | TaskUpdateInput | TaskStatusInput | FollowupFeedbackToolInput,
                     context: ToolExecutionContext) -> AssistantOperationResult:
        if isinstance(value, TaskUpdateInput) and value.mode == "preview" and not value.undo_of:
            return await save_group(self, value, context)
        submission = self._command(value)

        async def run(caller):
            verify_quote(caller.text, submission.source_quote)
            if isinstance(value, TaskCreateInput) and value.followup:
                verify_quote(caller.text, value.followup.source_quote)
            command = submission
            ids = allocated(caller.key, 1) if isinstance(value, TaskCreateInput) else []
            snapshot = await asyncio.to_thread(self.calendar.snapshot)
            with closing(self.repo._connect()) as db:
                if submission.undo_of:
                    command = inverse(db, "tool", submission.undo_of)
                    if (command.operation != submission.operation or command.intent.task_id != value.task_id
                            or command.intent.expected_version != value.expected_version
                            or not re.search(r"撤销|撤掉|还原|恢复原|退回", caller.text)):
                        raise CalendarFailure("forbidden", "请明确撤销原回执中的同一事项")
                    if isinstance(value, TaskStatusInput) and value.status != "cancelled":
                        raise CalendarFailure("forbidden", "撤销新建只能取消原项")
                    if isinstance(value, TaskUpdateInput) and value.patch.model_fields_set != {"planning"}:
                        raise CalendarFailure("forbidden", "撤销只恢复原安排，不允许附带修改")
                    command = command.model_copy(update={"source_quote": submission.source_quote})
                if submission.review_id:
                    previous = load_review(db, submission.review_id, "tool", submission.review_version)
                    ids = previous.payload.calendar_review.allocated_ids
                    if caller.current.created_at <= presented_at(db, display(previous)):
                        raise CalendarFailure("forbidden", "须在完整展示后再明确改选")
                prepared = prepare(snapshot, command, ids)
                if not submission.undo_of and not isinstance(value, FollowupFeedbackToolInput) and command.mode == "direct":
                    try:
                        require_direct(caller, prepared, snapshot, reported=command.change_origin == "reported",
                                       candidate=self._candidate(db, caller, prepared))
                    except CalendarFailure as error:
                        if error.code != "needs_preview" or not isinstance(value, TaskUpdateInput):
                            raise
                        command = command.model_copy(update={"mode": "preview"})
            if command.mode == "direct":
                await preflight(self.executor, caller, prepared.intent, ids, include_original=False)
            frozen = command.model_copy(update={"intent": prepared.intent})
            if command.undo_of:
                async def undo_action(db, tasks, reminders, now):
                    verified = inverse(db, caller.origin, command.undo_of)
                    return await self.calendar._submit_locked(db, tasks, now, caller,
                        verified.model_copy(update={"source_quote": submission.source_quote}), None)
                return await self.calendar._execute(command.operation, caller, value, undo_action)
            return await self.calendar.submit(frozen, caller, arguments=value)

        return await self.invoke(submission.operation, value, context, run)
