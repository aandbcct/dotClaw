import sqlite3

from tests.upgrade_support import prepare_upgrade

import pytest

from dotclaw.personal_tasks.repository import PersonalTaskStorageError
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


def _create_v2_database(path):
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE personal_tasks (
                id TEXT PRIMARY KEY NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','in_progress','completed','cancelled')),
                deadline_kind TEXT CHECK(deadline_kind IN ('date','datetime') OR deadline_kind IS NULL),
                deadline_value TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                completed_at TEXT, version INTEGER NOT NULL CHECK(version >= 1),
                CHECK((deadline_kind IS NULL) = (deadline_value IS NULL)),
                CHECK((status = 'completed') = (completed_at IS NOT NULL)));
            CREATE TABLE task_reminders(
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,
                rule_json TEXT NOT NULL, timezone TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('active','paused','cancelled','fired','missed')),
                reason TEXT, next_fire_at TEXT, version INTEGER NOT NULL CHECK(version>=1),
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                CHECK((status='active')=(next_fire_at IS NOT NULL)));
            CREATE TABLE reminder_occurrences(
                id TEXT PRIMARY KEY, reminder_id TEXT NOT NULL REFERENCES task_reminders(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,
                reminder_version INTEGER NOT NULL, scheduled_at TEXT NOT NULL, processed_at TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK(outcome IN ('fired','missed')), missed_until TEXT,
                UNIQUE(reminder_id,reminder_version,scheduled_at));
            CREATE TABLE notifications(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL CHECK(kind IN ('reminder','recovery_summary')),
                occurrence_id TEXT UNIQUE REFERENCES reminder_occurrences(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL, read_at TEXT, title TEXT NOT NULL, body TEXT NOT NULL,
                CHECK((kind='reminder')=(occurrence_id IS NOT NULL)));
            CREATE TABLE notification_members(
                notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,
                title_snapshot TEXT NOT NULL, missed INTEGER NOT NULL CHECK(missed IN (0,1)),
                overdue INTEGER NOT NULL CHECK(overdue IN (0,1)), PRIMARY KEY(notification_id,task_id));
            CREATE TABLE notification_deliveries(
                notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
                channel TEXT NOT NULL, claim_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK(status IN ('attempted','accepted','failed')),
                attempted_at TEXT NOT NULL, reported_at TEXT, error TEXT,
                PRIMARY KEY(notification_id,channel));
            CREATE TABLE reminder_scan_state(
                id INTEGER PRIMARY KEY CHECK(id=1), last_scan_at TEXT NOT NULL, timezone TEXT NOT NULL);
            CREATE INDEX idx_reminders_due ON task_reminders(status,next_fire_at);
            CREATE INDEX idx_reminders_task ON task_reminders(task_id);
            CREATE INDEX idx_occurrences_task ON reminder_occurrences(task_id,processed_at);
            CREATE INDEX idx_members_task ON notification_members(task_id);
            CREATE INDEX idx_notifications_read ON notifications(read_at,id);
            PRAGMA user_version=2;
        """)


def _add_v3_assistant_schema(connection):
    connection.executescript("""
        CREATE TABLE assistant_requests (
            id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('create_task','update_task','change_status','reminder','batch')),
            summary TEXT NOT NULL CHECK(length(summary)<=200),
            status TEXT NOT NULL CHECK(status IN ('awaiting_input','awaiting_confirmation','resolved','abandoned')),
            payload_json TEXT NOT NULL, source_refs_json TEXT NOT NULL, proposal_json TEXT,
            proposal_hash TEXT, proposal_run_id TEXT, result_refs_json TEXT NOT NULL DEFAULT '[]',
            version INTEGER NOT NULL CHECK(version>=1), created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE assistant_operations (
            operation_key TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
            call_id TEXT NOT NULL, tool_name TEXT NOT NULL, arguments_hash TEXT NOT NULL,
            request_id TEXT, result_json TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE assistant_result_sets (
            id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
            call_id TEXT NOT NULL, items_json TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(session_id,run_id,call_id));
        CREATE INDEX idx_assistant_requests_session_status_updated
            ON assistant_requests(session_id,status,updated_at DESC,id ASC);
        CREATE INDEX idx_assistant_operations_session_run_created
            ON assistant_operations(session_id,run_id,created_at,operation_key);
        CREATE INDEX idx_assistant_result_sets_session_created
            ON assistant_result_sets(session_id,created_at,id);
    """)


@pytest.mark.asyncio
async def test_fresh_database_migrates_zero_to_eleven_and_creates_assistant_tables(tmp_path):
    path = tmp_path / "fresh.sqlite3"
    repository = SqlitePersonalTaskRepository(path)
    await repository.initialize(new_standalone=True)

    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 13
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"personal_tasks", "task_reminders", "assistant_requests", "assistant_operations",
                "assistant_result_sets", "task_progress", "attentions", "followup_checks"} <= tables


@pytest.mark.asyncio
async def test_v2_to_v8_migration_preserves_existing_task_data(tmp_path):
    path = tmp_path / "v2.sqlite3"
    _create_v2_database(path)
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO personal_tasks VALUES(?,?,?,?,?,?,?,?,?,?)", (
            "v2-task", "旧数据保留", "说明", "pending", None, None,
            "2030-01-01T00:00:00.000000Z", "2030-01-01T00:00:00.000000Z", None, 3))

    repository = SqlitePersonalTaskRepository(path)
    prepare_upgrade(path)
    await repository.initialize()
    persisted = await repository.get("v2-task")
    assert persisted is not None
    assert persisted.title == "旧数据保留"
    assert persisted.version == 3
    assert persisted.planning.kind.value == "task"
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 13
        assert connection.execute("SELECT id FROM assistant_requests").fetchall() == []


@pytest.mark.asyncio
async def test_v3_to_v8_migration_preserves_requests_and_operation_receipts(tmp_path):
    path = tmp_path / "v3.sqlite3"
    _create_v2_database(path)
    with sqlite3.connect(path) as connection:
        _add_v3_assistant_schema(connection)
        connection.execute("INSERT INTO personal_tasks VALUES(?,?,?,?,?,?,?,?,?,?)", (
            "v3-task", "已有回执事务", "说明", "pending", None, None,
            "2030-01-01T00:00:00.000000Z", "2030-01-01T00:00:00.000000Z", None, 1))
        connection.execute("INSERT INTO assistant_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            "request-1", "session-1", "create_task", "保留未结请求", "awaiting_input", "{}", "[]",
            None, None, None, "[]", 2, "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z"))
        connection.execute("INSERT INTO assistant_operations VALUES(?,?,?,?,?,?,?,?,?)", (
            "operation-1", "session-1", "run-1", "call-1", "tasks.create", "hash-1", "request-1",
            '{"task_id":"v3-task"}', "2030-01-01T00:00:00Z"))
        connection.execute("INSERT INTO assistant_result_sets VALUES(?,?,?,?,?,?)", (
            "result-1", "session-1", "run-1", "call-1", '["v3-task"]', "2030-01-01T00:00:00Z"))
        connection.execute("PRAGMA user_version=3")

    repository = SqlitePersonalTaskRepository(path)
    prepare_upgrade(path)
    await repository.initialize()
    persisted = await repository.get("v3-task")
    assert persisted is not None and persisted.title == "已有回执事务"
    assert persisted.planning.kind.value == "task"
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 13
        assert connection.execute("SELECT id,summary,payload_json,version FROM assistant_requests").fetchone() == (
            "request-1", "保留未结请求", "{}", 2)
        assert connection.execute("SELECT operation_key,result_json FROM assistant_operations").fetchone() == (
            "operation-1", '{"task_id":"v3-task"}')
        assert connection.execute("SELECT id,items_json FROM assistant_result_sets").fetchone() == (
            "result-1", '["v3-task"]')
        operation_columns = {row[1] for row in connection.execute("PRAGMA table_info(assistant_operations)")}
        assert "origin" in operation_columns


@pytest.mark.asyncio
async def test_unknown_database_version_is_rejected_without_rewriting_version(tmp_path):
    path = tmp_path / "future.sqlite3"
    path.touch()
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version=999")

    with pytest.raises(PersonalTaskStorageError, match="不支持的数据库版本"):
        await SqlitePersonalTaskRepository(path).initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 999


@pytest.mark.asyncio
async def test_v4_migration_failure_rolls_back_every_prior_schema_change(tmp_path):
    path = tmp_path / "v4-conflict.sqlite3"
    _create_v2_database(path)
    with sqlite3.connect(path) as connection:
        _add_v3_assistant_schema(connection)
        connection.execute("ALTER TABLE personal_tasks ADD COLUMN planning_json TEXT NOT NULL DEFAULT '{}'")
        connection.execute("CREATE TABLE task_followups(task_id TEXT PRIMARY KEY, legacy_value TEXT NOT NULL)")
        connection.execute("INSERT INTO task_followups VALUES('legacy-task','preserve')")
        connection.execute("PRAGMA user_version=4")

    prepare_upgrade(path)
    with pytest.raises(PersonalTaskStorageError, match="初始化事务数据库失败"):
        await SqlitePersonalTaskRepository(path).initialize()

    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
        assert connection.execute("SELECT legacy_value FROM task_followups WHERE task_id='legacy-task'").fetchone() == ("preserve",)
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "task_progress" not in tables
        assert "assistant_requests_v4" not in tables
        request_sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='assistant_requests'").fetchone()[0]
        assert "'followup'" not in request_sql
