"""日程操作的前台来源、明示范围和下层工具许可。模型标签不授予权限。"""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
import re
from typing import TYPE_CHECKING, Iterable
from zoneinfo import ZoneInfo

from ..personal_tasks.calendar import ACTIVE
from ..personal_tasks.calendar_models import CalendarSnapshot
from ..runtime.domain.facts import MessageRole, RunMessageKind
from ..runtime.domain.scope import RunScope, RunScopeKind
from ..tools.base import ToolExecutionContext
from .calendar_planning import PreparedCalendar
from .calendar_reviews import CalendarFailure
from .calendar_service import CalendarCaller
from .models import (
    AssistantInputRef, AssistantRequest, RequestBatchIntent, RequestCreateIntent,
    RequestFollowupIntent, RequestStatusIntent, RequestUpdateIntent, TaskStatusAction,
)

if TYPE_CHECKING:
    from ..tools.executor import ToolExecutor
    from .service import AssistantService


FOREGROUND = RunScope(RunScopeKind.ASSISTANT, "personal", "foreground")
_NO_COMMIT = re.compile(r"不要|不用|不必|别(?!的)|暂不|不执行|不安排|不保存|先不|不想|没说|仅|只(?:想|看|查|需|给|规划|推荐|讨论)|"
                        r"假如|如果|假设|举例|比如|是否|能不能|可以吗|有空吗|何时|什么时候|哪(?:段|天)|先看|先给|[?？]|[“”「」\"]")
_PREVIEW = re.compile(r"规划|建议|推荐|方案|草案|预览|看看|可不可以")
_DO = re.compile(r"安排|排进|排到|排好|排入|排上|约在|约到|定在|定到|放到|加到|记下|记到|记录|登记|创建|新增|改到|改成|改为|挪到|调整到|改期|提前到|推迟到|延长到|取消|撤销|撤掉|完成|保留|就.*去")
_REPORTED = re.compile(r"(?:对方|通知|刚刚|已经|已|临时).*(?:改|调整|提前|推迟|挪|延)")
_OPTIMIZE = re.compile(r"重排|重新(?:帮我)?(?:安)?排|优化|帮我选|找(?:个|一段|时间|空档)|另找|挪一挪")
_TIME = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3])[:：][0-5]\d|(?:\d{1,2}|[一二两三四五六七八九十]{1,3})点")
_DECISIONS = {
    "accept_overlap": r"保留(?:原时间|重叠|冲突|两[项个])|允许重叠|接受(?:重叠|冲突)|就按原时间|确认重叠|照常安排",
    "accept_risk": r"接受(?:这个|该)?风险|知道.*风险.*(?:安排|保留)|仍然安排|确认风险",
    "accept_change": r"同意|接受|确认|照办|执行|应用|保存|就按|按.*(?:来|办|排)|可以|好的?|确定|安排吧",
    "abandon": r"算了|放弃|不要了|不办了|撤回|作废|取消(?:这次|本次|提案|计划|修改|申请)",
}


def _turn(assistant: "AssistantService", run_id: str):
    with closing(assistant._repository._connect()) as db:
        return db.execute("""SELECT user_message_id,user_text,accepted_at FROM assistant_turns
                           WHERE assistant_id='personal' AND run_id=?""", (run_id,)).fetchone()


async def verify_input(assistant: "AssistantService", run_id: str, message_id: str) -> tuple[AssistantInputRef, str]:
    runs = assistant._run_repo()
    run = await runs.find_run(run_id)
    if (run is None or run.scope != FOREGROUND or run.agent_id != "personal-assistant"
            or run.input_message_id != message_id or run.parent_run_id is not None):
        raise CalendarFailure("forbidden", "未找到本人前台运行的匹配输入")
    messages = await runs.load_messages(FOREGROUND, run_id)
    message = next((m for m in messages if m.message_id == message_id), None)
    turn = _turn(assistant, run_id)
    if (message is None or message.role is not MessageRole.USER or message.kind is not RunMessageKind.USER_INPUT
            or not turn or (turn[0], turn[1]) != (message_id, message.content)):
        raise CalendarFailure("forbidden", "原用户输入不可核实，请从当前对话重新说明")
    return AssistantInputRef(run_id=run_id, message_id=message_id, created_at=datetime.fromisoformat(turn[2])), message.content


async def foreground_input(assistant: "AssistantService", context: ToolExecutionContext) -> tuple[AssistantInputRef, str]:
    if (context.scope != FOREGROUND or context.agent_id != "personal-assistant"
            or not context.input_message_id or not context.agentrun_id or not context.tool_call_id
            or context.root_run_id not in (None, context.agentrun_id)):
        raise CalendarFailure("forbidden", "日程仅供本人前台对话办理")
    return await verify_input(assistant, context.agentrun_id, context.input_message_id)


