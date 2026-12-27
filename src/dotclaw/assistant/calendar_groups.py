"""在原计划与批量提案上保存日程差异，执行时按整组最终状态一次提交。"""

import asyncio
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import re
from typing import TYPE_CHECKING

from ..personal_tasks.calendar import ACTIVE
from ..personal_tasks.calendar_models import CalendarSnapshot
from ..personal_tasks.calendar_store import read_snapshot
from ..personal_tasks.models import InvalidPersonalTaskInput, PersonalTaskKind
from ..tools.base import ToolExecutionContext
from .calendar_access import (
    preflight, require_direct, verified_inverse, verify_group_facts, verify_initial, verify_quote, verify_task_fields,
)
from .calendar_approvals import reconcile
from .calendar_inputs import CalendarSubmission
from .calendar_planning import combine_constraints, prepare
from .calendar_reviews import (
    CalendarFailure, allocated, batch_proposal, display, inverse, load_review, presented_at,
    require_independent, retire, save_review,
)
from .calendar_service import CalendarCaller, _has_conflict, _review_result
from .calendar_text import group_clauses, require_coverage, spoken_window
from .models import (
    AssistantOperationResult, AssistantRequest,
    PlanItem, RequestBatchIntent, RequestCreateIntent, RequestDetailData,
    TaskUpdateAction,
)
from .schemas import BatchApplyInput, BatchPrepareInput, PlanApplyInput, PlanSaveInput, TaskUpdateInput
from .sqlite_repository import AssistantRequestConflict, SqliteAssistantRepository

if TYPE_CHECKING:
    from .calendar_tools import CalendarTools


def _intent(tools: "CalendarTools", value: PlanSaveInput | BatchPrepareInput | TaskUpdateInput,
            previous: AssistantRequest | None):
    old = previous.payload.intent_args if previous else None
    if isinstance(value, PlanSaveInput):
        rows = [PlanItem.model_validate(item.model_dump(exclude_unset=True)) for item in value.items]
        if old and old.plan_items:
            # 未保存的计划行没有事务 ID。同名行按原展示次序逐条继承，数量不匹配不能猜测。
            for title in {item.title for item in old.plan_items if item.constraints}:
                prior = [item for item in old.plan_items if item.title == title]
                revised = [item for item in rows if item.title == title]
                if not revised:
                    continue
                if len(prior) != len(revised):
                    raise InvalidPersonalTaskInput("同名计划项数量变化，请逐项区分标题后重新规划")
                for before, row in zip(prior, revised, strict=True):
                    if before.constraints:
                        row.constraints = combine_constraints(before.constraints, row.constraints)
        return RequestCreateIntent(action="create_task", plan_items=rows)
    if isinstance(value, TaskUpdateInput):
        return tools._command(value).intent
    items = []
    prior = {row.task_id: row.constraints for row in old.items
             if isinstance(row, TaskUpdateAction) and row.constraints} if isinstance(old, RequestBatchIntent) else {}
    for item in value.items:
        command = tools.assistant._batch_command(item)
        if isinstance(command, TaskUpdateAction):
            limits = combine_constraints(prior[item.task_id], item.constraints) if item.task_id in prior else item.constraints
            command = command.model_copy(update={"priority": item.priority, "constraints": limits})
        items.append(command)
    return RequestBatchIntent(action="batch", summary=value.summary, items=items)


def _old_request(db, request_id: str | None, version: int | None, *, plan: bool) -> AssistantRequest | None:
    if not request_id:
        return None
    row = db.execute("SELECT * FROM assistant_requests WHERE id=? AND assistant_id='personal'", (request_id,)).fetchone()
    if not row:
        raise AssistantRequestConflict("没有该草案")
    request = SqliteAssistantRepository._request(row)
    if request.version != version or request.status not in ("awaiting_input", "awaiting_confirmation"):
        raise AssistantRequestConflict("旧版本已失效，请读取当前草案")
    review = request.payload.calendar_review
    if plan:
        if not request.payload.planning_stage:
            raise AssistantRequestConflict("请指定原规划请求")
    elif not review or review.operation not in ("tasks.update", "batch.apply"):
        raise AssistantRequestConflict("请指定原重排请求")
    if review and (review.origin != "tool" or review.undo_of or review.change_origin == "reported"):
        raise AssistantRequestConflict("该提案不可从此入口修改")
    return request


