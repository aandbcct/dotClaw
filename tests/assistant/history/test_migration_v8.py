"""隔离 v7 迁移、备份恢复与失败回滚契约，不使用真实数据库。"""

import sqlite3

import pytest

from dotclaw.assistant.history import schema
from dotclaw.personal_tasks.repository import PersonalTaskStorageError
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


async def create_v7(path, monkeypatch):
    # 复用真实v1–v7迁移，仅暂时屏蔽v8步骤来建立历史版本fixture。
    with monkeypatch.context() as patch:
        patch.setattr(schema, "migrate_history_v8", lambda connection: None)
        patch.setattr(schema, "migrate_history_v9", lambda connection: None)
        patch.setattr(schema, "validate_history_schema", lambda connection: None)
        SqlitePersonalTaskRepository(path)._initialize_to_v10_sync()
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE background_control_requests")
        connection.execute("ALTER TABLE background_executions DROP COLUMN approval_wait_started_at")
        connection.execute("ALTER TABLE background_executions DROP COLUMN auto_resume_version")
        connection.execute("ALTER TABLE notifications DROP COLUMN background_event_key")
        connection.execute("PRAGMA user_version=7")
        for owner in ("personal-assistant", "other-owner"):
            connection.execute("INSERT INTO assistant_input_links VALUES(?,?,NULL,?)", (owner + "-input", owner, "2026-12-08T00:00:00Z"))
            connection.execute("INSERT INTO assistant_requests(id,session_id,kind,summary,status,payload_json,source_refs_json,version,created_at,updated_at) VALUES(?,?,'create_task','历史投影','resolved','{}','[]',1,?,?)", (owner + "-request", owner, "2026-12-08T00:00:00Z", "2026-12-08T00:00:00Z"))
            connection.execute("INSERT INTO assistant_operations(operation_key,session_id,origin,tool_name,arguments_hash,request_id,result_json,created_at) VALUES(?,?,'web','fixture','hash',?,'{}',?)", (owner + "-operation", owner, owner + "-request", "2026-12-08T00:00:00Z"))
            connection.execute("INSERT INTO assistant_result_sets VALUES(?,?,?,?,'[]',?)", (owner + "-result", owner, owner + "-run", "call", "2026-12-08T00:00:00Z"))
        connection.execute("INSERT INTO personal_tasks(id,title,description,status,created_at,updated_at,version,planning_json) VALUES('keep-task','保留事务','','pending','2026-12-08T00:00:00Z','2026-12-08T00:00:00Z',1,'{\"kind\":\"task\",\"event_time\":null,\"scheduled_time\":null,\"time_text\":\"\",\"related_task_id\":null}')")
        connection.execute("INSERT INTO task_reminders VALUES('keep-reminder','keep-task','{\"kind\":\"daily\",\"local_time\":\"09:00\"}','UTC','paused',NULL,NULL,1,'2026-12-08T00:00:00Z','2026-12-08T00:00:00Z')")
        connection.execute("INSERT INTO notifications(kind,created_at,title,body) VALUES('recovery_summary','2026-12-08T00:00:00Z','保留通知','内容')")
        connection.execute("INSERT INTO task_followups(task_id,status,stop_reason,agreement,source_json,waiting,checkpoints_json,consecutive_not_done,version,created_at,updated_at) VALUES('keep-task','stopped','user','保留跟进','{}','none','[]',0,1,'2026-12-08T00:00:00Z','2026-12-08T00:00:00Z')")
        connection.execute("INSERT INTO background_jobs(id,version,created_at,updated_at,title,objective,instructions,expected_output,constraints_json,input_refs_json,source_json,schedule_json,continuity,context_epoch,notification_mode,lifecycle) VALUES('keep-job',1,'2026-12-08T00:00:00Z','2026-12-08T00:00:00Z','保留后台工作','目标','说明','','[]','[]','{}','{}','independent',1,'silent','finished')")
        connection.execute("INSERT INTO background_executions(id,job_id,job_version,context_epoch,created_at,updated_at,trigger_kind,scheduled_first_at,scheduled_last_at,state,run_id) VALUES('keep-execution','keep-job',1,1,'2026-12-08T00:00:00Z','2026-12-08T00:00:00Z','immediate','2026-12-08T00:00:00Z','2026-12-08T00:00:00Z','queued','keep-run')")
        connection.execute("INSERT INTO background_artifacts VALUES('keep-artifact','keep-execution','result.txt','结果','text/plain',1,'fixture-sha','2026-12-08T00:00:00Z')")
        connection.execute("INSERT INTO background_operations VALUES('keep-operation','fixture','hash','{}','2026-12-08T00:00:00Z')")
        connection.execute("INSERT INTO followup_checks(id,task_id,node_id,due_node_ids_json,scheduled_at,task_version,followup_version,progress_sequence,state,attempt,attempts_json,created_at,updated_at) VALUES('keep-check','keep-task','node','[]','2026-12-08T00:00:00Z',1,1,0,'applied',1,'[]','2026-12-08T00:00:00Z','2026-12-08T00:00:00Z')")


