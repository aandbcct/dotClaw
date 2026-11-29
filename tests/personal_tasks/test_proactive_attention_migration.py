import sqlite3
import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_models import (
    FollowupAction, FollowupDecision, FollowupFeedbackInput, FollowupNodeDecision,
    FollowupNodeOutcome, FollowupReportKind, FollowupSetInput,
    FollowupSource, FollowupSourceKind,
)
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.models import PersonalTaskKind, TaskDeadline, TaskPlanning
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.personal_tasks.repository import PersonalTaskStorageError


async def _legacy_check(path, tasks, followups, task_id, now, *, bind=False):
    task = await PersonalTaskService(tasks, timezone=ZoneInfo("UTC")).get(task_id)
    await followups.set(FollowupSetInput(
        task_id=task_id, expected_task_version=task.task.version,
        expected_followup_version=None, agreement="按节点跟进",
        source_quote="请跟进"),
        FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id=f"source-{task_id}"),
        f"set-{task_id}")
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE task_followups SET checkpoints_json=?,next_check_at=? WHERE task_id=?", (
            json.dumps([{"id":f"progress-{task_id}","kind":"progress","at":(now-timedelta(minutes=1)).isoformat(),"purpose":"确认进展","basis_ref":"task","explicit_time":False}]),
            (now-timedelta(minutes=1)).isoformat(), task_id))
    check = await followups.prepare_check(task_id, now)
    with sqlite3.connect(path) as connection:
        row = connection.execute("SELECT input_json FROM followup_checks WHERE id=?", (check.id,)).fetchone()
        snapshot = json.loads(row[0])
        snapshot.pop("schema_version")
        snapshot.pop("contact_allowed_at")
        for key in ("mode", "discovery_basis", "next_action_reason", "review_basis", "review_count"):
            snapshot["arrangement"].pop(key)
        legacy_json = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
        connection.execute("UPDATE followup_checks SET input_json=? WHERE id=?", (legacy_json, check.id))
    check = await followups.load_check(check.id)
    assert check.input.schema_version == 1
    if bind:
        from dotclaw.assistant.service import ASSISTANT_AGENT_ID, ASSISTANT_SESSION_ID
        from dotclaw.runtime.application.dto import ConversationMessage, ConversationSnapshot, RunRequest
        from dotclaw.runtime.domain.facts import MessageRole, RunOrigin, RunOriginKind
        request = RunRequest(
            session_id=ASSISTANT_SESSION_ID, lease_id=f"followup-lease:{check.id}:1",
            agent_id=ASSISTANT_AGENT_ID,
            user_message=ConversationMessage(f"followup-input:{check.id}:1", MessageRole.SYSTEM,
                "冻结的 v1 检查请求", check.input.now.isoformat()),
            conversation=ConversationSnapshot(ASSISTANT_SESSION_ID, (), 0),
            run_id=check.run_id, model_id="v1-frozen-model",
            origin=RunOrigin(RunOriginKind.ASSISTANT_FOLLOWUP, check.id),
        )
        await followups.bind_request(check.id, check.attempt, request.to_dict(), now)
    return check, legacy_json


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
    task = await PersonalTaskService(repository, timezone=ZoneInfo("UTC")).create(title="迁移失败后仍可读取")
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
    readable = await PersonalTaskService(repository, timezone=ZoneInfo("UTC")).get(task.task.id)
    assert readable.task.title == "迁移失败后仍可读取"


