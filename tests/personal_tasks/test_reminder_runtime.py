import asyncio
import sqlite3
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
    await repository.initialize()
    task = await repository.get("legacy-task")
    connection = sqlite3.connect(path)
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    connection.close()

    assert version == 5
    assert task is not None
    assert task.title == "迁移保留"
    assert task.version == 4
    assert task.deadline.value.isoformat() == "2030-01-02"
    assert task.planning.kind.value == "task"
    assert task.planning.event_time is None
    assert {"task_reminders", "reminder_occurrences", "notifications", "notification_members", "notification_deliveries", "reminder_scan_state",
            "assistant_requests", "assistant_operations", "assistant_result_sets", "task_progress",
            "task_followups", "followup_checks", "assistant_contact_preferences", "assistant_input_links"} <= tables


@pytest.mark.asyncio
async def test_version_four_migration_preserves_assistant_requests_and_receipts(tmp_path):
    path = tmp_path / "v4.sqlite3"
    repository = SqlitePersonalTaskRepository(path)
    await repository.initialize()
    task = await PersonalTaskService(repository, timezone=ZoneInfo("UTC")).create(title="迁移历史")
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO assistant_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            "request-1", "session-1", "create_task", "保存中的请求", "awaiting_input", "{}", "[]",
            None, None, None, "[]", 1, "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z"))
        connection.execute("INSERT INTO assistant_operations VALUES(?,?,?,?,?,?,?,?,?,?)", (
            "operation-1", "session-1", "run-1", "call-1", "tasks.create", "hash-1", "request-1",
            "{\"ok\":true}", "2030-01-01T00:00:00Z", "tool"))
        connection.execute("PRAGMA user_version=5")

        # 还原为 v4 的回执与通知结构，保留旧工具回执后再真实执行 v5 迁移。
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("DROP TABLE assistant_input_links")
        connection.execute("DROP TABLE assistant_contact_preferences")
        connection.execute("DROP TABLE followup_checks")
        connection.execute("DROP INDEX idx_followups_due")
        connection.execute("DROP TABLE task_followups")
        connection.execute("DROP TABLE task_progress")
        connection.execute("DROP INDEX idx_notifications_read")
        connection.execute("DROP INDEX idx_members_task")
        connection.execute("DROP TABLE notification_deliveries")
        connection.execute("DROP TABLE notification_members")
        connection.execute("DROP TABLE notifications")
        connection.execute("CREATE TABLE notifications(id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL CHECK(kind IN ('reminder','recovery_summary')),occurrence_id TEXT UNIQUE REFERENCES reminder_occurrences(id) ON DELETE CASCADE,created_at TEXT NOT NULL,read_at TEXT,title TEXT NOT NULL,body TEXT NOT NULL,CHECK((kind='reminder')=(occurrence_id IS NOT NULL)))")
        connection.execute("CREATE TABLE notification_members(notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,title_snapshot TEXT NOT NULL,missed INTEGER NOT NULL CHECK(missed IN (0,1)),overdue INTEGER NOT NULL CHECK(overdue IN (0,1)),PRIMARY KEY(notification_id,task_id))")
        connection.execute("CREATE TABLE notification_deliveries(notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,channel TEXT NOT NULL,claim_id TEXT NOT NULL UNIQUE,status TEXT NOT NULL CHECK(status IN ('attempted','accepted','failed')),attempted_at TEXT NOT NULL,reported_at TEXT,error TEXT,PRIMARY KEY(notification_id,channel))")
        connection.execute("ALTER TABLE assistant_operations RENAME TO assistant_operations_v5")
        connection.execute("CREATE TABLE assistant_operations(operation_key TEXT PRIMARY KEY NOT NULL,session_id TEXT NOT NULL,run_id TEXT NOT NULL,call_id TEXT NOT NULL,tool_name TEXT NOT NULL,arguments_hash TEXT NOT NULL,request_id TEXT,result_json TEXT NOT NULL,created_at TEXT NOT NULL)")
        connection.execute("INSERT INTO assistant_operations(operation_key,session_id,run_id,call_id,tool_name,arguments_hash,request_id,result_json,created_at) SELECT operation_key,session_id,run_id,call_id,tool_name,arguments_hash,request_id,result_json,created_at FROM assistant_operations_v5")
        connection.execute("DROP TABLE assistant_operations_v5")
        connection.execute("CREATE INDEX idx_assistant_operations_session_run_created ON assistant_operations(session_id,run_id,created_at,operation_key)")
        connection.execute("CREATE INDEX idx_members_task ON notification_members(task_id)")
        connection.execute("CREATE INDEX idx_notifications_read ON notifications(read_at,id)")
        connection.execute("INSERT INTO notifications(id,kind,occurrence_id,created_at,read_at,title,body) VALUES(41,'recovery_summary',NULL,'2030-01-01T00:00:00Z',NULL,'历史消息','历史正文')")
        connection.execute("INSERT INTO notification_members VALUES(41,?,'迁移历史',0,0)", (task.task.id,))
        connection.execute("INSERT INTO notification_deliveries VALUES(41,'browser','legacy-claim','accepted','2030-01-01T00:00:00Z','2030-01-01T00:00:01Z',NULL)")
        connection.execute("PRAGMA user_version=4")

    await repository.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 5
        assert connection.execute("SELECT id,summary,payload_json FROM assistant_requests").fetchone() == (
            "request-1", "保存中的请求", "{}")
        assert connection.execute("SELECT operation_key,result_json FROM assistant_operations").fetchone() == (
            "operation-1", "{\"ok\":true}")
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
