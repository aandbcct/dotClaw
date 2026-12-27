"""G01–G08、G13、G19、G21 的时区、约束和占用集合。"""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from dotclaw.personal_tasks.calendar import check_changes, find_slots, query_calendar, span
from dotclaw.personal_tasks.calendar_models import (
    BusySource, CalendarPreferences, CalendarQuery, CalendarSnapshot, Constraints, Coverage, Interval,
)
from dotclaw.personal_tasks.models import (
    InvalidPersonalTaskInput, PersonalTask, PersonalTaskKind, PersonalTaskStatus, TaskDeadline, TaskPlanning,
)


ZONE = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 28, 9, tzinfo=ZONE)


def at(hour, minute=0, day=29):
    return NOW.replace(day=day, hour=hour, minute=minute).astimezone(UTC)


def dt(value):
    return TaskDeadline("datetime", value)


def period(start, end):
    return Interval(start=start, end=end)


def task(key, start=None, end=None, *, event=False, busy=True, due=None, related=None):
    plan = TaskPlanning(PersonalTaskKind.EVENT if event else PersonalTaskKind.TASK,
                        event_time=dt(start) if start and event else None,
                        scheduled_time=dt(start) if start and not event else None, end_time=dt(end) if end else None,
                        related_task_id=related, busy=busy)
    return PersonalTask(key, key, "", PersonalTaskStatus.PENDING, dt(due) if due else None, NOW, NOW, None, 1, plan)


def snapshot(*tasks, windows=None):
    prefs = CalendarPreferences(timezone=ZONE.key, version=1, windows=windows or [])
    return CalendarSnapshot(tasks=tuple(tasks), timezone=ZONE, as_of=NOW.astimezone(UTC), preferences=prefs)


def test_past_first_page_crossing_midnight_and_separate_deadline():
    current = snapshot(*(task(f"普通-{i}") for i in range(101)),
                       task("跨日", at(23, day=28), at(1), event=True),
                       task("截止", due=at(0, 30)))
    query = {"from": at(0), "until": at(2)}
    data = query_calendar(current, CalendarQuery(**query))
    assert [i.task_id for i in data.items] == ["跨日"]
    assert data.items[0].start.value == "2026-12-28T23:00:00+08:00"
    assert [i.task_id for i in data.deadlines] == ["截止"]
    found = find_slots(current, Constraints(**query))
    assert found.free == [period(at(1), at(2))]
    assert found.coverage[0].model_dump()["from"] == at(0)
    assert found.candidates == []


def test_unequal_gaps_touching_nested_duplicates_and_swap():
    a = task("甲", at(13), at(14))
    b = task("乙", at(15), at(16))
    current = snapshot(a, b, task("嵌套", at(13, 5), at(13, 15)))
    found = find_slots(current, Constraints(from_=at(13), until=at(18), duration_minutes=90))
    assert found.busy == [period(at(13), at(14)), period(at(15), at(16))]
    assert [(c.start, c.end) for c in found.candidates] == [(at(16), at(17, 30))]
    assert not check_changes(current, [task("丙", at(14), at(15))]).conflicts
    assert not check_changes(current, [replace(a, title="新标题")]).conflicts
    result = check_changes(current, [task("丙", at(13, 59), at(15))])
    assert result.conflicts[0].end - result.conflicts[0].start == timedelta(minutes=1)
    assert not check_changes(snapshot(a, b), [replace(a, planning=b.planning), replace(b, planning=a.planning)]).conflicts
    assert len(check_changes(snapshot(), [a, replace(b, planning=a.planning)]).conflicts) == 1
    with pytest.raises(InvalidPersonalTaskInput):
        check_changes(snapshot(), [a, a])


def test_unknown_transparent_and_all_day_on_dst_boundary():
    unknown = replace(task("日期"), planning=TaskPlanning(scheduled_time=TaskDeadline("date", date(2026, 12, 29))))
    current = snapshot(task("透明", at(11), at(15), busy=False), task("待补", at(15)), unknown)
    found = find_slots(current, Constraints(from_=at(10), until=at(20), duration_minutes=30))
    assert not found.busy and not found.free and len(found.uncertain) == 2
    assert len(check_changes(current, [task("练习", at(15), at(17))]).risks) == 2
    assert not check_changes(snapshot(*current.tasks[:2]), [task("练习", at(10), at(15))]).risks
    zone = ZoneInfo("America/New_York")
    for day, hours in [(date(2025, 3, 9), 23), (date(2025, 11, 2), 25)]:
        plan = TaskPlanning(scheduled_time=TaskDeadline("date", day),
                            end_time=TaskDeadline("date", day + timedelta(days=1)))
        interval = span(plan, zone)
        assert interval.end - interval.start == timedelta(hours=hours)
    with pytest.raises(InvalidPersonalTaskInput):
        TaskPlanning(scheduled_time=dt(at(10)), end_time=TaskDeadline("date", NOW.date()))
    with pytest.raises(InvalidPersonalTaskInput):
        TaskPlanning(scheduled_time=dt(at(10)), end_time=dt(at(10)))