@pytest.mark.asyncio
async def test_v6_migration_preserves_and_recovers_frozen_v1_checks(tmp_path):
    path = tmp_path / "proactive-v5-frozen.sqlite3"
    timezone = ZoneInfo("UTC")
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    repository = SqlitePersonalTaskRepository(path, timezone)
    await repository.initialize()
    tasks_service = PersonalTaskService(repository, timezone=timezone, clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=timezone, clock=lambda: now)
    first = await tasks_service.create(title="待恢复检查", deadline=TaskDeadline("date", date(2030, 1, 10)))
    second = await tasks_service.create(title="待技术重试", deadline=TaskDeadline("date", date(2030, 1, 10)))
    running, running_input = await _legacy_check(path, repository, followups, first.task.id, now, bind=True)
    retrying, retry_input = await _legacy_check(path, repository, followups, second.task.id, now)
    with sqlite3.connect(path) as connection:
        frozen = {row[0]: (row[1], row[2]) for row in connection.execute(
            "SELECT id,input_json,request_json FROM followup_checks")}
        _downgrade_to_v5(connection)

    await repository.initialize()
    await repository.initialize()
    restored = await followups.load_check(running.id)
    assert restored.state.value == "running"
    assert restored.input.schema_version == 1
    assert restored.request == json.loads(frozen[running.id][1])
    pending_input = await followups.load_check(retrying.id)
    assert pending_input.state.value == "pending"
    assert pending_input.input.schema_version == 1
    assert pending_input.request is None
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        migrated = {row[0]: (row[1], row[2]) for row in connection.execute(
            "SELECT id,input_json,request_json FROM followup_checks")}
    assert migrated[running.id] == frozen[running.id]
    assert migrated[retrying.id] == frozen[retrying.id]
    assert frozen[running.id][0] == running_input
    assert frozen[retrying.id][0] == retry_input

    await followups.mark_run_completed(running.id, 1, now)
    deferred = FollowupDecision(
        action=FollowupAction.WAIT, reason="稍后再问", evidence_refs=(), message=None,
        node_results=(FollowupNodeDecision(node_id=restored.input.due_checkpoints[0].id,
            outcome=FollowupNodeOutcome.DEFER, reason="稍后再问", next_at=now+timedelta(hours=1)),),
    )
    applied = await followups.apply_check(running.id, deferred, now)
    assert applied.check.state.value == "applied"
    assert applied.check.decision == deferred
    assert applied.check.input.schema_version == 1

    from dotclaw.assistant.service import ASSISTANT_AGENT_ID, ASSISTANT_SESSION_ID
    from dotclaw.runtime.application.dto import ConversationMessage, ConversationSnapshot, RunRequest
    from dotclaw.runtime.domain.facts import MessageRole, RunOrigin, RunOriginKind
    request = RunRequest(
        session_id=ASSISTANT_SESSION_ID, lease_id=f"followup-lease:{retrying.id}:1",
        agent_id=ASSISTANT_AGENT_ID,
        user_message=ConversationMessage(f"followup-input:{retrying.id}:1", MessageRole.SYSTEM,
            "冻结的 v1 检查请求", pending_input.input.now.isoformat()),
        conversation=ConversationSnapshot(ASSISTANT_SESSION_ID, (), 0),
        run_id=retrying.run_id, model_id="v1-frozen-model",
        origin=RunOrigin(RunOriginKind.ASSISTANT_FOLLOWUP, retrying.id),
    )
    await followups.bind_request(retrying.id, 1, request.to_dict(), now)
    await followups.fail_check(retrying.id, "temporary", "可重试故障", now)
    retried = await followups.prepare_check(second.task.id, now + timedelta(seconds=61))
    assert retried.id == retrying.id
    assert retried.attempt == 2
    assert retried.input.schema_version == 1

    current = await followups.get(first.task.id)
    feedback = await followups.record_feedback(FollowupFeedbackInput(
        task_id=first.task.id, expected_task_version=current.task.version,
        expected_followup_version=current.arrangement.version,
        report=FollowupReportKind.UPDATED, source_quote="仍在处理", summary="继续处理中"),
        FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id="post-migration-feedback"),
        "post-migration-feedback")
    new_check = await followups.prepare_check(first.task.id, now)
    assert new_check.input.schema_version == 2
    assert feedback.progress.sequence == 1