def _revise(db, previous: AssistantRequest, caller: CalendarCaller, command: CalendarSubmission) -> list[str]:
    state = previous.payload.calendar_review
    if not state:
        return []
    if state.reason != "rejected" and (state.run_id == caller.current.run_id
            or caller.current.created_at <= presented_at(db, display(previous))):
        raise CalendarFailure("forbidden", "需在展示当前草案后用新的用户输入修订")
    old = state.check.changes
    if isinstance(command.intent, RequestCreateIntent):
        included = {item.title for item in command.intent.plan_items}
        omitted = [c.title for c in old if c.title not in included]
    else:
        items = command.intent.items if isinstance(command.intent, RequestBatchIntent) else [command.intent]
        included = {item.task_id for item in items}
        omitted = [c.title for c in old if c.task_id not in included and c.task_id not in command.locked_task_ids]
    if omitted and state.unplaced and not re.search(r"只(?:办|排|要|做|保留)|仅(?:办|排|保留)|去掉|排除|先办可排", caller.text):
        raise CalendarFailure("forbidden", "原计划有未排项，请先确认是否缩小范围")
    return omitted


def _bind_row_windows(caller: CalendarCaller, command: CalendarSubmission, snapshot: CalendarSnapshot) -> None:
    """同一委托可以逐行给出不同的日期或时段，分配空档前就要与原有行限制取交集。"""
    intent = command.intent
    if isinstance(intent, RequestCreateIntent):
        rows = [(row.title, row) for row in intent.plan_items]
    elif isinstance(intent, RequestBatchIntent):
        titles = {t.id: t.title for t in snapshot.tasks}
        rows = [(titles[row.task_id], row) for row in intent.items
                if isinstance(row, TaskUpdateAction) and row.task_id in titles]
    else:
        return
    if len(rows) < 2:
        return
    clauses = group_clauses(caller.text, {title for title, _ in rows})
    for title, row in rows:
        if title not in clauses:
            continue
        limits = spoken_window(replace(caller, text=clauses[title]), command, snapshot.timezone)
        if limits:
            row.constraints = combine_constraints(limits, row.constraints)


