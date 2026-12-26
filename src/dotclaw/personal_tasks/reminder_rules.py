"""提醒规则的校验与日历时刻计算。"""

import calendar
from datetime import UTC, date, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo

from apscheduler.triggers.date import DateTrigger

from .models import PersonalTask, PersonalTaskStatus, ReminderChange
from .reminder_models import Reminder, ReminderRule, ReminderStatus
from ..scheduler.calendar_rules import _local_candidates


START_REASONS = {"before_event": "event_moved_past", "before_scheduled": "scheduled_moved_past"}
ONE_SHOT = {"at", "before_deadline", "before_date", *START_REASONS}


def validate_rule(rule: ReminderRule, task: PersonalTask, zone: ZoneInfo) -> None:
    fields = {"at": {"kind", "at"}, "before_deadline": {"kind", "offset_minutes"},
              "before_event": {"kind", "offset_minutes"}, "before_scheduled": {"kind", "offset_minutes"},
              "before_date": {"kind", "days_before", "local_time"}, "daily": {"kind", "local_time"},
              "weekly": {"kind", "weekdays", "local_time"}, "monthly": {"kind", "day", "local_time"},
              "yearly": {"kind", "month", "day", "local_time"}}
    if not isinstance(rule, dict) or not isinstance(rule.get("kind"), str) or rule["kind"] not in fields or set(rule) != fields[rule["kind"]]:
        raise ValueError("提醒规则字段无效")
    kind = rule["kind"]
    if kind == "at":
        if not isinstance(rule["at"], str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", rule["at"]) is None:
            raise ValueError("at 必须是带时区的 RFC3339 字符串")
        value = datetime.fromisoformat(rule["at"].replace("Z", "+00:00"))
        if value.tzinfo is None:
            raise ValueError("at 必须包含时区偏移")
    elif kind == "before_deadline":
        if type(rule["offset_minutes"]) is not int or task.deadline is None or task.deadline.kind != "datetime" or rule["offset_minutes"] < 0:
            raise ValueError("before_deadline 需要时刻截止和非负偏移")
    elif kind in START_REASONS:
        start = task.planning.event_time if kind == "before_event" else task.planning.scheduled_time
        if type(rule["offset_minutes"]) is not int or start is None or start.kind != "datetime" or rule["offset_minutes"] < 0:
            raise ValueError(f"{kind} 需要对应的精确开始时间和非负偏移")
    elif kind == "before_date":
        if type(rule["days_before"]) is not int or task.deadline is None or task.deadline.kind != "date" or rule["days_before"] < 0:
            raise ValueError("before_date 需要日期截止和非负天数")
        _validate_local_time(rule["local_time"])
    else:
        _validate_local_time(rule["local_time"])
        if kind == "weekly":
            if not isinstance(rule["weekdays"], list) or any(type(day) is not int for day in rule["weekdays"]):
                raise ValueError("weekly weekdays 类型无效")
            if not rule["weekdays"] or sorted(set(rule["weekdays"])) != rule["weekdays"] or any(day not in range(7) for day in rule["weekdays"]):
                raise ValueError("weekly weekdays 必须是去重升序的 0..6")
        if kind == "monthly" and (type(rule["day"]) is not int or rule["day"] not in range(1, 32)):
            raise ValueError("monthly day 必须为 1..31")
        if kind == "yearly" and (type(rule["month"]) is not int or type(rule["day"]) is not int or rule["month"] not in range(1, 13) or rule["day"] not in range(1, calendar.monthrange(2000, rule["month"])[1] + 1)):
            raise ValueError("yearly 月日无效")


def normalize_rule(rule: ReminderRule) -> ReminderRule:
    if rule["kind"] != "at":
        return rule
    value = datetime.fromisoformat(rule["at"].replace("Z", "+00:00"))
    return {**rule, "at": value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")}


def _validate_local_time(value: object) -> None:
    if not isinstance(value, str) or re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) is None:
        raise ValueError("当地时刻必须为 HH:MM")


def next_fire_at(rule: ReminderRule, task: PersonalTask, zone: ZoneInfo, after: datetime) -> datetime | None:
    after = after.astimezone(UTC)
    kind = rule["kind"]
    if kind == "at":
        candidate = DateTrigger(run_date=datetime.fromisoformat(rule["at"].replace("Z", "+00:00"))).run_date
    elif kind == "before_deadline":
        candidate = task.deadline.value - timedelta(minutes=rule["offset_minutes"])
    elif kind in START_REASONS:
        start = task.planning.event_time if kind == "before_event" else task.planning.scheduled_time
        candidate = start.value - timedelta(minutes=rule["offset_minutes"])
    elif kind == "before_date":
        local_day = task.deadline.value - timedelta(days=rule["days_before"])
        hour, minute = map(int, rule["local_time"].split(":"))
        local = datetime.combine(local_day, time(hour, minute), zone)
        candidate = local.astimezone(UTC)
        if candidate.astimezone(zone).replace(tzinfo=None) != local.replace(tzinfo=None):
            raise ValueError("提醒时刻在时区切换时不存在")
    else:
        return _local_candidates(rule, zone, after)
    return candidate.astimezone(UTC) if candidate.astimezone(UTC) > after else None


def reschedule_relative(reminder: Reminder, task: PersonalTask, now: datetime) -> Reminder:
    if reminder.rule["kind"] not in ("before_deadline", "before_date", *START_REASONS):
        return reminder
    zone = ZoneInfo(reminder.timezone)
    try:
        candidate = next_fire_at(reminder.rule, task, zone, now)
    except ValueError:
        candidate = None
        reason = "invalid_local_time"
    else:
        reason = START_REASONS.get(reminder.rule["kind"], "deadline_moved_past") if candidate is None else None
    return Reminder(reminder.id, reminder.task_id, reminder.rule, reminder.timezone,
                    ReminderStatus.ACTIVE if candidate else ReminderStatus.PAUSED, reason,
                    candidate, reminder.version + 1, reminder.created_at, now)


def reminder_change(before: PersonalTask, after: PersonalTask, reminder: Reminder, now: datetime) -> ReminderChange | None:
    """预览和提交共用同一联动规则。已结束的提醒不再参与。"""
    if reminder.status not in (ReminderStatus.ACTIVE, ReminderStatus.PAUSED):
        return None
    if after.status not in (PersonalTaskStatus.PENDING, PersonalTaskStatus.IN_PROGRESS):
        return ReminderChange(reminder.id, "cancelled", "task_ended", None, reminder.version + 1)
    kind = reminder.rule["kind"]
    if kind in START_REASONS:
        field = "event_time" if kind == "before_event" else "scheduled_time"
        start = getattr(after.planning, field)
        if getattr(before.planning, field) == start:
            return None
        invalid_time = start is None or start.kind != "datetime"
        cancel_reason = f"{field}_removed_or_changed_kind"
    elif kind in ("before_deadline", "before_date") and before.deadline != after.deadline:
        invalid_time = after.deadline is None or after.deadline.kind != ("datetime" if kind == "before_deadline" else "date")
        cancel_reason = "deadline_removed_or_changed_kind"
    else:
        return None
    if invalid_time:
        return ReminderChange(reminder.id, "cancelled", cancel_reason, None, reminder.version + 1)
    if reminder.status != ReminderStatus.ACTIVE and not (kind in START_REASONS and reminder.reason == START_REASONS[kind]):
        return None
    adjusted = reschedule_relative(reminder, after, now)
    action = "paused" if adjusted.status == ReminderStatus.PAUSED else "rescheduled"
    return ReminderChange(reminder.id, action, adjusted.reason, adjusted.next_fire_at, adjusted.version)
