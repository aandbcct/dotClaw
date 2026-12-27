"""日程操作的前台来源、明示范围和下层工具许可。模型标签不授予权限。"""

from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import re
import sqlite3
from typing import TYPE_CHECKING, Iterable, Literal

from ..personal_tasks.calendar import ACTIVE
from ..personal_tasks.calendar_models import CalendarSnapshot
from ..personal_tasks.followup_models import FollowupFeedbackInput
from ..personal_tasks.models import PersonalTaskKind, TaskDeadline
from ..runtime.domain.facts import MessageRole, RunMessageKind
from ..runtime.domain.scope import RunScope, RunScopeKind
from ..tools.base import ToolExecutionContext
from . import calendar_text as spoken
from .calendar_inputs import CalendarSubmission
from .calendar_planning import PreparedCalendar, _deadline
from .calendar_reviews import CalendarFailure, inverse, receipts
from .models import (
    AssistantInputRef, AssistantRequest, AssistantTaskRef, RequestBatchIntent, RequestCreateIntent,
    RequestFollowupIntent, RequestStatusIntent, RequestUpdateIntent, TaskStatusAction, TaskUpdateAction,
)

if TYPE_CHECKING:
    from ..tools.executor import ToolExecutor
    from .service import AssistantService


FOREGROUND = RunScope(RunScopeKind.ASSISTANT, "personal", "foreground")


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


def verified_inverse(db: sqlite3.Connection, caller: CalendarCaller, receipt_id: str) -> CalendarSubmission:
    """核对首次提出撤销的整句和原回执。后续接受预览只针对已展示的具体版本。"""
    text = caller.text.strip()
    if (spoken.NO_COMMIT.search(text) or spoken.PREVIEW.search(text)
            or not re.search(r"撤销|撤掉|还原|恢复原|退回", text)):
        raise CalendarFailure("forbidden", "请明确要撤销哪次日程操作")
    command = inverse(db, "tool", receipt_id)
    recent = receipts(db, "tool", None)
    receipt = next((item for item in recent if item.receipt_id == receipt_id), None)
    if not receipt:
        receipt = receipts(db, "tool", receipt_id)[0]
    titles = [change.title for change in receipt.changes]
    quantity = re.search(rf"({spoken.NUMBER})(?:项|件事|个任务)", text)
    if quantity and spoken.number(quantity[1]) != len(titles):
        raise CalendarFailure("forbidden", "撤销数量与原回执不符")
    scope = text.replace(receipt_id, "")
    named = 0
    for title in sorted(titles, key=len, reverse=True):
        if title in scope:
            scope = scope.replace(title, "", 1)
            named += 1
    if named and named != len(titles):
        raise CalendarFailure("forbidden", "不能据部分事项撤销整组")
    if quantity:
        scope = scope.replace(quantity[0], "")
    if (not re.fullmatch(r"(?:我|请|帮我|把|就|刚刚|刚才|刚|最后|上次|上一笔|这次|这个|上一个|那次|一笔|的|"
                         r"安排|日程|改期|变更|新建|创建|原时间|原安排|撤销|撤掉|还原|恢复原|退回|"
                         r"整组|全部|一起|都|和|与|吧|了|[、，,。！!\s])+", scope)
            or "改期" in scope and receipt.operation not in ("tasks.update", "batch.apply")
            or re.search(r"新建|创建", scope) and receipt.operation not in ("tasks.create", "plans.apply")):
        raise CalendarFailure("forbidden", "撤销对象或操作与原回执不符")
    if not named and receipt_id not in text or re.search(r"刚|上次|上一笔|最后|上一个", scope):
        if receipt_id != recent[0].receipt_id:
            raise CalendarFailure("forbidden", "这不是最近一次日程操作，请说明原事项")
    elif receipt_id not in text and any(
            item.receipt_id != receipt_id and item.can_undo and sorted(c.title for c in item.changes) == sorted(titles)
            for item in recent):
        raise CalendarFailure("forbidden", "有多个同名回执，请明确要撤销哪次操作")
    return command


_DEADLINE_SPLIT = re.compile(r"[，,。；;]|并且|并|然后")


def _deadline_clauses(text: str) -> list[str]:
    return [part for part in _DEADLINE_SPLIT.split(text)
            if re.search(r"截止|期限|到期", part) and not spoken.AUXILIARY.search(part)]


