"""个人事务写锁内的日历快照、窗口设置与最终集合检查。"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import json
import sqlite3
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter

from .calendar import ACTIVE, check_changes, time_changed
from .calendar_models import CalendarCheck, CalendarPreferences, CalendarPreferencesSet, CalendarSnapshot, WeeklyWindow
from .reminder_rules import reminder_change
from .models import InvalidPersonalTaskInput, PersonalTask, PersonalTaskKind
from .repository import PersonalTaskStorageError, PersonalTaskVersionConflict


_WINDOWS = TypeAdapter(list[WeeklyWindow])


def get_preferences(db: sqlite3.Connection) -> CalendarPreferences:
    row = db.execute("SELECT version,timezone,windows_json FROM calendar_preferences WHERE id=1").fetchone()
    if row is None:
        raise PersonalTaskStorageError("日历时间窗口缺失")
    try:
        return CalendarPreferences(version=row[0], timezone=row[1], windows=_WINDOWS.validate_json(row[2]))
    except ValueError as error:
        raise PersonalTaskStorageError("日历时间窗口损坏") from error


def set_preferences(db: sqlite3.Connection, value: CalendarPreferencesSet) -> CalendarPreferences:
    get_preferences(db)
    cursor = db.execute("""UPDATE calendar_preferences SET version=version+1,timezone=?,windows_json=?
                           WHERE id=1 AND version=?""",
                        (value.timezone, _WINDOWS.dump_json(value.windows).decode(), value.expected_version))
    if cursor.rowcount != 1:
        raise PersonalTaskVersionConflict("calendar_preferences")
    return get_preferences(db)


_REPORTS = """status='awaiting_input'
              AND json_extract(payload_json,'$.calendar_review.change_origin')='reported'"""


def read_snapshot(db: sqlite3.Connection, zone: ZoneInfo, now: datetime) -> CalendarSnapshot:
    # 仓储也在写入入口调用本模块，按需引入其统一的旧版安排解码器。
    from .sqlite_repository import SqlitePersonalTaskRepository

    try:
        tasks = {row["id"]: SqlitePersonalTaskRepository._row_to_task(row)
                 for row in db.execute("SELECT * FROM personal_tasks ORDER BY id")}
        reports = []
        for row in db.execute(f"""SELECT json_extract(payload_json,'$.intent_args.task_id'),
                json_extract(payload_json,'$.intent_args.patch.planning') FROM assistant_requests WHERE {_REPORTS}
                ORDER BY id"""):
            task = tasks.get(row[0])
            if task and task.status in ACTIVE and task.planning.kind == PersonalTaskKind.EVENT:
                reports.append(replace(task, planning=SqlitePersonalTaskRepository._decode_planning(row[1])))
        return CalendarSnapshot(tuple(tasks.values()), zone, now.astimezone(UTC), get_preferences(db), tuple(reports))
    except (ValueError, TypeError, sqlite3.Error) as error:
        raise PersonalTaskStorageError("日历快照无法完整读取") from error


def linked_effects(db: sqlite3.Connection, snapshot: CalendarSnapshot, targets: list[PersonalTask],
                   check: CalendarCheck) -> None:
    """仅查本次受影响目标；变更动作及版本也参与确认依据比对。"""
    from .sqlite_repository import SqlitePersonalTaskRepository

    old = {t.id: t for t in snapshot.tasks}
    for task in targets:
        before = old.get(task.id)
        if not before or not (time_changed(before, task) or before.deadline != task.deadline):
            continue
        for row in db.execute("""SELECT * FROM task_reminders WHERE task_id=? AND status IN ('active','paused')
                                 ORDER BY id""", (task.id,)):
            reminder = SqlitePersonalTaskRepository._row_to_reminder(row)
            change = reminder_change(before, task, reminder, snapshot.as_of)
            if change is None:
                continue
            check.linked_versions[f"reminder:{reminder.id}:{change.action}"] = reminder.version
            if change.action == "rescheduled":
                when = change.next_fire_at.astimezone(snapshot.timezone).isoformat()
                message = f"提醒将改到 {when}"
            elif change.action == "cancelled":
                message = "提醒将取消"
            else:
                message = "新的提醒时刻已过或不可用，提醒将暂停"
            check.impacts.append(f"“{task.title}”{message}")
        attention = db.execute("""SELECT version FROM attentions WHERE kind='task_progress'
                                  AND task_id=? AND status!='stopped'""", (task.id,)).fetchone()
        if attention:
            check.linked_versions[f"followup:{task.id}"] = attention[0]
            effect = "跟进将停止" if task.status not in ACTIVE else "将根据新安排重算跟进节点，保留明确约定"
            check.impacts.append(f"“{task.title}”{effect}")


def release_report(db: sqlite3.Connection, task_id: str, now: datetime, *, keep: str | None = None) -> None:
    db.execute(f"""UPDATE assistant_requests SET status='abandoned',version=version+1,updated_at=?
                   WHERE {_REPORTS} AND json_extract(payload_json,'$.intent_args.task_id')=?
                   AND id IS NOT ?""", (now.isoformat(), task_id, keep))


@dataclass
class CalendarWrites:
    """只允许已按最终集合核对过的目标通过当前事务。"""
    connection: sqlite3.Connection
    targets: dict[str, PersonalTask]
    request_id: str | None


_pending: ContextVar[CalendarWrites | None] = ContextVar("calendar_writes", default=None)


@contextmanager
def collect_writes(db: sqlite3.Connection, targets: list[PersonalTask], request_id: str | None):
    # asyncio.to_thread 会传递当前上下文，跟进写入也经过同一个事务仓储。
    writes = CalendarWrites(db, {task.id: task for task in targets}, request_id)
    token = _pending.set(writes)
    try:
        yield writes
    finally:
        _pending.reset(token)


def before_task_write(db: sqlite3.Connection, zone: ZoneInfo, before: PersonalTask | None,
                      after: PersonalTask) -> None:
    """非组合入口也必须持锁复查，不能通过原事务或跟进接口静默覆盖。"""
    writes = _pending.get()
    if writes is not None and writes.connection is not db:
        raise PersonalTaskStorageError("日程组合写入必须共用同一连接")
    changed = time_changed(before, after)
    if writes is not None:
        expected = writes.targets.get(after.id)
        if not expected or (after.version, after.status, after.planning, after.deadline) != (
                expected.version, expected.status, expected.planning, expected.deadline):
            raise PersonalTaskStorageError("事务实际写入与已核对的日程变更不一致")
    elif changed or (after.planning.related_task_id and
                     (before is None or before.planning.related_task_id != after.planning.related_task_id)):
        check = check_changes(read_snapshot(db, zone, after.updated_at), [after])
        if check.violations:
            raise InvalidPersonalTaskInput("；".join(check.violations))
        if check.conflicts or check.risks:
            raise InvalidPersonalTaskInput("日程存在冲突或时间待补，请通过日历确认")
    if before and before.planning.kind == PersonalTaskKind.EVENT:
        if changed or after.status not in ACTIVE:
            release_report(db, after.id, after.updated_at, keep=writes.request_id if writes else None)
        else:
            # 标题等非时间编辑使旧选择失效，报告仍参与风险投影。重显时按最新事实刷新。
            db.execute(f"""UPDATE assistant_requests SET version=version+1,updated_at=?,
                    payload_json=json_set(payload_json,'$.calendar_review.refresh',json('true'))
                    WHERE {_REPORTS} AND json_extract(payload_json,'$.intent_args.task_id')=?""",
                       (after.updated_at.isoformat(), after.id))
