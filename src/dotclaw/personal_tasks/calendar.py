"""个人日历的纯计算。统一使用半开区间和 UTC 瞬间，不从列表分页、提醒或草案补占用。"""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Iterable
from zoneinfo import ZoneInfo

from .calendar_models import (
    CalendarChange, CalendarCheck, CalendarItem, CalendarQuery, CalendarRange, CalendarSlots,
    CalendarSnapshot, CalendarTime, Candidate, Conflict, Constraints, Coverage, Interval,
)
from .models import (
    InvalidPersonalTaskInput, PersonalTask, PersonalTaskKind, PersonalTaskStatus,
    TaskDeadline, TaskPlanning, deadline_sort_at,
)


ACTIVE = (PersonalTaskStatus.PENDING, PersonalTaskStatus.IN_PROGRESS)
DAY = timedelta(days=1)
REPORT_REASON = "已报告改期，冲突待处理。正式安排与原提醒仍有效"


def boundary(value: TaskDeadline, zone: ZoneInfo) -> datetime:
    if isinstance(value.value, datetime):
        return value.value
    return datetime.combine(value.value, time.min, zone).astimezone(UTC)


def _day_start(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, zone).astimezone(UTC)


def span(planning: TaskPlanning, zone: ZoneInfo, *, include_unknown: bool = False) -> Interval | None:
    """不完整项仅给出风险边界，不能将其结束时间写回原记录。"""
    if planning.start is None:
        return None
    start = boundary(planning.start, zone)
    if planning.end_time:
        end = boundary(planning.end_time, zone)
    elif include_unknown:
        end = _day_start(start.astimezone(zone).date() + DAY, zone)
    else:
        return None
    return Interval(start=start, end=end)