def _shared_deadlines(text: str, names: set[str]) -> dict[str, str]:
    """共同截止只管本分句列出的事项。单独的“这两项都…”回指前面尚未分配的清单。"""
    titles, masked = spoken.mask_titles(text, names)
    labels = iter(titles)
    shared = {}
    preceding = []
    for clause in _DEADLINE_SPLIT.split(masked):
        named = [next(labels) for _ in range(clause.count("◆"))]
        if not _deadline_clauses(clause):
            preceding.extend(named)
            continue
        if spoken.SHARED.search(clause):
            recipients = named if len(named) > 1 else preceding + named
            counts = re.findall(rf"({spoken.NUMBER})(?:项|件事|个任务)", clause)
            if not recipients or any(spoken.number(n) != len(recipients) for n in counts):
                raise CalendarFailure("needs_confirmation", "请明确哪些事项共用这个截止时间")
            for name in recipients:
                if name in shared:
                    raise CalendarFailure("needs_confirmation", "同一事项有多个截止，请先明确")
                shared[name] = clause
        elif len(named) > 1 and len(re.findall(r"截止|期限|到期", clause)) == 1:
            raise CalendarFailure("needs_confirmation", "请明确截止是整组共用还是只针对其中一项")
        preceding.clear()
    return shared


def _check_deadline(text: str, deadline: TaskDeadline | None, now: datetime) -> None:
    clauses = _deadline_clauses(text)
    if len(clauses) != 1 or spoken.NO_COMMIT.search(text) or spoken.QUERY.search(text):
        raise CalendarFailure("forbidden", "改动截止时间需要单独明确说明，不能用提醒或跟进代替")
    clause = clauses[0]
    clearing = bool(re.search(r"取消|删除|去掉|清除|清空|移除|解除|不设", clause))
    if clearing != (deadline is None):
        raise CalendarFailure("forbidden", "清除截止与修改日期是不同操作，请明确委托")
    if deadline:
        local = deadline.value.astimezone(now.tzinfo) if deadline.kind == "datetime" else deadline.value
        # “明天十点开工，十五点截止”中的截止钟点沿用前文唯一的日期。
        if not spoken.DATE.search(clause):
            dates = set(re.findall(rf"(?:本|这|下)?周[一二三四五六日天]|{spoken.DATE.pattern}", spoken.parse_clocks(text)[0]))
            if len(dates) == 1:
                clause = dates.pop() + clause
        if not spoken.matches_auxiliary_time(clause, local, now):
            raise CalendarFailure("forbidden", "截止日期或时刻与委托不符")


_CONTACT = re.compile(r"跟进|追踪|督促|再问|问我|联系|盯进度|确认.*进度|检查.*进展")
_REMINDER = re.compile(r"提醒|通知|叫我|闹钟")
_DECLINE = re.compile(r"不(?:用|要|必|需要|准|再)?|没让|别|无须|无需|禁止|拒绝|反对|取消|关闭|清除|删除")
_LOWER_BOUND = re.compile(r"最早|下限|之后|以后|前(?:请)?(?:别|不)|后再联系|联系时间限制")
_CLEAR_CONTACT = re.compile(r"取消|清除|解除|去掉|撤销|删除|移除")
# 只把截止到某时刻前不联系视为下限，不能去掉对“改下限”这个动作的否定。
_BEFORE_CONTACT = re.compile(r"(?<=前)(?:请)?(?:不要|别|不准|不)(?=(?:再)?(?:联系|问我|跟进))")
_AUX_SPLIT = re.compile(r"[，,。；;]|并且|并|然后|还要|同时|以及")


def _contact_clauses(text: str) -> list[str]:
    return [s for s in _AUX_SPLIT.split(text) if _CONTACT.search(s)]


def _contact_times(parts: list[str]) -> list[str]:
    return [s for s in parts if spoken.TIME.search(s) or spoken.DATE.search(s)
            or re.search(r"明早|明晚|今晚|早上|上午|中午|下午|晚上", s)]


