"""日程操作的前台来源、明示范围和下层工具许可。模型标签不授予权限。"""

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
import re
import sqlite3
from typing import TYPE_CHECKING, Iterable
from zoneinfo import ZoneInfo

from ..personal_tasks.calendar import ACTIVE
from ..personal_tasks.calendar_models import (
    CalendarPreferences, CalendarPreferencesSet, CalendarSnapshot, Constraints, Interval,
)
from ..personal_tasks.followup_models import FollowupFeedbackInput
from ..personal_tasks.models import PersonalTaskKind, TaskDeadline
from ..runtime.domain.facts import MessageRole, RunMessageKind
from ..runtime.domain.scope import RunScope, RunScopeKind
from ..tools.base import ToolExecutionContext
from .calendar_inputs import CalendarSubmission
from .calendar_planning import PreparedCalendar
from .calendar_reviews import CalendarFailure, inverse, receipts
from .calendar_service import CalendarCaller
from .models import (
    AssistantInputRef, AssistantRequest, AssistantTaskRef, RequestBatchIntent, RequestCreateIntent,
    RequestFollowupIntent, RequestStatusIntent, RequestUpdateIntent, TaskStatusAction, TaskUpdateAction,
)

if TYPE_CHECKING:
    from ..tools.executor import ToolExecutor
    from .service import AssistantService


FOREGROUND = RunScope(RunScopeKind.ASSISTANT, "personal", "foreground")
_NO_COMMIT = re.compile(r"不要|不用|不必|别(?!的)|暂不|不执行|不安排|不保存|先不|不想|没说|仅|只(?:想|看|查|需|给|规划|推荐|讨论)|"
                        r"没(?:有)?(?:让|要求|叫|打算|准备|取消)|不(?:打算|准备|同意|允许|去|应该|取消|撤销|撤掉)|未取消|不再|怎么|如何|为什么|能否|可否|吗|"
                        r"假如|如果|假设|举例|比如|是否|能不能|有空吗|何时|什么时候|哪(?:段|天)|先看|先给|[?？]|[“”「」\"]")
_PREVIEW = re.compile(r"规划|建议|推荐|方案|草案|预览|看看|可不可以")
_QUERY = re.compile(r"查询|查一下|查查|查阅|查看|看一下|看下|有哪些|有没有|有无|想知道|想了解|告诉我|列出|什么时候|多少|几时|几点|什么安排")
_CREATE = re.compile(r"(?<!的)安排|排进|排到|排好|排入|排上|约在|约到|定在|定到|放到|加到|记下|记到|记录|登记|创建|新增")
_AUXILIARY = re.compile(r"提醒|通知|叫我|闹钟|跟进|追踪|督促|联系|再问|问我|确认.*进度|检查.*进展")
_EXTERNAL = re.compile(r"(?:外部|其他|其它|第三方|公司|工作|共享|谷歌|苹果|钉钉|飞书)(?:的)?(?:日历|日程|忙闲)|google\s*(?:calendar|日历)|outlook|icloud", re.I)
_DO = re.compile(r"安排|排进|排到|排好|排入|排上|约在|约到|定在|定到|放到|加到|记下|记到|记录|登记|创建|新增|改到|改成|改为|挪到|调整到|改期|提前到|推迟到|延长到|取消|清除|清空|撤销|撤掉|完成|做完|办完|保留")
_REPORTED = re.compile(r"(?:对方|通知|刚刚|已经|已|临时).*(?:改|调整|提前|推迟|挪|延)")
_OPTIMIZE = re.compile(r"重排|重新(?:帮我)?(?:安)?排|优化|帮我选|找(?:个|一段|时间|空档)|另找|挪一挪")
_NUMBER = r"(?:\d{1,3}|[零一二两三四五六七八九十]{1,3})"
_TIME = re.compile(rf"(?P<period>凌晨|早上|上午|中午|下午|晚上)?\s*(?P<h>{_NUMBER})"
                   rf"(?:[:：](?P<m>[0-5]\d)|点(?P<cn>半|{_NUMBER}分?)?)")
_WEEKDAY = re.compile(r"(本|这|下)?周([一二三四五六日天])")
_MOVE = re.compile(r"改期(?:到|至|为)?|改到|改为|改成|挪到|调整到|推迟到|提前到")
_DATE = re.compile(r"今天|明天|后天|周[一二三四五六日天]|\d{1,2}月\d{1,2}[日号]|\d{4}-\d{2}-\d{2}")
_RELATED_TIME = re.compile(r"提醒|闹钟|跟进|截止|到期|联系时间|通知时间")
_DURATION = re.compile(rf"({_NUMBER})(?:个)?(小时|分钟)")
_LEAD = re.compile(rf"(?P<anchor>截止|到期|开始|执行)?(?:提前|前)(半|{_NUMBER})(?:个)?(小时|分钟)(?=提醒|通知|叫我|闹钟)")
_DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")}
_DIGITS["两"] = 2


def _number(value: str) -> int:
    if value.isdigit():
        return int(value)
    if "十" in value:
        tens, units = value.split("十", 1)
        return _DIGITS.get(tens or "一", -1) * 10 + _DIGITS.get(units or "零", -1)
    return _DIGITS.get(value, -1)


def _clock_parts(match: re.Match) -> tuple[int, int]:
    hour = _number(match["h"])
    minute = match["m"] or match["cn"] or "0"
    minute = 30 if minute == "半" else _number(minute.rstrip("分"))
    if match["period"] in ("中午", "下午", "晚上") and hour < 12:
        hour += 12
    return hour, minute


def _matches_time(match: re.Match, local: datetime) -> bool:
    hour, minute = _clock_parts(match)
    if not match["period"] and not match["m"] and 1 <= hour <= 12:
        return hour % 12 == local.hour % 12 and minute == local.minute
    return (hour, minute) == (local.hour, local.minute)