def _union(intervals: Iterable[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for interval in sorted(intervals, key=lambda x: x.start):
        if not merged or interval.start > merged[-1].end:
            merged.append(interval)
        elif interval.end > merged[-1].end:
            merged[-1] = Interval(start=merged[-1].start, end=interval.end)
    return merged


def _subtract(intervals: Iterable[Interval], blocked: Iterable[Interval]) -> list[Interval]:
    remaining = []
    occupied = _union(blocked)
    index = 0
    for window in _union(intervals):
        cursor = window.start
        while index < len(occupied) and occupied[index].end <= cursor:
            index += 1
        while index < len(occupied) and occupied[index].start < window.end:
            item = occupied[index]
            if cursor < item.start:
                remaining.append(Interval(start=cursor, end=item.start))
            cursor = max(cursor, item.end)
            if cursor >= window.end:
                break
            index += 1
        if cursor < window.end:
            remaining.append(Interval(start=cursor, end=window.end))
    return remaining


def _intersect(left: list[Interval], right: list[Interval]) -> list[Interval]:
    return _union(overlap for a in left for b in right if (overlap := a.intersect(b)))


def _days(window: Interval, zone: ZoneInfo) -> Iterable[date]:
    day = window.start.astimezone(zone).date()
    last = (window.end - timedelta(microseconds=1)).astimezone(zone).date()
    while day <= last:
        yield day
        day += DAY


def _range(start: datetime, end: datetime, zone: ZoneInfo) -> Interval:
    if start >= end:
        raise InvalidPersonalTaskInput("查询结束必须晚于开始")
    window = Interval(start=start, end=end)
    if ((end - timedelta(microseconds=1)).astimezone(zone).date() - start.astimezone(zone).date()).days >= 31:
        raise InvalidPersonalTaskInput("一次最多查询 31 个当地日，请按日界分窗")
    return window


def _visible_time(value: TaskDeadline | None, zone: ZoneInfo) -> CalendarTime | None:
    if value is None:
        return None
    local = value.value.astimezone(zone) if isinstance(value.value, datetime) else value.value
    return CalendarTime(kind=value.kind, value=local.isoformat())


def _item(task: PersonalTask, zone: ZoneInfo, reason: str | None = None) -> CalendarItem:
    plan = task.planning
    return CalendarItem(task_id=task.id, title=task.title, kind=plan.kind.value, status=task.status.value,
                        version=task.version, start=_visible_time(plan.start, zone),
                        end=_visible_time(plan.end_time, zone), deadline=_visible_time(task.deadline, zone),
                        busy=plan.busy, estimated=plan.estimated, related_task_id=plan.related_task_id, reason=reason)


def _source_data(snapshot: CalendarSnapshot, window: Interval, requested: list[str]):
    coverage = [Coverage(source="local", from_=window.start, until=window.end,
                         as_of=snapshot.as_of, status="complete")]
    external = {source.coverage.source: source for source in snapshot.sources}
    busy: list[tuple[str, Interval]] = []
    versions: dict[str, str] = {}
    for source_id in dict.fromkeys(requested):
        if source_id == "local":
            continue
        source = external.get(source_id)
        if source is None:
            coverage.append(Coverage(source=source_id, from_=window.start, until=window.end,
                                     as_of=snapshot.as_of, status="unavailable"))
            continue
        original = source.coverage
        current = original.status
        if current == "complete" and (original.from_ > window.start or original.until < window.end):
            current = "partial"
        coverage.append(original.model_copy(update={"status": current}))
        if current in ("complete", "partial"):
            versions[source_id] = source.version
            busy.extend((source_id, overlap) for interval in source.busy if (overlap := interval.intersect(window)))
    return coverage, busy, versions


def query_calendar(snapshot: CalendarSnapshot, query: CalendarQuery) -> CalendarRange:
    zone = snapshot.timezone
    window = _range(query.from_, query.until, zone)
    tasks = {task.id: task for task in snapshot.tasks}
    reported = {task.id for task in snapshot.reports}
    items, deadlines, uncertain = [], [], []
    for task in tasks.values():
        if not query.include_ended and task.status not in ACTIVE:
            continue
        plan = task.planning
        reason = REPORT_REASON if task.id in reported else None
        if plan.related_task_id:
            parent = tasks.get(plan.related_task_id)
            if not parent or parent.planning.kind != PersonalTaskKind.EVENT or parent.status not in ACTIVE:
                reason = "关联事件已失效"
        duration = span(plan, zone, include_unknown=True)
        if duration and duration.intersect(window):
            items.append((duration.start, task.id, _item(task, zone, reason)))
            if task.status in ACTIVE and plan.busy and not plan.end_time:
                risk = "当日时间待定" if plan.start.kind == "date" else "结束时间未知"
                uncertain.append((duration.start, task.id, _item(task, zone, risk)))
        if task.deadline:
            at = boundary(task.deadline, zone)
            if window.start <= at < window.end:
                deadlines.append((at, task.id, _item(task, zone, reason)))
    for task in snapshot.reports:
        duration = span(task.planning, zone, include_unknown=True)
        if duration and duration.intersect(window):
            uncertain.append((duration.start, task.id, _item(task, zone, REPORT_REASON)))
    coverage, _, _ = _source_data(snapshot, window, query.sources)
    return CalendarRange(timezone=zone.key, as_of=snapshot.as_of, coverage=coverage,
                         items=[entry[2] for entry in sorted(items)],
                         deadlines=[entry[2] for entry in sorted(deadlines)],
                         uncertain=[entry[2] for entry in sorted(uncertain, key=lambda x: x[:2])])


def _wall_windows(day: date, start: str, end: str, zone: ZoneInfo) -> list[Interval]:
    """把周规则投到实际时间轴。重复的钟点两次适用，跳过的钟点不产生窗口。"""
    lower = datetime.combine(day, time.fromisoformat(start))
    upper = (datetime.combine(day + DAY, time.min) if end == "24:00"
             else datetime.combine(day, time.fromisoformat(end)))
    cursor, stop = _day_start(day, zone), _day_start(day + DAY, zone)
    windows = []
    while cursor < stop:
        # 按 UTC 偏移恒定的子区间求交，不能假设切换发生在整点或恰好相差一小时。
        local = cursor.astimezone(zone)
        left, right = cursor, stop
        if (right - datetime.resolution).astimezone(zone).utcoffset() != local.utcoffset():
            while right - left > datetime.resolution:
                mid = left + (right - left) // 2
                if mid.astimezone(zone).utcoffset() == local.utcoffset():
                    left = mid
                else:
                    right = mid
        wall = local.replace(tzinfo=None)
        begin = max(cursor, cursor + (lower - wall))
        finish = min(right, cursor + (upper - wall))
        if begin < finish:
            windows.append(Interval(start=begin, end=finish))
        cursor = right
    return _union(windows)


def _preferences(snapshot: CalendarSnapshot, window: Interval, *, defaults: bool):
    prefs = snapshot.preferences
    zone = ZoneInfo(prefs.timezone)
    windows: dict[str, list[Interval]] = {"allow": [], "block": [], "prefer": [], "avoid": []}
    for day in _days(window, zone):
        for rule in prefs.windows:
            if rule.weekday != day.isoweekday():
                continue
            windows[rule.mode].extend(_wall_windows(day, rule.start, rule.end, zone))
    if not any(rule.mode == "allow" for rule in prefs.windows):
        if defaults:
            for day in _days(window, snapshot.timezone):
                for start, end in (("09:00", "12:00"), ("14:00", "18:00")):
                    windows["allow"].extend(_wall_windows(day, start, end, snapshot.timezone))
        else:
            windows["allow"] = [window]
    allowed = _subtract(_intersect([window], windows["allow"]), windows["block"])
    return allowed, windows["prefer"], windows["avoid"]


def _related_limit(tasks: dict[str, PersonalTask], task_id: str, zone: ZoneInfo) -> datetime:
    task = tasks.get(task_id)
    if task is None or task.status not in ACTIVE or task.planning.kind != PersonalTaskKind.EVENT:
        raise InvalidPersonalTaskInput("关联事件已失效，请解除关联或改绑")
    if task.planning.event_time is None:
        raise InvalidPersonalTaskInput("请先补充关联事件的开始时间")
    return boundary(task.planning.event_time, zone)


def _rank(available: list[Interval], duration: timedelta, preferred: list[Interval],
          avoided: list[Interval]) -> list[Candidate]:
    choices = []
    for interval in available:
        if interval.end - interval.start < duration:
            continue
        starts = {interval.start, *(item.start for item in preferred), *(item.end for item in avoided)}
        ranked = []
        for start in starts:
            if start < interval.start or start + duration > interval.end:
                continue
            candidate = Interval(start=start, end=start + duration)
            good = any(p.start <= start and p.end >= candidate.end for p in preferred)
            bad = any(candidate.intersect(a) for a in avoided)
            reasons = ["连续空档内", "符合时间偏好" if good else "满足时长与硬约束"]
            if bad:
                reasons.append("涉及希望避开的时段")
            ranked.append((not good, bad, start, Candidate(start=start, end=candidate.end, reasons=reasons)))
        choices.append(min(ranked, key=lambda x: x[:3]))
    return [choice[-1] for choice in sorted(choices, key=lambda x: x[:3])[:3]]


def find_slots(snapshot: CalendarSnapshot, constraints: Constraints, *, split_days: bool = False) -> CalendarSlots:
    zone = snapshot.timezone
    start = constraints.from_ or snapshot.as_of
    end = constraints.until or constraints.deadline or _day_start(start.astimezone(zone).date() + 7 * DAY, zone)
    if split_days and end > start:
        # 一次读取的本地快照可跨窗复用。先按当地日界求差，合并边缘空档后才按时长排序。
        window = Interval(start=start, end=end)
    else:
        window = _range(start, end, zone)
    coverage, external_busy, _ = _source_data(snapshot, window, constraints.sources)
    busy = [period for _, period in external_busy]
    uncertain = []
    unsafe = []
    for task in snapshot.tasks:
        plan = task.planning
        if task.status not in ACTIVE or not plan.busy or plan.start is None:
            continue
        period = span(plan, zone, include_unknown=True).intersect(window)
        if not period:
            continue
        if plan.end_time:
            busy.append(period)
        else:
            unsafe.append(period)
            reason = "当日时间待定" if plan.start.kind == "date" else "结束时间未知"
            uncertain.append((period.start, task.id, _item(task, zone, reason)))
    for task in snapshot.reports:
        period = span(task.planning, zone, include_unknown=True).intersect(window)
        if period:
            unsafe.append(period)
            uncertain.append((period.start, task.id, _item(task, zone, REPORT_REASON)))
    busy = _union(busy)
    complete = all(item.status == "complete" for item in coverage)
    free = []
    if complete:
        cursor = window.start
        while cursor < window.end:
            first = cursor.astimezone(zone).date()
            last = (window.end - timedelta(microseconds=1)).astimezone(zone).date()
            boundary = _day_start(first + 31 * DAY, zone) if (last - first).days >= 31 else window.end
            free.extend(_subtract([Interval(start=cursor, end=boundary)], [*busy, *unsafe]))
            cursor = boundary
        free = _union(free)
    reasons = ["仅本地日程"] if len(coverage) == 1 else []
    if not complete:
        reasons.append("所需来源未完整核对，请重新连接或明确缩小查询范围")
    if unsafe:
        reasons.append("空档已排除待补时间与已报告的改期")
    candidates = []
    if constraints.duration_minutes and complete:
        # 只说某天的自动排程仍按默认时段选时。明确的钟点窗口和用户长期可排规则优先。
        local_start = start.astimezone(zone)
        whole_day = (split_days and local_start.time() == time.min
                     and end == _day_start(local_start.date() + DAY, zone))
        defaults = not constraints.windows and (constraints.from_ is None or whole_day)
        allowed, prefer, avoid = _preferences(snapshot, window, defaults=defaults)
        if constraints.windows:
            allowed = _intersect(allowed, constraints.windows)
        limit = min(end, constraints.deadline or end)
        if constraints.related_task_id:
            limit = min(limit, _related_limit({t.id: t for t in snapshot.tasks}, constraints.related_task_id, zone))
        # 空闲事实保留当前秒。若从现在起选时，首个候选从下一个整分钟开始，留给写入复核。
        if start <= snapshot.as_of:
            start = snapshot.as_of.replace(second=0, microsecond=0) + timedelta(minutes=1)
        available = _intersect(free, allowed)
        available = _intersect(available, [Interval(start=start, end=limit)]) if start < limit else []
        candidates = _rank(available, timedelta(minutes=constraints.duration_minutes),
                           [*prefer, *constraints.prefer], [*avoid, *constraints.avoid])
        if not candidates:
            longest = max(((i.end - i.start) // timedelta(minutes=1) for i in available), default=0)
            reasons.append(f"没有符合要求的连续空档，最长可用 {longest} 分钟。可调整时长或范围")
    return CalendarSlots(timezone=zone.key, as_of=snapshot.as_of, coverage=coverage, busy=busy, free=free,
                         uncertain=[entry[2] for entry in sorted(uncertain, key=lambda x: x[:2])],
                         candidates=candidates, reasons=reasons)


def time_changed(before: PersonalTask | None, after: PersonalTask) -> bool:
    if before is None:
        return after.planning.start is not None
    previous, current = before.planning, after.planning
    return ((previous.start, previous.end_time, previous.kind, previous.busy) !=
            (current.start, current.end_time, current.kind, current.busy) or
            (before.status in ACTIVE) != (after.status in ACTIVE))


def _validate_period(snapshot: CalendarSnapshot, task: PersonalTask, tasks: dict[str, PersonalTask],
                     period: Interval, constraints: Constraints, result: CalendarCheck) -> None:
    zone = snapshot.timezone
    violations = []
    complete = task.planning.end_time is not None
    # 待补时段的日末只用于风险投影。校验截止和关联上限时只排除已经不可能的开始。
    if complete:
        if constraints.duration_minutes and period.end - period.start != timedelta(minutes=constraints.duration_minutes):
            violations.append("duration_minutes 与起止时长不一致")
        if ((constraints.from_ and period.start < constraints.from_) or
                (constraints.until and period.end > constraints.until)):
            violations.append("安排超出委托范围")
        if constraints.windows and _subtract([period], constraints.windows):
            violations.append("安排未完整落入指定窗口")
        if constraints.deadline and period.end > constraints.deadline:
            violations.append("安排晚于委托截止时刻")
    earliest_end = period.end if complete else period.start + datetime.resolution
    if task.deadline and earliest_end > deadline_sort_at(task.deadline, zone):
        violations.append("安排晚于事务截止时间")
    target = task.planning.related_task_id
    if constraints.related_task_id and constraints.related_task_id != target:
        violations.append("指定的关联事件与事务不符")
    if target:
        try:
            limit = _related_limit(tasks, target, zone)
        except InvalidPersonalTaskInput as error:
            violations.append(str(error))
        else:
            result.versions[target] = tasks[target].version
            if earliest_end > limit:
                violations.append("准备事项应在关联事件开始前完成")
    if snapshot.preferences.windows and task.planning.busy and (complete or task.planning.start.kind == "datetime"):
        checked = period if complete else Interval(start=period.start, end=earliest_end)
        allowed, _, _ = _preferences(snapshot, checked, defaults=False)
        if _subtract([checked], allowed):
            violations.append("与长期可排窗口或禁排时段冲突")
    result.violations.extend(f"{task.title}：{message}" for message in violations)


def _alternatives(snapshot: CalendarSnapshot, task: PersonalTask, period: Interval,
                  constraints: Constraints) -> list[Interval]:
    duration = period.end - period.start
    if duration % timedelta(minutes=1) or duration > 31 * DAY or task.planning.start.kind == "date":
        return []
    start = max(snapshot.as_of, constraints.from_ or period.start)
    end = constraints.until or _day_start(start.astimezone(snapshot.timezone).date() + 7 * DAY, snapshot.timezone)
    if task.deadline:
        end = min(end, deadline_sort_at(task.deadline, snapshot.timezone))
    if start >= end:
        return []
    search = constraints.model_copy(update={"duration_minutes": duration // timedelta(minutes=1),
                                            "from_": start, "until": end,
                                            "related_task_id": task.planning.related_task_id})
    without_target = replace(snapshot, tasks=tuple(other for other in snapshot.tasks if other.id != task.id),
                             reports=tuple(other for other in snapshot.reports if other.id != task.id))
    found = find_slots(without_target, search, split_days=True)
    return [Interval(start=c.start, end=c.end) for c in found.candidates]


def _late_preparation(snapshot: CalendarSnapshot, final: dict[str, PersonalTask], prep: PersonalTask,
                      limit: datetime) -> str:
    """在事件的新安排下试算一个提前候选。每项独立试算，不移动准备项。"""
    message = f"准备事项“{prep.title}”尚未排好或晚于新事件，未自动改期"
    original = span(prep.planning, snapshot.timezone)
    if original is None or prep.planning.start.kind == "date":
        return message + "，请先明确所需时长"
    duration = original.end - original.start
    if duration % timedelta(minutes=1) or duration > 31 * DAY:
        return message + "，请单独指定准备时间"
    if prep.deadline:
        limit = min(limit, deadline_sort_at(prep.deadline, snapshot.timezone))
    if limit > snapshot.as_of:
        current = replace(snapshot, tasks=tuple(t for t in final.values() if t.id != prep.id))
        rule = Constraints(deadline=limit, duration_minutes=duration // timedelta(minutes=1))
        candidates = find_slots(current, rule, split_days=True).candidates
        if candidates:
            first = candidates[0]
            start = first.start.astimezone(snapshot.timezone).isoformat()
            end = first.end.astimezone(snapshot.timezone).isoformat()
            return f"{message}，可单独改到 {start} 至 {end}"
    return message + "，事件前没有足够的连续空档"


def check_changes(snapshot: CalendarSnapshot, changes: Iterable[PersonalTask],
                  constraints: Constraints | None = None, *,
                  per_task: dict[str, Constraints] | None = None) -> CalendarCheck:
    """拟议更改统一放到最终集合比对，交换时段不与自己的旧占用相撞。"""
    zone = snapshot.timezone
    existing = {task.id: task for task in snapshot.tasks}
    targets = list(changes)
    if not 1 <= len(targets) <= 20 or len({t.id for t in targets}) != len(targets):
        raise InvalidPersonalTaskInput("每次提交 1–20 个不同目标")
    final = {**existing, **{t.id: t for t in targets}}
    result = CalendarCheck(timezone=zone.key, changes=[], conflicts=[], risks=[], violations=[], impacts=[],
                           versions={}, linked_versions={}, source_versions={})
    constraints = constraints or Constraints()
    compared = set()
    for task in targets:
        before = existing.get(task.id)
        plan = task.planning
        original = span(before.planning, zone) if before and before.status in ACTIVE else None
        period = span(plan, zone) if task.status in ACTIVE else None
        reason = None
        if task.status not in ACTIVE:
            reason = "结束并释放占用"
        elif plan.estimated:
            reason = "时长为助理估计"
        elif plan.start and not plan.end_time:
            reason = f"{_visible_time(plan.start, zone).value}，时间待补"
        elif not plan.busy:
            reason = "显示但不占用"
        result.changes.append(CalendarChange(task_id=task.id, title=task.title, before=original, after=period,
            before_version=before.version if before else None, after_version=task.version, reason=reason))
        if before:
            result.versions[task.id] = before.version
        if task.deadline != (before.deadline if before else None):
            due = _visible_time(task.deadline, zone)
            result.impacts.append(f"“{task.title}”截止于 {due.value}" if due else f"“{task.title}”将清除截止时间")
        rule = (per_task or {}).get(task.id, constraints)
        changed = time_changed(before, task)
        new_relation = bool(plan.related_task_id and (not before or before.planning.related_task_id != plan.related_task_id))
        if before and before.planning.related_task_id and not plan.related_task_id and task.status in ACTIVE:
            result.impacts.append(f"“{task.title}”将解除原事件关联")
        if task.status not in ACTIVE or not (changed or new_relation):
            continue
        if plan.related_task_id and (new_relation or plan.start):
            target = final.get(plan.related_task_id)
            if (target is None or target.id == task.id or target.status not in ACTIVE
                    or target.planning.kind != PersonalTaskKind.EVENT):
                result.violations.append(f"{task.title}：关联事件已失效，请解除关联或改绑")
                continue
            result.versions[target.id] = target.version
            event_at = _visible_time(target.planning.event_time, zone)
            result.impacts.append(f"“{task.title}”关联事件“{target.title}”（{event_at.value if event_at else '时间待补'}）")
        if plan.kind == PersonalTaskKind.EVENT and plan.start and changed:
            limit = boundary(plan.start, zone)
            for prep in final.values():
                if prep.status in ACTIVE and prep.planning.related_task_id == task.id:
                    if not prep.planning.end_time or boundary(prep.planning.end_time, zone) > limit:
                        result.impacts.append(_late_preparation(snapshot, final, prep, limit))
                        result.versions[prep.id] = prep.version
        if period is None:
            if rule.duration_minutes or rule.windows or rule.deadline or rule.sources or rule.from_ or rule.until:
                result.violations.append(f"{task.title}：缺少完整区间，不能验证委托约束")
            if not plan.start:
                continue
            # 未知结束只能用于相交风险判断，不能生成确定冲突、建议时长或正式结束值。
            period = span(plan, zone, include_unknown=True)
        _validate_period(snapshot, task, final, period, rule, result)
        if not changed:
            continue
        coverage, external_busy, versions = _source_data(snapshot, period, rule.sources)
        result.source_versions.update(versions)
        if any(c.status != "complete" for c in coverage):
            result.violations.append(f"{task.title}：所需外部范围未完整核对")
        # 不占用只免除重叠判断，不能省略用户要求核对的来源。
        if not plan.busy:
            continue
        for source_id, interval in external_busy:
            result.conflicts.append(Conflict(task_id=source_id, title="外部忙碌", version=None,
                target_id=task.id, target_version=before.version if before else None,
                start=interval.start, end=interval.end))
        for other in final.values():
            if (other.id == task.id or other.status not in ACTIVE or not other.planning.busy
                    or not other.planning.start):
                continue
            # 两份待补事实都没有确定占用，可以并存；实际排入完整区间时须逐一核对。
            if not plan.end_time and not other.planning.end_time:
                continue
            overlap = period.intersect(span(other.planning, zone, include_unknown=True))
            if not overlap:
                continue
            pair = frozenset((task.id, other.id))
            if pair in compared:
                continue
            compared.add(pair)
            result.versions[other.id] = existing[other.id].version if other.id in existing else other.version
            if not plan.end_time or not other.planning.end_time:
                result.risks.append(f"“{task.title}”与“{other.title}”的时间可能相交，存在待补时间")
            else:
                result.conflicts.append(Conflict(task_id=other.id, title=other.title, version=other.version,
                    target_id=task.id, target_version=before.version if before else None,
                    start=overlap.start, end=overlap.end))
        for report in snapshot.reports:
            if report.id != task.id and period.intersect(span(report.planning, zone, include_unknown=True)):
                start = _visible_time(report.planning.start, zone)
                end = _visible_time(report.planning.end_time, zone)
                when = f"{start.value} 至 {end.value}" if end else f"{start.value} 起，结束待补"
                result.risks.append(f"“{task.title}”与“{report.title}”报告的新时段（{when}）可能相交。{REPORT_REASON}")
                result.versions[report.id] = report.version
        if plan.end_time and len(targets) == 1 and not result.violations and (result.conflicts or result.risks):
            result.alternatives = _alternatives(snapshot, task, period, rule)
    result.conflicts.sort(key=lambda c: (c.start, c.end, c.task_id, c.target_id))
    return result