def verify_feedback_target(caller: CalendarCaller, feedback: FollowupFeedbackInput, snapshot: CalendarSnapshot,
                           request: AssistantRequest | None = None) -> None:
    """本人点名的反馈必须写给该事项。只有旧请求确实绑定的目标可以承接省略的指代。"""
    bound = request and request.payload.intent_args.task_id
    if bound and bound != feedback.task_id:
        raise CalendarFailure("forbidden", "反馈事项与原跟进请求不一致")
    matches = {t.id: t.title for t in snapshot.tasks if t.status in ACTIVE and t.title in caller.text}
    if matches:
        names, _ = spoken.mask_titles(caller.text, set(matches.values()))
        if set(names) != {matches.get(feedback.task_id)}:
            raise CalendarFailure("forbidden", "本轮点名的事项与提交的反馈目标不一致")
        # 标题前的原日期或时刻优先于旧询问。新截止、联系和改期目标不能用来猜测原事项。
        title = names[0]
        prefix = _DEADLINE_SPLIT.split(caller.text.partition(title)[0])[-1]
        if spoken.DATE.search(prefix) or spoken.TIME.search(prefix):
            subject = re.sub(r"^(?:请|帮我|把|给|将|关于|我)*", "", prefix) + title
            hint = spoken.subject_hint(subject, title)
            spoken.verify_same_name_target(hint, snapshot, caller, feedback.task_id, title, explicit=True)
        elif not bound and list(matches.values()).count(title) > 1:
            raise CalendarFailure("needs_confirmation", "有多个同名事项，请明确原日期或时刻")
    elif not bound and feedback.model_fields_set.intersection({"scheduled_time", "deadline", "contact_after", "next_contact"}):
        raise CalendarFailure("needs_confirmation", "请先明确要调整安排的反馈事项")


def verify_feedback_fields(text: str, feedback: FollowupFeedbackInput, now: datetime) -> None:
    """按原输入的联系分句核对实际值，明确区分联系下限与下次约定。"""
    fields = feedback.model_fields_set
    if feedback.scheduled_time is None:
        # 明示改期时，漏填掩码和传空值都没有提供新时刻。改截止、提醒和联系约定不移动主项。
        for part in _DEADLINE_SPLIT.split(text):
            move = spoken.MOVE.search(part)
            if move and not (spoken.RELATED_TIME.search(part[:move.start()]) or _CONTACT.search(part[:move.start()])):
                raise CalendarFailure("forbidden", "本轮还明确要求改期，请与进展一并核对")
    if "deadline" in fields:
        _check_deadline(text, feedback.deadline, now)
    elif _deadline_clauses(text):
        raise CalendarFailure("forbidden", "本轮还明确约定了截止时间，请与进展一并核对")
    parts = _contact_clauses(text)
    for field, value in (("next_contact", feedback.next_contact.at if feedback.next_contact else None),
                         ("contact_after", feedback.contact_after)):
        clauses = [part for part in parts if bool(_LOWER_BOUND.search(part)) == (field == "contact_after")]
        if field not in fields:
            if _contact_times(clauses) or any(_CLEAR_CONTACT.search(c) for c in clauses):
                raise CalendarFailure("forbidden", "本轮还明确约定了联系时间，请一并核对")
            continue
        if len(clauses) != 1 or spoken.QUERY.search(text):
            raise CalendarFailure("forbidden", "改动后续联系约定需要明确说明")
        clause = clauses[0]
        if value is None:
            # “九点前别联系”要求设置下限，不能把局部否定视为清空联系时间的委托。
            remaining, actions = _CLEAR_CONTACT.subn("", clause)
            if (actions != 1 or spoken.NO_COMMIT.search(clause) or _DECLINE.search(remaining)
                    or _contact_times(clauses) or re.search(r"提醒|通知|闹钟", clause)):
                raise CalendarFailure("forbidden", "本轮没有明确取消原有联系约定")
        else:
            request = _BEFORE_CONTACT.sub("", clause) if field == "contact_after" else clause
            if (_DECLINE.search(request) or _CLEAR_CONTACT.search(request) or spoken.NO_COMMIT.search(request)
                    or not spoken.matches_auxiliary_time(clause, value.astimezone(now.tzinfo), now)):
                raise CalendarFailure("forbidden", "实际联系时间与原约定不符")
    spoken.verify_commit_scope(_BEFORE_CONTACT.sub("", text) if feedback.contact_after else text)


