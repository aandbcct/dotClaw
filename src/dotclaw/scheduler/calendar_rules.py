"""后台安排与提醒共用的纯日历计算。"""

import calendar
import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger


def validate_schedule(rule: dict) -> None:
    fields = {
        "immediate": {"kind"}, "at": {"kind", "at"},
        "daily": {"kind", "local_time", "timezone"},
        "weekly": {"kind", "local_time", "timezone", "weekdays"},
        "monthly": {"kind", "local_time", "timezone", "day"},
        "yearly": {"kind", "local_time", "timezone", "month", "day"},
    }
    kind = rule.get("kind") if isinstance(rule, dict) else None
    if kind not in fields or set(rule) != fields[kind]:
        raise ValueError("安排字段无效")
    if kind == "at":
        if not isinstance(rule["at"], str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", rule["at"]) is None or datetime.fromisoformat(rule["at"].replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("at 必须是带时区的 RFC3339 时间")
    if kind in {"daily", "weekly", "monthly", "yearly"}:
        if not isinstance(rule["local_time"], str) or re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", rule["local_time"]) is None:
            raise ValueError("当地时刻必须为 HH:MM")
        ZoneInfo(rule["timezone"])
    if kind == "weekly" and (not rule["weekdays"] or any(type(day) is not int or day not in range(7) for day in rule["weekdays"]) or rule["weekdays"] != sorted(set(rule["weekdays"]))):
        raise ValueError("weekdays 必须为升序去重的 0..6")
    if kind == "monthly" and (type(rule["day"]) is not int or rule["day"] not in range(1, 32)):
        raise ValueError("day 必须为 1..31")
    if kind == "yearly" and (type(rule["month"]) is not int or type(rule["day"]) is not int or rule["month"] not in range(1, 13) or rule["day"] not in range(1, calendar.monthrange(2000, rule["month"])[1] + 1)):
        raise ValueError("yearly 月日无效")


def _local_candidates(rule: dict, zone: ZoneInfo, after: datetime) -> datetime | None:
    values = {"timezone": zone, "second": 0}
    hour, minute = map(int, rule["local_time"].split(":"))
    values.update(hour=hour, minute=minute)
    if rule["kind"] == "weekly":
        values["day_of_week"] = ",".join(str(day) for day in rule["weekdays"])
    elif rule["kind"] == "monthly":
        values["day"] = rule["day"]
    elif rule["kind"] == "yearly":
        values.update(month=rule["month"], day=rule["day"])
    trigger = CronTrigger(**values)
    cursor = after.astimezone(zone)
    while True:
        candidate = trigger.get_next_fire_time(None, cursor)
        if candidate is None:
            return None
        utc_candidate = candidate.astimezone(UTC)
        roundtrip = utc_candidate.astimezone(zone)
        # 定时器可能将跳过的墙上时刻规范到下一小时，必须按原规则复核。
        if (_matches(rule, roundtrip.date()) and (roundtrip.hour, roundtrip.minute) == (hour, minute)
                and roundtrip.fold == 0 and utc_candidate > after):
            return utc_candidate
        # 回拨的第二次同名时刻不能通过当地时间加一秒，否则会退回第一轮。
        cursor = (utc_candidate + timedelta(seconds=1)).astimezone(zone)


def _matches(rule: dict, day: date) -> bool:
    kind = rule["kind"]
    return (kind == "daily" or kind == "weekly" and day.weekday() in rule["weekdays"]
            or kind == "monthly" and day.day == rule["day"]
            or kind == "yearly" and day.month == rule["month"] and day.day == rule["day"])


def _local_at(rule: dict, day: date, zone: ZoneInfo) -> datetime | None:
    hour, minute = map(int, rule["local_time"].split(":"))
    local = datetime.combine(day, time(hour, minute), zone)
    utc_value = local.astimezone(UTC)
    roundtrip = utc_value.astimezone(zone)
    if roundtrip.replace(tzinfo=None) != local.replace(tzinfo=None) or local.fold != 0:
        return None
    return utc_value


def next_after(rule: dict, at: datetime) -> datetime | None:
    validate_schedule(rule)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("at 必须带时区")
    at = at.astimezone(UTC)
    if rule["kind"] == "immediate":
        return at
    if rule["kind"] == "at":
        value = datetime.fromisoformat(rule["at"].replace("Z", "+00:00")).astimezone(UTC)
        return value if value > at else None
    if rule["kind"] in {"daily", "weekly", "monthly", "yearly"}:
        return _local_candidates(rule, ZoneInfo(rule["timezone"]), at)
    raise ValueError("未知安排类型")


def previous_at_or_before(rule: dict, at: datetime) -> datetime | None:
    validate_schedule(rule)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("at 必须带时区")
    at = at.astimezone(UTC)
    if rule["kind"] in {"immediate", "at"}:
        value = at if rule["kind"] == "immediate" else datetime.fromisoformat(rule["at"].replace("Z", "+00:00")).astimezone(UTC)
        return value if value <= at else None
    zone = ZoneInfo(rule["timezone"])
    local_day = at.astimezone(zone).date()
    if rule["kind"] == "yearly":
        for years in range(8):
            year = local_day.year - years
            try:
                day = date(year, rule["month"], rule["day"])
            except ValueError:
                continue
            candidate = _local_at(rule, day, zone)
            if candidate is not None and candidate <= at:
                return candidate
    elif rule["kind"] == "monthly":
        year, month = local_day.year, local_day.month
        for _ in range(12):
            try:
                day = date(year, month, rule["day"])
            except ValueError:
                day = None
            if day is not None:
                candidate = _local_at(rule, day, zone)
                if candidate is not None and candidate <= at:
                    return candidate
            year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    else:
        for offset in range(9):
            day = local_day - timedelta(days=offset)
            if _matches(rule, day):
                candidate = _local_at(rule, day, zone)
                if candidate is not None and candidate <= at:
                    return candidate
    return None


def due_range(rule: dict, next_fire_at: datetime, now: datetime) -> tuple[datetime, datetime, datetime | None]:
    if next_fire_at.tzinfo is None or next_fire_at.utcoffset() is None or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("due_range 时间必须带时区")
    first = next_fire_at.astimezone(UTC)
    now = now.astimezone(UTC)
    if first > now:
        raise ValueError("尚未到期")
    if rule["kind"] in {"immediate", "at"}:
        return first, first, None
    last = previous_at_or_before(rule, now)
    if last is None or last < first:
        last = first
    following = next_after(rule, now)
    return first, last, following