@pytest.mark.asyncio
async def test_v8_only_cleans_fixed_assistant_projection(tmp_path, monkeypatch):
    path = tmp_path / "v7.sqlite3"
    await create_v7(path, monkeypatch)
    with sqlite3.connect(path) as connection:
        protected = {name: connection.execute(f"SELECT * FROM {name}").fetchall() for name in ("personal_tasks", "task_reminders", "notifications", "task_followups", "followup_checks", "background_jobs", "background_executions", "background_artifacts", "background_operations")}
    SqlitePersonalTaskRepository(path)._initialize_to_v10_sync()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 10
        for table in ("assistant_requests", "assistant_operations", "assistant_result_sets", "assistant_input_links"):
            assert connection.execute(f"SELECT assistant_id FROM {table}").fetchall() == [("other-owner",)]
        assert connection.execute("SELECT assistant_id FROM assistant_history_state").fetchall() == [("personal",)]
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        for name, rows in protected.items():
            after = connection.execute(f"SELECT * FROM {name}").fetchall()
            assert [row[:len(original)] for row, original in zip(after, rows, strict=True)] == rows


@pytest.mark.asyncio
async def test_v8_schema_failure_rolls_back_delete_rename_and_version(tmp_path, monkeypatch):
    path = tmp_path / "failed-v7.sqlite3"
    await create_v7(path, monkeypatch)
    with sqlite3.connect(path) as connection:
        tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        original = {table: connection.execute(f'SELECT * FROM "{table}"').fetchall() for table in tables}
    migrate = schema.migrate_history_v8
    def fail(connection):
        migrate(connection)
        raise sqlite3.OperationalError("升级末尾故障")
    monkeypatch.setattr(schema, "migrate_history_v8", fail)
    with pytest.raises(PersonalTaskStorageError):
        SqlitePersonalTaskRepository(path)._initialize_to_v10_sync()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 7
        assert len(connection.execute("SELECT session_id FROM assistant_input_links").fetchall()) == 2
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name='assistant_history_state'").fetchall()
        assert [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")] == tables
        for table, rows in original.items():
            assert connection.execute(f'SELECT * FROM "{table}"').fetchall() == rows


@pytest.mark.asyncio
async def test_v7_backup_can_restore_original_database_after_v8_upgrade(tmp_path, monkeypatch):
    """仅在临时目录演练发布备份与回退，恢复文件不能残留新版本投影。"""
    path = tmp_path / "release-v7.sqlite3"
    backup = tmp_path / "release-v7.backup.sqlite3"
    await create_v7(path, monkeypatch)
    with sqlite3.connect(path) as source, sqlite3.connect(backup) as target:
        source.backup(target)
        tables = [row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        original = {table: source.execute(f'SELECT * FROM "{table}"').fetchall() for table in tables}
    SqlitePersonalTaskRepository(path)._initialize_to_v10_sync()
    with sqlite3.connect(path) as upgraded:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == 10
        assert upgraded.execute("SELECT COUNT(*) FROM assistant_history_state").fetchone()[0] == 1
    # 模拟停进程后从离线备份恢复；不调用新版初始化而再次升级回去。
    path.write_bytes(backup.read_bytes())
    with sqlite3.connect(path) as restored:
        assert restored.execute("PRAGMA user_version").fetchone()[0] == 7
        assert [row[0] for row in restored.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")] == tables
        for table, rows in original.items():
            assert restored.execute(f'SELECT * FROM "{table}"').fetchall() == rows
        assert {row[1] for row in restored.execute("PRAGMA table_info(assistant_requests)")} >= {"session_id"}
        assert not restored.execute("PRAGMA foreign_key_check").fetchall()