def verify_task_fields(caller: CalendarCaller, prepared: PreparedCalendar, snapshot: CalendarSnapshot) -> None:
    """逐个核对原事务的实际差异，单项、组内和预览都不能借排程移除原限制。"""
    text = caller.text
    existing = {task.id: task for task in snapshot.tasks}
    for target in prepared.targets:
        before = existing.get(target.id)
        if not before:
            continue
        due = _deadline_clauses(text.replace(before.title, "◆")) if isinstance(prepared.intent, RequestUpdateIntent) else []
        if target.planning.start != before.planning.start and any(
                "◆" in part and spoken.MOVE.search(part) and re.search(
                    r"截止|期限|到期", spoken.MOVE.split(part, maxsplit=1)[0]) for part in due):
            raise CalendarFailure("needs_confirmation", "本轮指定的是截止时间，请明确是否改动事项本身")
        if target.deadline != before.deadline or due:
            _check_deadline(text, target.deadline, caller.current.created_at.astimezone(snapshot.timezone))
        if (target.title != before.title and target.title not in text
                or target.description != before.description and not re.search(r"说明|描述|备注", text)):
            raise CalendarFailure("forbidden", "改期不能附带未委托的标题或说明变更")
        if before.planning.start and target.planning.kind != before.planning.kind:
            kind = "事件" if target.planning.kind == PersonalTaskKind.EVENT else "任务"
            if not re.search(rf"(?:转为|改为|转换为|改成){kind}", text):
                raise CalendarFailure("forbidden", "仅改期不能转换事项类型并停止原有联动")
        # 完整结果须兑现明示关联，即使工具省略字段或照抄旧值，也不能只写时间。
        scope = text.replace(before.title, "◆", 1)
        link = re.search(r"(?:重新)?(?:关联|改绑|绑定)(?:至|到|为)?([^，,。；;]+)", scope)
        unlink = re.search(r"解绑|(?:解除|取消|移除|清除|去掉)[^，,。；;]*(?:关联|绑定)", scope)
        if target.planning.related_task_id != before.planning.related_task_id or link or unlink:
            new = existing.get(target.planning.related_task_id)
            if new:
                allowed = link and new.title in link[1] and not re.search(r"取消|解除|移除|不再|解绑", scope)
                if allowed:
                    hint = spoken.subject_hint(link[1], new.title)
                    spoken.verify_same_name_target(hint, snapshot, caller, new.id, new.title, explicit=bool(hint))
            else:
                allowed = unlink and not target.planning.related_task_id
            if len(prepared.targets) > 1 or before.title not in text or not allowed or spoken.NO_COMMIT.search(text):
                raise CalendarFailure("forbidden", "请明确单独修改此项与事件的关联，再重新排程")


def verify_initial(text: str, intent: RequestCreateIntent, now: datetime,
                   previous: RequestCreateIntent | None = None) -> None:
    rows = intent.plan_items or [intent]
    if not intent.plan_items and (intent.deadline or _deadline_clauses(text.replace(intent.title, "◆"))):
        _check_deadline(text, _deadline(intent.deadline), now)
    # 顿号连接的主语可以共用一条提醒，只有前一项已带提醒动作时才分开。
    parts = re.split(r"[，,。；;]|(?<=提醒)、|(?<=通知)、", text)
    for index, item in enumerate(rows):
        prior = previous.plan_items[index] if previous and previous.plan_items and index < len(previous.plan_items) else None
        clauses = []
        for part in parts:
            scope = part.replace(item.title, "")
            if not _REMINDER.search(scope):
                continue
            if len(rows) > 1:
                named = {i for i, row in enumerate(rows) if row.title in part}
                positions = {spoken.number(n) - 1 for n in re.findall(rf"第({spoken.NUMBER})项", part)}
                shared = spoken.SHARED.search(part)
                recipients = named or positions or (set(range(len(rows))) if shared else set())
                if (named and positions and named != positions or len(recipients) > 1 and not shared
                        or any(i < 0 or i >= len(rows) for i in recipients)
                        or not recipients and not _DECLINE.search(part)):
                    raise CalendarFailure("forbidden", "请明确提醒对应的事项")
                if index not in recipients:
                    continue
            clauses.extend(c for c in _AUX_SPLIT.split(scope) if _REMINDER.search(c) and not _DECLINE.search(c))
        if not clauses and prior and prior.title == item.title and prior.reminders == item.reminders:
            continue
        # 每条明示提醒恰好对应一条规则，漏办、扩项或将一次提醒改成重复规则都不能放行。
        for rule in item.reminders:
            matched = next((c for c in clauses if spoken.matches_reminder(
                c, rule, now, event=bool(item.planning and item.planning.kind == "event"))), None)
            if not matched:
                raise CalendarFailure("forbidden", f"“{item.title}”的提醒类型或时刻与本轮委托不符")
            clauses.remove(matched)
        if clauses:
            raise CalendarFailure("forbidden", f"请一并核对“{item.title}”已明确要求的提醒")
    if intent.plan_items:
        return
    parts = _contact_clauses(text.replace(intent.title, ""))
    positive = [part for part in parts if not _DECLINE.search(part)]
    initial = intent.initial_followup
    if not initial:
        if positive:
            raise CalendarFailure("forbidden", "请一并核对用户要求的跟进约定")
        return
    verify_quote(text, initial.source_quote)
    if not positive or len(positive) != len(parts) or not _CONTACT.search(initial.source_quote):
        raise CalendarFailure("forbidden", "原文中没有明确的跟进约定")
    timed = _contact_times(positive)
    first = initial.first_checkpoint
    if timed or first and first.explicit_time:
        if not first or not first.explicit_time or len(timed) != 1:
            raise CalendarFailure("forbidden", "首个跟进节点与本人指定的时间不符")
        # 先分离联系条件，避免把“13点一定联系”的“一”当成分钟。
        qualifier = spoken.CONTACT_QUALIFIER.search(timed[0])
        timing = spoken.CONTACT_QUALIFIER.sub("", timed[0])
        if not spoken.matches_auxiliary_time(timing, first.at.astimezone(now.tzinfo), now):
            raise CalendarFailure("forbidden", "首个跟进节点与本人指定的时间不符")
        expected = "progress" if qualifier and qualifier["condition"] else "user_time"
        if first.kind != expected:
            raise CalendarFailure("forbidden", "首个跟进节点须区分按条件检查和到时必须联系")
    if initial.min_contact_interval_minutes is not None:
        interval = re.search(rf"间隔(?:至少)?({spoken.NUMBER})(小时|分钟)", text)
        if not interval or spoken.number(interval[1]) * (60 if interval[2] == "小时" else 1) != initial.min_contact_interval_minutes:
            raise CalendarFailure("forbidden", "未明确指定这个跟进间隔")


