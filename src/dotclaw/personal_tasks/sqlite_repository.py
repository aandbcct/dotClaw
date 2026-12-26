"""个人事务 SQLite 持久化适配器。"""

import asyncio
import calendar
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime
from dataclasses import replace
from pathlib import Path
import json
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from .models import PersonalTask, PersonalTaskStatus, ReminderChange, ReminderSummary, TaskDeadline, TaskPlanning, PersonalTaskKind
from .repository import PersonalTaskNotFound, PersonalTaskStorageError, PersonalTaskVersionConflict
from .reminder_models import Reminder, ReminderRule, ReminderStatus
from .notification_access import FollowupAccessDenied, Visibility, can_deliver_followup, followup_visible
from .notification_models import FollowupNotificationPage, Notification, NotificationMember, NotificationDelivery, NotificationPage, NotificationChanges, NotificationInputLink
from .followup_models import FollowupNodeKind, FollowupSource, FollowupSourceKind
from .followup_models import FollowupContactPreferenceSnapshot
from .followup_rules import earliest_contact_at
from .repository import ReminderNotFound, ReminderVersionConflict, NotificationNotFound, NotificationDeliveryConflict, NotificationInputLinkConflict
from .reminder_rules import ONE_SHOT, START_REASONS, next_fire_at, reschedule_relative
from .calendar_schema import migrate_v12
from .calendar_store import before_task_write, release_report
from .models import is_overdue, PersonalTaskStatus