async def tool_caller(assistant: "AssistantService", context: ToolExecutionContext) -> CalendarCaller:
    if not context.idempotency_key:
        raise CalendarFailure("forbidden", "缺少本轮日程操作键")
    ref, text = await foreground_input(assistant, context)
    return CalendarCaller(context.idempotency_key, "tool", context=context, current=ref, text=text)


def verify_quote(text: str, quote: str | None) -> None:
    if not quote or not quote.strip() or quote not in text:
        raise CalendarFailure("forbidden", "请引用本轮用户直接委托的原文")


def decision_matches(text: str, decision: str, request: AssistantRequest, *, ambiguous: bool) -> None:
    choice = text.strip().rstrip("。！!")
    if (not re.search(_DECISIONS[decision], choice) or
            re.search(r"为什么|解释|如果|是否|不是|假如|[?？“”「」\"]", choice)
            or decision != "abandon" and re.search(r"别|不要|先不|不同意|不接受|放弃|算了|暂不|没有|不可以", choice)):
        raise CalendarFailure("forbidden", "这条输入没有明确选择当前处理方式")
    if decision == "accept_change" and re.search(r"部分|只办|只排|只要|改到|换到", choice):
        raise CalendarFailure("forbidden", "修改范围须先展示新版本")
    changes = request.payload.calendar_review.check.changes
    if ambiguous and not any(c.title in choice for c in changes):
        raise CalendarFailure("forbidden", "当前有多个可能的待决，请明确要办理哪一项")


def require_direct(caller: CalendarCaller, prepared: PreparedCalendar, snapshot: CalendarSnapshot,
                   *, reported: bool = False, candidate: bool = False) -> None:
    text = caller.text
    if _NO_COMMIT.search(text) or _PREVIEW.search(text) or not (_DO.search(text) or reported or candidate):
        raise CalendarFailure("needs_confirmation", "当前输入未明确委托执行，请先展示方案或澄清")
    if reported and not _REPORTED.search(text):
        raise CalendarFailure("forbidden", "未核实对方已改期的事实，不能以报告登记")
    existing = {task.id: task for task in snapshot.tasks}
    for target in prepared.targets:
        before = existing.get(target.id)
        name = before.title if before else target.title
        if name not in text and not candidate:
            raise CalendarFailure("needs_confirmation", "请明确本次委托所含的事项，不能扩大办理范围")
        if before and before.planning.start and before.planning.start != target.planning.start:
            if _OPTIMIZE.search(text) or not _TIME.search(text) and not reported:
                raise CalendarFailure("needs_preview", "由助理重新选择已有时段时，须先展示差异")
        if target.status == "cancelled" and not re.search(r"取消|撤掉|撤销", text):
            raise CalendarFailure("forbidden", "未明确授权取消该事项")
        if not target.planning.busy and (not before or before.planning.busy) and not re.search(r"不占|透明|标为空闲", text):
            raise CalendarFailure("forbidden", "不能通过改为不占用来消除冲突")
    if len(prepared.targets) > 1:
        if _OPTIMIZE.search(text) or not re.search(r"直接|都|全部|一起|把|请|同时", text):
            raise CalendarFailure("needs_preview", "没有明确的整组执行委托")
        moved = [t for t in prepared.targets if t.id in existing and existing[t.id].planning.start and t.status in ACTIVE]
        if len(_TIME.findall(text)) < len(moved):
            raise CalendarFailure("needs_preview", "没有逐项指定改期时刻，请先展示重排差异")
    _time_scope(caller, prepared, snapshot.timezone)


def _time_scope(caller: CalendarCaller, prepared: PreparedCalendar, zone: ZoneInfo) -> None:
    """只核对能从委托明确提取的期限；相对日期以原输入日为准。"""
    text = caller.text
    today = caller.current.created_at.astimezone(zone).date()
    week = today - timedelta(days=today.weekday())
    deadline = re.search(r"(本|这|下)?周([一二三四五六日天])前", text)
    for change in prepared.check.changes:
        if not change.after:
            continue
        start, end = change.after.start.astimezone(zone), change.after.end.astimezone(zone)
        if deadline:
            weekday = "一二三四五六日".index(deadline[2].replace("天", "日"))
            limit = week + timedelta(days=weekday)
            if deadline[1] == "下" or deadline[1] is None and limit <= today:
                limit += timedelta(days=7)
            if end > datetime.combine(limit, datetime.min.time(), zone):
                raise CalendarFailure("invalid_time", "安排超出了用户指定的周内截止日期")
        if not deadline and re.search(r"[这本]周", text):
            if start.date() < week or end > datetime.combine(week + timedelta(days=7), datetime.min.time(), zone):
                raise CalendarFailure("invalid_time", "安排不在本周委托范围")
        if len(prepared.targets) == 1:
            if "明天" in text and start.date() != today + timedelta(days=1):
                raise CalendarFailure("invalid_time", "安排不在用户指定的明天")
            if "后天" in text and start.date() != today + timedelta(days=2):
                raise CalendarFailure("invalid_time", "安排不在用户指定的后天")


