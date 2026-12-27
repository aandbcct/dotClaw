"""个人助理日程工具适配。锁外核对前台输入及原动作权限，锁内重读事实。"""

import asyncio
from contextlib import closing
from hashlib import sha256
import re
from typing import TYPE_CHECKING

from pydantic import BaseModel

from ..personal_tasks.calendar import ACTIVE, find_slots, query_calendar
from ..personal_tasks.calendar_models import CalendarCheck, CalendarQuery, CalendarReceipts, CalendarReview, Constraints, Interval
from ..personal_tasks.calendar_store import get_preferences, read_snapshot
from ..personal_tasks.followup_models import FollowupFeedbackInput
from ..personal_tasks.models import InvalidPersonalTaskInput, validate_planning_time
from ..personal_tasks.repository import PersonalTaskNotFound, PersonalTaskVersionConflict
from ..tools.base import ToolExecutionContext
from .calendar_access import (
    preflight, require_direct, tool_caller, verified_inverse, verify_feedback_fields, verify_initial,
    verify_feedback_target, verify_input, verify_quote, verify_task_fields,
)
from .calendar_inputs import (
    CalendarCheckInput, CalendarFreebusyInput, CalendarPreferencesGet, CalendarPreferencesUpdate,
    CalendarReceiptInput, CalendarResolveInput, CalendarSubmission,
)
from .calendar_approvals import reconcile
from .calendar_groups import save_group
from .calendar_planning import PreparedCalendar, check_proposal, combine_constraints, derive_planning, prepare
from .calendar_reviews import CalendarFailure, allocated, display, load_review, presented_at, receipts, require_independent
from .calendar_service import CalendarCaller
from .calendar_text import (
    decision_matches, matches_choice, matches_group, require_coverage, spoken_window, verify_preferences,
)
from .models import (
    AssistantOperationName, AssistantOperationResult, AssistantRequest, RequestCreateIntent, RequestFollowupIntent,
    RequestStatusIntent, RequestUpdateIntent, TaskPatch, TaskPlanningInput,
)
from .schemas import FollowupFeedbackToolInput, TaskCreateInput, TaskStatusInput, TaskUpdateInput
from .sqlite_repository import AssistantRequestConflict, project_operation_result

if TYPE_CHECKING:
    from ..tools.executor import ToolExecutor
    from .service import AssistantService