def verify_preferences(text: str, before: CalendarPreferences, after: CalendarPreferencesSet) -> None:
    """整周替换保留未委托的规则，逐项删除和重置整周分别核对。"""
    text = re.sub(r"不(?:可(?:以)?排|能排|允许安排|允许排)", "禁排", text)
    deleting = re.search(r"删除|移除", text)
    if (_NO_COMMIT.search(text) or _PREVIEW.search(text) or re.search(r"临时|这次|只限|查|办法|怎么|了解|想知道", text)
            or not re.search(r"可排|禁排|排期|排程|日程|安排时间|时间偏好", text)):
        raise CalendarFailure("forbidden", "长期调整可排时间需要本人明确委托")
    if before.timezone != after.timezone and after.timezone not in text:
        raise CalendarFailure("forbidden", "未明确要求调整时间偏好的时区")
    if not after.windows and not deleting:
        reset = re.fullmatch(r"(?:请|帮我|替我|把|将|我的?|的|每周|一周|全部|所有|整周|长期|默认|"
                             r"可排|日程|排期|安排|时间|偏好|窗口|规则|设置|清空|清除|重置|恢复|[，,。！!\s])+", text)
        if not reset or not re.search(r"清空|清除全部|重置|恢复默认", text):
            raise CalendarFailure("forbidden", "清空全部可排时间需要单独明确要求")
        return
    if not (re.search(r"以后|每周|每天|工作日|周末|长期|从今|默认|始终|记住", text)
            and re.search(r"设为|设置|改为|改成|改到|保存|记住|新增|增加|添加|删除|移除|禁止安排|只排|只许|只允许", text)):
        raise CalendarFailure("forbidden", "请明确要求长期设置可排时间")
    weekdays = "一二三四五六日"
    days = {weekdays.index(m[2].replace("天", "日")) + 1 for m in _WEEKDAY.finditer(text)}
    for span in re.finditer(r"周([一二三四五六日])(?:到|至|-)(?:周)?([一二三四五六日])", text.replace("周天", "周日")):
        first, last = weekdays.index(span[1]), weekdays.index(span[2])
        days.update((first + offset) % 7 + 1 for offset in range((last - first) % 7 + 1))
    if "每天" in text or "工作日" in text:
        days.update(range(1, 6))
    if "每天" in text or "周末" in text:
        days.update((6, 7))
    modes = {"allow": r"可排|只排|只许|只允许", "block": r"禁排|禁止安排",
             "prefer": r"优先|偏好", "avoid": r"尽量避开|尽量不排"}
    clocks = ["%02d:%02d" % _clock_parts(m) for m in _TIME.finditer(_WEEKDAY.sub("", text))]
    ranges = set(zip(clocks[::2], clocks[1::2]))
    removed = [w for w in before.windows if w not in after.windows]
    added = [w for w in after.windows if w not in before.windows]
    if deleting:
        if added or not removed:
            raise CalendarFailure("forbidden", "删除时只能移除指定的原有时间窗口")
    else:
        for old in removed:
            same_kind = [w for w in before.windows if w.weekday == old.weekday and w.mode == old.mode]
            if (old.weekday not in days or not re.search(modes[old.mode], text)
                    or not re.search(r"改为|改成|改到", text)
                    or not any(w.weekday == old.weekday for w in added)
                    or len(same_kind) > 1 and (old.start, old.end) not in ranges):
                raise CalendarFailure("forbidden", "请保留未明确修改的原有周规则，或在时间窗口编辑器逐项调整")
        ranges -= {(w.start, w.end) for w in removed}

    # 增删都要逐项核对星期、起止及方向。跨夜包含午夜两侧，删除最后一条也只核对该条。
    changed = removed if deleting else added
    if not changed:
        return
    if (not days or not ranges or len(clocks) % 2 or len({w.mode for w in changed}) != 1
            or len(days) > 1 and len(ranges) > 1):
        raise CalendarFailure("forbidden", "请逐个明确长期规则的星期、起止时间和可排或禁排方式")
    mode = changed[0].mode
    target = re.split(r"设为|改为|改成", text)[-1]
    stated = {m for m, pattern in modes.items() if re.search(pattern, target)}
    if not stated:
        stated = {m for m, pattern in modes.items() if re.search(pattern, text)}
    if stated != {mode}:
        raise CalendarFailure("forbidden", "可排或禁排类型与本轮请求不符")
    expected = set()
    for start, end in ranges:
        if start == end:
            raise CalendarFailure("forbidden", "请明确不同的窗口起止时间")
        for day in days:
            if start < end:
                expected.add((day, start, end))
            else:
                expected.add((day, start, "24:00"))
                if end != "00:00":
                    expected.add((day % 7 + 1, "00:00", end))
    actual = {(w.weekday, w.start, w.end) for w in (removed if deleting else after.windows) if w.mode == mode}
    if not expected <= actual or any((w.weekday, w.start, w.end) not in expected for w in changed):
        raise CalendarFailure("forbidden", "提交的整周窗口与明确指定的日期、时段或类型不一致")


def require_coverage(text: str, sources: list[str]) -> None:
    if _EXTERNAL.search(text) and not any(source != "local" for source in sources):
        raise CalendarFailure("needs_confirmation", "本轮要求核对外部日历，请补充来源或明确改为仅按本地日程办理")


def _auxiliary_only(part: str) -> bool:
    """仅略过独立的提醒、联系分句。另一件事后面有“提醒”，也不能省掉那件事。"""
    action = _AUXILIARY.search(part)
    if not action or _CREATE.search(part) or _MOVE.search(part):
        return False
    prefix = _DURATION.sub("", _TIME.sub("", _WEEKDAY.sub("", part[:action.start()])))
    return bool(re.fullmatch(r"(?:并|还|也|请|要|给我|帮我|记得|不|用|需要|再|额外|顺便|主动|设置|提前|半小时|"
                             r"截止|开始|到期|执行|之|前|后|在|今天|明天|后天|明早|明晚|今晚|早上|上午|下午|晚上|\s)*", prefix))


def _clocks(text: str) -> tuple[str, list[re.Match], list[tuple[str, re.Match]]]:
    """只看要办理的时间，原时刻、提醒和联系约定不算新安排的指定时刻。"""
    clauses = re.split(r"[，,。；;]", text)
    timing = "，".join(_LEAD.sub("", part) for index, part in enumerate(clauses)
                      if not index or not (_auxiliary_only(part) or part.endswith(("截止", "到期"))))
    timing = _MOVE.split(timing)[-1]
    # 保留原文位置，跨日区间的两个日期分别归属起点和终点。
    clocks = list(_TIME.finditer(_WEEKDAY.sub(lambda m: "·" * len(m[0]), timing)))
    exact, bounds = [], []
    for index, match in enumerate(clocks):
        prefix = match.string[:match.start()].rstrip()
        suffix = match.string[match.end():].lstrip()
        if len(clocks) == 2 and re.search(r"之间|时段内|找(?:个|一个|一段)?空", timing):
            bounds.append(("from_" if index == 0 else "until", match))
        elif re.match(r"[以之]?前", suffix) or re.search(r"(?:最晚|最迟|截止到?|不晚于)$", prefix):
            bounds.append(("until", match))
        elif re.match(r"[以之]?后", suffix) or re.search(r"(?:最早|不早于)$", prefix):
            bounds.append(("from_", match))
        else:
            exact.append(match)
    return timing, exact, bounds