def _subactions(intent, ids: list[str], *, include_original: bool,
                group: AssistantRequest | None = None) -> Iterable[tuple[str, dict]]:
    if group and group.payload.calendar_review.operation in ("plans.apply", "batch.apply"):
        args = {"request_id": group.id, "expected_version": group.version}
        state = group.payload.calendar_review
        if state.operation == "batch.apply":
            args["proposal_hash"] = state.group_digest
        yield state.operation, args
    if isinstance(intent, RequestCreateIntent):
        for item, task_id in zip(intent.plan_items or [intent], ids, strict=True):
            if include_original or intent.plan_items:
                args = item.model_dump(mode="json", exclude_unset=True,
                    exclude={"action", "initial_followup", "plan_items", "priority"})
                if intent.initial_followup is not None:
                    args["followup"] = intent.initial_followup.model_dump(mode="json", exclude_unset=True)
                yield "tasks.create", args
            for reminder in item.reminders:
                yield "reminders.create", {"task_id": task_id, "expected_task_version": 1,
                                           "rule": reminder.model_dump(mode="json")}
            if intent.initial_followup is not None:
                initial = intent.initial_followup
                fields = ["first_checkpoint", "min_contact_interval_minutes"]
                yield "followups.set", {**initial.model_dump(mode="json", exclude_unset=True),
                    "task_id": task_id, "expected_task_version": 1, "expected_followup_version": None,
                    "update_fields": [f for f in fields if f in initial.model_fields_set]}
    elif isinstance(intent, RequestBatchIntent):
        for command in intent.items:
            yield ("tasks.status" if isinstance(command, TaskStatusAction) else "tasks.update",
                   command.model_dump(mode="json", exclude_unset=True, exclude={"action", "priority"}))
    elif isinstance(intent, RequestFollowupIntent):
        fields = ["summary", "blocker", "deadline", "scheduled_time", "next_contact", "contact_after"]
        if include_original:
            yield "followups.feedback", {**intent.feedback.model_dump(mode="json", exclude_unset=True),
                "update_fields": [f for f in fields if f in intent.feedback.model_fields_set]}
        task_fields = set(fields[2:4]) & intent.feedback.model_fields_set
        if task_fields:
            feedback = intent.feedback
            patch = {}
            if "deadline" in task_fields:
                patch["deadline"] = feedback.deadline.value.isoformat() if feedback.deadline else None
            if "scheduled_time" in task_fields:
                patch["planning"] = {"scheduled_time": feedback.model_dump(mode="json")["scheduled_time"]}
            yield "tasks.update", {"task_id": intent.task_id, "expected_version": feedback.expected_task_version, "patch": patch}
    elif include_original and isinstance(intent, (RequestUpdateIntent, RequestStatusIntent)):
        yield ("tasks.update" if isinstance(intent, RequestUpdateIntent) else "tasks.status",
               intent.model_dump(mode="json", exclude_unset=True, exclude={"action", "origin"}))


async def preflight(executor: "ToolExecutor | None", caller: CalendarCaller, intent,
                    ids: list[str], *, include_original: bool, group: AssistantRequest | None = None) -> None:
    """沿用真实执行器的当前/冻结许可，外层批准绝不传递给子动作。"""
    context = replace(caller.context, approved=False, approval_operation_keys=None)
    for operation, arguments in _subactions(intent, ids, include_original=include_original, group=group):
        name = f"builtin.assistant.{operation}"
        if executor is None or name not in context.available_tool_names:
            raise CalendarFailure("forbidden", f"请先按授权发现并加载 {name}，未执行任何子动作")
        result = await executor.preflight_for_runtime(name, arguments, context, approved=False)
        if result.approval_required:
            raise CalendarFailure("approval_required", f"{name} 还需单独审批，未执行任何子动作")
        if result.is_error:
            raise CalendarFailure("forbidden", f"当前没有执行 {name} 的许可或参数无效，整组未执行")
