"""覆盖存量 v8 两种结构升级、数据保留与事务回滚。"""

import sqlite3

from tests.upgrade_support import prepare_upgrade

import pytest

from dotclaw.assistant.history import schema
from dotclaw.personal_tasks.repository import PersonalTaskStorageError
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


@pytest.mark.asyncio
@pytest.mark.parametrize("has_attempt_started_at", [False, True])
async def test_v8_upgrade_preserves_batches_and_unknown_start_time(tmp_path, has_attempt_started_at):
    path = tmp_path / "v8.sqlite3"
    repository = SqlitePersonalTaskRepository(path)
    repository._initialize_to_v10_sync()
    with sqlite3.connect(path) as connection:
        for state in ("prepared", "running", "failed", "committed"):
            connection.execute(
                "INSERT INTO assistant_history_batches(id,assistant_id,kind,state,attempt,run_id,attempts_json,frozen_input_json,frozen_request_json,created_at) VALUES(?,?,'incremental',?,1,?,'[]','{}','{}',?)",
                (state, state, state, state, "2026-12-08T00:00:00Z"),
            )
        if not has_attempt_started_at:
            connection.execute("ALTER TABLE assistant_history_batches DROP COLUMN attempt_started_at")
        else:
            connection.execute("UPDATE assistant_history_batches SET attempt_started_at='2026-12-08T00:01:00Z' WHERE id='committed'")
        connection.execute("DROP TABLE background_control_requests")
        connection.execute("ALTER TABLE background_executions DROP COLUMN approval_wait_started_at")
        connection.execute("ALTER TABLE background_executions DROP COLUMN auto_resume_version")
        connection.execute("ALTER TABLE notifications DROP COLUMN background_event_key")
        connection.execute("PRAGMA user_version=8")
        columns = [row[1] for row in connection.execute("PRAGMA table_info(assistant_history_batches)")]
        original = connection.execute(f"SELECT {','.join(columns)} FROM assistant_history_batches ORDER BY id").fetchall()
    # 再次初始化同时验证迁移完成后的正常重入。
    prepare_upgrade(path)
    await repository.initialize()
    await repository.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 13
        schema.validate_history_schema(connection)
        assert connection.execute(f"SELECT {','.join(columns)} FROM assistant_history_batches ORDER BY id").fetchall() == original
        starts = dict(connection.execute("SELECT id,attempt_started_at FROM assistant_history_batches"))
        assert starts == {state: ("2026-12-08T00:01:00Z" if has_attempt_started_at and state == "committed" else None) for state in ("prepared", "running", "failed", "committed")}
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.asyncio
async def test_v9_validation_failure_rolls_back_column_and_version(tmp_path, monkeypatch):
    path = tmp_path / "v8.sqlite3"
    repository = SqlitePersonalTaskRepository(path)
    repository._initialize_to_v10_sync()
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE assistant_history_batches DROP COLUMN attempt_started_at")
        connection.execute("DROP TABLE background_control_requests")
        connection.execute("ALTER TABLE background_executions DROP COLUMN approval_wait_started_at")
        connection.execute("ALTER TABLE background_executions DROP COLUMN auto_resume_version")
        connection.execute("ALTER TABLE notifications DROP COLUMN background_event_key")
        connection.execute("PRAGMA user_version=8")

    def fail(connection):
        schema_columns = {row[1] for row in connection.execute("PRAGMA table_info(assistant_history_batches)")}
        assert "attempt_started_at" in schema_columns
        raise sqlite3.OperationalError("迁移校验失败")

    prepare_upgrade(path)
    monkeypatch.setattr(schema, "validate_history_schema", fail)
    with pytest.raises(PersonalTaskStorageError):
        await repository.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 8
        assert "attempt_started_at" not in {row[1] for row in connection.execute("PRAGMA table_info(assistant_history_batches)")}