def _suggestion(caller: CalendarCaller, summary: str, check: CalendarCheck) -> CalendarReview:
    card = CalendarReview(request_id="slots-" + allocated(caller.key, 1)[0], version=1, display_digest="",
        timezone=check.timezone, origin="tool", run_id=caller.current.run_id, summary=summary, changes=check.changes,
        conflicts=[], risks=[], impacts=check.impacts, alternatives=check.alternatives, decisions=[])
    digest = sha256(card.model_dump_json().encode()).hexdigest()
    return card.model_copy(update={"display_digest": digest})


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
                    scope = value.constraints if isinstance(value, CalendarCheckInput) else value
                    require_coverage(caller.text, scope.sources)
                    snapshot = await asyncio.to_thread(read_snapshot, db, self.calendar.zone, now)
                    if isinstance(value, CalendarQuery):
                        data = query_calendar(snapshot, value)
                    elif isinstance(value, CalendarFreebusyInput):
                        data = find_slots(snapshot, value)
                        if value.subject:
                            verify_quote(caller.text, value.subject)
                            data.subject = value.subject
                            matches = [t for t in snapshot.tasks if t.status in ACTIVE and t.title == value.subject]
                            if len(matches) > 1:
                                data.reasons.append("有多条同名事项，请先说明要安排哪一条")
                            elif data.candidates:
                                if matches:
                                    data.subject_task_id = matches[0].id
                                    data.subject_version = matches[0].version
                                check = CalendarCheck(timezone=data.timezone, alternatives=[
                                    Interval(start=c.start, end=c.end) for c in data.candidates])
                                label = "已有事项" if matches else ""
                                suggestion = _suggestion(caller, f"{label}“{value.subject}”可选时段，尚未安排", check)
                    else:
                        data = check_proposal(snapshot, value, db)
                        if (len(data.changes) > 1 and not (data.violations or data.conflicts or data.risks)
                                and all(c.before is None and c.before_version and c.after for c in data.changes)
                                and all(row.action == "update" and row.patch.model_fields_set == {"planning"}
                                        for row in value.changes)):
                            suggestion = _suggestion(caller, f"{len(data.changes)} 项试排，尚未保存", data)
                return AssistantOperationResult(operation=operation, outcome="succeeded", data=data,
                                                calendar_suggestion=suggestion)
            return await self.calendar._execute(operation, caller, value, action)

        return await self.invoke(operation, value, context, run)

    async def preferences(self, value: CalendarPreferencesUpdate, context: ToolExecutionContext):
        async def run(caller):
            verify_quote(caller.text, value.source_quote)
            current = await self.calendar.read(CalendarPreferencesGet())
            if current.version != value.expected_version:
                raise PersonalTaskVersionConflict("calendar_preferences")
            # 提交时仓储用同一个版本做条件写，预检之后并发修改也不能被覆盖。
            verify_preferences(caller.text, current, value)
            return await self.calendar.preferences(value, caller)

        return await self.invoke("calendar.preferences.set", value, context, run)

    def candidate(self, db, caller: CalendarCaller, prepared: PreparedCalendar) -> bool:
        group = len(prepared.targets) > 1
        if group and not matches_group(caller.text, len(prepared.targets)):
            return False
        if not group and not re.search(r"就|选|去|这个|第|好|可以", caller.text):
            return False
        # 只接续紧邻的前台轮次。多个展示集合即使数量相同也不猜用户选了哪份。
        rows = db.execute("""SELECT o.* FROM assistant_operations o JOIN assistant_turns t ON t.run_id=o.run_id
            WHERE o.assistant_id='personal' AND o.origin='tool'
            AND json_extract(o.result_json,'$.calendar_suggestion.request_id') IS NOT NULL
            AND t.seq=(SELECT max(seq) FROM assistant_turns WHERE assistant_id='personal'
                AND seq<(SELECT seq FROM assistant_turns WHERE run_id=?))
            LIMIT 2""", (caller.current.run_id,)).fetchall()
        if len(rows) != 1:
            return False
        result = self.repo._operation(rows[0]).result
        suggestion = result.calendar_suggestion
        if group:
            if (result.operation != "calendar.check" or suggestion.changes != prepared.check.changes
                    or suggestion.impacts != prepared.check.impacts):
                return False
        else:
            if result.operation != "calendar.freebusy" or result.data.subject != prepared.targets[0].title:
                return False
            change = prepared.check.changes[0]
            original = (change.task_id if change.before_version else None, change.before_version)
            if original != (result.data.subject_task_id, result.data.subject_version):
                return False
            if not matches_choice(caller.text, change.after, suggestion.alternatives, self.calendar.zone, change.title):
                return False
        return caller.current.created_at > presented_at(db, suggestion)

    async def _validate_origin(self, request: AssistantRequest) -> None:
        state = request.payload.calendar_review
        source, text = await verify_input(self.assistant, state.run_id, state.input_id)
        verify_quote(text, state.source_quote)
        intent = request.payload.intent_args
        if state.initial_source:
            source, text = await verify_input(self.assistant, state.initial_source.run_id, state.initial_source.message_id)
        original_time = source.created_at.astimezone(self.calendar.zone)
        if isinstance(intent, RequestCreateIntent) and not intent.plan_items and intent.initial_followup:
            verify_initial(text, intent, original_time)
        if isinstance(intent, RequestFollowupIntent):
            verify_quote(text, intent.feedback.source_quote)
            verify_feedback_fields(text, intent.feedback, original_time)

    def _decision(self, db, caller: CalendarCaller, request: AssistantRequest, decision: str) -> None:
        state = request.payload.calendar_review
        # 报告超限时只有锁内重算才知道可放弃的展示摘要，统一交给 resolve 复核。
        if not (decision == "abandon" and state.change_origin == "reported") and (
                caller.current.created_at <= presented_at(db, display(request))
                or caller.current.run_id == state.run_id or caller.current.message_id == state.input_id):
            raise CalendarFailure("forbidden", "只能在展示本版后，用下一次输入接受")
        rows = db.execute("""SELECT * FROM assistant_requests WHERE assistant_id='personal'
            AND status IN ('awaiting_input','awaiting_confirmation')
            AND json_extract(payload_json,'$.calendar_review.origin')='tool'""").fetchall()
        zone = self.calendar.zone
        decision_matches(caller.text, decision, request, [self.repo._request(row) for row in rows],
                         zone, caller.current.created_at.astimezone(zone).date())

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
            review_id=getattr(value, "review_id", None) or value.request_id, associated=value.request_id is not None,
            review_version=getattr(value, "review_version", None) or value.expected_request_version,
            locked_task_ids=getattr(value, "locked_task_ids", []), undo_of=getattr(value, "undo_of", None))

    async def _confirm_original(self, value: TaskCreateInput | TaskUpdateInput, submission: CalendarSubmission,
                                caller: CalendarCaller) -> AssistantOperationResult:
        """由原工具完成自身审批，确认主体仍是完整展示过的服务器版本。"""
        snapshot = await asyncio.to_thread(self.calendar.snapshot)
        with closing(self.repo._connect()) as db:
            previous = load_review(db, value.review_id, "tool", value.review_version)
            state = previous.payload.calendar_review
            self._decision(db, caller, previous, value.decision)
            if state.operation != submission.operation or state.undo_of:
                raise CalendarFailure("forbidden", "请通过原始动作办理")
            prepared = prepare(snapshot, submission, state.allocated_ids)
            if (prepared.intent != previous.payload.intent_args or submission.change_origin != state.change_origin
                    or value.constraints is not None and value.constraints != state.constraints
                    or submission.locked_task_ids and submission.locked_task_ids != list(state.locked)):
                raise CalendarFailure("forbidden", "原动作确认不能同时改变待决内容")
        await reconcile(self.assistant, [previous], caller.context)
        await self._validate_origin(previous)
        await preflight(self.executor, caller, prepared.intent, state.allocated_ids, include_original=False)
        decision = CalendarResolveInput(request_id=previous.id, expected_version=previous.version, decision=value.decision)
        return await self.calendar.resolve(decision, caller, operation=submission.operation, arguments=value)

    async def single(self, value: TaskCreateInput | TaskUpdateInput | TaskStatusInput | FollowupFeedbackToolInput,
                     context: ToolExecutionContext) -> AssistantOperationResult:
        # 对方通知的事实即使先预览也要核原文，并在确认前投影为待核实风险。
        if (isinstance(value, TaskUpdateInput) and value.mode == "preview"
                and value.change_origin != "reported" and not value.undo_of):
            return await save_group(self, value, context)
        submission = self._command(value)

        async def run(caller):
            # 校验原始偏移；submission 内的领域时刻已经归一到 UTC。
            if (isinstance(value, FollowupFeedbackToolInput) and "scheduled_time" in value.update_fields
                    and value.scheduled_time is not None):
                validate_planning_time(value.scheduled_time.value, self.calendar.zone)
            # 老状态工具允许省略摘录，此时只用已核实的整轮本人输入判断取消或完成。
            quote = submission.source_quote
            if isinstance(value, TaskStatusInput) and quote is None and not value.undo_of:
                quote = caller.text
            verify_quote(caller.text, quote)
            if isinstance(value, (TaskCreateInput, TaskUpdateInput)) and value.decision:
                return await self._confirm_original(value, submission, caller)
            limits = submission.constraints
            if not submission.undo_of and (isinstance(value, (TaskCreateInput, TaskUpdateInput))
                    or isinstance(submission.intent, RequestFollowupIntent) and submission.intent.feedback.scheduled_time):
                limits = combine_constraints(limits, spoken_window(caller, submission, self.calendar.zone))
            command = submission.model_copy(update={"constraints": limits, "source_quote": quote})
            previous = None
            reselect_from = None
            ids = allocated(caller.key, 1) if isinstance(value, TaskCreateInput) else []
            snapshot = await asyncio.to_thread(self.calendar.snapshot)
            with closing(self.repo._connect()) as db:
                if submission.undo_of:
                    command = verified_inverse(db, caller, submission.undo_of)
                    if (command.operation != submission.operation or command.intent.task_id != value.task_id
                            or command.intent.expected_version != value.expected_version):
                        raise CalendarFailure("forbidden", "请明确撤销原回执中的同一事项")
                    if isinstance(value, TaskStatusInput) and value.status != "cancelled":
                        raise CalendarFailure("forbidden", "撤销新建只能取消原项")
                    if isinstance(value, TaskUpdateInput) and (value.patch.model_fields_set != {"planning"}
                            or value.patch.planning != command.intent.patch.planning):
                        raise CalendarFailure("forbidden", "撤销只恢复原安排，不允许附带修改")
                    command = command.model_copy(update={"source_quote": submission.source_quote})
                if submission.review_id:
                    prior = self.calendar._previous(db, submission, caller)
                    if prior.payload.calendar_review:
                        previous = prior
                        state = previous.payload.calendar_review
                        ids = state.allocated_ids
                        if caller.current.created_at <= presented_at(db, display(previous)):
                            raise CalendarFailure("forbidden", "须在完整展示后再明确改选")
                        command = command.model_copy(update={
                            "constraints": combine_constraints(state.constraints, limits, reselect=True)})
                        if isinstance(value, FollowupFeedbackToolInput):
                            reselect_from = previous.payload.intent_args.feedback.scheduled_time
                            restored = self.calendar.reselect_feedback(previous.payload.intent_args, submission.intent)
                            command = command.model_copy(update={"intent": restored})
                        elif isinstance(value, TaskCreateInput):
                            old = previous.payload.intent_args
                            if (any(getattr(old, field) != getattr(value, field) for field in ("description", "reminders")
                                    if field in value.model_fields_set)
                                    or "followup" in value.model_fields_set and old.initial_followup != value.followup
                                    or "deadline" in value.model_fields_set and old.deadline != submission.intent.deadline):
                                raise CalendarFailure("forbidden", "改选时段不能丢弃或替换原提醒、跟进和事务内容")
                        elif isinstance(value, TaskUpdateInput) and value.patch.model_fields_set != {"planning"}:
                            raise CalendarFailure("forbidden", "改选时段只能调整安排")
                        if isinstance(value, (TaskCreateInput, TaskUpdateInput)):
                            create = isinstance(value, TaskCreateInput)
                            old = previous.payload.intent_args
                            original = (old.planning if create else old.patch.planning).to_domain()
                            reselect_from = original.start
                            supplied = submission.intent.planning if create else submission.intent.patch.planning
                            if not supplied or not (supplied.scheduled_time or supplied.event_time):
                                raise CalendarFailure("forbidden", "改选必须指定新的安排")
                            moved = derive_planning(supplied, original, command.constraints, snapshot)
                            # 待建事项尚无正式记录，时长和关联要同已展示的安排比对。
                            if (moved.start.kind != original.start.kind
                                    or bool(moved.end_time) != bool(original.end_time)
                                    or original.end_time and moved.end_time.value - moved.start.value
                                    != original.end_time.value - original.start.value):
                                raise CalendarFailure("invalid_time", "改选须保持原时长，如需改变请另行安排")
                            if (moved.kind, moved.related_task_id, moved.busy, moved.time_text) != (
                                    original.kind, original.related_task_id, original.busy, original.time_text):
                                raise CalendarFailure("forbidden", "改选不能更换事务类型、关联或占用设置")
                            planning = TaskPlanningInput.from_domain(moved).model_copy(update={"estimated": original.estimated})
                            intent = old.model_copy(update={"planning": planning} if create else {
                                "patch": old.patch.model_copy(update={"planning": planning})})
                            command = command.model_copy(update={"intent": intent})
                if isinstance(value, TaskCreateInput) and not previous:
                    # 已有草案时先引导回到原方案，不能提示用户另建一份整组预览。
                    require_independent(db, title=command.intent.title, current=command.review_id)
                if not submission.undo_of:
                    require_coverage(caller.text, command.constraints.sources)
                prepared = prepare(snapshot, command, ids)
                if not previous and not command.undo_of:
                    if isinstance(command.intent, RequestFollowupIntent):
                        verify_feedback_fields(caller.text, command.intent.feedback,
                                               caller.current.created_at.astimezone(snapshot.timezone))
                        verify_feedback_target(caller, command.intent.feedback, snapshot)
                    elif isinstance(command.intent, RequestUpdateIntent):
                        verify_task_fields(caller, prepared, snapshot)
                candidate = False
                if not submission.undo_of and (command.mode == "direct" or command.change_origin == "reported"):
                    if previous:
                        pending = db.execute("""SELECT count(*) FROM assistant_requests WHERE assistant_id='personal'
                            AND status IN ('awaiting_input','awaiting_confirmation')
                            AND json_extract(payload_json,'$.calendar_review.origin')='tool'""").fetchone()[0]
                        choice = prepared.check.changes[0].after
                        candidate = pending == 1 and matches_choice(caller.text, choice,
                            previous.payload.calendar_review.check.alternatives, self.calendar.zone, prepared.targets[0].title)
                    else:
                        candidate = self.candidate(db, caller, prepared)
                    try:
                        require_direct(caller, prepared, snapshot, reported=command.change_origin == "reported",
                                       candidate=candidate, reselect_from=reselect_from)
                    except CalendarFailure as error:
                        if error.code == "needs_preview" and command.change_origin == "reported":
                            raise CalendarFailure("needs_confirmation", "请核实对方明确改到的起止，再登记改期事实") from error
                        if error.code != "needs_preview" or not isinstance(value, TaskUpdateInput) or previous:
                            raise
                        command = command.model_copy(update={"mode": "preview"})
                if isinstance(value, TaskCreateInput) and not previous:
                    # 先定位整份委托与安排，再将提醒、跟进归到本项，避免把下一项的要求套给当前项。
                    if prepared.check.violations and not prepared.unplaced:
                        raise CalendarFailure("invalid_time", "；".join(prepared.check.violations))
                    verify_initial(caller.text, command.intent, caller.current.created_at.astimezone(snapshot.timezone))
            if previous:
                await reconcile(self.assistant, [previous], context)
                await self._validate_origin(previous)
            if command.mode == "direct":
                await preflight(self.executor, caller, prepared.intent, ids, include_original=False)
            frozen = command.model_copy(update={"intent": prepared.intent, "selections": prepared.selections,
                                                "constraints": limits, "from_suggestion": candidate})
            if command.undo_of:
                async def undo_action(db, tasks, reminders, now):
                    verified = verified_inverse(db, caller, command.undo_of)
                    return await self.calendar._submit_locked(db, tasks, now, caller,
                        verified.model_copy(update={"source_quote": submission.source_quote}), None)
                return await self.calendar._execute(command.operation, caller, value, undo_action)
            return await self.calendar.submit(frozen, caller, arguments=value)

        return await self.invoke(submission.operation, value, context, run)
