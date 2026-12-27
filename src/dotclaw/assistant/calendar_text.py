"""从前台原文核对日期、窗口、清单和选择。不以模型生成的参数代替用户表达。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import re
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from ..personal_tasks.calendar import ACTIVE
from ..personal_tasks.calendar_models import (
    CalendarPreferences, CalendarPreferencesSet, CalendarSnapshot, Constraints, Interval,
)
from ..personal_tasks.models import TaskDeadline, TaskPlanning
from .calendar_inputs import CalendarSubmission
from .calendar_planning import PreparedCalendar
from .calendar_reviews import CalendarFailure
from .models import (
    AssistantRequest, ReminderRule, RequestBatchIntent, RequestCreateIntent, RequestFollowupIntent, RequestUpdateIntent,
)

if TYPE_CHECKING:
    from .calendar_service import CalendarCaller


NO_COMMIT = re.compile(r"不要|不用|不必|别(?!的)|暂不|不执行|不安排|不保存|先不|不想|没说|仅|只(?:想|看|查|需|给|规划|推荐|讨论)|"
                        r"没(?:有)?(?:让|要求|叫|打算|准备|取消)|不(?:打算|准备|同意|允许|去|应该|取消|撤销|撤掉)|未取消|不再|怎么|如何|为什么|能否|可否|吗|"
                        r"假如|如果|假设|举例|比如|是否|能不能|有空吗|何时|什么时候|哪(?:段|天)|先看|先给|[?？]|[“”「」\"]")
# 否定可出现在局部清单中。仅排除本身就是时间约束或拒绝附加动作的表达。
EXCLUDED = re.compile(r"不(?!早于|晚于|得晚于|占|提醒|通知|跟进|联系|再问)|排除|暂缓|暂停|放一放|先放下|先搁置|除外|跳过|无须|无需")
PREVIEW = re.compile(r"规划|建议|推荐|方案|草案|预览|看看|可不可以")
QUERY = re.compile(r"查询|查一下|查查|查阅|查看|看一下|看下|有哪些|有没有|有无|想知道|想了解|告诉我|列出|什么时候|多少|几时|几点|什么安排")
CREATE = re.compile(r"(?<!的)安排|排进|排到|排好|排入|排上|约在|约到|定在|定到|放到|加到|记下|记到|记录|登记|创建|新增")
AUXILIARY = re.compile(r"提醒|通知|叫我|闹钟|跟进|追踪|督促|联系|再问|问我|确认.*进度|检查.*进展")
CONTACT_QUALIFIER = re.compile(r"(?:(?P<condition>(?:仍|还)?(?:没(?:有)?|未)(?:收到)?(?:消息|回复|答复|回音)(?:才|再)?)"
                               r"|一定|必须)(?=联系|问我|跟进|再问)")
_EXTERNAL = re.compile(r"(?:外部|其他|其它|第三方|公司|工作|共享|谷歌|苹果|钉钉|飞书)(?:的)?(?:日历|日程|忙闲)|google\s*(?:calendar|日历)|outlook|icloud", re.I)
ACTION = re.compile(r"安排|排进|排到|排好|排入|排上|约在|约到|定在|定到|放到|加到|记下|记到|记录|登记|创建|新增|改到|改成|改为|挪到|调整到|改期|提前到|推迟到|延长到|取消|清除|清空|撤销|撤掉|完成|做完|办完|保留")
REPORTED = re.compile(r"(?:对方|通知|刚刚|已经|已|临时).*(?:改|调整|提前|推迟|挪|延)")
OPTIMIZE = re.compile(r"重排|重新(?:帮我)?(?:安)?排|优化|帮我选|找(?:个|一段|时间|空档)|另找|挪一挪")
NUMBER = r"(?:\d{1,3}|[零一二两三四五六七八九十]{1,3})"
TIME = re.compile(rf"(?P<period>凌晨|早上|上午|中午|下午|晚上)?\s*(?P<h>{NUMBER})"
                   rf"(?:[:：](?P<m>[0-5]\d)|点(?P<cn>半|{NUMBER}分?)?)")
WEEKDAY = re.compile(r"(本|这|下)?周([一二三四五六日天])")
MOVE = re.compile(r"改期(?:到|至|为)?|改到|改为|改成|挪到|调整到|推迟到|提前到")
DATE = re.compile(r"今天|明天|后天|周[一二三四五六日天]|\d{1,2}月\d{1,2}[日号]|\d{4}-\d{2}-\d{2}")
ITEM_SEPARATOR = re.compile(r"[，,。；;、]|以及|还有|然后|另外|并且|和|与|及|跟(?!进)")
RELATED_TIME = re.compile(r"提醒|闹钟|跟进|截止|到期|联系时间|通知时间")
RECORD = re.compile(r"(?<!已)(?:记下|记录|登记)")
SHARED = re.compile(r"都|均|全部|每项|各自")
DUE_STAMP = re.compile(rf"(?:{WEEKDAY.pattern}|{DATE.pattern})(?:{TIME.pattern})?(?:截止|到期)")
DURATION = re.compile(rf"({NUMBER})(?:个)?(小时|分钟)")
LEAD = re.compile(rf"(?P<anchor>截止|到期|开始|执行)?(?:提前|前)(半|{NUMBER})(?:个)?(小时|分钟)(?=提醒|通知|叫我|闹钟)")
_DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")}
_DIGITS["两"] = 2


def number(value: str) -> int:
    if value.isdigit():
        return int(value)
    if "十" in value:
        tens, units = value.split("十", 1)
        return _DIGITS.get(tens or "一", -1) * 10 + _DIGITS.get(units or "零", -1)
    return _DIGITS.get(value, -1)


def _clock_parts(match: re.Match) -> tuple[int, int]:
    hour = number(match["h"])
    minute = match["m"] or match["cn"] or "0"
    minute = 30 if minute == "半" else number(minute.rstrip("分"))
    if match["period"] in ("中午", "下午", "晚上") and hour < 12:
        hour += 12
    return hour, minute


def _matches_time(match: re.Match, local: datetime) -> bool:
    hour, minute = _clock_parts(match)
    if not match["period"] and not match["m"] and 1 <= hour <= 12:
        return hour % 12 == local.hour % 12 and minute == local.minute
    return (hour, minute) == (local.hour, local.minute)


def _end_clock(match: re.Match, start: tuple[int, int]) -> tuple[int, int]:
    """结束未标明上下午时，从已知起点顺推到最近的同名钟点。"""
    hour, minute = _clock_parts(match)
    if not match["period"] and not match["m"] and 1 <= hour <= 12:
        hour = hour % 12 + start[0] // 12 * 12
        if (hour, minute) < start:
            hour = (hour + 12) % 24
    return hour, minute


def _weekly_windows(text: str, days: set[int], mode: str) -> set[tuple[int, str, str, str]]:
    """把原文中的规则换算成与网页一致的同日窗口，跨午夜在次日继续。"""
    clocks = list(TIME.finditer(WEEKDAY.sub("", text)))
    if not days or not clocks or len(clocks) % 2 or len(days) > 1 and len(clocks) > 2:
        raise CalendarFailure("forbidden", "请明确长期规则的星期、起止和可排或禁排方式")
    result = set()
    for first, last in zip(clocks[::2], clocks[1::2], strict=True):
        start = "%02d:%02d" % _clock_parts(first)
        end = "%02d:%02d" % _end_clock(last, _clock_parts(first))
        if start == end:
            raise CalendarFailure("forbidden", "请明确不同的窗口起止时间")
        for day in days:
            if start < end:
                result.add((day, start, end, mode))
            else:
                result.add((day, start, "24:00", mode))
                if end != "00:00":
                    result.add((day % 7 + 1, "00:00", end, mode))
    return result


def _weekdays(text: str) -> set[int]:
    weekdays = "一二三四五六日"
    days = {weekdays.index(m[2].replace("天", "日")) + 1 for m in WEEKDAY.finditer(text)}
    for span in re.finditer(r"周([一二三四五六日])(?:到|至|-)(?:周)?([一二三四五六日])", text.replace("周天", "周日")):
        first, last = weekdays.index(span[1]), weekdays.index(span[2])
        days.update((first + offset) % 7 + 1 for offset in range((last - first) % 7 + 1))
    if "每天" in text or "工作日" in text:
        days.update(range(1, 6))
    if "每天" in text or "周末" in text:
        days.update((6, 7))
    return days


def verify_preferences(text: str, before: CalendarPreferences, after: CalendarPreferencesSet) -> None:
    """整周替换保留未委托的规则，逐项删除和重置整周分别核对。"""
    text = re.sub(r"不(?:可(?:以)?排|能排|允许安排|允许排)", "禁排", text)
    deleting = re.search(r"删除|移除", text)
    if (NO_COMMIT.search(text) or PREVIEW.search(text) or re.search(r"临时|这次|只限|查|办法|怎么|了解|想知道", text)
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
    modes = {"allow": r"可排|只排|只许|只允许", "block": r"禁排|禁止安排",
             "prefer": r"优先|偏好", "avoid": r"尽量避开|尽量不排"}
    # 先从原规则和本轮指令算出完整结果，再与工具提交的整周集合比对。
    prior = {(w.weekday, w.start, w.end, w.mode) for w in before.windows}
    actual = {(w.weekday, w.start, w.end, w.mode) for w in after.windows}
    split = re.split(r"改为|改成|改到|设为", text, maxsplit=1)
    source, target = split[0], split[-1]
    old_modes = {m for m, pattern in modes.items() if re.search(pattern, source)}
    new_modes = {m for m, pattern in modes.items() if re.search(pattern, target)} or old_modes
    if len(old_modes) > 1 or len(new_modes) != 1:
        raise CalendarFailure("forbidden", "请明确可排、禁排或偏好的规则类型")
    mode = next(iter(new_modes))
    replacing = len(split) == 2 and (old_modes or "改" in text) and not re.search(r"新增|增加|添加", text)
    days = _weekdays(source if replacing else text)
    if deleting:
        removed = _weekly_windows(text, days, mode)
        expected = prior - removed
    elif replacing:
        previous_mode = next(iter(old_modes or new_modes))
        if TIME.search(WEEKDAY.sub("", source)):
            removed = _weekly_windows(source, days, previous_mode)
        else:
            removed = {w for w in prior if w[0] in days and w[3] == previous_mode}
            if len(removed) != len(days) or {w[0] for w in removed} != days:
                raise CalendarFailure("forbidden", "请明确要替换的原时段")
        new_times = target if TIME.search(WEEKDAY.sub("", target)) else source
        expected = (prior - removed) | _weekly_windows(new_times, _weekdays(target) or days, mode)
    else:
        removed = set()
        expected = prior | _weekly_windows(text, days, mode)
    if not removed <= prior or expected != actual or len(actual) != len(after.windows):
        raise CalendarFailure("forbidden", "提交的整周窗口与明确指定的日期、时段或类型不一致")


def require_coverage(text: str, sources: list[str]) -> None:
    if _EXTERNAL.search(text) and not any(source != "local" for source in sources):
        raise CalendarFailure("needs_confirmation", "本轮要求核对外部日历，请补充来源或明确改为仅按本地日程办理")


def _auxiliary_only(part: str) -> bool:
    """仅略过独立的提醒、联系分句。另一件事后面有“提醒”，也不能省掉那件事。"""
    part = CONTACT_QUALIFIER.sub("", part)
    action = AUXILIARY.search(part)
    # “把联系下限改到 9 点”中的改到只作用于联系，不覆盖前面已指定的事项时间。
    if action and re.fullmatch(
            rf"(?:请|再|把|将|并)*(?:联系下限|最早联系时间|联系时间限制)(?:改到|改为|调整到|设为)"
            rf"(?:(?:{WEEKDAY.pattern})|(?:{DATE.pattern}))?{TIME.pattern}", part):
        return True
    if not action or CREATE.search(part) or MOVE.search(part):
        return False
    prefix = re.sub(r"每月\d{1,2}[日号]|每年(?=\d{1,2}月)", "", part[:action.start()])
    prefix = DURATION.sub("", TIME.sub("", DATE.sub("", WEEKDAY.sub("", prefix))))
    return bool(re.fullmatch(r"(?:并|还|也|请|要|给我|帮我|记得|不|别|用|需要|再|额外|顺便|主动|设置|提前|半小时|"
                             r"截止|开始|到期|执行|之|前|后|在|每天|每日|每个工作日|每|明早|明晚|今晚|早上|上午|下午|晚上|\s)*", prefix))


def parse_clocks(text: str) -> tuple[str, list[re.Match], list[tuple[str, re.Match]]]:
    """只看要办理的时间，原时刻、提醒和联系约定不算新安排的指定时刻。"""
    # 先拆出独立截止分句，保留“改到十五点并后天截止”中的改期。截止不限定执行日期。
    clauses = re.split(r"[，,。；;]|并(?:且)?(?=[^，,。；;]*(?:截止|到期))", text)
    timing = "，".join(LEAD.sub("", part) for index, part in enumerate(clauses)
                      if not index or not (_auxiliary_only(part) or part.endswith(("截止", "到期"))))
    timing = MOVE.split(DUE_STAMP.sub("", timing))[-1]
    # 保留原文位置，跨日区间的两个日期分别归属起点和终点。
    clocks = list(TIME.finditer(WEEKDAY.sub(lambda m: "·" * len(m[0]), timing)))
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


def verify_commit_scope(text: str) -> None:
    """查阅、暂缓和仅预览的范围是整条前台输入，不能按工具摘录或选中的字段缩小。"""
    if (NO_COMMIT.search(text) or PREVIEW.search(text) or QUERY.search(text)
            or re.search(r"暂缓|先暂停|暂时不(?:要)?(?:执行|记录|保存|修改|更新|安排)", text)):
        raise CalendarFailure("needs_confirmation", "当前输入未明确委托执行，请先展示方案或澄清")


def verify_unscheduled(text: str) -> None:
    """即使工具没有提供任何排程字段，也不能将已说明日期或时段的事项降为普通待办。"""
    verify_commit_scope(text)
    timing, _, _ = parse_clocks(text)
    for clause in re.split(r"[，,。；;]|并且|并|然后", timing):
        if "全天" in clause or (not re.search(r"截止|期限|到期", clause)
                and (DATE.search(clause) or TIME.search(clause) or DURATION.search(clause))):
            raise CalendarFailure("needs_confirmation", "请保留原话中的日期和时段，无法确定时先补问")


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
    for weekday in WEEKDAY.finditer(text):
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
    if AUXILIARY.search(caller.text) and not (CREATE.search(caller.text) or MOVE.search(caller.text)
            or OPTIMIZE.search(caller.text) or PREVIEW.search(caller.text)):
        # “写作加一个今天上午的提醒”里的上午不限制写作本身。
        return None
    timing, exact, bounds = parse_clocks(caller.text)
    today = caller.current.created_at.astimezone(zone).date()
    # 明确的周内截止随原请求保存，改选不使用下一轮的相对日期重新解释它。
    deadline = _week_cutoff(caller.text, today, zone)
    # “下午三点”已指定时刻。多项委托仅共享共同的日期和窗口，各行独立给出的时间仍逐行核对。
    group = (isinstance(intent, RequestBatchIntent)
             or isinstance(intent, RequestCreateIntent) and len(intent.plan_items or []) > 1)
    periods = set(re.findall(r"上午|下午(?!茶)|晚上", TIME.sub("", timing)))
    days = _relative_days(timing, today)
    if group and (len(periods) > 1 or len(set(DATE.findall(caller.text))) > 1 or len(MOVE.findall(caller.text)) > 1):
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


def matches_auxiliary_time(text: str, local: date | datetime, now: datetime) -> bool:
    """单独核对提醒、联系或截止分句。日期锚定原输入，不借用主项的起止钟点。"""
    text = (text.replace("明早", "明天早上").replace("明晚", "明天晚上")
            .replace("今晚", "今天晚上").replace("今早", "今天早上"))
    day = local.date() if isinstance(local, datetime) else local
    if not _matches_day(text, day, now.date()):
        return False
    clocks = list(TIME.finditer(WEEKDAY.sub("", text)))
    period = re.search(r"凌晨|早上|上午|中午|下午|晚上", text)
    if not isinstance(local, datetime):
        return bool(DATE.search(text)) and not clocks and not period
    if not DATE.search(text) and day not in (now.date(), now.date() + timedelta(days=1)):
        return False
    if clocks:
        return (len(clocks) == 1 and _clock_parts(clocks[0]) == (local.hour, local.minute)
                and not local.second and not local.microsecond)
    if not period:
        return False
    lower, upper = {"凌晨": (0, 6), "早上": (6, 12), "上午": (6, 12),
                    "中午": (11, 14), "下午": (12, 18), "晚上": (18, 24)}[period[0]]
    return lower <= local.hour < upper


def matches_reminder(text: str, rule: ReminderRule, now: datetime, *, event: bool) -> bool:
    """把提醒分句绑定到一条实际规则。固定钟点、相对提前和周期规则不能互换。"""
    repeating = re.search(r"每天|每日|天天|每周|每月|每年|每个工作日", text)
    leads = list(LEAD.finditer(text))
    if leads:
        if repeating or len(leads) != 1:
            return False
        lead = leads[0]
        minutes = 30 if lead[2] == "半" else number(lead[2]) * (60 if lead[3] == "小时" else 1)
        kind = ("before_deadline" if lead["anchor"] in ("截止", "到期") else
                "before_event" if event else "before_scheduled")
        return rule.kind == kind and rule.offset_minutes == minutes
    if rule.kind == "at":
        return not repeating and matches_auxiliary_time(text, datetime.fromisoformat(rule.at).astimezone(now.tzinfo), now)
    if rule.kind in ("before_scheduled", "before_event", "before_deadline"):
        return False
    clocks = list(TIME.finditer(WEEKDAY.sub("", text)))
    if len(clocks) != 1 or "%02d:%02d" % _clock_parts(clocks[0]) != rule.local_time:
        return False
    if rule.kind == "before_date":
        offset = re.search(rf"(?:截止|到期)(?:日期)?(?:当天|前({NUMBER})天)", text)
        return not repeating and bool(offset and number(offset[1] or "0") == rule.days_before)
    if not repeating:
        return False
    if rule.kind == "daily":
        return repeating[0] in ("每天", "每日", "天天")
    if rule.kind == "weekly":
        if repeating[0] == "每个工作日":
            return rule.weekdays == list(range(5))
        weekdays = {"一二三四五六日".index(m[2].replace("天", "日")) for m in WEEKDAY.finditer(text)}
        return repeating[0] == "每周" and sorted(weekdays) == rule.weekdays
    if rule.kind == "monthly":
        return bool(re.search(rf"每月0?{rule.day}[日号]", text))
    return bool(re.search(rf"每年0?{rule.month}月0?{rule.day}[日号]", text))


def matches_choice(text: str, choice: Interval | None, alternatives: list[Interval],
                   zone: ZoneInfo, title: str) -> bool:
    """只有完整指代候选的答复才能省略事项名。相同时刻不代表同一件事。"""
    if choice is None or choice not in alternatives:
        return False
    words = WEEKDAY.sub("", text.replace(title, "", 1))
    ordinals = re.findall(r"第([一二三123])", words)
    if ordinals and (len(ordinals) != 1 or alternatives.index(choice) + 1 != number(ordinals[0])):
        return False
    stamps = list(TIME.finditer(words))
    if stamps:
        matching = [slot for slot in alternatives if _matches_time(stamps[0], slot.start.astimezone(zone))]
        if choice not in matching or not ordinals and len(matching) != 1:
            return False
        if len(stamps) > 1:
            start, end = choice.start.astimezone(zone), choice.end.astimezone(zone)
            if len(stamps) != 2 or _end_clock(stamps[1], (start.hour, start.minute)) != (end.hour, end.minute):
                return False
    elif not ordinals and len(alternatives) != 1:
        return False
    rest = re.sub(r"第[一二三123](?:项|个|段)?|今天|明天|后天", "", TIME.sub("", words))
    return bool((ordinals or stamps or re.search(r"好|可以|这个|这段|安排|就去", words)) and re.fullmatch(
        r"(?:那|好|行|我|可以|就|请|帮我|把|按|选|选择|这个|这段|时间|时段|空档|改到|改成|安排|到|至|去|吧|了|的|[，,。！!\s])*", rest))


DECISIONS = {
    "accept_overlap": r"保留所列重叠及风险|保留(?:原时间|原安排|重叠|冲突|两[项个])|允许重叠|接受(?:重叠|冲突)|就按原时间(?:办|安排)?|确认重叠|照常安排",
    "accept_risk": r"接受所列时间风险|接受(?:这个|该)?风险|(?:知道|明白)(?:了|这个)?风险，?(?:仍然?|还是)?(?:安排|保留)|仍然安排|确认风险",
    "accept_change": (r"(?:同意|接受|确认|执行|应用|保存|照办|可以|好的?|确定|安排)"
                      r"(?:(?:之前的|当前|这份|这个|这一|这版|最新|本|新|原)?(?:计划|安排|版本|版|提案|方案|改期|修改|变更|执行))?"
                      r"|(?:就|同意)?按(?:之前的|当前|这份|这个|最新|本|新|原)?(?:计划|安排|版本|版|提案|方案|时间|这个)(?:来|办|排|执行|安排)?"),
    "abandon": r"算了|放弃本次请求|放弃|不要了|不办了|撤回|作废|取消(?:这次|本次|提案|计划|修改|申请)",
}


def matches_group(text: str, count: int) -> bool:
    choice = re.fullmatch(rf"(?:那|就|请|帮我|直接|把)*这({NUMBER})(?:个任务|项|件事)(?:都|一起|直接|全部)*"
                          r"(?:排好|排进|安排|安排好|安排进去|排进去)(?:本周|这周)?[吧。！!]*", text.strip())
    if not choice:
        choice = re.fullmatch(rf"(?:那|就|请|帮我|直接)*(?:安排好?|排好)这({NUMBER})(?:个任务|项|件事)[吧。！!]*", text.strip())
    return bool(choice and number(choice[1]) == count)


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
    clocks = list(TIME.finditer(WEEKDAY.sub("", choice)))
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
    choice = TIME.sub("", WEEKDAY.sub("", choice))
    choice = re.sub(r"今天|明天|后天|[，、,\s]", "", choice)
    if review.undo_of and decision == "accept_change" and re.fullmatch(r"(?:我)?(?:同意|确认|执行)撤销", choice):
        return
    if not re.fullmatch(r"(?:我|那|就|请|帮我|决定|确认|明确|可以|好|把|的|这次|这项|本次|都)*"
                        rf"(?:{DECISIONS[decision]})(?:吧|了|的|这次|本次|这项|安排|提案|计划|申请|修改|冲突)*", choice):
        raise CalendarFailure("forbidden", "这条输入没有明确选择当前处理方式")


def subject_hint(phrase: str, title: str) -> str:
    """只用紧邻完整事项标题的日期和时刻消歧。"""
    match = re.fullmatch(rf"((?:{WEEKDAY.pattern}|{DATE.pattern})?(?:{TIME.pattern})?)(?:的)?{re.escape(title)}",
                         phrase.strip())
    if not match:
        raise CalendarFailure("needs_confirmation", "请核对事项的完整名称和原日期或时刻")
    return match[1]


def creation_scope(caller: CalendarCaller, prepared: PreparedCalendar, snapshot: CalendarSnapshot) -> str:
    """只剥离已匹配的关联事件说明，避免拿准备任务的钟点去猜同名事件。"""
    text = caller.text
    for task in prepared.targets:
        key = task.planning.related_task_id
        if not key:
            continue
        event = next((t for t in snapshot.tasks if t.id == key), None)
        if not event or event.title not in text:
            raise CalendarFailure("needs_confirmation", "请指明这项准备工作要关联的事件")
        hint = ""
        suffix = None
        if len(prepared.targets) == 1:
            suffix = re.search(r"[，,；;](?:关联|绑定)(?:到|至)?([^，,。；;！]+)[。！]?$", text)
            if suffix:
                hint = subject_hint(suffix[1], event.title)
                text = text[:suffix.start()]
        if not suffix and any(
                other.status in ACTIVE and other.planning.kind == "event" and other.title != event.title
                and event.title in other.title and other.title in text for other in snapshot.tasks):
            raise CalendarFailure("needs_confirmation", "事件名称与另一场事件重合，请明确完整的关联名称")
        verify_same_name_target(hint, snapshot, caller, event.id, event.title, explicit=bool(hint))
    return text


def verify_same_name_target(text: str, snapshot: CalendarSnapshot, caller: CalendarCaller, target_id: str, title: str,
                            *, explicit: bool = False) -> None:
    matches = [task for task in snapshot.tasks if task.status in ACTIVE and task.title == title]
    if len(matches) <= 1 and not explicit:
        return
    # 只有改期指令前半句能定位原事项，目标时间不能拿来消除同名歧义。
    scope = MOVE.split(text, maxsplit=1)[0]
    clock = TIME.search(WEEKDAY.sub("", scope))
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
        raise CalendarFailure("needs_confirmation", "请核对原日期或时刻，明确对应的事项")


def release_matches(text: str, title: str, action: str, start: TaskDeadline | None,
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
        clause = WEEKDAY.sub("", clause)
        for stamp in TIME.finditer(clause):
            if not local or not _matches_time(stamp, local):
                return False
        clause = re.sub(r"今天|明天|后天|\d{4}-\d{2}-\d{2}|(?:\d{4}年)?\d{1,2}月\d{1,2}[日号]", "", TIME.sub("", clause))
    if action == "release":
        return not re.search(r"提醒|跟进|联系|截止|通知", clause) and bool(
            re.search(r"清除|清空|取消.*(?:时间|安排)|暂不定|不占|透明|标为空闲", clause))
    # 撤销必须凭原回执走反向操作，不能退化成逐项取消。
    verb = r"(?:完成|做完|办完|结束)" if action == "completed" else "取消"
    words = r"(?:请|帮我|替我|我|把|将|就|这|那|项|已经|已|刚刚|刚|现在|直接|都|一起|全部|也|的|了|吧|标记为|标为|设为|确认)*"
    return bool(re.fullmatch(rf"{words}(?:◆{words}{verb}|{verb}{words}◆){words}", clause))


def mask_titles(text: str, names: set[str]) -> tuple[list[str], str]:
    pattern = re.compile("|".join(map(re.escape, sorted(names, key=len, reverse=True))))
    text = text.replace("◆", "")
    return pattern.findall(text), pattern.sub("◆", text)


def group_clauses(text: str, names: set[str], *, direct: bool = False,
                  allow_shared_reminder: bool = False) -> dict[str, str]:
    """先遮住完整标题再分句。约束只绑定确定的行，同轮直办还要求每条指令都能对应。"""
    terms, masked = mask_titles(text, names)
    if direct:
        counts = re.findall(rf"({NUMBER})(?:项|件事|个任务)", masked)
        if len(terms) != len(names) or set(terms) != names or any(number(n) != len(names) for n in counts):
            raise CalendarFailure("needs_preview", "提交项与本轮完整清单不一致，请先检查范围")
    labels = iter(terms)
    rows = {}
    for clause in ITEM_SEPARATOR.split(masked.strip("。！!")):
        keys = [next(labels) for _ in range(clause.count("◆"))]
        if len(keys) == 1 and terms.count(keys[0]) == 1:
            rows[keys[0]] = clause
            continue
        if not direct:
            continue
        if (not keys and SHARED.search(clause) and re.search(r"截止|到期|期限", clause)
                and not AUXILIARY.search(clause) and scheduling_clause(clause)):
            continue
        if allow_shared_reminder and re.fullmatch(
                rf"(?:这)?(?:{NUMBER}项)?(?:{SHARED.pattern})(?:提醒|通知|叫我|闹钟)我?", LEAD.sub("", clause)):
            continue
        raise CalendarFailure("needs_preview", "请逐项核对委托对象和办理方式")
    return rows


def scheduling_clause(clause: str) -> bool:
    """整组直办只接受可辨认的排期和时间修饰语。其余意图须先展示，不靠枚举否定词放行。"""
    scope = LEAD.sub("", clause)
    scope = DURATION.sub("", TIME.sub("", DATE.sub("", WEEKDAY.sub("", scope))))
    scope = re.sub(rf"{NUMBER}(?:项|件事|个任务)", "", scope)
    scope = MOVE.sub("", CREATE.sub("", scope))
    return bool(re.fullmatch(
        rf"(?:◆|我|请|帮我|替我|给我|先|把|将|在|也|要|的|已|直接|{SHARED.pattern}|这|一起|同时|并|"
        r"从|到|至|前|后|之前|之后|开始|连续|时长|共|本周|这周|下周|上午|下午|晚上|中午|凌晨|早上|"
        r"全天|次日|截止|到期|期限|提醒|通知|叫我|闹钟|不占用|透明|标为空闲|[！!\s–—-])*", scope))


def verify_single_item(text: str, name: str) -> None:
    """只允许本项与其时间限制、提醒和跟进分句。无法对应的并列事项先走整组预览。"""
    masked = text.replace("◆", "").replace(name, "◆")
    count = re.search(rf"({NUMBER})(?:项|件事|个任务)", masked)
    if (count and number(count[1]) > 1) or re.search(r"或|二选一|选其一|还是|[/／]", masked):
        raise CalendarFailure("needs_preview", "请先展示整组安排，不能只办理其中一项")
    for part in ITEM_SEPARATOR.split(masked):
        if not part or "◆" in part or _auxiliary_only(part):
            continue
        scope = TIME.sub("", WEEKDAY.sub("", part))
        scope = DURATION.sub("", MOVE.sub("", scope))
        if re.fullmatch(r"(?:明天|今天|后天|本周|这周|下周|上午|下午|晚上|中午|凌晨|给我|帮我|请|在|从|到|至|改|前|后|之|以|"
                        r"最早|最晚|最迟|截止|不得晚于|不晚于|不早于|开始|结束|之间|时段内|要|只|需|连续|(?:清空|清除)执行时间|"
                        r"就|那|还|并|你|来|自己|定|时长|估计|估时|保留(?:重叠)?|允许重叠|直接|安排|[！!\s])*", scope):
            continue
        raise CalendarFailure("needs_preview", "有分句无法归入本项，请先核对完整安排")


def implicit_day_change(timing: str, before: TaskDeadline | None, after: TaskDeadline | None, zone: ZoneInfo) -> bool:
    if not before or not after or DATE.search(timing):
        return False
    old, new = before.value, after.value
    old_day = old.astimezone(zone).date() if isinstance(old, datetime) else old
    new_day = new.astimezone(zone).date() if isinstance(new, datetime) else new
    return old_day != new_day


def matches_span(timing: str, times: list[re.Match], start: datetime, end: datetime | None, today: date) -> bool:
    """两个钟点之间若有日期，只约束结束。没说跨日时不允许模型多排一天。"""
    if not times:
        return _matches_day(timing, start.date(), today)
    if not _matches_time(times[0], start):
        return False
    if len(times) == 1:
        return _matches_day(timing, start.date(), today)
    if len(times) != 2 or end is None or _end_clock(times[1], (start.hour, start.minute)) != (end.hour, end.minute):
        return False
    between = timing[times[0].end():times[1].start()]
    link = re.search(r"到|至|[-–—]", between)
    if not link or not _matches_day(timing[:times[0].end() + link.start()], start.date(), today):
        return False
    finish = between[link.end():]
    if DATE.search(finish):
        return _matches_day(finish, end.date(), today)
    overnight = "次日" in finish or end.time() < start.time()
    return end.date() == start.date() + timedelta(days=int(overnight))


def verify_record_precision(text: str, plan: TaskPlanning) -> None:
    """单项和整组记录都保持原话的精度，不能把只给开始的事实补成估时安排。"""
    timing, stated, _ = parse_clocks(text)
    has_end = bool(len(stated) == 2 or DURATION.search(timing) or "全天" in timing)
    if (not DATE.search(timing) or not plan.start or (plan.start.kind == "datetime") != bool(stated)
            or bool(plan.end_time) != has_end or plan.estimated):
        raise CalendarFailure("needs_confirmation", "请按原话保留事件日期和起止精度，缺失的时刻须先确认")


def verify_all_day(text: str, plan: TaskPlanning, today: date) -> None:
    if (not plan.start or plan.start.kind != "date" or not plan.end_time
            or plan.end_time.value != plan.start.value + timedelta(days=1)
            or not DATE.search(text) or not _matches_day(text, plan.start.value, today)):
        raise CalendarFailure("invalid_time", "全天须使用指定日期和当地次日边界")


def verify_item_time(text: str, plan: TaskPlanning, now: datetime) -> None:
    """用事项本身的当地起止核对原话。时长按保存在库中的绝对时间计算。"""
    timing, times, _ = parse_clocks(text)
    if "全天" in timing:
        verify_all_day(timing, plan, now.date())
    if plan.start.kind == "date":
        matches = not times and _matches_day(timing, plan.start.value, now.date())
    else:
        start = plan.start.value.astimezone(now.tzinfo)
        end = plan.end_time.value.astimezone(now.tzinfo) if plan.end_time else None
        matches = matches_span(timing, times, start, end, now.date())
    if not matches:
        raise CalendarFailure("invalid_time", "安排日期或起止与指定时间不一致")
    duration = DURATION.search(timing)
    if duration and not re.search(r"提前|提醒|推迟|延后|跟进", timing):
        minutes = number(duration[1]) * (60 if duration[2] == "小时" else 1)
        if not plan.end_time or plan.end_time.value - plan.start.value != timedelta(minutes=minutes):
            raise CalendarFailure("invalid_time", "安排与委托时长不一致")


def verify_times(caller: CalendarCaller, prepared: PreparedCalendar, zone: ZoneInfo) -> None:
    """只核对能从委托明确提取的期限；相对日期以原输入日为准。"""
    text = caller.text
    local_input = caller.current.created_at.astimezone(zone)
    today = local_input.date()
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
            verify_item_time(text, target.planning, local_input)