def test_allow_and_block_are_hard_partial_preference_drives_ranking():
    windows = [dict(weekday=2, start="19:00", end="22:00", mode="allow"),
               dict(weekday=2, start="20:00", end="21:00", mode="block")]
    current = snapshot(windows=windows)
    query = Constraints(from_=at(18), until=at(23), duration_minutes=120, prefer=[period(at(21), at(22))])
    found = find_slots(current, query)
    assert found.free == [period(at(18), at(23))]
    assert not found.candidates and "60 分钟" in found.reasons[-1]
    assert check_changes(current, [task("晚课", at(19), at(21))]).violations
    result = find_slots(current, query.model_copy(update={"duration_minutes": 60}))
    assert [candidate.start for candidate in result.candidates] == [at(21), at(19)]
    assert find_slots(snapshot(), query.model_copy(update={"duration_minutes": 45})).candidates[0].start == at(21)
    assert not find_slots(current, Constraints(from_=at(18, day=30), until=at(23, day=30), duration_minutes=60)).candidates
    with pytest.raises(ValueError):
        Constraints(duration_minutes=0)
    with pytest.raises(ValueError):
        Constraints(from_="2026-12-29T00:00:00")


def test_alternative_avoids_target_and_preparation_time_is_bounded():
    busy = task("组会", at(14, 30), at(15, 30))
    new = task("模拟面试", at(15), at(16), event=True)
    result = check_changes(snapshot(busy), [new])
    assert result.conflicts[0].start == at(15) and result.conflicts[0].end == at(15, 30)
    assert result.alternatives[0] == period(at(15, 30), at(16, 30))
    prep = task("准备", at(14), at(15), related=new.id)
    assert not check_changes(snapshot(new), [prep]).violations
    assert check_changes(snapshot(new), [task("准备", at(14), at(15, 1), related=new.id)]).violations
    earlier = check_changes(snapshot(new, prep), [task(new.id, at(9), at(10), event=True)])
    assert not earlier.violations and earlier.versions[prep.id] == 1
    # 当前整点仍是空闲事实。真正可接受的候选从下一个整分钟开始，不能在确认时已经过期。
    available = find_slots(snapshot(new, prep), Constraints(duration_minutes=60))
    assert available.free[0].start == NOW and available.candidates[0].start == NOW + timedelta(minutes=1)
    assert any("准备" in line and "未自动改期" in line and "2026-12-28T09:01:00+08:00" in line
               and "2026-12-28T10:01:00+08:00" in line for line in earlier.impacts)
    assert prep.planning.start.value == at(14)
    assert check_changes(snapshot(), [new], Constraints(deadline=at(15, 59))).violations


@pytest.mark.parametrize("status", ["complete", "partial", "denied", "unavailable"])
def test_external_busy_is_opaque_and_partial_never_free(status):
    cover = Coverage(source="外部", from_=at(8), until=at(16), status=status, as_of=NOW)
    source = BusySource(cover, "v1", (period(at(10), at(11)),))
    state = replace(snapshot(), sources=(source,))
    query = Constraints(from_=at(9), until=at(12), duration_minutes=60, sources=["外部"])
    found = find_slots(state, query)
    result = check_changes(state, [task("健身", at(10), at(11))], query)
    transparent = check_changes(state, [task("纪念日", at(10), at(11), busy=False)], query)
    assert not transparent.conflicts
    assert bool(transparent.violations) == (status != "complete")
    assert transparent.source_versions == result.source_versions
    if status == "complete":
        assert found.free == [period(at(9), at(10)), period(at(11), at(12))]
        assert result.conflicts[0].title == "外部忙碌"
        assert result.source_versions == {"外部": "v1"}
        assert not find_slots(state, query.model_copy(update={"until": at(18)})).free
    else:
        assert not found.free and not found.candidates and result.violations
    assert not find_slots(snapshot(), query).free


def test_cross_month_scope_and_day_limit():
    start = at(0, day=31)
    within = Constraints(from_=start, until=start + 31 * timedelta(days=1))
    assert find_slots(snapshot(), within).free == [period(start, within.until)]
    with pytest.raises(InvalidPersonalTaskInput, match="31"):
        find_slots(snapshot(), within.model_copy(update={"until": within.until + timedelta(seconds=1)}))