async def save_group(tools: "CalendarTools", value: PlanSaveInput | BatchPrepareInput | TaskUpdateInput,
                     context: ToolExecutionContext) -> AssistantOperationResult:
    plan, single = isinstance(value, PlanSaveInput), isinstance(value, TaskUpdateInput)
    operation = "plans.save" if plan else ("tasks.update" if single else "batch.prepare")
    request_id = (value.review_id or value.request_id) if single else value.request_id
    version = (value.expected_version if plan else (value.review_version or value.expected_request_version)
               if single else value.expected_request_version)
    direct = value.mode == "direct" if plan else (False if single else value.direct)
    undo_of = value.undo_of if isinstance(value, BatchPrepareInput) else None

    async def run(caller: CalendarCaller):
        quote = value.source_quote or caller.text
        verify_quote(caller.text, quote)
        with closing(tools.repo._connect()) as db:
            previous = _old_request(db, request_id, version, plan=plan)
        if previous:
            await reconcile(tools.assistant, [previous], context)
        intent = _intent(tools, value, previous)
        if plan:
            verify_initial(caller.text, intent, caller.current.created_at.astimezone(tools.calendar.zone),
                           previous.payload.intent_args if previous else None)
        if single and value.patch.model_fields_set != {"planning"}:
            raise InvalidPersonalTaskInput("重排只修改原安排")
        if undo_of and request_id:
            raise CalendarFailure("forbidden", "须明确撤销已保存的整组安排")

        async def action(db, tasks, reminders, now):
            existing = _old_request(db, request_id, version, plan=plan)
            prior = existing.payload.calendar_review if existing else None
            locks = list(dict.fromkeys([*(prior.locked if prior else []), *value.locked_task_ids]))
            # 草案改版沿用整组和对应行的限制。显式空对象与省略都不能扩大原委托范围。
            constraints = combine_constraints(prior.constraints, value.constraints) if prior else value.constraints
            if single and prior and isinstance(existing.payload.intent_args, RequestBatchIntent):
                for old in existing.payload.intent_args.items:
                    if isinstance(old, TaskUpdateAction) and old.task_id == intent.task_id:
                        constraints = combine_constraints(constraints, old.constraints)
            submission = CalendarSubmission(intent=intent, mode="preview", source_quote=quote,
                constraints=constraints or {}, locked_task_ids=locks, undo_of=undo_of)
            if not undo_of:
                require_coverage(caller.text, submission.constraints.sources)
                limits = spoken_window(caller, submission, tools.calendar.zone)
                submission = submission.model_copy(update={"constraints": combine_constraints(submission.constraints, limits)})
            if undo_of:
                actual = verified_inverse(db, caller, undo_of)
                if (not isinstance(actual.intent, RequestBatchIntent) or actual.intent.items != intent.items
                        or locks or submission.constraints.model_fields_set):
                    raise CalendarFailure("forbidden", "撤销必须完整匹配原回执中的反向操作")
                submission = actual.model_copy(update={"source_quote": quote})
            excluded = _revise(db, existing, caller, submission) if existing else []
            snapshot = await asyncio.to_thread(read_snapshot, db, tools.calendar.zone, now)
            if not undo_of and not single:
                _bind_row_windows(caller, submission, snapshot)
            ids = allocated(caller.key, len(intent.plan_items)) if plan else []
            prepared = prepare(snapshot, submission, ids, db)
            if not undo_of:
                if not single:
                    verify_group_facts(caller.text, prepared, caller.current.created_at.astimezone(snapshot.timezone))
                if not plan:
                    verify_task_fields(caller, prepared, snapshot)
                for target in prepared.targets:
                    require_independent(db, task_id=None if plan else target.id,
                                        title=target.title if plan else None, current=request_id)
            if plan:
                events = {t.id for t in snapshot.tasks if t.planning.kind == PersonalTaskKind.EVENT and t.status in ACTIVE}
                if not set(value.event_ids) <= events or any(t.planning.kind != PersonalTaskKind.TASK for t in prepared.targets):
                    raise InvalidPersonalTaskInput("计划只能新增任务，且必须关联有效事件")
            if excluded:
                prepared.check.impacts.append("本版不办理：" + "、".join(excluded))
            # 起止相同仍可能更换关联、改为透明或解除关联。只忽略版本与更新时间。
            originals = {task.id: task for task in snapshot.tasks}
            if not plan and not prepared.unplaced and all(
                    (task.planning, task.status) == (originals[task.id].planning, originals[task.id].status)
                    for task in prepared.targets):
                if existing:
                    retire(db, tools.repo, existing, now)
                return AssistantOperationResult(operation=operation, outcome="succeeded", impacts=["安排未变化，未写入事务"])
            state = tools.calendar._state(submission, prepared, snapshot, caller, ids)
            conflict = _has_conflict(prepared.check)
            ready = not (conflict or prepared.check.violations or prepared.unplaced)
            # 单项重排即使同时有冲突，也必须保留重排资格及原有锁定，改选后仍要展示。
            if not undo_of and not single:
                state.reason = ("conflict" if prepared.check.conflicts else "uncertain" if prepared.check.risks
                                else "plan" if plan else "batch")
            if ready and direct and not existing and not undo_of and value.source_quote:
                try:
                    candidate = not plan and tools.candidate(db, caller, prepared)
                    require_direct(caller, prepared, snapshot, candidate=candidate)
                except CalendarFailure as error:
                    if error.code not in ("needs_confirmation", "needs_preview", "review_not_presented"):
                        raise
                else:
                    state.direct = True
            proposal = None
            if isinstance(prepared.intent, RequestBatchIntent):
                proposal = await batch_proposal(tools.assistant, tasks, prepared, submission)
                state.group_digest = sha256(proposal.canonical_json().encode("utf-8")).hexdigest()
            saved = save_review(db, tools.repo, prepared, state, now, existing=existing, current=caller.current,
                replace_kind=bool(existing and existing.kind != intent.action), summary=None if single else value.summary,
                proposal=proposal if ready else None, event_ids=value.event_ids if plan else None)
            result = _review_result(operation, saved, conflict)
            return result.model_copy(update={"data": RequestDetailData(kind="request_detail", request=saved),
                                             "calendar_review": None if state.direct else result.calendar_review})

        return await tools.calendar._execute(operation, caller, value, action)

    return await tools.invoke(operation, value, context, run)


