"""从实际调用的运行账本投影审批，不把提案所在轮当作审批所在轮。"""

from contextlib import closing
import json
from typing import TYPE_CHECKING

from ..runtime.domain.tool_recovery import ToolCallRecord, ToolCallState
from ..tools.base import ToolExecutionContext
from .calendar_access import FOREGROUND
from .calendar_reviews import clear_proposal, display, load_review
from .models import AssistantRequest
from .sqlite_repository import AssistantRequestConflict

if TYPE_CHECKING:
    from .service import AssistantService


def _matches(record: ToolCallRecord, request: AssistantRequest) -> bool:
    action = record.call.name
    args = record.call.arguments
    state = request.payload.calendar_review
    if action in ("builtin.assistant.tasks.create", "builtin.assistant.tasks.update"):
        return (action == "builtin.assistant." + state.operation and args.get("decision") is not None
                and args.get("review_id") == request.id and args.get("review_version") == request.version)
    if action == "builtin.assistant.calendar.resolve":
        if args.get("display_digest") not in (None, display(request).display_digest):
            return False
    elif action == "builtin.assistant.batch.apply":
        if not request.proposal_hash or args.get("proposal_hash") != request.proposal_hash:
            return False
    elif action != "builtin.assistant.plans.apply" or state.operation != "plans.apply":
        return False
    return args.get("request_id") == request.id and args.get("expected_version") == request.version


async def reconcile(assistant: "AssistantService", requests: list[AssistantRequest],
                    context: ToolExecutionContext | None = None, run_id: str | None = None) -> None:
    """运行在审批前已经持久化完整调用。跨轮从最早相关输入起读，正常收尾只看当前轮。"""
    pending = {r.id: r for r in requests if r.payload.calendar_review is not None
               and r.payload.calendar_review.origin == "tool" and r.payload.calendar_review.reason != "rejected"}
    if not pending:
        return
    if run_id:
        run_ids = [run_id]
    else:
        with closing(assistant._repository._connect()) as db:
            # 修订后的更新时间不代表创建或申请审批的先后顺序。
            run_ids = [row[0] for row in db.execute("""SELECT run_id FROM assistant_turns
                WHERE assistant_id='personal' AND seq >= (SELECT min(seq) FROM assistant_turns
                    WHERE assistant_id='personal' AND run_id IN (SELECT value FROM json_each(?)))
                ORDER BY seq""", (json.dumps([r.payload.calendar_review.run_id for r in pending.values()]),))]
    rejected = set()
    active = set()
    repository = assistant._run_repo()
    for candidate in run_ids:
        ledger = await repository.load_tool_ledger(FOREGROUND, candidate)
        if ledger is None:
            continue
        for record in ledger.calls:
            request_id = record.call.arguments.get("review_id") or record.call.arguments.get("request_id")
            if not isinstance(request_id, str):
                continue
            request = pending.get(request_id)
            if not request or not _matches(record, request):
                continue
            if context and (candidate, record.call.call_id) == (context.agentrun_id, context.tool_call_id):
                continue
            if record.approval_decision is False or (record.approval_id and record.is_settled
                                                     and record.approval_decision is not True):
                rejected.add(request.id)
            elif not record.is_settled:
                if record.state is ToolCallState.PENDING:
                    run = await repository.find_run(candidate)
                    if run and run.state.is_ended():
                        continue
                active.add(request.id)
    if context and active:
        raise AssistantRequestConflict("该版本仍有其他未结束的办理或审批，请先处理")
    if not rejected - active:
        return

    async def invalidate(db, tasks, reminders, now):
        for key in rejected - active:
            request = pending[key]
            row = db.execute("SELECT version FROM assistant_requests WHERE id=?", (key,)).fetchone()
            if row and row[0] == request.version:
                current = load_review(db, key, "tool", request.version)
                clear_proposal(db, assistant._repository, current, now, rejected=True)

    await assistant._in_transaction(invalidate)
    if context:
        raise AssistantRequestConflict("该版办理已被拒绝或取消，请重新准备")