def _week_cutoff(text: str, today: date, zone: ZoneInfo) -> datetime | None:
    deadline = re.search(r"(本|这|下)?周([一二三四五六日天])前", text)
    if not deadline:
        return None
    weekday = "一二三四五六日".index(deadline[2].replace("天", "日"))
    limit = today + timedelta(days=weekday - today.weekday())
    if deadline[1] == "下" or deadline[1] is None and limit <= today:
        limit += timedelta(days=7)
    return datetime.combine(limit, datetime.min.time(), zone)


def _relative_days(text: str, today: date) -> set[date]:
    """选时和落库复核共用原输入日，不能在生成候选以后才发现选错日子。"""
    days = {today + timedelta(days=n) for n, label in enumerate(("今天", "明天", "后天")) if label in text}
    for weekday in _WEEKDAY.finditer(text):
        if text[weekday.end():].startswith("前"):
            continue
        index = "一二三四五六日".index(weekday[2].replace("天", "日"))
        expected = today + timedelta(days=index - today.weekday())
        if weekday[1] == "下" or (weekday[1] is None and expected < today):
            expected += timedelta(days=7)
        days.add(expected)
    return days


def spoken_window(caller: CalendarCaller, command: CalendarSubmission, zone: ZoneInfo) -> Constraints | None:
    intent = command.intent
    if isinstance(intent, RequestUpdateIntent) and not command.constraints.duration_minutes:
        plan = intent.patch.planning
        if not plan or not (plan.event_time or plan.scheduled_time):
            # 清除具体时间后保留的“晚上”等原文不是新的排程窗口。
            return None
    if _AUXILIARY.search(caller.text) and not (_CREATE.search(caller.text) or _MOVE.search(caller.text)
            or _OPTIMIZE.search(caller.text) or _PREVIEW.search(caller.text)):
        # “写作加一个今天上午的提醒”里的上午不限制写作本身。
        return None
    timing, exact, bounds = _clocks(caller.text)
    today = caller.current.created_at.astimezone(zone).date()
    # 明确的周内截止随原请求保存，改选不使用下一轮的相对日期重新解释它。
    deadline = _week_cutoff(caller.text, today, zone)
    # “下午三点”已指定时刻。多项委托仅共享共同的日期和窗口，各行独立给出的时间仍逐行核对。
    group = (isinstance(intent, RequestBatchIntent)
             or isinstance(intent, RequestCreateIntent) and len(intent.plan_items or []) > 1)
    periods = set(re.findall(r"上午|下午(?!茶)|晚上", _TIME.sub("", timing)))
    days = _relative_days(timing, today)
    if group and (len(periods) > 1 or len(set(_DATE.findall(caller.text))) > 1 or len(_MOVE.findall(caller.text)) > 1):
        return Constraints(deadline=deadline) if deadline else None
    if len(periods) > 1:
        raise CalendarFailure("needs_confirmation", "请明确本项的可排窗口")
    day_only = (group or command.constraints.duration_minutes) and len(days) == 1 and not exact
    if not bounds and not periods and not day_only:
        return Constraints(deadline=deadline) if deadline else None
    if len(days) > 1:
        raise CalendarFailure("needs_confirmation", "请明确可排窗口对应的日期")
    day = next(iter(days), None)
    if day is None:
        if isinstance(intent, RequestCreateIntent):
            plan = (intent.plan_items or [intent])[0].planning
        else:
            plan = intent.patch.planning if isinstance(intent, RequestUpdateIntent) else None
        stamp = (plan.event_time or plan.scheduled_time) if plan else None
        if isinstance(intent, RequestFollowupIntent):
            stamp = intent.feedback.scheduled_time
        hint = stamp.value if stamp else command.constraints.from_
        if not isinstance(hint, datetime):
            raise CalendarFailure("needs_confirmation", "请明确可排时间所属的日期")
        day = hint.astimezone(zone).date()
    midnight = datetime.combine(day, datetime.min.time(), zone)
    if periods:
        lower, upper = {"上午": (9, 12), "下午": (13, 18), "晚上": (19, 21)}[periods.pop()]
        start, end = midnight.replace(hour=lower), midnight.replace(hour=upper)
    else:
        start, end = midnight, midnight + timedelta(days=1)
    for edge, match in bounds:
        hour, minute = _clock_parts(match)
        if not 0 <= hour < 24 or not 0 <= minute < 60:
            raise CalendarFailure("invalid_time", "委托时刻无效")
        bound = midnight.replace(hour=hour, minute=minute)
        if bound.utcoffset() != bound.replace(fold=1).utcoffset():
            raise CalendarFailure("needs_confirmation", "时限落在当地跳时或回拨，请明确实际时刻")
        if edge == "from_":
            start = max(start, bound)
        else:
            end = min(end, bound)
    if start >= end:
        raise CalendarFailure("invalid_time", "委托时段没有交集")
    return Constraints(from_=start, until=end, deadline=deadline)


def _matches_day(text: str, day: date, today: date) -> bool:
    """按原输入的当地日核对明确日期，周五前等截止表达由期限检查处理。"""
    if any(expected != day for expected in _relative_days(text, today)):
        return False
    exact = re.search(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})[日号]", text)
    if exact and (day.month != int(exact[2]) or day.day != int(exact[3]) or exact[1] and day.year != int(exact[1])):
        return False
    iso = re.search(r"\d{4}-\d{2}-\d{2}", text)
    return not iso or iso[0] == day.isoformat()