async def apply_group(tools: "CalendarTools", value: PlanApplyInput | BatchApplyInput,
                      context: ToolExecutionContext) -> AssistantOperationResult:
    batch = isinstance(value, BatchApplyInput)
    operation = "batch.apply" if batch else "plans.apply"

    async def run(caller: CalendarCaller):
        if not batch:
            prior = await tools.repo.get_request("personal", value.request_id)
            if prior and not prior.payload.calendar_review:
                # 旧版计划没有展示凭据。第一次应用只重建可核对的预览，不能顺带确认。
                async def preview(db, tasks, reminders, now):
                    old = _old_request(db, value.request_id, value.expected_version, plan=True)
                    intent = old.payload.intent_args
                    if (old.payload.planning_stage != "proposed" or old.payload.missing_fields
                            or not isinstance(intent, RequestCreateIntent) or not intent.plan_items):
                        raise AssistantRequestConflict("旧计划尚未形成可执行版本，请先补齐草案")
                    command = CalendarSubmission(intent=intent, mode="preview", source_quote=caller.text)
                    ids = allocated(caller.key, len(intent.plan_items))
                    snapshot = await asyncio.to_thread(read_snapshot, db, tools.calendar.zone, now)
                    prepared = prepare(snapshot, command, ids, db)
                    state = tools.calendar._state(command, prepared, snapshot, caller, ids)
                    state.reason = "plan"
                    saved = save_review(db, tools.repo, prepared, state, now, existing=old, current=caller.current,
                                        summary=old.summary, event_ids=old.payload.selected_task_ids)
                    return _review_result(operation, saved, "review_changed")
                return await tools.calendar._execute(operation, caller, value, preview)
        with closing(tools.repo._connect()) as db:
            request = load_review(db, value.request_id, "tool", value.expected_version)
            state = request.payload.calendar_review
            if (state.operation != operation or state.reason not in ("plan", "batch", "undo")
                    or state.unplaced or state.check.conflicts or state.check.risks or state.check.violations):
                raise AssistantRequestConflict("当前版本不支持直接应用，请先处理冲突或未排项")
            if batch and (not request.proposal or request.status != "awaiting_confirmation"
                    or value.proposal_hash != state.group_digest or value.proposal_hash != request.proposal_hash
                    or sha256(request.proposal.canonical_json().encode()).hexdigest() != value.proposal_hash
                    or [i.command for i in request.proposal.items] != request.payload.intent_args.items):
                raise AssistantRequestConflict("日程提案或摘要已变更")
            same_turn = (state.direct and request.version == 1 and caller.current.run_id == state.run_id
                         and caller.current.message_id == state.input_id)
            if not same_turn:
                tools._decision(db, caller, request, "accept_change")
        await reconcile(tools.assistant, [request], context)
        await tools._validate_origin(request)
        refusal = None
        try:
            await preflight(tools.executor, caller, request.payload.intent_args, state.allocated_ids, include_original=False)
        except CalendarFailure as error:
            if not batch:
                raise
            # 已核实来源的批量调用即使子操作被拒，也要按原调用键保存一次失败回执。
            refusal = tools.assistant._domain_error_result("builtin.assistant.batch.apply", error)

        async def action(db, tasks, reminders, now):
            if refusal is not None:
                return refusal.model_copy(update={"request_id": request.id})
            current = load_review(db, value.request_id, "tool", value.expected_version)
            if state.undo_of:
                inverse(db, "tool", state.undo_of)
            snapshot = await asyncio.to_thread(read_snapshot, db, tools.calendar.zone, now)
            return await tools.calendar._accept(db, tasks, snapshot, caller, current)

        return await tools.calendar._execute(operation, caller, value, action)

    return await tools.invoke(operation, value, context, run)
