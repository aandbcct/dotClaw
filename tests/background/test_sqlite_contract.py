import sqlite3

import pytest

from dotclaw.background.models import BackgroundConflict, SourceEntry, SourceRef
from dotclaw.background.schemas import CreateJobInput, UpdateJobInput
from dotclaw.background.service import BackgroundService
from dotclaw.background.sqlite_repository import SqliteBackgroundRepository
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


@pytest.mark.asyncio
async def test_create_replay_returns_original_receipt_and_v11_schema(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    tasks = SqlitePersonalTaskRepository(path)
    await tasks.initialize(new_standalone=True)
    service = BackgroundService(SqliteBackgroundRepository(tasks), workspace_root=tmp_path)
    command = CreateJobInput.model_validate({
        "title": "整理材料", "objective": "整理指定文件", "instructions": "读取并总结",
        "schedule": {"kind": "immediate"}, "continuity": "independent", "notification_mode": "each",
    })
    source = SourceRef(SourceEntry.WORKBENCH, "session-1", "run-1", "call-1")
    first = await service.create_job(command, source, "run-1:call-1")
    replay = await service.create_job(command, source, "run-1:call-1")
    assert first == replay
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 13
        assert connection.execute("SELECT version,context_epoch,lifecycle FROM background_jobs WHERE id=?", (first.id,)).fetchone() == (1, 1, "active")
        assert {row[1] for row in connection.execute("PRAGMA table_info(notifications)")} >= {
            "background_execution_id", "deliver_after", "background_event_key",
        }
        assert {row[1] for row in connection.execute("PRAGMA table_info(background_executions)")} >= {
            "approval_wait_started_at", "auto_resume_version",
        }
        assert {row[1] for row in connection.execute("PRAGMA table_info(background_control_requests)")} >= {
            "request_id", "execution_id", "run_id", "action", "approval_id", "target_version",
            "approved", "payload_hash", "status", "reason", "created_at", "updated_at",
        }


@pytest.mark.asyncio
async def test_same_operation_key_with_different_payload_conflicts(tmp_path):
    tasks = SqlitePersonalTaskRepository(tmp_path / "tasks.sqlite3")
    await tasks.initialize(new_standalone=True)
    service = BackgroundService(SqliteBackgroundRepository(tasks), workspace_root=tmp_path)
    source = SourceRef(SourceEntry.ASSISTANT, "assistant-chat", "run-1", "call-1")
    first = CreateJobInput.model_validate({"title": "A", "objective": "A", "instructions": "A", "schedule": {"kind": "immediate"}})
    second = CreateJobInput.model_validate({"title": "B", "objective": "B", "instructions": "B", "schedule": {"kind": "immediate"}})
    await service.create_job(first, source, "run-1:call-1")
    with pytest.raises(BackgroundConflict):
        await service.create_job(second, source, "run-1:call-1")


@pytest.mark.asyncio
async def test_database_limits_job_to_one_queued_execution(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    tasks = SqlitePersonalTaskRepository(path)
    await tasks.initialize(new_standalone=True)
    service = BackgroundService(SqliteBackgroundRepository(tasks), workspace_root=tmp_path)
    command = CreateJobInput.model_validate({"title": "A", "objective": "A", "instructions": "A", "schedule": {"kind": "immediate"}})
    receipt = await service.create_job(command, SourceRef(SourceEntry.WORKBENCH, "session-1", "run-1", "call-1"), "run-1:call-1")
    values = ("exec-1", receipt.id, 1, 1, "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z", "immediate", "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z", "queued", "run-one")
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO background_executions(id,job_id,job_version,context_epoch,created_at,updated_at,trigger_kind,scheduled_first_at,scheduled_last_at,state,run_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)", values)
        notification = connection.execute("INSERT INTO notifications(kind,created_at,title,body,background_execution_id,deliver_after) VALUES('background','2030-01-01T00:00:00Z','后台结果','已完成','exec-1',NULL)").lastrowid
        assert connection.execute("SELECT kind,background_execution_id FROM notifications WHERE id=?", (notification,)).fetchone() == ("background", "exec-1")
        assert connection.execute("SELECT 1 FROM notification_members WHERE notification_id=?", (notification,)).fetchone() is None
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO background_executions(id,job_id,job_version,context_epoch,created_at,updated_at,trigger_kind,scheduled_first_at,scheduled_last_at,state,run_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)", ("exec-2", *values[1:-1], "run-two"))


@pytest.mark.asyncio
async def test_definition_updates_keep_or_rebind_queued_execution(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    tasks = SqlitePersonalTaskRepository(path)
    await tasks.initialize(new_standalone=True)
    service = BackgroundService(SqliteBackgroundRepository(tasks), workspace_root=tmp_path)
    command = CreateJobInput.model_validate({"title": "A", "objective": "A", "instructions": "A", "schedule": {"kind": "immediate"}})
    receipt = await service.create_job(command, SourceRef(SourceEntry.WORKBENCH, None, "run-1", "call-1"), "run-1:call-1")
    queued = ("exec-1", receipt.id, 1, 1, "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z", "immediate", "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z", "queued", "run-one")
    with sqlite3.connect(path) as connection:
        connection.execute("INSERT INTO background_executions(id,job_id,job_version,context_epoch,created_at,updated_at,trigger_kind,scheduled_first_at,scheduled_last_at,state,run_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)", queued)
    metadata = await service.update_job(receipt.id, UpdateJobInput.model_validate({"title": "B"}), 1, "run-2:call-1")
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT version,context_epoch,lifecycle FROM background_jobs WHERE id=?", (receipt.id,)).fetchone() == (2, 1, "active")
        assert connection.execute("SELECT state,job_version,context_epoch FROM background_executions WHERE id='exec-1'").fetchone() == ("queued", metadata.version, 1)
    content = await service.update_job(receipt.id, UpdateJobInput.model_validate({"instructions": "新的说明"}), 2, "run-3:call-1")
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT version,context_epoch FROM background_jobs WHERE id=?", (receipt.id,)).fetchone() == (content.version, 2)
        assert connection.execute("SELECT state,job_version,context_epoch FROM background_executions WHERE id='exec-1'").fetchone() == ("queued", content.version, 2)
    schedule = await service.update_job(receipt.id, UpdateJobInput.model_validate({"schedule": {"kind": "daily", "local_time": "23:59", "timezone": "UTC"}}), content.version, "run-4:call-1")
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT state,outcome FROM background_executions WHERE id='exec-1'").fetchone() == ("settled", "superseded")
        assert connection.execute("SELECT version,context_epoch,next_fire_at FROM background_jobs WHERE id=?", (receipt.id,)).fetchone() == (schedule.version, 2, schedule.next_fire_at.isoformat(timespec="microseconds").replace("+00:00", "Z"))


@pytest.mark.asyncio
async def test_deleting_linked_personal_task_preserves_background_job(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    tasks = SqlitePersonalTaskRepository(path)
    await tasks.initialize(new_standalone=True)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("INSERT INTO personal_tasks(id,title,description,status,deadline_kind,deadline_value,created_at,updated_at,completed_at,version,planning_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            "task-1", "事务", "", "pending", None, None, "2030-01-01T00:00:00Z", "2030-01-01T00:00:00Z", None, 1,
            '{"kind":"task","event_time":null,"scheduled_time":null,"time_text":"","related_task_id":null}',
        ))
    service = BackgroundService(SqliteBackgroundRepository(tasks), workspace_root=tmp_path)
    command = CreateJobInput.model_validate({"title": "A", "objective": "A", "instructions": "A", "task_id": "task-1", "schedule": {"kind": "immediate"}})
    receipt = await service.create_job(command, SourceRef(SourceEntry.WORKBENCH, None, "run-1", "call-1"), "run-1:call-1")
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("DELETE FROM personal_tasks WHERE id='task-1'")
        assert connection.execute("SELECT task_id FROM background_jobs WHERE id=?", (receipt.id,)).fetchone() == (None,)