def matches_choice(text: str, choice: Interval | None, alternatives: list[Interval],
                   zone: ZoneInfo, title: str) -> bool:
    """只有完整指代候选的答复才能省略事项名。相同时刻不代表同一件事。"""
    if choice is None or choice not in alternatives:
        return False
    words = _WEEKDAY.sub("", text.replace(title, "", 1))
    ordinals = re.findall(r"第([一二三123])", words)
    if ordinals and (len(ordinals) != 1 or alternatives.index(choice) + 1 != _number(ordinals[0])):
        return False
    stamps = list(_TIME.finditer(words))
    if stamps:
        matching = [slot for slot in alternatives if _matches_time(stamps[0], slot.start.astimezone(zone))]
        if choice not in matching or not ordinals and len(matching) != 1:
            return False
        if len(stamps) > 1 and (len(stamps) != 2 or not _matches_time(stamps[1], choice.end.astimezone(zone))):
            return False
    elif not ordinals and len(alternatives) != 1:
        return False
    rest = re.sub(r"第[一二三123](?:项|个|段)?|今天|明天|后天", "", _TIME.sub("", words))
    return bool((ordinals or stamps or re.search(r"好|可以|这个|这段|安排|就去", words)) and re.fullmatch(
        r"(?:那|好|行|我|可以|就|请|帮我|把|按|选|选择|这个|这段|时间|时段|空档|改到|改成|安排|到|至|去|吧|了|的|[，,。！!\s])*", rest))


