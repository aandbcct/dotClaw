import sqlite3
from zoneinfo import ZoneInfo

import pytest

from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.models import PersonalTaskKind, TaskPlanning
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.personal_tasks.repository import PersonalTaskStorageError


def _downgrade_to_v5(connection: sqlite3.Connection) -> None:
    for column in ("review_count", "review_basis", "next_action_reason", "discovery_basis", "mode"):
        connection.execute(f"ALTER TABLE task_followups DROP COLUMN {column}")
    connection.execute("PRAGMA user_version=5")


@pytest.mark.asyncio
async def test_v6_migration_preserves_stopped_state_notifications_and_receipts(tmp_path):
    path = tmp_path / "proactive-v5.sqlite3"
    tasks = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await tasks.initialize()
    task = await PersonalTaskService(tasks, timezone=ZoneInfo("UTC")).create(title="已停止事务")
    with sqlite3.connect(path) as connection:
        connection.execute("""INSERT INTO task_followups(task_id,status,stop_reason,agreement,source_json,waiting,checkpoints_json,next_check_at,contact_after,min_contact_interval_minutes,consecutive_not_done,version,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            task.task.id, "stopped", "user_stopped", "旧约定",
            '{"kind":"web_input","recorded_at":"2030-01-01T00:00:00Z","input_message_id":"old-input","task_version":1}',
            "none", "[]", None, None, None, 2, 4, "2030-01-01T00:00:00Z", "2030-01-02T00:00:00Z"))
        connection.execute("INSERT INTO notifications(id,kind,created_at,read_at,title,body) VALUES(77,'recovery_summary','2030-01-01T00:00:00Z',NULL,'历史通知','正文')")
        connection.execute("INSERT INTO notification_members VALUES(77,?,'已停止事务',0,0)", (task.task.id,))
        connection.execute("INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at,error) VALUES(77,'browser','claim-old','accepted','2030-01-01T00:00:00Z','2030-01-01T00:00:01Z',NULL)")
        connection.execute("INSERT INTO assistant_operations(operation_key,session_id,origin,run_id,call_id,tool_name,arguments_hash,request_id,result_json,created_at) VALUES('receipt-old','session','web',NULL,NULL,'followups.stop','hash','request-old','{\"ok\":true}','2030-01-01T00:00:00Z')")
        _downgrade_to_v5(connection)

    await tasks.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        row = connection.execute("SELECT status,stop_reason,waiting,checkpoints_json,mode,discovery_basis,review_count FROM task_followups WHERE task_id=?", (task.task.id,)).fetchone()
        assert row == ("stopped", "user_stopped", "none", "[]", "explicit", None, 0)
        assert connection.execute("SELECT id,title,body FROM notifications WHERE id=77").fetchone() == (77, "历史通知", "正文")
        assert connection.execute("SELECT notification_id,channel,claim_id,status FROM notification_deliveries WHERE notification_id=77").fetchone() == (77, "browser", "claim-old", "accepted")
        assert connection.execute("SELECT operation_key,request_id,result_json FROM assistant_operations WHERE operation_key='receipt-old'").fetchone() == ("receipt-old", "request-old", '{"ok":true}')
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.asyncio
async def test_v6_migration_rolls_back_all_ddl_on_failure(tmp_path):
    path = tmp_path / "proactive-v5-bad.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize()
    with sqlite3.connect(path) as connection:
        _downgrade_to_v5(connection)
        connection.execute("ALTER TABLE task_followups ADD COLUMN next_action_reason TEXT")

    with pytest.raises(PersonalTaskStorageError):
        await repository.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 5
        columns = {row[1] for row in connection.execute("PRAGMA table_info(task_followups)")}
        assert "mode" not in columns
        assert "discovery_basis" not in columns
        assert "next_action_reason" in columns