class SqlitePersonalTaskRepository:
    def __init__(self, db_path: Path, timezone: ZoneInfo = ZoneInfo("UTC"), *, connection: sqlite3.Connection | None = None):
        self._db_path = db_path
        self._timezone = timezone
        self._connection = connection
        self._visible: Visibility | None = None

    def bind_visibility(self, visible: Visibility) -> None:
        self._visible = visible

    @contextmanager
    def _connection_scope(self, *, write: bool = False, snapshot: bool = False):
        if self._connection is None:
            owned = True
            connection = self._connect()
        else:
            owned = False
            connection = self._connection
        try:
            if owned and write:
                connection.execute("BEGIN IMMEDIATE")
            elif owned and snapshot:
                connection.execute("BEGIN")
            yield connection
            if owned and connection.in_transaction:
                connection.execute("COMMIT")
        except BaseException:
            if owned and connection.in_transaction:
                connection.rollback()
            raise
        finally:
            if owned:
                connection.close()

    def _connect(self) -> sqlite3.Connection:
        connection = None
        try:
            connection = sqlite3.connect(self._db_path, timeout=5.0, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA foreign_keys=ON")
            return connection
        except sqlite3.Error as error:
            if connection is not None:
                connection.close()
            raise PersonalTaskStorageError("打开事务数据库失败") from error

    @staticmethod
    def _stamp(value: datetime | None) -> str | None:
        return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z") if value else None

    @staticmethod
    def _date(value: str | None) -> datetime | None:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC) if value else None

    @classmethod
    def _row_to_reminder(cls, row: sqlite3.Row) -> Reminder:
        rule = json.loads(row["rule_json"])
        fields = {"at": {"kind", "at"}, "before_deadline": {"kind", "offset_minutes"}, "before_event": {"kind", "offset_minutes"}, "before_scheduled": {"kind", "offset_minutes"}, "before_date": {"kind", "days_before", "local_time"}, "daily": {"kind", "local_time"}, "weekly": {"kind", "weekdays", "local_time"}, "monthly": {"kind", "day", "local_time"}, "yearly": {"kind", "month", "day", "local_time"}}
        if not isinstance(rule, dict) or rule.get("kind") not in fields or set(rule) != fields[rule["kind"]]:
            raise ValueError("数据库中的提醒规则结构无效")
        if "local_time" in rule and (not isinstance(rule["local_time"], str) or re.fullmatch(r"\d{2}:[0-5]\d", rule["local_time"]) is None or int(rule["local_time"][:2]) > 23):
            raise ValueError("数据库中的提醒当地时刻无效")
        if rule["kind"] == "at" and (not isinstance(rule["at"], str) or datetime.fromisoformat(rule["at"].replace("Z", "+00:00")).tzinfo is None):
            raise ValueError("数据库中的提醒时刻无效")
        if rule["kind"] in ("before_deadline", "before_date", *START_REASONS) and (type(rule["offset_minutes"] if rule["kind"] != "before_date" else rule["days_before"]) is not int or (rule["offset_minutes"] if rule["kind"] != "before_date" else rule["days_before"]) < 0):
            raise ValueError("数据库中的相对提醒偏移无效")
        if rule["kind"] in ("monthly", "yearly"):
            if type(rule["day"]) is not int or not 1 <= rule["day"] <= 31:
                raise ValueError("数据库中的提醒日期无效")
            if rule["kind"] == "yearly" and (type(rule["month"]) is not int or not 1 <= rule["month"] <= 12 or rule["day"] > calendar.monthrange(2000, rule["month"])[1]):
                raise ValueError("数据库中的年提醒日期无效")
        if rule["kind"] == "weekly" and (not isinstance(rule["weekdays"], list) or not rule["weekdays"] or any(type(day) is not int or not 0 <= day <= 6 for day in rule["weekdays"]) or rule["weekdays"] != sorted(set(rule["weekdays"]))):
            raise ValueError("数据库中的星期规则无效")
        status = ReminderStatus(row["status"])
        next_fire = cls._date(row["next_fire_at"])
        if (status == ReminderStatus.ACTIVE) != (next_fire is not None) or row["version"] < 1 or (status in (ReminderStatus.FIRED, ReminderStatus.MISSED) and rule["kind"] not in ONE_SHOT):
            raise ValueError("数据库中的提醒状态不一致")
        ZoneInfo(row["timezone"])
        return Reminder(row["id"], row["task_id"], rule, row["timezone"], status, row["reason"], next_fire, row["version"], cls._date(row["created_at"]), cls._date(row["updated_at"]))

    def _row_to_notification(self, connection: sqlite3.Connection, row: sqlite3.Row) -> Notification:
        members = []
        now = datetime.now(UTC)
        for member in connection.execute("SELECT * FROM notification_members WHERE notification_id=? ORDER BY task_id", (row["id"],)).fetchall():
            task_row = connection.execute("SELECT * FROM personal_tasks WHERE id=?", (member["task_id"],)).fetchone()
            task = self._row_to_task(task_row)
            members.append(NotificationMember(member["task_id"], member["title_snapshot"], bool(member["missed"]), bool(member["overdue"]), task.status.value, is_overdue(task, now, self._timezone)))
        deliveries = tuple(NotificationDelivery(d["notification_id"], d["channel"], d["claim_id"], d["status"], self._date(d["attempted_at"]), self._date(d["reported_at"]), d["error"], d["attempt_count"]) for d in connection.execute("SELECT * FROM notification_deliveries WHERE notification_id=?", (row["id"],)).fetchall())
        body = row["body"]
        if row["kind"] == "recovery_summary":
            missed_count = sum(member.missed for member in members)
            overdue_count = sum(member.overdue for member in members)
            body = f"离线期间有 {missed_count} 件事务错过提醒，目前有 {overdue_count} 件事务已逾期"
        contact_keys = tuple((FollowupNodeKind(item["kind"]), item["basis_ref"]) for item in json.loads(row["contact_keys_json"])) if row["contact_keys_json"] else ()
        background_job_id = None
        if row["background_execution_id"] is not None:
            execution = connection.execute("SELECT job_id FROM background_executions WHERE id=?", (row["background_execution_id"],)).fetchone()
            background_job_id = execution["job_id"]
        item = Notification(row["id"], row["kind"], row["occurrence_id"], self._date(row["created_at"]), self._date(row["read_at"]), row["title"], body, tuple(members), deliveries, row["followup_check_id"], contact_keys, self._date(row["superseded_at"]), row["background_execution_id"], self._date(row["deliver_after"]), background_job_id)

        if row["kind"] != "followup":
            return item
        if not followup_visible(connection, row["id"], self._visible):
            return replace(item, title="助理消息", body="当前无权查看原始内容", members=(), contact_keys=(),
                           deliveries=tuple(replace(d, error=None) for d in deliveries),
                           followup_check_id=None, basis_status="unavailable")
        if row["followup_check_id"] is None:
            return replace(item, members=(), contact_keys=(), basis_status="unavailable", can_reply=True)
        check = connection.execute("SELECT * FROM followup_checks WHERE id=?", (row["followup_check_id"],)).fetchone()
        meta = json.loads(check["contact_meta_json"] or "{}")
        ids = tuple(t["attention_id"] for t in meta.get("targets", ()))
        if not meta and check["strategy"] == "task":
            ids = (check["attention_id"],)
        events = tuple(ref for ref in meta.get("evidence_refs", ()) if not ref.startswith(("attention:", "coverage:")))
        successor = row["superseded_by_id"]
        if successor and not followup_visible(connection, successor, self._visible):
            successor = None
        return replace(item, strategy=check["strategy"], purpose=meta.get("purpose"), attention_ids=ids,
                       event_ids=events, basis_status="available", superseded_by_id=successor, can_reply=True)

    def _delivery_due(self, connection: sqlite3.Connection, notification: sqlite3.Row, now: datetime) -> bool:
        if notification["kind"] == "followup":
            return can_deliver_followup(connection, notification, now, self._visible, self._timezone)
        if notification["kind"] != "background":
            return True
        if notification["deliver_after"] is None:
            return False
        row = connection.execute("SELECT window_start,window_end,version FROM assistant_contact_preferences WHERE id=1").fetchone()
        preferences = FollowupContactPreferenceSnapshot(row["window_start"], row["window_end"], row["version"])
        allowed_at = earliest_contact_at(
            now, timezone=self._timezone, preferences=preferences, contact_after=None,
            last_contact=None, min_contact_interval_minutes=None, explicit_user_time_due=False,
        )
        existing = self._date(notification["deliver_after"])
        if allowed_at > existing:
            connection.execute("UPDATE notifications SET deliver_after=? WHERE id=?", (self._stamp(allowed_at), notification["id"]))
            existing = allowed_at
        return existing <= now

    @staticmethod
    def _encode(task: PersonalTask) -> tuple:
        deadline_kind = task.deadline.kind if task.deadline else None
        deadline_value = None
        if task.deadline:
            deadline_value = task.deadline.value.isoformat() if deadline_kind == "date" else task.deadline.value.isoformat(timespec="microseconds").replace("+00:00", "Z")
        return (task.id, task.title, task.description, task.status.value, deadline_kind, deadline_value,
                task.created_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                task.updated_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
                task.completed_at.isoformat(timespec="microseconds").replace("+00:00", "Z") if task.completed_at else None,
                task.version, json.dumps({"kind": task.planning.kind.value,
                    "event_time": SqlitePersonalTaskRepository._encode_deadline(task.planning.event_time),
                    "scheduled_time": SqlitePersonalTaskRepository._encode_deadline(task.planning.scheduled_time),
                    "end_time": SqlitePersonalTaskRepository._encode_deadline(task.planning.end_time),
                    "busy": task.planning.busy, "estimated": task.planning.estimated,
                    "time_text": task.planning.time_text, "related_task_id": task.planning.related_task_id}, ensure_ascii=False))

    @staticmethod
    def _encode_deadline(value: TaskDeadline | None) -> dict | None:
        return None if value is None else {"kind": value.kind, "value": value.value.isoformat()}

    @staticmethod
    def _decode_planning(value: str) -> TaskPlanning:
        data = json.loads(value)
        legacy = {"kind", "event_time", "scheduled_time", "time_text", "related_task_id"}
        if not isinstance(data, dict) or set(data) not in (legacy, legacy | {"end_time", "busy", "estimated"}):
            raise ValueError("数据库中的事务安排结构无效")
        def decode_deadline(item):
            if item is None:
                return None
            if (not isinstance(item, dict) or set(item) != {"kind", "value"}
                    or not isinstance(item["value"], str)):
                raise ValueError("数据库中的安排时间结构无效")
            return TaskDeadline(item["kind"], date.fromisoformat(item["value"]) if item["kind"] == "date" else datetime.fromisoformat(item["value"].replace("Z", "+00:00")))
        if not isinstance(data["time_text"], str) or (data["related_task_id"] is not None and not isinstance(data["related_task_id"], str)):
            raise ValueError("数据库中的事务安排字段无效")
        return TaskPlanning(PersonalTaskKind(data["kind"]), decode_deadline(data["event_time"]), decode_deadline(data["scheduled_time"]),
                            data["time_text"], data["related_task_id"], decode_deadline(data.get("end_time")),
                            data.get("busy", True), data.get("estimated", False))

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> PersonalTask:
        kind, value = row["deadline_kind"], row["deadline_value"]
        deadline = None if kind is None else TaskDeadline(kind, date.fromisoformat(value) if kind == "date" else datetime.fromisoformat(value.replace("Z", "+00:00")))
        return PersonalTask(row["id"], row["title"], row["description"], PersonalTaskStatus(row["status"]),
                            deadline, datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).astimezone(UTC),
                            datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00")).astimezone(UTC),
                            datetime.fromisoformat(row["completed_at"].replace("Z", "+00:00")).astimezone(UTC) if row["completed_at"] else None,
                            row["version"], SqlitePersonalTaskRepository._decode_planning(row["planning_json"]))

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize_sync)

    def _initialize_sync(self) -> None:
        from ..awareness.schema import migrate_v11

        self._initialize_to_v10_sync()
        connection = self._connect()
        try:
            if connection.execute("PRAGMA user_version").fetchone()[0] == 10:
                migrate_v11(connection, self._db_path)
            migrate_v12(connection, self._timezone)
        except sqlite3.Error as error:
            raise PersonalTaskStorageError(f"初始化个人事务数据库失败：{error}") from error
        finally:
            connection.close()

    def _initialize_to_v10_sync(self) -> None:
        """早期迁移独立提交，v11 失败可从已提交的 v10 重试。"""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        initial_version = connection.execute("PRAGMA user_version").fetchone()[0]
        foreign_keys_disabled = initial_version == 6
        try:
            if foreign_keys_disabled:
                connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                existing_table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*' LIMIT 1"
                ).fetchone()
                if existing_table is not None:
                    raise PersonalTaskStorageError("版本 0 数据库已有用户表")
                connection.execute("""CREATE TABLE personal_tasks (
                    id TEXT PRIMARY KEY NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending','in_progress','completed','cancelled')),
                    deadline_kind TEXT CHECK(deadline_kind IN ('date','datetime') OR deadline_kind IS NULL),
                    deadline_value TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    completed_at TEXT, version INTEGER NOT NULL CHECK(version >= 1),
                    CHECK((deadline_kind IS NULL) = (deadline_value IS NULL)),
                    CHECK((status = 'completed') = (completed_at IS NOT NULL)))""")
                version = 1
            if version == 1:
                connection.execute("SELECT id,title,description,status,deadline_kind,deadline_value,created_at,updated_at,completed_at,version FROM personal_tasks LIMIT 0")
                schema = """
                    CREATE TABLE task_reminders(id TEXT PRIMARY KEY,task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,rule_json TEXT NOT NULL,timezone TEXT NOT NULL,status TEXT NOT NULL CHECK(status IN ('active','paused','cancelled','fired','missed')),reason TEXT,next_fire_at TEXT,version INTEGER NOT NULL CHECK(version>=1),created_at TEXT NOT NULL,updated_at TEXT NOT NULL,CHECK((status='active')=(next_fire_at IS NOT NULL)));
                    CREATE TABLE reminder_occurrences(id TEXT PRIMARY KEY,reminder_id TEXT NOT NULL REFERENCES task_reminders(id) ON DELETE CASCADE,task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,reminder_version INTEGER NOT NULL,scheduled_at TEXT NOT NULL,processed_at TEXT NOT NULL,outcome TEXT NOT NULL CHECK(outcome IN ('fired','missed')),missed_until TEXT,UNIQUE(reminder_id,reminder_version,scheduled_at));
                    CREATE TABLE notifications(id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL CHECK(kind IN ('reminder','recovery_summary')),occurrence_id TEXT UNIQUE REFERENCES reminder_occurrences(id) ON DELETE CASCADE,created_at TEXT NOT NULL,read_at TEXT,title TEXT NOT NULL,body TEXT NOT NULL,CHECK((kind='reminder')=(occurrence_id IS NOT NULL)));
                    CREATE TABLE notification_members(notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,title_snapshot TEXT NOT NULL,missed INTEGER NOT NULL CHECK(missed IN (0,1)),overdue INTEGER NOT NULL CHECK(overdue IN (0,1)),PRIMARY KEY(notification_id,task_id));
                    CREATE TABLE notification_deliveries(notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,channel TEXT NOT NULL,claim_id TEXT NOT NULL UNIQUE,status TEXT NOT NULL CHECK(status IN ('attempted','accepted','failed')),attempted_at TEXT NOT NULL,reported_at TEXT,error TEXT,PRIMARY KEY(notification_id,channel));
                    CREATE TABLE reminder_scan_state(id INTEGER PRIMARY KEY CHECK(id=1),last_scan_at TEXT NOT NULL,timezone TEXT NOT NULL);
                    CREATE INDEX idx_reminders_due ON task_reminders(status,next_fire_at); CREATE INDEX idx_reminders_task ON task_reminders(task_id); CREATE INDEX idx_occurrences_task ON reminder_occurrences(task_id,processed_at); CREATE INDEX idx_members_task ON notification_members(task_id); CREATE INDEX idx_notifications_read ON notifications(read_at,id);
                """
                for statement in schema.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute("PRAGMA user_version=2")
                version = 2
            if version == 2:
                for query in (
                    "SELECT id,task_id,rule_json,timezone,status,reason,next_fire_at,version,created_at,updated_at FROM task_reminders LIMIT 0",
                    "SELECT id,reminder_id,task_id,reminder_version,scheduled_at,processed_at,outcome,missed_until FROM reminder_occurrences LIMIT 0",
                    "SELECT id,kind,occurrence_id,created_at,read_at,title,body FROM notifications LIMIT 0",
                    "SELECT notification_id,task_id,title_snapshot,missed,overdue FROM notification_members LIMIT 0",
                    "SELECT notification_id,channel,claim_id,status,attempted_at,reported_at,error FROM notification_deliveries LIMIT 0",
                    "SELECT id,last_scan_at,timezone FROM reminder_scan_state LIMIT 0",
                ):
                    connection.execute(query)
                from ..assistant.sqlite_repository import migrate_assistant_schema
                migrate_assistant_schema(connection)
                connection.execute("PRAGMA user_version=3")
                version = 3
            if version == 3:
                for query in (
                    "SELECT id,title,description,status,deadline_kind,deadline_value,created_at,updated_at,completed_at,version FROM personal_tasks LIMIT 0",
                    "SELECT id,task_id,rule_json,timezone,status,reason,next_fire_at,version,created_at,updated_at FROM task_reminders LIMIT 0",
                    "SELECT id,reminder_id,task_id,reminder_version,scheduled_at,processed_at,outcome,missed_until FROM reminder_occurrences LIMIT 0",
                    "SELECT id,kind,occurrence_id,created_at,read_at,title,body FROM notifications LIMIT 0",
                    "SELECT notification_id,task_id,title_snapshot,missed,overdue FROM notification_members LIMIT 0",
                    "SELECT notification_id,channel,claim_id,status,attempted_at,reported_at,error FROM notification_deliveries LIMIT 0",
                    "SELECT id,last_scan_at,timezone FROM reminder_scan_state LIMIT 0",
                ):
                    connection.execute(query)
                from ..assistant.sqlite_repository import validate_assistant_schema
                validate_assistant_schema(connection)
                connection.execute("ALTER TABLE personal_tasks ADD COLUMN planning_json TEXT NOT NULL DEFAULT '{\"kind\":\"task\",\"event_time\":null,\"scheduled_time\":null,\"time_text\":\"\",\"related_task_id\":null}'")
                connection.execute("PRAGMA user_version=4")
                version = 4
            if version == 4:
                connection.execute("SELECT id,title,description,status,deadline_kind,deadline_value,created_at,updated_at,completed_at,version,planning_json FROM personal_tasks LIMIT 0")
                from ..assistant.sqlite_repository import validate_assistant_schema
                validate_assistant_schema(connection)
                from .followup_repository import migrate_followup_schema, validate_followup_schema
                migrate_followup_schema(connection)
                validate_followup_schema(connection, schema_version=5)
                connection.execute("PRAGMA user_version=5")
                version = 5
            if version == 5:
                from ..assistant.sqlite_repository import validate_assistant_schema
                validate_assistant_schema(connection)
                connection.execute("SELECT id,title,description,status,deadline_kind,deadline_value,created_at,updated_at,completed_at,version,planning_json FROM personal_tasks LIMIT 0")
                for statement in (
                    "ALTER TABLE task_followups ADD COLUMN mode TEXT NOT NULL DEFAULT 'explicit' CHECK(mode IN ('explicit','observed'))",
                    "ALTER TABLE task_followups ADD COLUMN discovery_basis TEXT",
                    "ALTER TABLE task_followups ADD COLUMN next_action_reason TEXT CHECK(next_action_reason IS NULL OR length(next_action_reason)<=500)",
                    "ALTER TABLE task_followups ADD COLUMN review_basis TEXT",
                    "ALTER TABLE task_followups ADD COLUMN review_count INTEGER NOT NULL DEFAULT 0 CHECK(review_count>=0)",
                ):
                    connection.execute(statement)
                connection.execute("PRAGMA user_version=6")
                version = 6
            if version == 6:
                from .followup_repository import validate_followup_schema
                validate_followup_schema(connection)
                from ..assistant.sqlite_repository import validate_assistant_schema
                validate_assistant_schema(connection)
                connection.execute("SELECT id,title,description,status,deadline_kind,deadline_value,created_at,updated_at,completed_at,version,planning_json FROM personal_tasks LIMIT 0")
                if initial_version != 6:
                    connection.execute("COMMIT")
                    connection.execute("PRAGMA foreign_keys=OFF")
                    foreign_keys_disabled = True
                    connection.execute("BEGIN IMMEDIATE")
                self._migrate_background_v7(connection)
                violations = connection.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise sqlite3.IntegrityError("v7 迁移产生外键错误")
                connection.execute("PRAGMA user_version=7")
                version = 7
            elif version == 7:
                from .followup_repository import validate_followup_schema
                from ..assistant.sqlite_repository import validate_assistant_schema

                validate_followup_schema(connection)
                validate_assistant_schema(connection)
                connection.execute("SELECT id,title,description,status,deadline_kind,deadline_value,created_at,updated_at,completed_at,version,planning_json FROM personal_tasks LIMIT 0")
                for query in (
                    "SELECT id,version,context_epoch,source_json,schedule_json FROM background_jobs LIMIT 0",
                    "SELECT id,job_id,job_version,run_id,state,request_json,result_json FROM background_executions LIMIT 0",
                    "SELECT operation_key,action,payload_hash,response_json,created_at FROM background_operations LIMIT 0",
                    "SELECT id,execution_id,relative_path,sha256 FROM background_artifacts LIMIT 0",
                    "SELECT id,kind,background_execution_id,deliver_after FROM notifications LIMIT 0",
                ):
                    connection.execute(query)
                required_schema = {
                    "background_jobs": ("check(version>=1)", "check(length(title) between 1 and 200)", "check(context_epoch>=1)", "on delete set null", "references background_executions(id) on delete restrict"),
                    "background_executions": ("check(state in ('queued','preparing','dispatched','settled'))", "check((state='settled')=(outcome is not null))", "check((request_json is null)=(request_hash is null))", "run_id text not null unique", "references background_jobs(id) on delete restrict"),
                    "background_operations": ("operation_key text primary key not null", "payload_hash text not null", "response_json text not null"),
                    "background_artifacts": ("unique(execution_id,relative_path)", "on delete restrict"),
                    "notifications": ("'background'", "background_execution_id text unique references background_executions(id) on delete restrict", "deliver_after text", "check((kind='background')=(background_execution_id is not null))"),
                }
                for table, fragments in required_schema.items():
                    definition = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0].lower()
                    if any(fragment not in definition for fragment in fragments):
                        raise PersonalTaskStorageError(f"版本 7 数据表约束不完整：{table}")
                index_names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
                if not {"idx_background_jobs_due", "idx_background_jobs_task", "idx_background_executions_job", "idx_background_executions_deadline", "idx_background_one_active", "idx_background_one_queued", "idx_notifications_read"} <= index_names:
                    raise PersonalTaskStorageError("版本 7 数据库索引不完整")
                if connection.execute("PRAGMA foreign_key_check").fetchall():
                    raise PersonalTaskStorageError("版本 7 数据库存在外键错误")
            elif version not in (8, 9, 10, 11, 12):
                raise PersonalTaskStorageError(f"不支持的数据库版本：{version}")
            if version == 7:
                from ..assistant.history.schema import migrate_history_v8
                migrate_history_v8(connection)
                connection.execute("PRAGMA user_version=8")
                version = 8
            if version == 8:
                from ..assistant.history.schema import migrate_history_v9
                migrate_history_v9(connection)
                connection.execute("PRAGMA user_version=9")
                version = 9
            if version == 9:
                connection.execute("ALTER TABLE background_executions ADD COLUMN approval_wait_started_at TEXT")
                connection.execute("ALTER TABLE background_executions ADD COLUMN auto_resume_version TEXT")
                connection.execute("ALTER TABLE notifications ADD COLUMN background_event_key TEXT")
                connection.execute("""CREATE TABLE background_control_requests(
                    request_id TEXT PRIMARY KEY NOT NULL, execution_id TEXT NOT NULL REFERENCES background_executions(id),
                    run_id TEXT NOT NULL, action TEXT NOT NULL CHECK(action IN ('approval','resume')),
                    approval_id TEXT, target_version TEXT NOT NULL, approved INTEGER CHECK(approved IN (0,1)),
                    payload_hash TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','claimed','applied','stale','failed')),
                    reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    CHECK((action='approval' AND approval_id IS NOT NULL AND approved IS NOT NULL)
                       OR (action='resume' AND approval_id IS NULL AND approved IS NULL)))""")
                connection.execute("CREATE UNIQUE INDEX idx_background_control_approval ON background_control_requests(approval_id) WHERE approval_id IS NOT NULL")
                connection.execute("CREATE UNIQUE INDEX idx_background_control_active ON background_control_requests(execution_id,target_version) WHERE status IN ('pending','claimed')")
                connection.execute("CREATE INDEX idx_background_control_execution ON background_control_requests(execution_id,created_at)")
                connection.execute("PRAGMA user_version=10")
                version = 10
            if version in (10, 11, 12):
                connection.execute("SELECT approval_wait_started_at,auto_resume_version FROM background_executions LIMIT 0")
                connection.execute("SELECT background_event_key FROM notifications LIMIT 0")
                connection.execute("SELECT request_id,execution_id,run_id,action,approval_id,target_version,approved,payload_hash,status,reason,created_at,updated_at FROM background_control_requests LIMIT 0")
                from ..assistant.history.schema import validate_history_schema
                validate_history_schema(connection)
                if initial_version < 10 and connection.execute("PRAGMA foreign_key_check").fetchone():
                    raise PersonalTaskStorageError("版本 10 数据库存在外键错误")
            connection.execute("COMMIT")
            if foreign_keys_disabled:
                connection.execute("PRAGMA foreign_keys=ON")
        except PersonalTaskStorageError:
            connection.rollback()
            raise
        except sqlite3.Error as error:
            connection.rollback()
            raise PersonalTaskStorageError("初始化事务数据库失败") from error
        finally:
            if connection.in_transaction:
                connection.rollback()
            if foreign_keys_disabled:
                connection.execute("PRAGMA foreign_keys=ON")
            connection.close()

    @staticmethod
    def _migrate_background_v7(connection: sqlite3.Connection) -> None:
        """同一 v7 事务内创建后台表并重建通知目标约束。"""
        sequence_row = connection.execute("SELECT seq FROM sqlite_sequence WHERE name='notifications'").fetchone()
        notification_sequence = sequence_row["seq"] if sequence_row is not None else 0
        surviving_max_row = connection.execute("SELECT coalesce(max(id),0) FROM notifications").fetchone()
        notification_sequence = max(notification_sequence, surviving_max_row[0])
        schema = (
            """CREATE TABLE background_jobs(
                id TEXT PRIMARY KEY NOT NULL,version INTEGER NOT NULL CHECK(version>=1),created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
                title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 200),objective TEXT NOT NULL CHECK(length(objective) BETWEEN 1 AND 4000),
                instructions TEXT NOT NULL CHECK(length(instructions) BETWEEN 1 AND 32000),expected_output TEXT NOT NULL CHECK(length(expected_output)<=8000),
                constraints_json TEXT NOT NULL,input_refs_json TEXT NOT NULL,source_json TEXT NOT NULL,
                task_id TEXT REFERENCES personal_tasks(id) ON DELETE SET NULL,schedule_json TEXT NOT NULL,valid_until TEXT,
                occurrence_ttl_seconds INTEGER CHECK(occurrence_ttl_seconds IS NULL OR occurrence_ttl_seconds>0),
                continuity TEXT NOT NULL CHECK(continuity IN ('independent','continue')),context_epoch INTEGER NOT NULL CHECK(context_epoch>=1),
                notification_mode TEXT NOT NULL CHECK(notification_mode IN ('each','silent')),
                lifecycle TEXT NOT NULL CHECK(lifecycle IN ('active','stopped','finished','expired','archived')),
                next_fire_at TEXT,blocked_execution_id TEXT REFERENCES background_executions(id) ON DELETE RESTRICT)""",
            """CREATE TABLE background_executions(
                id TEXT PRIMARY KEY NOT NULL,job_id TEXT NOT NULL REFERENCES background_jobs(id) ON DELETE RESTRICT,
                job_version INTEGER NOT NULL CHECK(job_version>=1),context_epoch INTEGER NOT NULL CHECK(context_epoch>=1),
                created_at TEXT NOT NULL,updated_at TEXT NOT NULL,trigger_kind TEXT NOT NULL CHECK(trigger_kind IN ('immediate','scheduled','catchup','coalesced')),
                scheduled_first_at TEXT NOT NULL,scheduled_last_at TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('queued','preparing','dispatched','settled')),run_id TEXT NOT NULL UNIQUE,
                request_json TEXT,request_hash TEXT,job_snapshot_json TEXT,previous_execution_id TEXT REFERENCES background_executions(id) ON DELETE RESTRICT,
                effective_deadline TEXT,timeout_at TEXT,started_at TEXT,settled_at TEXT,
                outcome TEXT CHECK(outcome IS NULL OR outcome IN ('completed','partial','failed','cancelled','expired','interrupted','superseded','needs_attention')),
                stop_reason TEXT CHECK(stop_reason IS NULL OR stop_reason IN ('user','expired','timeout','host_shutdown')),
                result_json TEXT,error_code TEXT,error_message TEXT,cancel_requested_at TEXT,
                CHECK((state='settled')=(settled_at IS NOT NULL)),CHECK((state='settled')=(outcome IS NOT NULL)),
                CHECK((request_json IS NULL)=(request_hash IS NULL)))""",
            "CREATE INDEX idx_background_jobs_due ON background_jobs(lifecycle,next_fire_at,id)",
            "CREATE INDEX idx_background_jobs_task ON background_jobs(task_id,created_at)",
            "CREATE INDEX idx_background_executions_job ON background_executions(job_id,created_at,id)",
            "CREATE INDEX idx_background_executions_deadline ON background_executions(state,effective_deadline)",
            "CREATE UNIQUE INDEX idx_background_one_active ON background_executions(job_id) WHERE state IN ('preparing','dispatched')",
            "CREATE UNIQUE INDEX idx_background_one_queued ON background_executions(job_id) WHERE state='queued'",
            "CREATE TABLE background_operations(operation_key TEXT PRIMARY KEY NOT NULL,action TEXT NOT NULL,payload_hash TEXT NOT NULL,response_json TEXT NOT NULL,created_at TEXT NOT NULL)",
            """CREATE TABLE background_artifacts(
                id TEXT PRIMARY KEY NOT NULL,execution_id TEXT NOT NULL REFERENCES background_executions(id) ON DELETE RESTRICT,
                relative_path TEXT NOT NULL,display_name TEXT NOT NULL,mime_type TEXT NOT NULL,size_bytes INTEGER NOT NULL CHECK(size_bytes>=0),
                sha256 TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(execution_id,relative_path))""",
        )
        for statement in schema:
            connection.execute(statement)
        connection.execute("CREATE TABLE notifications_v7(id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL CHECK(kind IN ('reminder','recovery_summary','followup','background')),occurrence_id TEXT UNIQUE REFERENCES reminder_occurrences(id) ON DELETE CASCADE,followup_check_id TEXT UNIQUE REFERENCES followup_checks(id) ON DELETE SET NULL,contact_keys_json TEXT,superseded_at TEXT,created_at TEXT NOT NULL,read_at TEXT,title TEXT NOT NULL,body TEXT NOT NULL,background_execution_id TEXT UNIQUE REFERENCES background_executions(id) ON DELETE RESTRICT,deliver_after TEXT,CHECK((kind='reminder')=(occurrence_id IS NOT NULL)),CHECK(kind!='followup' OR contact_keys_json IS NOT NULL),CHECK(followup_check_id IS NULL OR kind='followup'),CHECK(kind='followup' OR (contact_keys_json IS NULL AND superseded_at IS NULL)),CHECK((kind='background')=(background_execution_id IS NOT NULL)))")
        connection.execute("INSERT INTO notifications_v7(id,kind,occurrence_id,followup_check_id,contact_keys_json,superseded_at,created_at,read_at,title,body) SELECT id,kind,occurrence_id,followup_check_id,contact_keys_json,superseded_at,created_at,read_at,title,body FROM notifications")
        connection.execute("DROP TABLE notifications")
        connection.execute("ALTER TABLE notifications_v7 RENAME TO notifications")
        connection.execute("DELETE FROM sqlite_sequence WHERE name='notifications'")
        connection.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('notifications',?)", (notification_sequence,))
        connection.execute("CREATE INDEX idx_notifications_read ON notifications(read_at,id)")

    async def create(self, task: PersonalTask) -> PersonalTask:
        return await asyncio.to_thread(self._create_sync, task)

    def _create_sync(self, task: PersonalTask) -> PersonalTask:
        with self._connection_scope(write=True) as connection:
            try:
                before_task_write(connection, self._timezone, None, task)
                connection.execute("INSERT INTO personal_tasks VALUES (?,?,?,?,?,?,?,?,?,?,?)", self._encode(task))
                return task
            except sqlite3.Error as error:
                raise PersonalTaskStorageError("创建事务失败") from error

    async def create_with_reminders(self, task: PersonalTask, reminders: tuple[Reminder, ...]) -> PersonalTask:
        return await asyncio.to_thread(self._create_with_reminders_sync, task, reminders)

    def _create_with_reminders_sync(self, task: PersonalTask, reminders: tuple[Reminder, ...]) -> PersonalTask:
        with self._connection_scope(write=True) as connection:
            try:
                before_task_write(connection, self._timezone, None, task)
                connection.execute("INSERT INTO personal_tasks VALUES (?,?,?,?,?,?,?,?,?,?,?)", self._encode(task))
                for reminder in reminders:
                    connection.execute(
                        "INSERT INTO task_reminders VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (reminder.id, reminder.task_id, json.dumps(reminder.rule, ensure_ascii=False), reminder.timezone,
                         reminder.status.value, reminder.reason, self._stamp(reminder.next_fire_at), reminder.version,
                         self._stamp(reminder.created_at), self._stamp(reminder.updated_at)),
                    )
                return task
            except sqlite3.Error as error:
                raise PersonalTaskStorageError("创建事务及初始提醒失败") from error

    async def get(self, task_id: str) -> PersonalTask | None:
        return await asyncio.to_thread(self._get_sync, task_id)

    def _get_sync(self, task_id: str) -> PersonalTask | None:
        with self._connection_scope() as connection:
            try:
                row = connection.execute("SELECT * FROM personal_tasks WHERE id=?", (task_id,)).fetchone()
                return self._row_to_task(row) if row else None
            except (sqlite3.Error, ValueError, TypeError) as error:
                raise PersonalTaskStorageError("读取事务失败") from error

    async def get_detail(self, task_id: str) -> tuple[PersonalTask | None, tuple[Reminder, ...]]:
        return await asyncio.to_thread(self._get_detail_sync, task_id)

    def _get_detail_sync(self, task_id: str) -> tuple[PersonalTask | None, tuple[Reminder, ...]]:
        with self._connection_scope(snapshot=True) as connection:
            try:
                row = connection.execute("SELECT * FROM personal_tasks WHERE id=?", (task_id,)).fetchone()
                if row is None:
                    return None, ()
                reminders = tuple(self._row_to_reminder(item) for item in connection.execute(
                    "SELECT * FROM task_reminders WHERE task_id=? ORDER BY created_at,id", (task_id,)).fetchall())
                return self._row_to_task(row), reminders
            except (sqlite3.Error, ValueError, TypeError) as error:
                raise PersonalTaskStorageError("读取事务详情失败") from error

    async def list(self, statuses: tuple[PersonalTaskStatus, ...] | None) -> tuple[PersonalTask, ...]:
        return await asyncio.to_thread(self._list_sync, statuses)

    def _list_sync(self, statuses: tuple[PersonalTaskStatus, ...] | None) -> tuple[PersonalTask, ...]:
        connection = self._connect()
        try:
            if statuses is None:
                rows = connection.execute("SELECT * FROM personal_tasks").fetchall()
            else:
                marks = ",".join("?" for _ in statuses)
                rows = connection.execute(f"SELECT * FROM personal_tasks WHERE status IN ({marks})", tuple(s.value for s in statuses)).fetchall()
            return tuple(self._row_to_task(row) for row in rows)
        except (sqlite3.Error, ValueError, TypeError) as error:
            raise PersonalTaskStorageError("列出事务失败") from error
        finally:
            connection.close()

    async def read_task_snapshot(self) -> tuple[tuple[PersonalTask, ...], dict[str, ReminderSummary]]:
        return await asyncio.to_thread(self._read_task_snapshot_sync)

    def _read_task_snapshot_sync(self) -> tuple[tuple[PersonalTask, ...], dict[str, ReminderSummary]]:
        with self._connection_scope(snapshot=True) as connection:
            try:
                tasks = tuple(self._row_to_task(row) for row in connection.execute("SELECT * FROM personal_tasks").fetchall())
                rows = connection.execute("SELECT task_id,count(*) AS active_count,min(next_fire_at) AS next_fire_at FROM task_reminders WHERE status='active' GROUP BY task_id").fetchall()
                summaries = {row["task_id"]: ReminderSummary(row["active_count"], self._date(row["next_fire_at"])) for row in rows}
                for task in tasks:
                    summaries.setdefault(task.id, ReminderSummary(0, None))
                return tasks, summaries
            except (sqlite3.Error, ValueError, TypeError) as error:
                raise PersonalTaskStorageError("查询事务失败") from error

    async def replace(self, task: PersonalTask, *, expected_version: int, now: datetime | None = None, timezone: ZoneInfo | None = None) -> PersonalTask:
        saved, _ = await self.replace_with_effects(task, expected_version=expected_version, now=now, timezone=timezone)
        return saved

    async def replace_with_effects(self, task: PersonalTask, *, expected_version: int, now: datetime | None = None, timezone: ZoneInfo | None = None) -> tuple[PersonalTask, tuple[ReminderChange, ...]]:
        return await asyncio.to_thread(self._replace_sync, task, expected_version, now or task.updated_at, timezone)

    def _replace_sync(self, task: PersonalTask, expected_version: int, now: datetime, timezone: ZoneInfo | None) -> tuple[PersonalTask, tuple[ReminderChange, ...]]:
        with self._connection_scope(write=True) as connection:
            changes: list[ReminderChange] = []
            try:
                old_row = connection.execute("SELECT * FROM personal_tasks WHERE id=?", (task.id,)).fetchone()
                old_task = self._row_to_task(old_row) if old_row else None
                if old_task and old_task.version == expected_version:
                    before_task_write(connection, timezone or self._timezone, old_task, task)
                values = self._encode(task)
                cursor = connection.execute("UPDATE personal_tasks SET title=?,description=?,status=?,deadline_kind=?,deadline_value=?,updated_at=?,completed_at=?,version=?,planning_json=? WHERE id=? AND version=?",
                (values[1], values[2], values[3], values[4], values[5], values[7], values[8], values[9], values[10], task.id, expected_version))
                if cursor.rowcount == 0:
                    exists = connection.execute("SELECT 1 FROM personal_tasks WHERE id=?", (task.id,)).fetchone()
                    raise PersonalTaskVersionConflict(task.id) if exists else PersonalTaskNotFound(task.id)
                if old_task is not None:
                    from .followup_repository import apply_task_change_sync
                    apply_task_change_sync(connection, old_task, task, FollowupSource(FollowupSourceKind.TASK_CHANGE, now, task_version=task.version), now=now, timezone=timezone or self._timezone)
                if task.status not in (PersonalTaskStatus.PENDING, PersonalTaskStatus.IN_PROGRESS):
                    rows = connection.execute("SELECT id,reason,next_fire_at,version FROM task_reminders WHERE task_id=? AND status IN ('active','paused')", (task.id,)).fetchall()
                    connection.execute("UPDATE task_reminders SET status='cancelled',reason='task_ended',next_fire_at=NULL,version=version+1,updated_at=? WHERE task_id=? AND status IN ('active','paused')", (self._stamp(now), task.id))
                    changes.extend(ReminderChange(row["id"], "cancelled", "task_ended", None, row["version"] + 1) for row in rows)
                elif old_task and (old_task.deadline != task.deadline or old_task.planning.event_time != task.planning.event_time
                                   or old_task.planning.scheduled_time != task.planning.scheduled_time):
                    reminders = connection.execute("SELECT * FROM task_reminders WHERE task_id=? AND status IN ('active','paused')", (task.id,)).fetchall()
                    for row in reminders:
                        reminder = self._row_to_reminder(row)
                        kind = reminder.rule["kind"]
                        if kind in START_REASONS:
                            field = "event_time" if kind == "before_event" else "scheduled_time"
                            start = getattr(task.planning, field)
                            if getattr(old_task.planning, field) == start:
                                continue
                            invalid_time = start is None or start.kind != "datetime"
                            cancel_reason = f"{field}_removed_or_changed_kind"
                        elif kind in ("before_deadline", "before_date") and old_task.deadline != task.deadline:
                            invalid_time = task.deadline is None or task.deadline.kind != ("datetime" if kind == "before_deadline" else "date")
                            cancel_reason = "deadline_removed_or_changed_kind"
                        else:
                            continue
                        if invalid_time:
                            connection.execute("UPDATE task_reminders SET status='cancelled',reason=?,next_fire_at=NULL,version=version+1,updated_at=? WHERE id=?", (cancel_reason, self._stamp(now), reminder.id))
                            changes.append(ReminderChange(reminder.id, "cancelled", cancel_reason, None, reminder.version + 1))
                        elif reminder.status == ReminderStatus.ACTIVE or (kind in START_REASONS and reminder.reason == START_REASONS[kind]):
                            adjusted = reschedule_relative(reminder, task, now)
                            connection.execute("UPDATE task_reminders SET status=?,reason=?,next_fire_at=?,version=?,updated_at=? WHERE id=?", (adjusted.status.value, adjusted.reason, self._stamp(adjusted.next_fire_at), adjusted.version, self._stamp(now), reminder.id))
                            action = "paused" if adjusted.status == ReminderStatus.PAUSED else "rescheduled"
                            changes.append(ReminderChange(reminder.id, action, adjusted.reason, adjusted.next_fire_at, adjusted.version))
                return task, tuple(changes)
            except (PersonalTaskNotFound, PersonalTaskVersionConflict):
                raise
            except sqlite3.Error as error:
                raise PersonalTaskStorageError("更新事务失败") from error

    async def delete(self, task_id: str, *, expected_version: int) -> None:
        await asyncio.to_thread(self._delete_sync, task_id, expected_version)

    def _delete_sync(self, task_id: str, expected_version: int) -> None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            from .attention_repository import detach_task
            detach_task(connection, task_id, datetime.now(UTC))
            release_report(connection, task_id, datetime.now(UTC))
            cursor = connection.execute("DELETE FROM personal_tasks WHERE id=? AND version=?", (task_id, expected_version))
            if cursor.rowcount == 0:
                exists = connection.execute("SELECT 1 FROM personal_tasks WHERE id=?", (task_id,)).fetchone()
                raise PersonalTaskVersionConflict(task_id) if exists else PersonalTaskNotFound(task_id)
            summaries = connection.execute("SELECT n.id FROM notifications n WHERE n.kind='recovery_summary' AND NOT EXISTS(SELECT 1 FROM notification_members m WHERE m.notification_id=n.id)").fetchall()
            for summary in summaries:
                connection.execute("DELETE FROM notifications WHERE id=?", (summary[0],))
            for summary in connection.execute("SELECT id FROM notifications WHERE kind='recovery_summary'").fetchall():
                totals = connection.execute("SELECT count(*),sum(missed),sum(overdue) FROM notification_members WHERE notification_id=?", (summary[0],)).fetchone()
                connection.execute("UPDATE notifications SET body=? WHERE id=?", (f"离线期间有 {totals[1] or 0} 件事务错过提醒，目前有 {totals[2] or 0} 件事务已逾期", summary[0]))
            connection.execute("COMMIT")
        except (PersonalTaskNotFound, PersonalTaskVersionConflict):
            connection.rollback()
            raise
        except sqlite3.Error as error:
            connection.rollback()
            raise PersonalTaskStorageError("删除事务失败") from error
        finally:
            connection.close()

    async def list_reminders(self, task_id: str) -> tuple[Reminder, ...]:
        return await asyncio.to_thread(self._list_reminders_sync, task_id)

    def _list_reminders_sync(self, task_id: str) -> tuple[Reminder, ...]:
        with self._connection_scope() as connection:
            try:
                return tuple(self._row_to_reminder(row) for row in connection.execute("SELECT * FROM task_reminders WHERE task_id=? ORDER BY created_at,id", (task_id,)).fetchall())
            except (sqlite3.Error, ValueError, TypeError, KeyError) as error:
                raise PersonalTaskStorageError("读取提醒失败") from error

    async def get_reminder(self, task_id: str, reminder_id: str) -> Reminder:
        return await asyncio.to_thread(self._get_reminder_sync, task_id, reminder_id)

    def _get_reminder_sync(self, task_id: str, reminder_id: str) -> Reminder:
        with self._connection_scope() as connection:
            try:
                row = connection.execute("SELECT * FROM task_reminders WHERE task_id=? AND id=?", (task_id, reminder_id)).fetchone()
                if row is None:
                    raise ReminderNotFound(reminder_id)
                return self._row_to_reminder(row)
            except ReminderNotFound:
                raise
            except (sqlite3.Error, ValueError, TypeError, KeyError) as error:
                raise PersonalTaskStorageError("读取提醒失败") from error

    async def create_reminder(self, reminder: Reminder, *, expected_task_version: int) -> Reminder:
        return await asyncio.to_thread(self._create_reminder_sync, reminder, expected_task_version)

    def _create_reminder_sync(self, reminder: Reminder, expected_task_version: int) -> Reminder:
        with self._connection_scope(write=True) as connection:
            try:
                task = connection.execute("SELECT status,version FROM personal_tasks WHERE id=?", (reminder.task_id,)).fetchone()
                if task is None:
                    raise PersonalTaskNotFound(reminder.task_id)
                if task["version"] != expected_task_version:
                    raise PersonalTaskVersionConflict(reminder.task_id)
                if task["status"] not in ("pending", "in_progress"):
                    raise ValueError("已结束事务不能新增提醒")
                connection.execute("INSERT INTO task_reminders VALUES(?,?,?,?,?,?,?,?,?,?)", (reminder.id, reminder.task_id, json.dumps(reminder.rule, ensure_ascii=False), reminder.timezone, reminder.status.value, reminder.reason, self._stamp(reminder.next_fire_at), reminder.version, self._stamp(reminder.created_at), self._stamp(reminder.updated_at)))
                return reminder
            except (PersonalTaskNotFound, PersonalTaskVersionConflict):
                raise
            except (sqlite3.Error, ValueError) as error:
                raise PersonalTaskStorageError("创建提醒失败") from error

    async def replace_reminder(self, reminder: Reminder, *, expected_version: int, expected_task_version: int) -> Reminder:
        return await asyncio.to_thread(self._replace_reminder_sync, reminder, expected_version, expected_task_version)

    def _replace_reminder_sync(self, reminder: Reminder, expected_version: int, expected_task_version: int) -> Reminder:
        with self._connection_scope(write=True) as connection:
            try:
                task = connection.execute("SELECT status,version FROM personal_tasks WHERE id=?", (reminder.task_id,)).fetchone()
                if task is None:
                    raise PersonalTaskNotFound(reminder.task_id)
                if task["version"] != expected_task_version:
                    raise PersonalTaskVersionConflict(reminder.task_id)
                if reminder.status == ReminderStatus.ACTIVE and task["status"] not in ("pending", "in_progress"):
                    raise ValueError("已结束事务不能启用提醒")
                cursor = connection.execute("UPDATE task_reminders SET rule_json=?,timezone=?,status=?,reason=?,next_fire_at=?,version=?,updated_at=? WHERE task_id=? AND id=? AND version=?", (json.dumps(reminder.rule, ensure_ascii=False), reminder.timezone, reminder.status.value, reminder.reason, self._stamp(reminder.next_fire_at), reminder.version, self._stamp(reminder.updated_at), reminder.task_id, reminder.id, expected_version))
                if cursor.rowcount == 0:
                    exists = connection.execute("SELECT 1 FROM task_reminders WHERE id=? AND task_id=?", (reminder.id, reminder.task_id)).fetchone()
                    raise ReminderVersionConflict(reminder.id) if exists else ReminderNotFound(reminder.id)
                return reminder
            except (PersonalTaskNotFound, PersonalTaskVersionConflict, ReminderNotFound, ReminderVersionConflict):
                raise
            except (sqlite3.Error, ValueError) as error:
                raise PersonalTaskStorageError("更新提醒失败") from error

    async def process_due(self, *, now: datetime, timezone: ZoneInfo, startup: bool) -> None:
        await asyncio.to_thread(self._process_due_sync, now, timezone, startup)

    def _process_due_sync(self, now: datetime, timezone: ZoneInfo, startup: bool) -> None:
        connection = self._connect()
        now = now.astimezone(UTC)
        try:
            connection.execute("BEGIN IMMEDIATE")
            state = connection.execute("SELECT * FROM reminder_scan_state WHERE id=1").fetchone()
            previous = self._date(state["last_scan_at"]) if state else None
            if previous and now < previous:
                connection.execute("COMMIT")
                return
            recovering = startup or previous is None or (now - previous).total_seconds() > 30
            due = connection.execute("SELECT r.*,t.title,t.status,t.deadline_kind,t.deadline_value FROM task_reminders r JOIN personal_tasks t ON t.id=r.task_id WHERE r.status='active' AND t.status IN ('pending','in_progress') AND r.next_fire_at<=? ORDER BY r.next_fire_at,r.id", (self._stamp(now),)).fetchall()
            missed_tasks: dict[str, tuple[str, bool]] = {}
            for row in due:
                reminder = self._row_to_reminder(row)
                scheduled = reminder.next_fire_at
                outcome = "missed" if recovering else "fired"
                occurrence_id = str(uuid4())
                connection.execute("INSERT INTO reminder_occurrences VALUES(?,?,?,?,?,?,?,?)", (occurrence_id, reminder.id, reminder.task_id, reminder.version, self._stamp(scheduled), self._stamp(now), outcome, self._stamp(now) if recovering else None))
                task = self._row_to_task(connection.execute("SELECT * FROM personal_tasks WHERE id=?", (reminder.task_id,)).fetchone())
                one_shot = reminder.rule["kind"] in ONE_SHOT
                following = None if one_shot else next_fire_at(reminder.rule, task, ZoneInfo(reminder.timezone), now)
                new_status = (ReminderStatus.MISSED if recovering else ReminderStatus.FIRED) if one_shot else ReminderStatus.ACTIVE
                connection.execute("UPDATE task_reminders SET status=?,next_fire_at=?,version=version+1,updated_at=? WHERE id=?", (new_status.value, self._stamp(following), self._stamp(now), reminder.id))
                if recovering:
                    missed_tasks[task.id] = (task.title, True)
                else:
                    deadline_text = f"；事务截止：{task.deadline.value}" if task.deadline else ""
                    cursor = connection.execute("INSERT INTO notifications(kind,occurrence_id,created_at,title,body) VALUES('reminder',?,?,?,?)", (occurrence_id, self._stamp(now), task.title, f"提醒时间：{scheduled.isoformat()}{deadline_text}"))
                    connection.execute("INSERT INTO notification_members VALUES(?,?,?,?,?)", (cursor.lastrowid, task.id, task.title, 0, 0))
            if recovering:
                if previous:
                    old_zone = ZoneInfo(state["timezone"])
                    for task_row in connection.execute("SELECT * FROM personal_tasks WHERE status IN ('pending','in_progress')").fetchall():
                        task = self._row_to_task(task_row)
                        if not is_overdue(task, now, timezone) or is_overdue(task, previous, old_zone):
                            continue
                        missed_tasks.setdefault(task.id, (task.title, False))
                if missed_tasks:
                    current_overdue = []
                    for task_row in connection.execute("SELECT * FROM personal_tasks WHERE status IN ('pending','in_progress')").fetchall():
                        task = self._row_to_task(task_row)
                        if is_overdue(task, now, timezone):
                            current_overdue.append(task)
                    for task in current_overdue:
                        missed_tasks.setdefault(task.id, (task.title, False))
                    missed_count = sum(missed for _, missed in missed_tasks.values())
                    cursor = connection.execute("INSERT INTO notifications(kind,created_at,title,body) VALUES('recovery_summary',?,?,?)", (self._stamp(now), "离线期间提醒汇总", f"离线期间有 {missed_count} 件事务错过提醒，目前有 {len(current_overdue)} 件事务已逾期"))
                    overdue_ids = {task.id for task in current_overdue}
                    for task_id, (title, missed) in missed_tasks.items():
                        connection.execute("INSERT INTO notification_members VALUES(?,?,?,?,?)", (cursor.lastrowid, task_id, title, int(missed), int(task_id in overdue_ids)))
            connection.execute("INSERT INTO reminder_scan_state VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET last_scan_at=excluded.last_scan_at,timezone=excluded.timezone", (self._stamp(now), str(timezone)))
            connection.execute("COMMIT")
        except (sqlite3.Error, ValueError, TypeError) as error:
            connection.rollback()
            raise PersonalTaskStorageError("扫描提醒失败") from error
        finally:
            connection.close()

    async def get_scan_time(self) -> datetime | None:
        return await asyncio.to_thread(self._get_scan_time_sync)

    def _get_scan_time_sync(self) -> datetime | None:
        connection = self._connect()
        try:
            row = connection.execute("SELECT last_scan_at FROM reminder_scan_state WHERE id=1").fetchone()
            return self._date(row[0]) if row else None
        finally:
            connection.close()

    async def list_notifications(self, *, unread_only: bool, before_id: int | None, limit: int) -> NotificationPage:
        return await asyncio.to_thread(self._list_notifications_sync, unread_only, before_id, limit)

    def _list_notifications_sync(self, unread_only: bool, before_id: int | None, limit: int) -> NotificationPage:
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            clauses, params = [], []
            if unread_only: clauses.append("read_at IS NULL")
            if before_id is not None: clauses.append("id<?"); params.append(before_id)
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            rows = connection.execute(f"SELECT * FROM notifications{where} ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
            unread = connection.execute("SELECT count(*) FROM notifications WHERE read_at IS NULL").fetchone()[0]
            watermark = connection.execute("SELECT coalesce(seq,0) FROM sqlite_sequence WHERE name='notifications'").fetchone()
            items = tuple(self._row_to_notification(connection, row) for row in rows)
            connection.execute("COMMIT")
            return NotificationPage(items, items[-1].id if len(items) == limit else None, unread, watermark[0] if watermark else 0)
        finally:
            connection.close()

    async def get_notification(self, notification_id: int) -> Notification:
        return await asyncio.to_thread(self._get_notification_sync, notification_id)

    def _get_notification_sync(self, notification_id: int) -> Notification:
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            row = connection.execute("SELECT * FROM notifications WHERE id=?", (notification_id,)).fetchone()
            if row is None:
                connection.rollback()
                raise NotificationNotFound(notification_id)
            result = self._row_to_notification(connection, row)
            connection.execute("COMMIT")
            return result
        finally: connection.close()

    async def notification_changes(self, *, after_id: int, limit: int) -> NotificationChanges:
        return await asyncio.to_thread(self._notification_changes_sync, after_id, limit)

    async def list_background_pending(self, *, now: datetime, limit: int) -> tuple[Notification, ...]:
        return await asyncio.to_thread(self._list_background_pending_sync, now, limit)

    def _list_background_pending_sync(self, now: datetime, limit: int) -> tuple[Notification, ...]:
        with self._connection_scope(snapshot=True) as connection:
            rows = connection.execute(
                "SELECT * FROM notifications WHERE kind='background' AND read_at IS NULL "
                "AND superseded_at IS NULL AND deliver_after IS NOT NULL AND deliver_after<=? "
                "AND NOT EXISTS(SELECT 1 FROM notification_deliveries d WHERE d.notification_id=notifications.id) "
                "ORDER BY created_at DESC,id DESC LIMIT ?",
                (self._stamp(now), limit),
            ).fetchall()
            return tuple(self._row_to_notification(connection, row) for row in rows)

    def _notification_changes_sync(self, after_id: int, limit: int) -> NotificationChanges:
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            rows = connection.execute("SELECT * FROM notifications WHERE id>? ORDER BY id ASC LIMIT ?", (after_id, limit + 1)).fetchall()
            has_more = len(rows) > limit
            rows = rows[:limit]
            watermark_row = connection.execute("SELECT coalesce(seq,0) FROM sqlite_sequence WHERE name='notifications'").fetchone()
            watermark = watermark_row[0] if watermark_row else 0
            unread = connection.execute("SELECT count(*) FROM notifications WHERE read_at IS NULL").fetchone()[0]
            items = tuple(self._row_to_notification(connection, row) for row in rows)
            next_id = items[-1].id if has_more and items else watermark
            connection.execute("COMMIT")
            return NotificationChanges(items, next_id, has_more, unread, watermark)
        finally: connection.close()

    async def mark_notification_read(self, notification_id: int, *, now: datetime) -> Notification:
        return await asyncio.to_thread(self._mark_notification_read_sync, notification_id, now)

    def _mark_notification_read_sync(self, notification_id: int, now: datetime) -> Notification:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE notifications SET read_at=coalesce(read_at,?) WHERE id=?", (self._stamp(now), notification_id))
            row = connection.execute("SELECT * FROM notifications WHERE id=?", (notification_id,)).fetchone()
            if row is None: raise NotificationNotFound(notification_id)
            item = self._row_to_notification(connection, row)
            connection.execute("COMMIT")
            return item
        except Exception:
            connection.rollback()
            raise
        finally: connection.close()

    async def claim_notification_delivery(self, notification_id: int, *, channel: str, claim_id: str, now: datetime) -> NotificationDelivery | None:
        return await asyncio.to_thread(self._claim_notification_delivery_sync, notification_id, channel, claim_id, now)

    def _claim_notification_delivery_sync(self, notification_id: int, channel: str, claim_id: str, now: datetime) -> NotificationDelivery | None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            notification = connection.execute("SELECT * FROM notifications WHERE id=?", (notification_id,)).fetchone()
            if notification is None: raise NotificationNotFound(notification_id)
            if (not self._delivery_due(connection, notification, now)
                    or (notification["kind"] == "followup" and connection.execute(
                        "SELECT 1 FROM notification_deliveries WHERE notification_id=?", (notification_id,)).fetchone())):
                connection.execute("COMMIT")
                return None
            try:
                connection.execute("INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at,error,attempt_count) VALUES(?,?,?,'attempted',?,NULL,NULL,1)", (notification_id, channel, claim_id, self._stamp(now)))
            except sqlite3.IntegrityError:
                connection.execute("COMMIT"); return None
            connection.execute("COMMIT")
            return NotificationDelivery(notification_id, channel, claim_id, "attempted", now, None, None, 1)
        except Exception:
            connection.rollback(); raise
        finally: connection.close()

    async def list_followup_pending(self, *, now: datetime, limit: int) -> tuple[Notification, ...]:
        return await asyncio.to_thread(self._list_pending_sync, "browser", now, limit)

    async def list_native_pending(self, *, limit: int, now: datetime | None = None) -> tuple[Notification, ...]:
        return await asyncio.to_thread(self._list_pending_sync, "windows", now or datetime.now(UTC), limit)

    def _list_pending_sync(self, channel: str, now: datetime, limit: int) -> tuple[Notification, ...]:
        with self._connection_scope(write=channel == "windows", snapshot=True) as c:
            rows = c.execute("""SELECT n.* FROM notifications n WHERE (?='windows' OR n.kind='followup')
                AND (n.kind!='followup' OR (n.read_at IS NULL AND n.superseded_at IS NULL
                    AND n.followup_check_id IS NOT NULL AND (n.deliver_after IS NULL OR n.deliver_after<=?)))
                AND NOT EXISTS(SELECT 1 FROM notification_deliveries d WHERE d.notification_id=n.id
                    AND (d.channel=? OR n.kind='followup')) ORDER BY n.created_at,n.id""",
                (channel, self._stamp(now), channel))
            pending = []
            for row in rows:
                if self._delivery_due(c, row, now):
                    pending.append(self._row_to_notification(c, row))
                    if len(pending) == limit:
                        break
            return tuple(pending)

    async def verify_followup_delivery(self, notification_id: int, *, channel: str, claim_id: str, now: datetime) -> bool:
        return await asyncio.to_thread(self._verify_followup_delivery_sync, notification_id, channel, claim_id, now)

    def _verify_followup_delivery_sync(self, notification_id: int, channel: str, claim_id: str, now: datetime) -> bool:
        with self._connection_scope(write=True) as c:
            key = (notification_id, channel, claim_id)
            row = c.execute("""SELECT n.*,d.attempt_count FROM notifications n JOIN notification_deliveries d
                ON n.id=d.notification_id WHERE n.id=? AND d.channel=? AND d.claim_id=?
                AND d.status='attempted' AND n.kind='followup'""", key).fetchone()
            if row is None:
                return False
            if can_deliver_followup(c, row, now, self._visible, self._timezone):
                return True
            # 仅处置本次尚未发送的认领。暂缓可重新排队，人工重试不能丢失原失败次数。
            if row["read_at"] or row["superseded_at"] or row["attempt_count"] > 1:
                status = "skipped" if row["read_at"] or row["superseded_at"] else "failed"
                c.execute("""UPDATE notification_deliveries SET status=?,reported_at=?,error='delivery_not_allowed'
                    WHERE notification_id=? AND channel=? AND claim_id=? AND status='attempted'""",
                    (status, self._stamp(now), *key))
            else:
                c.execute("""DELETE FROM notification_deliveries WHERE notification_id=? AND channel=?
                    AND claim_id=? AND status='attempted'""", key)
            return False

    async def reconcile_native_startup(self, *, expired_before: datetime, now: datetime) -> int:
        return await asyncio.to_thread(self._reconcile_native_startup_sync, expired_before, now)

    def _reconcile_native_startup_sync(self, expired_before: datetime, now: datetime) -> int:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT n.* FROM notifications n WHERE n.created_at<? AND (n.kind!='followup' OR coalesce(n.deliver_after,n.created_at)<?) "
                "AND NOT EXISTS(SELECT 1 FROM notification_deliveries d WHERE d.notification_id=n.id "
                "AND (d.channel='windows' OR n.kind='followup'))",
                (self._stamp(expired_before), self._stamp(expired_before)),
            ).fetchall()
            skipped = 0
            for row in rows:
                if not self._delivery_due(connection, row, now):
                    continue
                skipped += 1
                reason = self._native_skip_reason(row) or "startup_expired"
                connection.execute("INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at,error,attempt_count) VALUES(?,'windows',?,'skipped',?,?,?,1)", (row["id"], str(uuid4()), self._stamp(now), self._stamp(now), reason))
            connection.execute("COMMIT")
            return skipped
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    async def claim_native_delivery(self, notification_id: int, *, claim_id: str, now: datetime) -> NotificationDelivery | None:
        return await asyncio.to_thread(self._claim_native_delivery_sync, notification_id, claim_id, now)

    async def defer_native_delivery(self, notification_id: int, *, claim_id: str, now: datetime) -> bool:
        return await asyncio.to_thread(self._defer_native_delivery_sync, notification_id, claim_id, now)

    def _defer_native_delivery_sync(self, notification_id: int, claim_id: str, now: datetime) -> bool:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            notification = connection.execute("SELECT * FROM notifications WHERE id=? AND kind='background'", (notification_id,)).fetchone()
            if notification is None:
                connection.execute("COMMIT")
                return False
            delivery = connection.execute(
                "SELECT 1 FROM notification_deliveries WHERE notification_id=? AND channel='windows' AND claim_id=? AND status='attempted'",
                (notification_id, claim_id),
            ).fetchone()
            if delivery is None or self._delivery_due(connection, notification, now):
                connection.execute("COMMIT")
                return False
            deleted = connection.execute(
                "DELETE FROM notification_deliveries WHERE notification_id=? AND channel='windows' AND claim_id=? AND status='attempted'",
                (notification_id, claim_id),
            ).rowcount
            connection.execute("COMMIT")
            return deleted == 1
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _claim_native_delivery_sync(self, notification_id: int, claim_id: str, now: datetime) -> NotificationDelivery | None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            notification = connection.execute("SELECT * FROM notifications WHERE id=?", (notification_id,)).fetchone()
            if notification is None:
                raise NotificationNotFound(notification_id)
            existing = connection.execute("SELECT * FROM notification_deliveries WHERE notification_id=? AND channel='windows'", (notification_id,)).fetchone()
            if existing is not None:
                connection.execute("COMMIT")
                return None
            if (not self._delivery_due(connection, notification, now)
                    or (notification["kind"] == "followup" and connection.execute(
                        "SELECT 1 FROM notification_deliveries WHERE notification_id=?", (notification_id,)).fetchone())):
                connection.execute("COMMIT")
                return None
            reason = self._native_skip_reason(notification)
            status = "skipped" if reason else "attempted"
            connection.execute("INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at,error,attempt_count) VALUES(?,'windows',?,?,?, ?,?,1)", (notification_id, claim_id, status, self._stamp(now), self._stamp(now) if reason else None, reason))
            row = connection.execute("SELECT * FROM notification_deliveries WHERE notification_id=? AND channel='windows'", (notification_id,)).fetchone()
            connection.execute("COMMIT")
            return NotificationDelivery(notification_id, "windows", claim_id, row["status"], self._date(row["attempted_at"]), self._date(row["reported_at"]), row["error"], row["attempt_count"])
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _native_skip_reason(notification: sqlite3.Row) -> str | None:
        if notification["read_at"] is not None:
            return "read"
        if notification["superseded_at"] is not None:
            return "superseded"
        if notification["kind"] == "background":
            if notification["deliver_after"] is None:
                return "silent"
        return None

    async def retry_native_delivery(self, notification_id: int, *, claim_id: str, now: datetime) -> NotificationDelivery:
        return await asyncio.to_thread(self._retry_native_delivery_sync, notification_id, claim_id, now)

    def _retry_native_delivery_sync(self, notification_id: int, claim_id: str, now: datetime) -> NotificationDelivery:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            notification = connection.execute("SELECT * FROM notifications WHERE id=?", (notification_id,)).fetchone()
            if notification is None:
                raise NotificationNotFound(notification_id)
            row = connection.execute("SELECT * FROM notification_deliveries WHERE notification_id=? AND channel='windows'", (notification_id,)).fetchone()
            if row is None or row["status"] != "failed":
                raise NotificationDeliveryConflict(str(notification_id))
            if not self._delivery_due(connection, notification, now):
                raise NotificationDeliveryConflict(str(notification_id))
            reason = self._native_skip_reason(notification)
            if reason:
                connection.execute("UPDATE notification_deliveries SET status='skipped',reported_at=?,error=? WHERE notification_id=? AND channel='windows' AND claim_id=?", (self._stamp(now), reason, notification_id, row["claim_id"]))
                new_claim_id, status, error, attempt_count = row["claim_id"], "skipped", reason, row["attempt_count"]
            else:
                connection.execute("UPDATE notification_deliveries SET claim_id=?,status='attempted',attempted_at=?,reported_at=NULL,error=NULL,attempt_count=attempt_count+1 WHERE notification_id=? AND channel='windows' AND claim_id=? AND status='failed'", (claim_id, self._stamp(now), notification_id, row["claim_id"]))
                new_claim_id, status, error, attempt_count = claim_id, "attempted", None, row["attempt_count"] + 1
            connection.execute("COMMIT")
            attempted_at = self._date(row["attempted_at"]) if status == "skipped" else now
            return NotificationDelivery(notification_id, "windows", new_claim_id, status, attempted_at, now if status == "skipped" else None, error, attempt_count)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    async def bind_input_link(self, input_message_id: str, assistant_id: str, notification_id: int, *, now: datetime) -> NotificationInputLink:
        return await asyncio.to_thread(self._bind_input_link_sync, input_message_id, assistant_id, notification_id, now)

    def _bind_input_link_sync(self, input_message_id: str, assistant_id: str, notification_id: int, now: datetime) -> NotificationInputLink:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            result = self.bind_input_link_in_connection(connection, input_message_id, assistant_id, notification_id, now=now)
            connection.execute("COMMIT")
            return result
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def bind_input_link_in_connection(self, connection: sqlite3.Connection, input_message_id: str, assistant_id: str, notification_id: int, *, now: datetime) -> NotificationInputLink:
        """在接入方已有事务中绑定通知，不提交或开启嵌套事务。"""
        if assistant_id != "personal":
            raise FollowupAccessDenied("通知不属于当前助理")
        if not connection.execute("SELECT 1 FROM notifications WHERE id=? AND kind='followup'",
                                  (notification_id,)).fetchone():
            raise NotificationNotFound(notification_id)
        if not followup_visible(connection, notification_id, self._visible):
            raise FollowupAccessDenied("主动消息依据不可见或关联失效")
        existing = connection.execute("SELECT * FROM assistant_input_links WHERE input_message_id=?", (input_message_id,)).fetchone()
        if existing is not None:
            if existing["assistant_id"] != assistant_id or existing["notification_id"] != notification_id:
                raise NotificationInputLinkConflict(input_message_id)
            result = self._input_link_from_row(connection, existing)
            return result
        connection.execute("INSERT INTO assistant_input_links(input_message_id,assistant_id,notification_id,created_at) VALUES(?,?,?,?)", (input_message_id, assistant_id, notification_id, self._stamp(now)))
        row = connection.execute("SELECT * FROM assistant_input_links WHERE input_message_id=?", (input_message_id,)).fetchone()
        result = self._input_link_from_row(connection, row)
        return result

    async def get_input_link(self, input_message_id: str, assistant_id: str) -> NotificationInputLink | None:
        if assistant_id != "personal":
            return None
        return await asyncio.to_thread(self._get_input_link_sync, input_message_id, assistant_id)

    def _get_input_link_sync(self, input_message_id: str, assistant_id: str) -> NotificationInputLink | None:
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            row = connection.execute("SELECT * FROM assistant_input_links WHERE input_message_id=? AND assistant_id=?", (input_message_id, assistant_id)).fetchone()
            result = self._input_link_from_row(connection, row) if row is not None else None
            connection.execute("COMMIT")
            return result
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    async def list_reply_notifications(self, assistant_id: str) -> dict[str, tuple[int, str, str]]:
        return await asyncio.to_thread(self._list_reply_notifications_sync, assistant_id)

    def _list_reply_notifications_sync(self, assistant_id: str) -> dict[str, tuple[int, str, str]]:
        with self._connection_scope(snapshot=True) as connection:
            rows = connection.execute(
                "SELECT l.input_message_id,n.id,n.title,n.body "
                "FROM assistant_input_links l JOIN notifications n ON n.id=l.notification_id "
                "WHERE l.assistant_id=? ORDER BY l.created_at,l.input_message_id",
                (assistant_id,),
            ).fetchall()
            return {row["input_message_id"]: (row["id"], row["title"], row["body"]) for row in rows
                    if assistant_id == "personal" and followup_visible(connection, row["id"], self._visible)}

    def _input_link_from_row(self, connection: sqlite3.Connection, row: sqlite3.Row) -> NotificationInputLink:
        notification_row = connection.execute("SELECT * FROM notifications WHERE id=?", (row["notification_id"],)).fetchone() if row["notification_id"] is not None else None
        notification = self._row_to_notification(connection, notification_row) if notification_row is not None else None
        return NotificationInputLink(row["input_message_id"], row["assistant_id"], row["notification_id"], self._date(row["created_at"]), notification)

    async def query_followup_messages(self, *, after_id: int | None, before_id: int | None, limit: int) -> FollowupNotificationPage:
        return await asyncio.to_thread(self._query_followup_messages_sync, after_id, before_id, limit)

    def _query_followup_messages_sync(self, after_id: int | None, before_id: int | None, limit: int) -> FollowupNotificationPage:
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            if before_id is not None:
                rows = connection.execute("SELECT * FROM notifications WHERE kind='followup' AND id<? ORDER BY id DESC LIMIT ?", (before_id, limit + 1)).fetchall()
                has_more = len(rows) > limit
                rows = rows[:limit]
            elif after_id is not None and after_id > 0:
                rows = connection.execute("SELECT * FROM notifications WHERE kind='followup' AND id>? ORDER BY id ASC LIMIT ?", (after_id, limit + 1)).fetchall()
                has_more = len(rows) > limit
                rows = rows[:limit]
            else:
                rows = connection.execute("SELECT * FROM notifications WHERE kind='followup' ORDER BY id DESC LIMIT ?", (limit + 1,)).fetchall()
                has_more = len(rows) > limit
                rows = rows[:limit]
            items = tuple(self._row_to_notification(connection, row) for row in sorted(rows, key=lambda item: (item["created_at"], item["id"])))
            next_after_id = max((item.id for item in items), default=after_id or 0)
            next_before_id = min((item.id for item in items), default=0) if has_more else None
            connection.execute("COMMIT")
            return FollowupNotificationPage(items, next_after_id, next_before_id, has_more)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    async def get_followup_message(self, notification_id: int) -> Notification:
        return await asyncio.to_thread(self._get_followup_message_sync, notification_id)

    async def list_pending_followup_contacts(self, *, assistant_id: str, created_after: datetime, limit: int = 3) -> tuple[Notification, ...]:
        if assistant_id != "personal":
            return ()
        return await asyncio.to_thread(
            self._list_pending_followup_contacts_sync,
            created_after,
            limit,
        )

    def _list_pending_followup_contacts_sync(self, created_after: datetime, limit: int) -> tuple[Notification, ...]:
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            rows = connection.execute(
                "SELECT n.* FROM notifications n WHERE n.kind='followup' AND n.superseded_at IS NULL "
                "AND n.created_at>=? AND EXISTS ("
                "SELECT 1 FROM followup_checks q JOIN notification_members m ON m.notification_id=n.id AND m.task_id=q.task_id "
                "JOIN personal_tasks t ON t.id=m.task_id JOIN attentions f ON f.task_id=t.id AND f.kind='task_progress' "
                "WHERE q.id=n.followup_check_id AND q.strategy='task' AND q.attention_id=f.id "
                "AND coalesce(json_extract(q.contact_meta_json,'$.purpose'),'question')='question' "
                "AND t.status IN ('pending','in_progress') AND f.status='active' "
                "AND coalesce((SELECT max(p.sequence) FROM task_progress p WHERE p.task_id=t.id),0)=q.progress_sequence"
                ") ORDER BY n.created_at DESC,n.id DESC",
                (self._stamp(created_after),),
            )
            notifications = []
            for row in rows:
                if len(notifications) == limit:
                    break
                notification = self._row_to_notification(connection, row)
                if not notification.can_reply:
                    continue
                eligible = {
                    item[0]
                    for item in connection.execute(
                        "SELECT m.task_id FROM followup_checks q JOIN notification_members m ON m.notification_id=? AND m.task_id=q.task_id "
                        "JOIN personal_tasks t ON t.id=m.task_id JOIN attentions f ON f.task_id=t.id AND f.kind='task_progress' "
                        "WHERE q.id=? AND q.strategy='task' AND q.attention_id=f.id "
                        "AND t.status IN ('pending','in_progress') AND f.status='active' "
                        "AND coalesce((SELECT max(p.sequence) FROM task_progress p WHERE p.task_id=t.id),0)=q.progress_sequence",
                        (row["id"], row["followup_check_id"]),
                    ).fetchall()
                }
                notifications.append(replace(
                    notification,
                    members=tuple(member for member in notification.members if member.task_id in eligible),
                ))
            connection.execute("COMMIT")
            return tuple(notifications)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _get_followup_message_sync(self, notification_id: int) -> Notification:
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            row = connection.execute("SELECT * FROM notifications WHERE id=? AND kind='followup'", (notification_id,)).fetchone()
            if row is None:
                raise NotificationNotFound(notification_id)
            result = self._row_to_notification(connection, row)
            connection.execute("COMMIT")
            return result
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    async def report_notification_delivery(self, notification_id: int, *, claim_id: str, status: str, error: str | None, now: datetime, expected_channel: str | None = None) -> NotificationDelivery:
        return await asyncio.to_thread(self._report_notification_delivery_sync, notification_id, claim_id, status, error, now, expected_channel)

    def _report_notification_delivery_sync(self, notification_id: int, claim_id: str, status: str, error: str | None, now: datetime, expected_channel: str | None) -> NotificationDelivery:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if expected_channel is None:
                row = connection.execute("SELECT * FROM notification_deliveries WHERE notification_id=? AND claim_id=?", (notification_id, claim_id)).fetchone()
            else:
                row = connection.execute("SELECT * FROM notification_deliveries WHERE notification_id=? AND claim_id=? AND channel=?", (notification_id, claim_id, expected_channel)).fetchone()
            if row is None:
                if not connection.execute("SELECT 1 FROM notifications WHERE id=?", (notification_id,)).fetchone(): raise NotificationNotFound(notification_id)
                raise NotificationDeliveryConflict(claim_id)
            if row["status"] != "attempted" and (row["status"] != status or row["error"] != error): raise NotificationDeliveryConflict(claim_id)
            if row["status"] != "attempted":
                connection.execute("COMMIT")
                return NotificationDelivery(notification_id, row["channel"], claim_id, row["status"], self._date(row["attempted_at"]), self._date(row["reported_at"]), row["error"], row["attempt_count"])
            connection.execute("UPDATE notification_deliveries SET status=?,reported_at=?,error=? WHERE notification_id=? AND claim_id=?", (status, self._stamp(now), error, notification_id, claim_id))
            updated = connection.execute("SELECT * FROM notification_deliveries WHERE notification_id=? AND claim_id=?", (notification_id, claim_id)).fetchone()
            connection.execute("COMMIT")
            return NotificationDelivery(notification_id, updated["channel"], claim_id, updated["status"], self._date(updated["attempted_at"]), self._date(updated["reported_at"]), updated["error"], updated["attempt_count"])
        except Exception:
            connection.rollback(); raise
        finally: connection.close()