async def require_release_batch(assistant: "AssistantService", context: ToolExecutionContext,
                                request: AssistantRequest) -> None:
    releases, deadlines = [], []
    for item in request.proposal.items:
        if not isinstance(item.target, AssistantTaskRef):
            continue
        before = item.target.planning.to_domain()
        command = item.command
        if before.start and isinstance(command, TaskUpdateAction) and item.before.deadline != item.after.deadline:
            deadlines.append((item.target.title, _deadline(item.after.deadline)))
        if isinstance(command, TaskStatusAction) and command.status in ("completed", "cancelled"):
            releases.append((item.target.title, command.status, before.start))
        elif before.start and isinstance(command, TaskUpdateAction) and command.patch.planning:
            after = command.patch.planning.to_domain(before)
            if not after.start or before.busy and not after.busy:
                releases.append((item.target.title, "release", before.start))
    # 有一项释放日程就按整份委托核对，未排同伴也不能被捎带取消。
    if not deadlines and not any(start for _, _, start in releases):
        return
    current, text = await foreground_input(assistant, context)
    # 已有普通提案的确认或断点续办仍须能回查原委托，不能将无关输入视作整组同意。
    approval = re.fullmatch(rf"(?:{spoken.DECISIONS['accept_change']}|继续(?:刚才的)?(?:这)?({spoken.NUMBER})(?:项|个任务))[。！!]*",
                            text.strip())
    if approval and current.run_id != request.proposal_run_id:
        ref = next((ref for ref in request.source_refs if ref.run_id == request.proposal_run_id), None)
        if not ref or approval[1] and spoken.number(approval[1]) != len(request.proposal.items):
            raise CalendarFailure("forbidden", "请按完整待办范围重新确认批量操作")
        current, text = await verify_input(assistant, ref.run_id, ref.message_id)
    zone = assistant.calendar.zone
    today = current.created_at.astimezone(zone).date()
    if spoken.NO_COMMIT.search(text) or spoken.PREVIEW.search(text) or spoken.QUERY.search(text):
        raise CalendarFailure("forbidden", "未明确委托变更这组已排事项")
    for title, deadline in deadlines:
        clauses = [part for part in re.split(r"[，,。；;]", text) if title in part]
        if len(clauses) != 1:
            raise CalendarFailure("forbidden", "请逐项指定要修改的截止时间")
        _check_deadline(clauses[0], deadline, current.created_at.astimezone(zone))
    if not releases:
        return
    titles = {title for title, _, _ in releases}
    if len(releases) != len(request.proposal.items) and (
            spoken.MOVE.search(text) or spoken.CREATE.search(text) or spoken.OPTIMIZE.search(text)):
        raise CalendarFailure("forbidden", "混合安排需核对整组，不能只执行取消或完成")
    if len(releases) == len(request.proposal.items):
        clauses = [part for part in re.split(r"[，,。；;]|然后|但是|另外", text) if part.strip()]
        if len(clauses) == 1 and len({kind for _, kind, _ in releases}) == 1:
            # 共享一个终态动词时，数量或完整的并列清单必须恰好对应整组。
            count = re.search(rf"({spoken.NUMBER})(?:项|件事|个任务)", text)
            if (count and spoken.number(count[1]) == len(releases) and re.search(r"都|全部|一起", text)
                    and spoken.release_matches(text, count[0], releases[0][1], None, zone, today)):
                return
            name = "(?:" + "|".join(map(re.escape, sorted(titles, key=len, reverse=True))) + ")"
            group = re.search(rf"{name}(?:(?:、|和|与|及|以及){name})+", text)
            if group and len(titles) == len(releases):
                listed = re.findall(name, group[0])
                if (len(listed) == len(releases) and set(listed) == titles
                        and spoken.release_matches(text, group[0], releases[0][1], None, zone, today)):
                    return
        if any(not any(title in part for title in titles) for part in clauses):
            raise CalendarFailure("forbidden", "请先核对完整委托，不能只办理其中的终态动作")
    if len(titles) != len(releases) or any(
            not spoken.release_matches(text, title, action, start, zone, today) for title, action, start in releases):
        raise CalendarFailure("forbidden", "请明确每项已排事项的完成、取消或释放操作")


