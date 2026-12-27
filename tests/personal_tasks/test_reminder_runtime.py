import asyncio
import sqlite3

from tests.upgrade_support import prepare_upgrade
from datetime import UTC, datetime

import pytest
from zoneinfo import ZoneInfo

from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.scheduler.reminder_scheduler import ReminderScheduler
from dotclaw.personal_tasks.service import PersonalTaskService


@pytest.mark.asyncio
async def test_version_one_database_migrates_without_losing_tasks(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("""CREATE TABLE personal_tasks (
        id TEXT PRIMARY KEY NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','in_progress','completed','cancelled')),
        deadline_kind TEXT CHECK(deadline_kind IN ('date','datetime') OR deadline_kind IS NULL),
        deadline_value TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        completed_at TEXT, version INTEGER NOT NULL CHECK(version >= 1),
        CHECK((deadline_kind IS NULL) = (deadline_value IS NULL)),
        CHECK((status = 'completed') = (completed_at IS NOT NULL)))""")
    connection.execute("INSERT INTO personal_tasks VALUES(?,?,?,?,?,?,?,?,?,?)", (
        "legacy-task", "迁移保留", "说明", "pending", "date", "2030-01-02",
        "2030-01-01T00:00:00.000000Z", "2030-01-01T00:00:00.000000Z", None, 4,
    ))
    connection.execute("PRAGMA user_version=1")
    connection.commit()
    connection.close()

    repository = SqlitePersonalTaskRepository(path)
    prepare_upgrade(path)
    await repository.initialize()
    task = await repository.get("legacy-task")
    connection = sqlite3.connect(path)
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    connection.close()

    assert version == 13
    assert task is not None
    assert task.title == "迁移保留"
    assert task.version == 4
    assert task.deadline.value.isoformat() == "2030-01-02"
    assert task.planning.kind.value == "task"
    assert task.planning.event_time is None
    assert {"task_reminders", "reminder_occurrences", "notifications", "notification_members", "notification_deliveries", "reminder_scan_state",
            "assistant_requests", "assistant_operations", "assistant_result_sets", "task_progress",
            "attentions", "followup_checks", "assistant_contact_preferences", "assistant_input_links"} <= tables


@pytest.mark.asyncio
async def test_version_four_migration_preserves_assistant_requests_and_receipts(tmp_path):
    path = tmp_path / "v4.sqlite3"
    # 提交 a1fd38e（10827a2 引入跟进前）的真实 v4 表形状，无当前库降级步骤。
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE personal_tasks (
                id TEXT PRIMARY KEY NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','in_progress','completed','cancelled')),
                deadline_kind TEXT CHECK(deadline_kind IN ('date','datetime') OR deadline_kind IS NULL),
                deadline_value TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                completed_at TEXT, version INTEGER NOT NULL CHECK(version>=1), planning_json TEXT NOT NULL,
                CHECK((deadline_kind IS NULL)=(deadline_value IS NULL)),
                CHECK((status='completed')=(completed_at IS NOT NULL)));
            CREATE TABLE task_reminders (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,
                rule_json TEXT NOT NULL, timezone TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('active','paused','cancelled','fired','missed')),
                reason TEXT, next_fire_at TEXT, version INTEGER NOT NULL CHECK(version>=1),
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                CHECK((status='active')=(next_fire_at IS NOT NULL)));
            CREATE TABLE reminder_occurrences (
                id TEXT PRIMARY KEY, reminder_id TEXT NOT NULL REFERENCES task_reminders(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE, reminder_version INTEGER NOT NULL,
                scheduled_at TEXT NOT NULL, processed_at TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK(outcome IN ('fired','missed')), missed_until TEXT,
                UNIQUE(reminder_id,reminder_version,scheduled_at));
            CREATE TABLE notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL CHECK(kind IN ('reminder','recovery_summary')),
                occurrence_id TEXT UNIQUE REFERENCES reminder_occurrences(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL, read_at TEXT, title TEXT NOT NULL, body TEXT NOT NULL,
                CHECK((kind='reminder')=(occurrence_id IS NOT NULL)));
            CREATE TABLE notification_members (
                notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,
                title_snapshot TEXT NOT NULL, missed INTEGER NOT NULL CHECK(missed IN (0,1)),
                overdue INTEGER NOT NULL CHECK(overdue IN (0,1)), PRIMARY KEY(notification_id,task_id));
            CREATE TABLE notification_deliveries (
                notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
                channel TEXT NOT NULL, claim_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK(status IN ('attempted','accepted','failed')),
                attempted_at TEXT NOT NULL, reported_at TEXT, error TEXT, PRIMARY KEY(notification_id,channel));
            CREATE TABLE reminder_scan_state(id INTEGER PRIMARY KEY CHECK(id=1),last_scan_at TEXT NOT NULL,timezone TEXT NOT NULL);
            CREATE TABLE assistant_requests (
                id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('create_task','update_task','change_status','reminder','batch')),
                summary TEXT NOT NULL CHECK(length(summary)<=200),
                status TEXT NOT NULL CHECK(status IN ('awaiting_input','awaiting_confirmation','resolved','abandoned')),
                payload_json TEXT NOT NULL, source_refs_json TEXT NOT NULL, proposal_json TEXT,
                proposal_hash TEXT, proposal_run_id TEXT, result_refs_json TEXT NOT NULL DEFAULT '[]',
                version INTEGER NOT NULL CHECK(version>=1), created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE assistant_operations (
                operation_key TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL,
                run_id TEXT NOT NULL, call_id TEXT NOT NULL, tool_name TEXT NOT NULL,
                arguments_hash TEXT NOT NULL, request_id TEXT, result_json TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE assistant_result_sets (
                id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
                call_id TEXT NOT NULL, items_json TEXT NOT NULL, created_at TEXT NOT NULL,
                UNIQUE(session_id,run_id,call_id));
            CREATE INDEX idx_reminders_due ON task_reminders(status,next_fire_at);
            CREATE INDEX idx_reminders_task ON task_reminders(task_id);
            CREATE INDEX idx_occurrences_task ON reminder_occurrences(task_id,processed_at);
            CREATE INDEX idx_members_task ON notification_members(task_id);
            CREATE INDEX idx_notifications_read ON notifications(read_at,id);
            CREATE INDEX idx_assistant_requests_session_status_updated ON assistant_requests(session_id,status,updated_at DESC,id ASC);
            CREATE INDEX idx_assistant_operations_session_run_created ON assistant_operations(session_id,run_id,created_at,operation_key);
            CREATE INDEX idx_assistant_result_sets_session_created ON assistant_result_sets(session_id,created_at,id);
            INSERT INTO personal_tasks VALUES('v4-task','迁移历史','说明','pending','date','2030-01-10',
                '2030-01-01T00:00:00Z','2030-01-02T00:00:00Z',NULL,3,
                '{"kind":"event","event_time":{"kind":"datetime","value":"2030-01-08T10:00:00+00:00"},"scheduled_time":null,"time_text":"原始事件时间","related_task_id":null}');
            INSERT INTO assistant_requests VALUES('request-1','session-1','create_task','保存中的请求','awaiting_input',
                '{}','[]',NULL,NULL,NULL,'[]',2,'2030-01-01T00:00:00Z','2030-01-02T00:00:00Z');
            INSERT INTO assistant_operations VALUES('operation-1','session-1','run-1','call-1','tasks.create','hash-1',
                'request-1','{"task_id":"v4-task"}','2030-01-01T00:00:00Z');
            INSERT INTO notifications(id,kind,occurrence_id,created_at,read_at,title,body)
                VALUES(41,'recovery_summary',NULL,'2030-01-01T00:00:00Z',NULL,'历史消息','历史正文');
            INSERT INTO notification_members VALUES(41,'v4-task','迁移历史',0,0);
            INSERT INTO notification_deliveries VALUES(41,'browser','legacy-claim','accepted',
                '2030-01-01T00:00:00Z','2030-01-01T00:00:01Z',NULL);
            PRAGMA user_version=4;
        """)
    repository = SqlitePersonalTaskRepository(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
        assert "followup" not in connection.execute("SELECT sql FROM sqlite_master WHERE name='assistant_requests'").fetchone()[0]
        assert "origin" not in {row[1] for row in connection.execute("PRAGMA table_info(assistant_operations)")}

    prepare_upgrade(path)
    await repository.initialize()
    persisted = await PersonalTaskService(repository, timezone=ZoneInfo("UTC")).get("v4-task")
    assert persisted.task.title == "迁移历史"
    assert persisted.task.version == 3
    assert persisted.task.planning.kind.value == "event"
    assert persisted.task.planning.event_time.value.isoformat() == "2030-01-08T10:00:00+00:00"
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 13
        assert connection.execute("SELECT id,summary,payload_json FROM assistant_requests").fetchone() == (
            "request-1", "保存中的请求", "{}")
        assert connection.execute("SELECT operation_key,result_json FROM assistant_operations").fetchone() == (
            "operation-1", "{\"task_id\":\"v4-task\"}")
        assert connection.execute("SELECT id,kind,title,body FROM notifications").fetchone() == (
            41, "recovery_summary", "历史消息", "历史正文")
        assert connection.execute("SELECT notification_id,channel,claim_id,status FROM notification_deliveries").fetchone() == (
            41, "browser", "legacy-claim", "accepted")


@pytest.mark.asyncio
async def test_reminder_scheduler_runs_initial_recovery_and_periodic_tick():
    class Service:
        def __init__(self):
            self.calls: list[bool] = []
            self.ticked = asyncio.Event()

        async def scan(self, *, startup: bool = False) -> None:
            self.calls.append(startup)
            if not startup:
                self.ticked.set()

    service = Service()
    scheduler = ReminderScheduler(service)
    await scheduler.start()
    await asyncio.wait_for(service.ticked.wait(), timeout=4)
    await scheduler.stop()

    assert service.calls[0] is True
    assert service.calls[1] is False