_DECISIONS = {
    "accept_overlap": r"保留所列重叠及风险|保留(?:原时间|原安排|重叠|冲突|两[项个])|允许重叠|接受(?:重叠|冲突)|就按原时间(?:办|安排)?|确认重叠|照常安排",
    "accept_risk": r"接受所列时间风险|接受(?:这个|该)?风险|(?:知道|明白)(?:了|这个)?风险，?(?:仍然?|还是)?(?:安排|保留)|仍然安排|确认风险",
    "accept_change": (r"(?:同意|接受|确认|执行|应用|保存|照办|可以|好的?|确定|安排)"
                      r"(?:(?:之前的|当前|这份|这个|这一|这版|最新|本|新|原)?(?:计划|安排|版本|版|提案|方案|改期|修改|变更|执行))?"
                      r"|(?:就)?按(?:之前的|当前|这份|这个|最新|本|新|原)?(?:计划|安排|版本|版|提案|方案|时间|这个)(?:来|办|排|执行|安排)?"),
    "abandon": r"算了|放弃本次请求|放弃|不要了|不办了|撤回|作废|取消(?:这次|本次|提案|计划|修改|申请)",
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


def matches_group(text: str, count: int) -> bool:
    choice = re.fullmatch(rf"(?:那|就|请|帮我|直接|把)*这({_NUMBER})(?:个任务|项|件事)(?:都|一起|直接|全部)*"
                          r"(?:排好|排进|安排|安排好|安排进去|排进去)(?:本周|这周)?[吧。！!]*", text.strip())
    if not choice:
        choice = re.fullmatch(rf"(?:那|就|请|帮我|直接)*(?:安排好?|排好)这({_NUMBER})(?:个任务|项|件事)[吧。！!]*", text.strip())
    return bool(choice and _number(choice[1]) == count)


def decision_matches(text: str, decision: str, request: AssistantRequest,
                     pending: list[AssistantRequest], zone: ZoneInfo, today: date) -> None:
    choice = text.strip().rstrip("。！!")
    review = request.payload.calendar_review
    changes = review.check.changes
    if decision == "accept_change" and len(pending) == 1 and len(changes) > 1 and matches_group(choice, len(changes)):
        if re.search(r"[这本]周", choice):
            week = datetime.combine(today - timedelta(days=today.weekday()), datetime.min.time(), zone)
            if any(not c.after or c.after.start < week or c.after.end > week + timedelta(days=7) for c in changes):
                raise CalendarFailure("forbidden", "原方案不完全在本周内，请先按新范围修订再确认")
        return

    # 标题和时间只能限定本版的对象，不能把与安排无关的“同意/确认”当作接受。
    dates = re.search(r"今天|明天|后天|周[一二三四五六日天]", choice)
    clocks = list(_TIME.finditer(_WEEKDAY.sub("", choice)))
    stated = clocks[0] if clocks else None
    if len(changes) > 1 and (dates or stated):
        # 仅点出同组中的一个时刻，不是对整个提案的确认。
        for change in changes:
            slot = change.after or change.before
            if not slot or len(clocks) > 1 or not _matches_day(choice, slot.start.astimezone(zone).date(), today) or (
                    stated and not _matches_time(stated, slot.start.astimezone(zone))):
                raise CalendarFailure("forbidden", "所指时间只涉及部分事项，请明确确认整组或先修订范围")
    if len(pending) > 1 or stated or dates:
        matches = set()
        for item in pending:
            for change in item.payload.calendar_review.check.changes:
                if len(pending) > 1 and change.title not in choice:
                    continue
                slot = change.after or change.before
                if slot:
                    start = slot.start.astimezone(zone)
                    if not _matches_day(choice, start.date(), today) or stated and not _matches_time(stated, start):
                        continue
                elif stated:
                    continue
                matches.add(item.id)
        if matches != {request.id}:
            raise CalendarFailure("forbidden", "请明确要办理的待决事项和时间")
    titles = {c.title for c in changes}
    mentioned = set()
    for title in sorted(titles, key=len, reverse=True):
        if title in choice:
            mentioned.add(title)
            choice = choice.replace(title, "")
    if len(changes) > 1 and mentioned:
        if len(mentioned) != len(changes):
            raise CalendarFailure("forbidden", "只提及了部分事项，不能据此办理整组")
        choice = re.sub(r"和|以及|与", "", choice)
    choice = _TIME.sub("", _WEEKDAY.sub("", choice))
    choice = re.sub(r"今天|明天|后天|[，、,\s]", "", choice)
    if review.undo_of and decision == "accept_change" and re.fullmatch(r"(?:我)?(?:同意|确认|执行)撤销", choice):
        return
    if not re.fullmatch(r"(?:我|那|就|请|帮我|决定|确认|明确|可以|好|把|的|这次|这项|本次|都)*"
                        rf"(?:{_DECISIONS[decision]})(?:吧|了|的|这次|本次|这项|安排|提案|计划|申请|修改|冲突)*", choice):
        raise CalendarFailure("forbidden", "这条输入没有明确选择当前处理方式")


def verified_inverse(db: sqlite3.Connection, caller: CalendarCaller, receipt_id: str) -> CalendarSubmission:
    """核对首次提出撤销的整句和原回执。后续接受预览只针对已展示的具体版本。"""
    text = caller.text.strip()
    if (_NO_COMMIT.search(text) or _PREVIEW.search(text)
            or not re.search(r"撤销|撤掉|还原|恢复原|退回", text)):
        raise CalendarFailure("forbidden", "请明确要撤销哪次日程操作")
    command = inverse(db, "tool", receipt_id)
    recent = receipts(db, "tool", None)
    receipt = next((item for item in recent if item.receipt_id == receipt_id), None)
    if not receipt:
        receipt = receipts(db, "tool", receipt_id)[0]
    titles = [change.title for change in receipt.changes]
    quantity = re.search(rf"({_NUMBER})(?:项|件事|个任务)", text)
    if quantity and _number(quantity[1]) != len(titles):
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


def _check_deadline(text: str, *, clearing: bool) -> None:
    deadline = r"(?:截止|期限|到期)"
    remove = r"(?:取消|删除|去掉|清除|清空|移除|解除|不设)"
    if (not re.search(deadline, text) or _NO_COMMIT.search(text) or _QUERY.search(text)
            or clearing and not re.search(rf"{remove}[^，,。；;]*{deadline}|{deadline}[^，,。；;]*{remove}", text)):
        raise CalendarFailure("forbidden", "改动或清除截止时间需要单独明确说明")


def verify_feedback_fields(text: str, feedback: FollowupFeedbackInput) -> None:
    """使用实际生效的反馈字段，不能借改期清空截止或替用户增加联系约定。"""
    fields = feedback.model_fields_set
    if "deadline" in fields:
        _check_deadline(text, clearing=feedback.deadline is None)
    if fields & {"next_contact", "contact_after"} and not _AUXILIARY.search(text):
        raise CalendarFailure("forbidden", "改动后续联系约定需要明确说明")


def verify_task_fields(text: str, prepared: PreparedCalendar, snapshot: CalendarSnapshot) -> None:
    """逐个核对原事务的实际差异，单项、组内和预览都不能借排程移除原限制。"""
    existing = {task.id: task for task in snapshot.tasks}
    for target in prepared.targets:
        before = existing.get(target.id)
        if not before:
            continue
        if target.deadline != before.deadline:
            _check_deadline(text, clearing=target.deadline is None)
        if (target.title != before.title and target.title not in text
                or target.description != before.description and not re.search(r"说明|描述|备注", text)):
            raise CalendarFailure("forbidden", "改期不能附带未委托的标题或说明变更")
        if before.planning.start and target.planning.kind != before.planning.kind:
            kind = "事件" if target.planning.kind == PersonalTaskKind.EVENT else "任务"
            if not re.search(rf"(?:转为|改为|转换为|改成){kind}", text):
                raise CalendarFailure("forbidden", "仅改期不能转换事项类型并停止原有联动")
        if target.planning.related_task_id != before.planning.related_task_id:
            new = existing.get(target.planning.related_task_id)
            if new:
                allowed = new.title in text and re.search(r"关联|绑定|准备", text)
            else:
                allowed = re.search(r"解绑|(?:解除|取消|移除|清除|去掉)[^，,。；;]*(?:关联|绑定)", text)
            if len(prepared.targets) > 1 or before.title not in text or not allowed or _NO_COMMIT.search(text):
                raise CalendarFailure("forbidden", "请明确单独修改此项与事件的关联，再重新排程")


def verify_initial(text: str, intent: RequestCreateIntent, previous: RequestCreateIntent | None = None) -> None:
    negative = r"(?:不(?:用|要|必|需要|准|再)?|没让|别|无须|无需|禁止|取消|关闭)(?:给我|再|任何|主动|自动|额外|设置|提前)*"
    reminder = r"(?:提醒|通知|叫我|闹钟)"
    contact = r"(?:跟进|追踪|盯|督促|再问|问我|确认.*进度|检查.*进展)"
    rows = intent.plan_items or [intent]
    for index, item in enumerate(rows):
        if not item.reminders:
            continue
        if previous and previous.plan_items and index < len(previous.plan_items):
            prior = previous.plan_items[index]
            if (prior.title, prior.reminders) == (item.title, item.reminders):
                continue
        scope = text
        if len(rows) > 1:
            clauses = [part for part in re.split(r"[，,。；;、]", text) if item.title in part]
            if len(clauses) != 1 or (sum(r.title in clauses[0] for r in rows) > 1
                                     and not re.search(r"都|全部|每项|各自", clauses[0])):
                raise CalendarFailure("forbidden", "请明确提醒对应的事项")
            scope = clauses[0]
        if not re.search(reminder, scope) or re.search(negative + reminder, scope):
            raise CalendarFailure("forbidden", f"本轮未明确委托给“{item.title}”添加提醒")
        leads = list(_LEAD.finditer(scope))
        if leads:
            expected = []
            for lead in leads:
                offset = 30 if lead[2] == "半" else _number(lead[2]) * (60 if lead[3] == "小时" else 1)
                anchor = ("before_deadline" if lead["anchor"] in ("截止", "到期") else
                          "before_event" if item.planning and item.planning.kind == "event" else "before_scheduled")
                expected.append((anchor, offset))
            actual = [(rule.kind, getattr(rule, "offset_minutes", None)) for rule in item.reminders]
            if sorted(actual) != sorted(expected):
                raise CalendarFailure("forbidden", "提前提醒的依据和分钟数需要与本项委托一致")
    if intent.initial_followup:
        quote = intent.initial_followup.source_quote
        verify_quote(text, quote)
        if not re.search(contact, quote) or re.search(negative + contact, text):
            raise CalendarFailure("forbidden", "原文中没有明确的跟进约定")


def _same_name_target(text: str, snapshot: CalendarSnapshot, caller: CalendarCaller, target_id: str, title: str) -> None:
    matches = [task for task in snapshot.tasks if task.status in ACTIVE and task.title == title]
    if len(matches) <= 1:
        return
    # 只有改期指令前半句能定位原事项，目标时间不能拿来消除同名歧义。
    scope = _MOVE.split(text, maxsplit=1)[0]
    clock = _TIME.search(_WEEKDAY.sub("", scope))
    today = caller.current.created_at.astimezone(snapshot.timezone).date()
    selected = []
    for item in matches:
        if not item.planning.start:
            continue
        raw = item.planning.start.value
        local = raw.astimezone(snapshot.timezone) if isinstance(raw, datetime) else None
        if clock and (not local or not _matches_time(clock, local)):
            continue
        if _matches_day(scope, local.date() if local else raw, today):
            selected.append(item.id)
    if selected != [target_id] or not (clock or re.search(r"今天|明天|后天|周|月|\d{4}-\d\d-", scope)):
        raise CalendarFailure("needs_confirmation", "有同名事项，请提供原日期或时刻以明确目标")


def _release_matches(text: str, title: str, action: str, start: TaskDeadline | None,
                     zone: ZoneInfo, today: date) -> bool:
    # 对象须为终止动作的宾语或已结束的主体。“取消组会的提醒”不能结束组会。
    masked = text.replace("◆", "").replace(title, "◆")
    clauses = [part for part in re.split(r"[，,。；;]|然后|但是|另外", masked) if "◆" in part]
    if len(clauses) != 1:
        return False
    clause = re.sub(r"[\s！!]", "", clauses[0])
    if start:
        local = start.value.astimezone(zone) if start.kind == "datetime" else None
        if not _matches_day(clause, local.date() if local else start.value, today):
            return False
        clause = _WEEKDAY.sub("", clause)
        for stamp in _TIME.finditer(clause):
            if not local or not _matches_time(stamp, local):
                return False
        clause = re.sub(r"今天|明天|后天|\d{4}-\d{2}-\d{2}|(?:\d{4}年)?\d{1,2}月\d{1,2}[日号]", "", _TIME.sub("", clause))
    if action == "release":
        return not re.search(r"提醒|跟进|联系|截止|通知", clause) and bool(
            re.search(r"清除|清空|取消.*(?:时间|安排)|暂不定|不占|透明|标为空闲", clause))
    # 撤销必须凭原回执走反向操作，不能退化成逐项取消。
    verb = r"(?:完成|做完|办完|结束)" if action == "completed" else "取消"
    words = r"(?:请|帮我|替我|我|把|将|就|这|那|项|已经|已|刚刚|刚|现在|直接|都|一起|全部|也|的|了|吧|标记为|标为|设为|确认)*"
    return bool(re.fullmatch(rf"{words}(?:◆{words}{verb}|{verb}{words}◆){words}", clause))


async def require_release_batch(assistant: "AssistantService", context: ToolExecutionContext,
                                request: AssistantRequest) -> None:
    releases = []
    for item in request.proposal.items:
        if not isinstance(item.target, AssistantTaskRef):
            continue
        before = item.target.planning.to_domain()
        if not before.start:
            continue
        command = item.command
        if isinstance(command, TaskStatusAction) and command.status in ("completed", "cancelled"):
            releases.append((item.target.title, command.status, before.start))
        elif isinstance(command, TaskUpdateAction) and command.patch.planning:
            after = command.patch.planning.to_domain(before)
            if not after.start or before.busy and not after.busy:
                releases.append((item.target.title, "release", before.start))
    if not releases:
        return
    current, text = await foreground_input(assistant, context)
    # 已有普通提案的确认或断点续办仍须能回查原委托，不能将无关输入视作整组同意。
    approval = re.fullmatch(rf"(?:{_DECISIONS['accept_change']}|继续(?:刚才的)?(?:这)?({_NUMBER})(?:项|个任务))[。！!]*",
                            text.strip())
    if approval and current.run_id != request.proposal_run_id:
        ref = next((ref for ref in request.source_refs if ref.run_id == request.proposal_run_id), None)
        if not ref or approval[1] and _number(approval[1]) != len(request.proposal.items):
            raise CalendarFailure("forbidden", "请按完整待办范围重新确认批量操作")
        current, text = await verify_input(assistant, ref.run_id, ref.message_id)
    zone = assistant.calendar.zone
    today = current.created_at.astimezone(zone).date()
    if _NO_COMMIT.search(text) or _PREVIEW.search(text) or _QUERY.search(text):
        raise CalendarFailure("forbidden", "未明确委托变更这组已排事项")
    titles = {title for title, _, _ in releases}
    if len(releases) == len(request.proposal.items):
        clauses = [part for part in re.split(r"[，,。；;]|然后|但是|另外", text) if part.strip()]
        if len(clauses) == 1 and len({kind for _, kind, _ in releases}) == 1:
            # 共享一个终态动词时，数量或完整的并列清单必须恰好对应整组。
            count = re.search(rf"({_NUMBER})(?:项|件事|个任务)", text)
            if (count and _number(count[1]) == len(releases) and re.search(r"都|全部|一起", text)
                    and _release_matches(text, count[0], releases[0][1], None, zone, today)):
                return
            name = "(?:" + "|".join(map(re.escape, sorted(titles, key=len, reverse=True))) + ")"
            group = re.search(rf"{name}(?:(?:、|和|与|及|以及){name})+", text)
            if group and len(titles) == len(releases):
                listed = re.findall(name, group[0])
                if (len(listed) == len(releases) and set(listed) == titles
                        and _release_matches(text, group[0], releases[0][1], None, zone, today)):
                    return
        if any(not any(title in part for title in titles) for part in clauses):
            raise CalendarFailure("forbidden", "请先核对完整委托，不能只办理其中的终态动作")
    if len(titles) != len(releases) or any(
            not _release_matches(text, title, action, start, zone, today) for title, action, start in releases):
        raise CalendarFailure("forbidden", "请明确每项已排事项的完成、取消或释放操作")


def _single_item_scope(text: str, name: str) -> None:
    """只允许本项与其时间限制、提醒和跟进分句。无法对应的并列事项先走整组预览。"""
    masked = text.replace("◆", "").replace(name, "◆")
    count = re.search(rf"({_NUMBER})(?:项|件事|个任务)", masked)
    if count and _number(count[1]) > 1:
        raise CalendarFailure("needs_preview", "请先展示整组安排，不能只办理其中一项")
    for part in re.split(r"[，,。；;、]|以及|还有|然后|另外|和|与", masked):
        if not part or "◆" in part or _auxiliary_only(part):
            continue
        scope = _TIME.sub("", _WEEKDAY.sub("", part))
        scope = _DURATION.sub("", _MOVE.sub("", scope))
        if re.fullmatch(r"(?:明天|今天|后天|本周|这周|下周|上午|下午|晚上|中午|凌晨|给我|帮我|请|在|从|到|至|改|前|后|之|以|"
                        r"最早|最晚|最迟|截止|不得晚于|不晚于|不早于|开始|结束|之间|时段内|要|只|需|连续|(?:清空|清除)执行时间|"
                        r"就|那|还|你|来|自己|定|时长|估计|估时|保留(?:重叠)?|允许重叠|直接|安排|[！!\s])*", scope):
            continue
        raise CalendarFailure("needs_preview", "有分句无法归入本项，请先核对完整安排")


def _implicit_day_change(timing: str, before: TaskDeadline | None, after: TaskDeadline | None, zone: ZoneInfo) -> bool:
    if not before or not after or _DATE.search(timing):
        return False
    old, new = before.value, after.value
    old_day = old.astimezone(zone).date() if isinstance(old, datetime) else old
    new_day = new.astimezone(zone).date() if isinstance(new, datetime) else new
    return old_day != new_day


def _matches_span(timing: str, times: list[re.Match], start: datetime, end: datetime | None, today: date) -> bool:
    """两个钟点之间若有日期，只约束结束。没说跨日时不允许模型多排一天。"""
    if not times:
        return _matches_day(timing, start.date(), today)
    if not _matches_time(times[0], start):
        return False
    if len(times) == 1:
        return _matches_day(timing, start.date(), today)
    if len(times) != 2 or end is None or not _matches_time(times[1], end):
        return False
    between = timing[times[0].end():times[1].start()]
    link = re.search(r"到|至|[-–—]", between)
    if not link or not _matches_day(timing[:times[0].end() + link.start()], start.date(), today):
        return False
    finish = between[link.end():]
    if _DATE.search(finish):
        return _matches_day(finish, end.date(), today)
    overnight = "次日" in finish or end.time() < start.time()
    return end.date() == start.date() + timedelta(days=int(overnight))


def require_direct(caller: CalendarCaller, prepared: PreparedCalendar, snapshot: CalendarSnapshot,
                   *, reported: bool = False, candidate: bool = False, reselect_from: TaskDeadline | None = None) -> None:
    text = caller.text
    target = prepared.targets[0]
    reselect = reselect_from is not None
    fact = False
    if (len(prepared.targets) == 1 and isinstance(prepared.intent, RequestCreateIntent)
            and target.planning.start and not candidate and not reselect
            and (target.planning.kind == PersonalTaskKind.EVENT or re.search(r"记下|记录|登记", text))):
        # “记下”等动词只授权记录事实，不能替代事实本身的日期、钟点和时长。
        timing, stated, _ = _clocks(text)
        has_end = bool(len(stated) == 2 or _DURATION.search(timing) or "全天" in timing)
        if (not _DATE.search(timing) or (target.planning.start.kind == "datetime") != bool(stated)
                or bool(target.planning.end_time) != has_end):
            raise CalendarFailure("needs_confirmation", "请按原话保留事件日期和起止精度，缺失的时刻须先确认")
        statement = text.strip().rstrip("。！")
        prefix = statement.removesuffix(target.title)
        scope = _TIME.sub("时", _WEEKDAY.sub("当天", prefix))
        fact = prefix != statement and re.fullmatch(
            r"我?(?:当天|今天|明天|后天)(?:时(?:[到至-]时)?)?我?(?:有(?:一场|一个|个)?)?", scope)
    action = _CREATE if isinstance(prepared.intent, RequestCreateIntent) and not reselect else _DO
    if (_NO_COMMIT.search(text) or _PREVIEW.search(text) or _QUERY.search(text)
            or not (action.search(text) or reported or candidate or fact)):
        raise CalendarFailure("needs_confirmation", "当前输入未明确委托执行，请先展示方案或澄清")
    if reported:
        if not _REPORTED.search(text):
            raise CalendarFailure("forbidden", "未核实对方已改期的事实，不能以报告登记")
        timing, stated, _ = _clocks(text)
        if not (stated if target.planning.start.kind == "datetime" else _DATE.search(timing)):
            raise CalendarFailure("needs_confirmation", "对方尚未说明新的确切时间，请先核实")
    if reselect and not candidate and _implicit_day_change(
            _clocks(text)[0], reselect_from, target.planning.start, snapshot.timezone):
        raise CalendarFailure("invalid_time", "改选只指定了钟点，须保留已展示的日期或明确指定新日期")
    existing = {task.id: task for task in snapshot.tasks}
    today = caller.current.created_at.astimezone(snapshot.timezone).date()
    for target, change in zip(prepared.targets, prepared.check.changes, strict=True):
        before = existing.get(target.id)
        name = before.title if before else target.title
        if name not in text and not candidate:
            raise CalendarFailure("needs_confirmation", "请明确本次委托所含的事项，不能扩大办理范围")
        if before and not candidate:
            _same_name_target(text, snapshot, caller, target.id, name)
        if target.status in ("completed", "cancelled") and not _release_matches(
                text, name, target.status, before.planning.start, snapshot.timezone, today):
            raise CalendarFailure("needs_preview" if len(prepared.targets) > 1 else "forbidden",
                                  "未明确说明该事项已经完成或授权取消该事项")
        if len(prepared.targets) == 1 and not candidate:
            _single_item_scope(text, name)
        moving = before and target.planning.start != before.planning.start
        if (moving or reselect) and target.status in ACTIVE and not candidate:
            if len(prepared.targets) == 1 and target.planning.start and not (
                    reported or _MOVE.search(text) or _CREATE.search(text) or _OPTIMIZE.search(text)):
                raise CalendarFailure("needs_confirmation", "请明确改选的时段，取消或放弃不能作为改选")
            # 会议本身与它的提醒、跟进、截止是独立的时间。逐项定位动作，不能互换。
            for part in re.split(r"[，,。；;、]", text):
                if name in part and _RELATED_TIME.search(_MOVE.split(part.replace(name, ""), maxsplit=1)[0]):
                    raise CalendarFailure("needs_confirmation", "本轮涉及关联时间，请明确是否改动事项本身")
        if before and before.planning.start and target.status in ACTIVE and (
                before.planning.start != target.planning.start or before.planning.end_time != target.planning.end_time):
            releasing = not target.planning.start and _release_matches(
                text, name, "release", before.planning.start, snapshot.timezone, today)
            timing, exact, bounds = _clocks(text)
            if len(prepared.targets) == 1 and not candidate and not reselect and _implicit_day_change(
                    timing, before.planning.start, target.planning.start, snapshot.timezone):
                raise CalendarFailure("needs_preview", "未指定新日期，跨日改期须先核对差异")
            if not releasing and (_OPTIMIZE.search(text) or not exact and (bounds or not reported)):
                raise CalendarFailure("needs_preview", "由助理重新选择已有时段时，须先展示差异")
            if (before.planning.kind == PersonalTaskKind.EVENT and not before.planning.end_time
                    and target.planning.end_time and not candidate and len(exact) < 2 and not _DURATION.search(timing)):
                raise CalendarFailure("needs_confirmation", "原事件结束未知，请明确结束或只改开始时刻")
            if change.before and not releasing and len(prepared.targets) == 1:
                duration_changed = not change.after or (
                    change.after.end - change.after.start != change.before.end - change.before.start)
                if duration_changed and not (_DURATION.search(text) or len(exact) >= 2
                                             or re.search(r"结束|延长|缩短|时长", text)):
                    raise CalendarFailure("needs_preview", "原时长发生变化，请先核对起止")
        if not target.planning.busy and (not before or before.planning.busy) and not re.search(r"不占|透明|标为空闲", text):
            raise CalendarFailure("forbidden", "不能通过改为不占用来消除冲突")
    if len(prepared.targets) > 1:
        if _OPTIMIZE.search(text) or not re.search(r"直接|都|全部|一起|把|请|同时", text):
            raise CalendarFailure("needs_preview", "没有明确的整组执行委托")
        if not candidate:
            names = {existing[t.id].title if t.id in existing else t.title for t in prepared.targets}
            count = re.search(rf"({_NUMBER})(?:项|件事|个任务)", text)
            # 先遮住完整标题，避免标题自带连接词。列表中未匹配的事项不能被静默略过。
            pattern = re.compile("|".join(map(re.escape, sorted(names, key=len, reverse=True))))
            terms = pattern.findall(text)
            masked = pattern.sub("◆", text.replace("◆", ""))
            clauses = re.split(r"[，,；;。、]|以及|还有|和|与|及", masked.strip("。！!"))
            if (len(set(terms)) != len(prepared.targets) or count and _number(count[1]) != len(names)
                    or any("◆" not in clause for clause in clauses)):
                raise CalendarFailure("needs_preview", "提交项与本轮完整清单不一致，请先检查范围")
        # 数量相同并不说明每个时刻都属于正确的事项。无法逐项定位时保留预览。
        parts = re.split(r"[，,；;。、]", text)
        for task, change in zip(prepared.targets, prepared.check.changes, strict=True):
            prior = existing.get(task.id)
            title = prior.title if prior else task.title
            clauses = [s for s in parts if title in s]
            if task.status == "cancelled":
                if len(clauses) != 1 or not re.search(r"取消|撤掉|撤销", clauses[0]):
                    raise CalendarFailure("needs_preview", "须逐项明确取消对象")
                continue
            if candidate:
                continue
            if len(clauses) != 1 or not task.planning.start or task.planning.start.kind != "datetime":
                raise CalendarFailure("needs_preview", "须逐项核对安排时间，请先展示差异")
            clause, stated, bounds = _clocks(clauses[0])
            if bounds:
                raise CalendarFailure("needs_preview", "多项时间窗口须先展示整组安排")
            start = task.planning.start.value.astimezone(snapshot.timezone)
            end = task.planning.end_time.value.astimezone(snapshot.timezone) if task.planning.end_time else None
            if (prior and prior.planning.start and not stated
                    or prior and _implicit_day_change(clause, prior.planning.start, task.planning.start, snapshot.timezone)
                    or not _matches_span(clause, stated, start, end, today)):
                raise CalendarFailure("needs_preview", "指定日期或时刻与安排对象无法对应，请先展示差异")
            duration = _DURATION.search(clause)
            if duration or len(stated) == 1 and change.before:
                expected = (timedelta(minutes=_number(duration[1]) * (60 if duration[2] == "小时" else 1))
                            if duration else change.before.end - change.before.start)
                if not change.after or change.after.end - change.after.start != expected:
                    raise CalendarFailure("needs_preview", "没有保留原时长或指定时长，请先展示差异")
    _time_scope(caller, prepared, snapshot.timezone)


def _time_scope(caller: CalendarCaller, prepared: PreparedCalendar, zone: ZoneInfo) -> None:
    """只核对能从委托明确提取的期限；相对日期以原输入日为准。"""
    text = caller.text
    today = caller.current.created_at.astimezone(zone).date()
    week = today - timedelta(days=today.weekday())
    deadline = _week_cutoff(text, today, zone)
    for target, change in zip(prepared.targets, prepared.check.changes, strict=True):
        if target.status not in ACTIVE or not target.planning.start:
            continue
        if change.after:
            start, end = change.after.start.astimezone(zone), change.after.end.astimezone(zone)
        else:
            raw = target.planning.start.value
            start = end = raw.astimezone(zone) if isinstance(raw, datetime) else datetime.combine(raw, datetime.min.time(), zone)
        if deadline and end > deadline:
            raise CalendarFailure("invalid_time", "安排超出了用户指定的周内截止日期")
        if not deadline and re.search(r"[这本]周", text):
            if start.date() < week or end > datetime.combine(week + timedelta(days=7), datetime.min.time(), zone):
                raise CalendarFailure("invalid_time", "安排不在本周委托范围")
        if len(prepared.targets) == 1:
            timing, times, _ = _clocks(text)
            if (times and target.planning.start.kind != "datetime"
                    or not _matches_span(timing, times, start, end if change.after else None, today)):
                raise CalendarFailure("invalid_time", "安排日期或起止与指定时间不一致")
            duration = _DURATION.search(timing)
            if duration and not re.search(r"提前|提醒|推迟|延后|跟进", timing):
                minutes = _number(duration[1]) * (60 if duration[2] == "小时" else 1)
                if not change.after or change.after.end - change.after.start != timedelta(minutes=minutes):
                    raise CalendarFailure("invalid_time", "安排与委托时长不一致")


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