def test_g03_g05_minute_oracle_and_subminute_gaps():
    # 对小范围用逐分钟集合独立核对，不依赖日历的区间合并或裁剪算法。
    origin = at(10)
    minute = timedelta(minutes=1)
    for conflicts in [[], [(-4, 1), (3, 8), (4, 5), (8, 11), (15, 26)], [(12, 18), (3, 9), (8, 13)],
                      [(0, 20)], [(0, 1), (19, 20)], [(3, 10), (3, 10), (16, 20)]]:
        events = [task(str(i), origin + left * minute, origin + right * minute)
                  for i, (left, right) in enumerate(conflicts)]
        for length in (1, 3, 7):
            result = find_slots(snapshot(*events), Constraints(from_=origin, until=origin + 20 * minute,
                                                               duration_minutes=length))
            expected = {i for i in range(20) if not any(a <= i < b for a, b in conflicts)}
            assert {i for i in range(20) if any(g.start <= origin + i * minute < g.end for g in result.free)} == expected
            possible = [i for i in sorted(expected) if i - 1 not in expected
                        and all(j in expected for j in range(i, i + length))]
            assert [c.start for c in result.candidates] == [origin + i * minute for i in possible[:3]]
    precise = at(10, 1) + timedelta(seconds=47, microseconds=500000)
    busy = task("短会", origin, precise)
    assert not find_slots(snapshot(busy), Constraints(from_=origin, until=at(10, 2), duration_minutes=1)).candidates
    assert find_slots(snapshot(busy), Constraints(from_=origin, until=at(10, 3), duration_minutes=1)).candidates[0].start == precise


def test_g07_long_assignment_combines_the_only_gap_across_a_window_boundary():
    start = at(0, day=31)
    edge = start + timedelta(days=31)
    end = edge + timedelta(days=2)
    left, right = edge - timedelta(minutes=40), edge + timedelta(minutes=50)
    occupied = [task("封闭一", start, left), task("封闭二", right, end)]
    slots = find_slots(snapshot(*occupied), Constraints(from_=start, until=end, duration_minutes=90), split_days=True)
    assert slots.free == [period(left, right)]
    assert [(c.start, c.end) for c in slots.candidates] == [(left, right)]


def test_g04_precise_start_without_end_does_not_bypass_a_busy_period():
    current = snapshot(task("组会", at(15), at(16)))
    risky = check_changes(current, [task("面试", at(15, 30), event=True)])
    assert not risky.conflicts and risky.changes[0].after is None
    assert any("组会" in reason and "面试" in reason for reason in risky.risks)
    assert not check_changes(current, [task("面试", at(16), event=True)]).risks
    assert not check_changes(current, [task("纪念日", at(15), event=True, busy=False)]).risks
    unknown = task("面试", at(15, 30), event=True)
    assert not check_changes(snapshot(task("约谈", at(15))), [unknown]).risks
    assert len(check_changes(snapshot(task("约谈", at(15)), unknown), [task("健身", at(16), at(17))]).risks) == 2


@pytest.mark.parametrize("instant,mode,lower,upper,allowed", [
    ("2025-11-02T01:30:00-04:00", "block", "01:20", "01:50", False),
    ("2025-11-02T01:30:00-05:00", "block", "01:20", "01:50", False),
    ("2025-11-02T01:05:00-05:00", "allow", "01:20", "02:20", False),
    ("2025-11-02T01:30:00-05:00", "allow", "01:20", "01:50", True),
    ("2025-03-09T03:10:00-04:00", "allow", "01:30", "02:30", False),
    ("2025-03-09T03:10:00-04:00", "allow", "02:30", "03:30", True),
    ("2025-03-09T01:55:00-05:00", "allow", "01:30", "03:30", True),
])
def test_g05_g07_weekly_rules_follow_wall_clock_on_both_sides_of_transition(instant, mode, lower, upper, allowed):
    zone = ZoneInfo("America/New_York")
    start = datetime.fromisoformat(instant).astimezone(UTC)
    end = start + timedelta(minutes=10)
    prefs = CalendarPreferences(timezone=zone.key, version=1, windows=[
        {"mode": mode, "weekday": 7, "start": lower, "end": upper}])
    state = CalendarSnapshot(tasks=(), timezone=zone, as_of=start - timedelta(days=1), preferences=prefs)
    choices = find_slots(state, Constraints(from_=start, until=end, duration_minutes=10))
    checked = check_changes(state, [task("复习", start, end)])
    assert bool(choices.candidates) is allowed
    assert bool(checked.violations) is not allowed


def test_g04_missing_end_cannot_hide_a_known_start_outside_hard_bounds():
    exam = task("考试", at(14), at(14, 30), event=True)
    current = snapshot(exam, windows=[dict(weekday=2, start="10:00", end="12:00", mode="block")])
    for item, reason in [
        (task("复习", at(15), related=exam.id), "关联事件"),
        (task("复习", at(14), related=exam.id), "关联事件"),
        (task("交卷", at(13), due=at(13)), "事务截止"),
        (task("晨读", at(10)), "禁排"),
    ]:
        assert any(reason in msg for msg in check_changes(current, [item]).violations)
    # 不能用不确定的日末冒充结束时刻，误报提前量或禁排。
    for start in (at(9), at(12)):
        valid = check_changes(current, [task("复习", start, due=at(13), related=exam.id)])
        assert not valid.violations and valid.changes[0].after is None
        assert valid.risks