def verify_group_facts(text: str, prepared: PreparedCalendar, now: datetime) -> None:
    """先核明示的事实与截止。冲突确认不能代替对日期或时长的委托。"""
    record = spoken.RECORD.search(text)
    if not record and "全天" not in text and not _deadline_clauses(text):
        return
    names = {task.title for task in prepared.targets}
    shared = _shared_deadlines(text, names) if len(prepared.targets) > 1 else {}
    clauses = spoken.group_clauses(text, names)
    for task in prepared.targets:
        if task.status not in ACTIVE:
            continue
        scope = text.replace(task.title, "◆") if len(prepared.targets) == 1 else clauses.get(task.title, "")
        if task.title in shared or _deadline_clauses(scope):
            _check_deadline(shared.get(task.title, scope), task.deadline, now)
        if "全天" in scope:
            spoken.verify_all_day(scope, task.planning, now.date())
        elif record and scope:
            spoken.verify_record_precision(scope, task.planning)
            spoken.verify_item_time(scope, task.planning, now)


def require_direct(caller: CalendarCaller, prepared: PreparedCalendar, snapshot: CalendarSnapshot,
                   *, reported: bool = False, candidate: bool = False, reselect_from: TaskDeadline | None = None) -> None:
    reselect = reselect_from is not None
    if isinstance(prepared.intent, RequestCreateIntent) and not reselect:
        caller = replace(caller, text=spoken.creation_scope(caller, prepared, snapshot))
    if isinstance(prepared.intent, RequestFollowupIntent) and prepared.intent.feedback.contact_after:
        caller = replace(caller, text=_BEFORE_CONTACT.sub("", caller.text))
    text = caller.text
    target = prepared.targets[0]
    fact = False
    if (isinstance(prepared.intent, RequestCreateIntent) and len(prepared.targets) == 1
            and not prepared.unplaced and not target.planning.start):
        spoken.verify_unscheduled(text)
    if (len(prepared.targets) == 1 and isinstance(prepared.intent, RequestCreateIntent)
            and target.planning.start and not candidate and not reselect
            and (target.planning.kind == PersonalTaskKind.EVENT or spoken.RECORD.search(text))):
        spoken.verify_record_precision(text, target.planning)
        statement = text.strip().rstrip("。！")
        prefix = statement.removesuffix(target.title)
        scope = spoken.TIME.sub("时", spoken.WEEKDAY.sub("当天", prefix))
        fact = prefix != statement and re.fullmatch(
            r"我?(?:当天|今天|明天|后天)(?:时(?:[到至-]时)?)?我?(?:有(?:一场|一个|个)?)?", scope)
    action = spoken.CREATE if isinstance(prepared.intent, RequestCreateIntent) and not reselect else spoken.ACTION
    spoken.verify_commit_scope(text)
    if spoken.EXCLUDED.search(text) or not (action.search(text) or reported or candidate or fact):
        raise CalendarFailure("needs_confirmation", "当前输入未明确委托执行，请先展示方案或澄清")
    if reported:
        if not spoken.REPORTED.search(text):
            raise CalendarFailure("forbidden", "未核实对方已改期的事实，不能以报告登记")
        timing, stated, _ = spoken.parse_clocks(text)
        if not (stated if target.planning.start.kind == "datetime" else spoken.DATE.search(timing)):
            raise CalendarFailure("needs_confirmation", "对方尚未说明新的确切时间，请先核实")
    if reselect and not candidate and spoken.implicit_day_change(
            spoken.parse_clocks(text)[0], reselect_from, target.planning.start, snapshot.timezone):
        raise CalendarFailure("invalid_time", "改选只指定了钟点，须保留已展示的日期或明确指定新日期")
    existing = {task.id: task for task in snapshot.tasks}
    local_input = caller.current.created_at.astimezone(snapshot.timezone)
    today = local_input.date()
    clauses = {}
    if len(prepared.targets) > 1 and not candidate:
        names = {existing[t.id].title if t.id in existing else t.title for t in prepared.targets}
        if len(names) != len(prepared.targets):
            raise CalendarFailure("needs_preview", "整组有同名事项，请先核对每项的安排")
        clauses = spoken.group_clauses(text, names, direct=True,
                                      allow_shared_reminder=isinstance(prepared.intent, RequestCreateIntent))
    if isinstance(prepared.intent, RequestCreateIntent) and prepared.intent.plan_items:
        shared = _shared_deadlines(text, set(clauses)) if clauses else {}
        for task in prepared.targets:
            scope = clauses.get(task.title, text)
            if task.deadline and task.title not in shared and not _deadline_clauses(scope):
                raise CalendarFailure("needs_preview", "计划中增加了未明确委托的截止时间，请先核对")
    for target, change in zip(prepared.targets, prepared.check.changes, strict=True):
        before = existing.get(target.id)
        name = before.title if before else target.title
        if name not in text and not candidate:
            raise CalendarFailure("needs_confirmation", "请明确本次委托所含的事项，不能扩大办理范围")
        if before and not candidate:
            spoken.verify_same_name_target(text, snapshot, caller, target.id, name)
        if target.status in ("completed", "cancelled") and not spoken.release_matches(
                text, name, target.status, before.planning.start, snapshot.timezone, today):
            raise CalendarFailure("needs_preview" if len(prepared.targets) > 1 else "forbidden",
                                  "未明确说明该事项已经完成或授权取消该事项")
        if len(prepared.targets) == 1 and not candidate:
            spoken.verify_single_item(text, name)
        if (isinstance(prepared.intent, RequestUpdateIntent) and target.planning == before.planning
                and target.deadline != before.deadline):
            # 截止已按原话单独核对，不能拿新截止去比对未改动的执行时刻。
            for due in _deadline_clauses(text):
                caller = replace(caller, text=caller.text.replace(due, ""))
        moving = before and target.planning.start != before.planning.start
        if (not before or moving or reselect) and target.status in ACTIVE and target.planning.start and not candidate:
            # 同一句可以要求安排甲、取消乙。乙被点名并不表示它也要排入。
            parts = spoken.ITEM_SEPARATOR.split(text.replace("◆", "").replace(name, "◆"))
            if any("◆" in part and re.search(
                    r"取消|撤掉|撤销|删除|放弃|已(?:经)?(?:结束|完成|做完|办完)|(?:完成|做完|办完)(?:了)?◆", part)
                    for part in parts):
                raise CalendarFailure("needs_confirmation", "请先核对要排入和要结束的事项")
        if (moving or reselect) and target.status in ACTIVE and not candidate:
            if len(prepared.targets) == 1 and target.planning.start and not (
                    reported or spoken.MOVE.search(text) or spoken.CREATE.search(text) or spoken.OPTIMIZE.search(text)):
                raise CalendarFailure("needs_confirmation", "请明确改选的时段，取消或放弃不能作为改选")
            # 会议本身与它的提醒、跟进、截止是独立的时间。逐项定位动作，不能互换。
            for part in re.split(r"[，,。；;、]", text):
                scope = part.replace(name, "")
                if (len(prepared.targets) > 1 and not before.planning.start
                        and spoken.CREATE.search(text) and not spoken.MOVE.search(scope)):
                    scope = spoken.DUE_STAMP.sub("", scope)
                if name in part and spoken.RELATED_TIME.search(spoken.MOVE.split(scope, maxsplit=1)[0]):
                    raise CalendarFailure("needs_confirmation", "本轮涉及关联时间，请明确是否改动事项本身")
        if before and before.planning.start and target.status in ACTIVE and (
                before.planning.start != target.planning.start or before.planning.end_time != target.planning.end_time):
            releasing = not target.planning.start and spoken.release_matches(
                text, name, "release", before.planning.start, snapshot.timezone, today)
            if not target.planning.start and not releasing:
                raise CalendarFailure("forbidden", "未明确要求清空原执行时间，不能以空值代替改期")
            timing, exact, bounds = spoken.parse_clocks(text)
            if len(prepared.targets) == 1 and not candidate and not reselect and spoken.implicit_day_change(
                    timing, before.planning.start, target.planning.start, snapshot.timezone):
                raise CalendarFailure("needs_preview", "未指定新日期，跨日改期须先核对差异")
            if not releasing and (spoken.OPTIMIZE.search(text) or not exact and (bounds or not reported)):
                raise CalendarFailure("needs_preview", "由助理重新选择已有时段时，须先展示差异")
            if (len(prepared.targets) == 1 and not before.planning.end_time and target.planning.end_time
                    and not candidate and len(exact) < 2 and not spoken.DURATION.search(timing) and "全天" not in timing):
                raise CalendarFailure("needs_confirmation", "原事项结束未知，请明确结束或只改开始时刻")
            if change.before and not releasing and len(prepared.targets) == 1:
                duration_changed = not change.after or (
                    change.after.end - change.after.start != change.before.end - change.before.start)
                if duration_changed and not (spoken.DURATION.search(text) or len(exact) >= 2
                                             or re.search(r"结束|延长|缩短|时长", text)):
                    raise CalendarFailure("needs_preview", "原时长发生变化，请先核对起止")
        if not target.planning.busy and (not before or before.planning.busy) and not re.search(r"不占|透明|标为空闲", text):
            raise CalendarFailure("forbidden", "不能通过改为不占用来消除冲突")
    if len(prepared.targets) > 1:
        if spoken.OPTIMIZE.search(text) or not re.search(r"直接|都|全部|一起|把|请|同时", text):
            raise CalendarFailure("needs_preview", "没有明确的整组执行委托")
        if not candidate and any(t.status in ACTIVE for t in prepared.targets) and not any(
                spoken.CREATE.search(part) or spoken.MOVE.search(part) for part in clauses.values()):
            raise CalendarFailure("needs_preview", "没有明确的整组排期动作")
        for task, change in zip(prepared.targets, prepared.check.changes, strict=True):
            if candidate or task.status == "cancelled":
                continue
            prior = existing.get(task.id)
            part = clauses[prior.title if prior else task.title]
            if not task.planning.start or not spoken.scheduling_clause(part):
                raise CalendarFailure("needs_preview", "须逐项核对排期动作，请先展示差异")
            clause, stated, bounds = spoken.parse_clocks(part)
            if "全天" in clause:
                continue  # 在生成冲突或预览之前已按当地日期核对。
            if task.planning.start.kind != "datetime":
                raise CalendarFailure("needs_preview", "请逐项保留原日期和钟点精度")
            if bounds:
                raise CalendarFailure("needs_preview", "多项时间窗口须先展示整组安排")
            start = task.planning.start.value.astimezone(snapshot.timezone)
            end = task.planning.end_time.value.astimezone(snapshot.timezone) if task.planning.end_time else None
            if (prior and prior.planning.start and not stated
                    or prior and spoken.implicit_day_change(clause, prior.planning.start, task.planning.start, snapshot.timezone)
                    or not spoken.matches_span(clause, stated, start, end, today)):
                raise CalendarFailure("needs_preview", "指定日期或时刻与安排对象无法对应，请先展示差异")
            duration = spoken.DURATION.search(clause)
            if prior and prior.planning.start and not prior.planning.end_time and end and len(stated) < 2 and not duration:
                raise CalendarFailure("needs_preview", "原事项结束未知，请先核对增加的时长")
            if duration or len(stated) == 1 and change.before:
                expected = (timedelta(minutes=spoken.number(duration[1]) * (60 if duration[2] == "小时" else 1))
                            if duration else change.before.end - change.before.start)
                if not change.after or change.after.end - change.after.start != expected:
                    raise CalendarFailure("needs_preview", "没有保留原时长或指定时长，请先展示差异")
    spoken.verify_times(caller, prepared, snapshot.timezone)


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
        if intent.feedback.report.value in ("completed", "cancelled"):
            yield "tasks.status", {"task_id": intent.task_id, "expected_version": intent.feedback.expected_task_version,
                                   "status": intent.feedback.report.value}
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
    actions = _subactions(intent, ids, include_original=include_original, group=group)
    await preflight_calls(executor, caller.context, ((f"builtin.assistant.{op}", args) for op, args in actions))


async def preflight_calls(executor: "ToolExecutor | None", context: ToolExecutionContext,
                          calls: Iterable[tuple[str, dict]]) -> None:
    context = replace(context, approved=False, approval_operation_keys=None)
    for name, arguments in calls:
        if executor is None or name not in context.available_tool_names:
            raise CalendarFailure("forbidden", f"请先按授权发现并加载 {name}，未执行任何子动作")
        result = await executor.preflight_for_runtime(name, arguments, context, approved=False)
        if result.approval_required:
            raise CalendarFailure("approval_required", f"{name} 还需单独审批，未执行任何子动作")
        if result.is_error:
            raise CalendarFailure("forbidden", f"当前没有执行 {name} 的许可或参数无效，整组未执行")
