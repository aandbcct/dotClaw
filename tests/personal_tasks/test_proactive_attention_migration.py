import json
import sqlite3

from tests.upgrade_support import prepare_upgrade
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_models import (
    FollowupAction, FollowupDecision, FollowupNodeDecision, FollowupNodeOutcome,
)
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.personal_tasks.repository import PersonalTaskStorageError


def _v1_check_input(check_id: str, task_id: str) -> str:
    """返回 PA4 旧运行冻结的 v1 JSON，不含 v6 快照字段。"""
    timestamp = "2030-01-02T10:00:00+00:00"
    checkpoint = {
        "id": f"progress-{task_id}", "kind": "progress", "at": "2030-01-02T09:59:00+00:00",
        "purpose": "确认进展", "basis_ref": "task", "explicit_time": False,
    }
    value = {
        "check_id": check_id,
        "due_checkpoints": [checkpoint],
        "now": timestamp,
        "timezone": "UTC",
        "task": {
            "id": task_id, "title": "历史事务", "description": "原始说明", "status": "pending",
            "deadline_kind": "date", "deadline": "2030-01-10", "event_time_kind": None,
            "event_time": None, "scheduled_time_kind": None, "scheduled_time": None,
            "time_text": "", "version": 4,
        },
        "progress": None,
        "recent_progress": [],
        "arrangement": {
            "status": "active", "stop_reason": None, "agreement": "旧约定",
            "source": {
                "kind": "web_input", "recorded_at": timestamp, "session_id": None,
                "input_message_id": "old-input", "run_id": None, "request_id": None,
                "task_version": 4,
            },
            "waiting": "checkpoint", "checkpoints": [checkpoint],
            "next_check_at": "2030-01-02T09:59:00+00:00", "contact_after": None,
            "min_contact_interval_minutes": None, "consecutive_not_done": 0, "version": 4,
        },
        "contact_preferences": {"window_start": "09:00", "window_end": "20:00", "version": 1},
        "recent_contacts": [], "already_contacted": [], "reminder_coverage": [],
        "progress_sequence": 0, "preference_version": 1,
    }
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _create_v5_database(path) -> None:
    """构造提交 0c9f82d（f2b4e3f 的父提交）保存的真实 v5 表形状。"""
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
                kind TEXT NOT NULL CHECK(kind IN ('reminder','recovery_summary','followup')),
                occurrence_id TEXT UNIQUE REFERENCES reminder_occurrences(id) ON DELETE CASCADE,
                followup_check_id TEXT UNIQUE REFERENCES followup_checks(id) ON DELETE SET NULL,
                contact_keys_json TEXT, superseded_at TEXT, created_at TEXT NOT NULL, read_at TEXT,
                title TEXT NOT NULL, body TEXT NOT NULL,
                CHECK((kind='reminder')=(occurrence_id IS NOT NULL)),
                CHECK(kind!='followup' OR contact_keys_json IS NOT NULL),
                CHECK(followup_check_id IS NULL OR kind='followup'),
                CHECK(kind='followup' OR (contact_keys_json IS NULL AND superseded_at IS NULL)));
            CREATE TABLE notification_members (
                notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
                task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,
                title_snapshot TEXT NOT NULL, missed INTEGER NOT NULL CHECK(missed IN (0,1)),
                overdue INTEGER NOT NULL CHECK(overdue IN (0,1)), PRIMARY KEY(notification_id,task_id));
            CREATE TABLE notification_deliveries (
                notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
                channel TEXT NOT NULL, claim_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK(status IN ('attempted','accepted','failed','skipped')),
                attempted_at TEXT NOT NULL, reported_at TEXT, error TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 1 CHECK(attempt_count>0),
                PRIMARY KEY(notification_id,channel));
            CREATE TABLE reminder_scan_state(id INTEGER PRIMARY KEY CHECK(id=1),last_scan_at TEXT NOT NULL,timezone TEXT NOT NULL);
            CREATE TABLE assistant_requests (
                id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('create_task','update_task','change_status','reminder','batch','followup')),
                summary TEXT NOT NULL CHECK(length(summary)<=200),
                status TEXT NOT NULL CHECK(status IN ('awaiting_input','awaiting_confirmation','resolved','abandoned')),
                payload_json TEXT NOT NULL, source_refs_json TEXT NOT NULL, proposal_json TEXT,
                proposal_hash TEXT, proposal_run_id TEXT, result_refs_json TEXT NOT NULL DEFAULT '[]',
                version INTEGER NOT NULL CHECK(version>=1), created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE assistant_operations (
                operation_key TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL,
                origin TEXT NOT NULL CHECK(origin IN ('tool','web')), run_id TEXT, call_id TEXT,
                tool_name TEXT NOT NULL, arguments_hash TEXT NOT NULL, request_id TEXT,
                result_json TEXT NOT NULL, created_at TEXT NOT NULL,
                CHECK((origin='tool' AND run_id IS NOT NULL AND call_id IS NOT NULL) OR
                      (origin='web' AND request_id IS NOT NULL AND run_id IS NULL AND call_id IS NULL)));
            CREATE TABLE assistant_result_sets (
                id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
                call_id TEXT NOT NULL, items_json TEXT NOT NULL, created_at TEXT NOT NULL,
                UNIQUE(session_id,run_id,call_id));
            CREATE TABLE task_progress (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,
                sequence INTEGER NOT NULL CHECK(sequence>0), summary TEXT NOT NULL CHECK(length(summary)<=2000),
                blocker TEXT CHECK(blocker IS NULL OR length(blocker)<=1000),
                report TEXT NOT NULL CHECK(report IN ('updated','not_done','completed','cancelled')),
                source_json TEXT NOT NULL, quote TEXT NOT NULL CHECK(length(quote)<=1000),
                operation_key TEXT NOT NULL UNIQUE, operation_hash TEXT NOT NULL, created_at TEXT NOT NULL,
                UNIQUE(task_id,sequence));
            CREATE TABLE task_followups (
                task_id TEXT PRIMARY KEY REFERENCES personal_tasks(id) ON DELETE CASCADE,
                status TEXT NOT NULL CHECK(status IN ('active','stopped')), stop_reason TEXT,
                agreement TEXT NOT NULL, source_json TEXT NOT NULL,
                waiting TEXT NOT NULL CHECK(waiting IN ('checkpoint','user','none')),
                checkpoints_json TEXT NOT NULL, next_check_at TEXT, contact_after TEXT,
                min_contact_interval_minutes INTEGER CHECK(min_contact_interval_minutes IS NULL OR min_contact_interval_minutes>0),
                consecutive_not_done INTEGER NOT NULL CHECK(consecutive_not_done>=0),
                version INTEGER NOT NULL CHECK(version>0), created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                CHECK((status='stopped' AND waiting='none' AND checkpoints_json='[]' AND next_check_at IS NULL) OR status='active'));
            CREATE TABLE followup_checks (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,
                node_id TEXT NOT NULL, due_node_ids_json TEXT NOT NULL, scheduled_at TEXT NOT NULL,
                task_version INTEGER NOT NULL, followup_version INTEGER NOT NULL, progress_sequence INTEGER NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending','running','applied','failed','stale')),
                attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 3), run_id TEXT, input_json TEXT, request_json TEXT,
                attempts_json TEXT NOT NULL, decision_json TEXT,
                notification_id INTEGER UNIQUE REFERENCES notifications(id) ON DELETE SET NULL,
                retry_at TEXT, error_code TEXT, error_message TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE(task_id,node_id));
            CREATE TABLE assistant_contact_preferences (
                id INTEGER PRIMARY KEY CHECK(id=1), window_start TEXT NOT NULL, window_end TEXT NOT NULL,
                version INTEGER NOT NULL CHECK(version>0), updated_at TEXT NOT NULL);
            CREATE TABLE assistant_input_links (
                input_message_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                notification_id INTEGER REFERENCES notifications(id) ON DELETE SET NULL, created_at TEXT NOT NULL);
            CREATE INDEX idx_reminders_due ON task_reminders(status,next_fire_at);
            CREATE INDEX idx_reminders_task ON task_reminders(task_id);
            CREATE INDEX idx_occurrences_task ON reminder_occurrences(task_id,processed_at);
            CREATE INDEX idx_members_task ON notification_members(task_id);
            CREATE INDEX idx_notifications_read ON notifications(read_at,id);
            CREATE INDEX idx_assistant_requests_session_status_updated ON assistant_requests(session_id,status,updated_at DESC,id ASC);
            CREATE INDEX idx_assistant_operations_session_run_created ON assistant_operations(session_id,run_id,created_at,operation_key);
            CREATE INDEX idx_assistant_result_sets_session_created ON assistant_result_sets(session_id,created_at,id);
            CREATE INDEX idx_followups_due ON task_followups(status,next_check_at);
            CREATE INDEX idx_followup_checks_state ON followup_checks(state,retry_at,scheduled_at);
            INSERT INTO personal_tasks VALUES('legacy-task','历史事务','原始说明','pending','date','2030-01-10',
                '2030-01-01T00:00:00Z','2030-01-02T00:00:00Z',NULL,4,
                '{"kind":"task","event_time":null,"scheduled_time":null,"time_text":"","related_task_id":null}');
            INSERT INTO task_followups VALUES('legacy-task','stopped','user_stopped','旧约定',
                '{"kind":"web_input","recorded_at":"2030-01-01T00:00:00Z","input_message_id":"old-input","task_version":4}',
                'none','[]',NULL,NULL,NULL,2,4,'2030-01-01T00:00:00Z','2030-01-02T00:00:00Z');
            INSERT INTO notifications(id,kind,created_at,read_at,title,body)
                VALUES(77,'recovery_summary','2030-01-01T00:00:00Z',NULL,'历史通知','正文');
            INSERT INTO notification_members VALUES(77,'legacy-task','历史事务',0,0);
            INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at,error)
                VALUES(77,'browser','claim-old','accepted','2030-01-01T00:00:00Z','2030-01-01T00:00:01Z',NULL);
            INSERT INTO assistant_operations VALUES('receipt-old','session','web',NULL,NULL,'followups.stop','hash',
                'request-old','{"ok":true}','2030-01-01T00:00:00Z');
            INSERT INTO assistant_contact_preferences VALUES(1,'09:00','20:00',1,'2030-01-01T00:00:00Z');
            PRAGMA user_version=5;
        """)


@pytest.mark.asyncio
async def test_v6_migration_preserves_stopped_state_notifications_and_receipts(tmp_path):
    path = tmp_path / "proactive-v5.sqlite3"
    _create_v5_database(path)
    tasks = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    with sqlite3.connect(path) as connection:
        old_columns = {row[1] for row in connection.execute("PRAGMA table_info(task_followups)")}
        assert not {"mode", "discovery_basis", "next_action_reason", "review_basis", "review_count"} & old_columns
    prepare_upgrade(path)
    await tasks.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 13
        columns = {row[1] for row in connection.execute("PRAGMA table_info(attentions)")}
        assert {"mode", "discovery_basis", "next_action_reason", "review_basis", "review_count"} <= columns
        row = connection.execute("SELECT status,stop_reason,waiting,checkpoints_json,mode,discovery_basis,review_count FROM attentions WHERE task_id='legacy-task'").fetchone()
        assert row == ("stopped", "user_stopped", "none", "[]", "explicit", None, 0)
        assert connection.execute("SELECT id,title,body FROM notifications WHERE id=77").fetchone() == (77, "历史通知", "正文")
        assert connection.execute("SELECT notification_id,channel,claim_id,status FROM notification_deliveries WHERE notification_id=77").fetchone() == (77, "browser", "claim-old", "accepted")
        assert connection.execute("SELECT operation_key,request_id,result_json FROM assistant_operations WHERE operation_key='receipt-old'").fetchone() == ("receipt-old", "request-old", '{"ok":true}')
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    migrated_task = await PersonalTaskService(tasks, timezone=ZoneInfo("UTC")).get("legacy-task")
    assert migrated_task.task.title == "历史事务"
    assert migrated_task.task.version == 4


@pytest.mark.asyncio
async def test_v6_migration_rolls_back_all_ddl_on_failure(tmp_path):
    path = tmp_path / "proactive-v5-bad.sqlite3"
    _create_v5_database(path)
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE task_followups ADD COLUMN next_action_reason TEXT")

    prepare_upgrade(path)
    with pytest.raises(PersonalTaskStorageError):
        await repository.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 5
        columns = {row[1] for row in connection.execute("PRAGMA table_info(task_followups)")}
        assert "mode" not in columns
        assert "discovery_basis" not in columns
        assert "next_action_reason" in columns
    readable = await PersonalTaskService(repository, timezone=ZoneInfo("UTC")).get("legacy-task")
    assert readable.task.title == "历史事务"


@pytest.mark.asyncio
async def test_v6_migration_preserves_and_recovers_frozen_v1_checks(tmp_path):
    path = tmp_path / "proactive-v5-frozen.sqlite3"
    timezone = ZoneInfo("UTC")
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    _create_v5_database(path)
    running_input = _v1_check_input("check-running", "legacy-task")
    retry_input = _v1_check_input("check-retrying", "retry-task")
    checkpoint_json = json.dumps([{
        "id": "progress-legacy-task", "kind": "progress", "at": "2030-01-02T09:59:00+00:00",
        "purpose": "确认进展", "basis_ref": "task", "explicit_time": False,
    }], ensure_ascii=False)
    retry_checkpoint_json = checkpoint_json.replace("progress-legacy-task", "progress-retry-task")
    with sqlite3.connect(path) as connection:
        connection.execute("""UPDATE task_followups SET status='active',stop_reason=NULL,agreement='旧约定',
            waiting='checkpoint',checkpoints_json=?,next_check_at='2030-01-02T09:59:00Z' WHERE task_id='legacy-task'""",
            (checkpoint_json,))
        connection.execute("INSERT INTO personal_tasks VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            "retry-task", "重试事务", "原始说明", "pending", "date", "2030-01-10",
            "2030-01-01T00:00:00Z", "2030-01-02T00:00:00Z", None, 4,
            '{"kind":"task","event_time":null,"scheduled_time":null,"time_text":"","related_task_id":null}',
        ))
        connection.execute("INSERT INTO task_followups VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            "retry-task", "active", None, "旧约定",
            '{"kind":"web_input","recorded_at":"2030-01-02T10:00:00Z","input_message_id":"old-input","task_version":4}',
            "checkpoint", retry_checkpoint_json, "2030-01-02T09:59:00Z", None, None, 0, 4,
            "2030-01-01T00:00:00Z", "2030-01-02T00:00:00Z",
        ))
        for check_id, task_id, input_json, request_json in (
            ("check-running", "legacy-task", running_input, '{"run_id":"followup-check-running-1","model":"old"}'),
            ("check-retrying", "retry-task", retry_input, None),
        ):
            run_id = f"followup-{check_id}-1"
            state = "running" if request_json is not None else "pending"
            persisted_run_id = run_id if request_json is not None else None
            attempts = json.dumps([{
                "attempt": 1, "run_id": run_id, "outcome": "running", "error_code": None,
            }] if request_json is not None else [])
            connection.execute("""INSERT INTO followup_checks(
                id,task_id,node_id,due_node_ids_json,scheduled_at,task_version,followup_version,
                progress_sequence,state,attempt,run_id,input_json,request_json,attempts_json,
                decision_json,notification_id,retry_at,error_code,error_message,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                check_id, task_id, f"progress-{task_id}", json.dumps([f"progress-{task_id}"]),
                "2030-01-02T10:00:00Z", 4, 4, 0, state, 1, persisted_run_id, input_json,
                request_json, attempts, None, None, None, None, None,
                "2030-01-02T10:00:00Z", "2030-01-02T10:00:00Z",
            ))
        connection.execute("PRAGMA user_version=5")

    repository = SqlitePersonalTaskRepository(path, timezone)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=timezone, clock=lambda: now)
    with sqlite3.connect(path) as connection:
        frozen = {row[0]: (row[1], row[2]) for row in connection.execute(
            "SELECT id,input_json,request_json FROM followup_checks")}
    prepare_upgrade(path)
    await repository.initialize()
    await repository.initialize()
    restored = await followups.load_check("check-running")
    assert restored.state.value == "running"
    assert restored.input.schema_version == 1
    assert restored.request == json.loads(frozen["check-running"][1])
    pending_input = await followups.load_check("check-retrying")
    assert pending_input.state.value == "pending"
    assert pending_input.input.schema_version == 1
    assert pending_input.request is None
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 13
        migrated = {row[0]: (row[1], row[2]) for row in connection.execute(
            "SELECT id,input_json,request_json FROM followup_checks")}
    assert migrated["check-running"] == frozen["check-running"]
    assert migrated["check-retrying"] == frozen["check-retrying"]
    assert frozen["check-running"][0] == running_input
    assert frozen["check-retrying"][0] == retry_input

    recoverable = await followups.list_recoverable()
    assert {item.id for item in recoverable} == {"check-running", "check-retrying"}
    await followups.mark_run_completed("check-running", 1, now)
    deferred = FollowupDecision(
        action=FollowupAction.WAIT, reason="稍后再问", evidence_refs=(), message=None,
        node_results=(FollowupNodeDecision(node_id=restored.input.due_checkpoints[0].id,
            outcome=FollowupNodeOutcome.DEFER, reason="稍后再问", next_at=now+timedelta(hours=1)),),
    )
    applied = await followups.apply_check("check-running", deferred, now)
    assert applied.check.state.value == "applied"
    assert applied.check.decision == deferred
    assert applied.check.input.schema_version == 1

    request = {"run_id": pending_input.run_id, "model": "old"}
    bound_retry = await followups.bind_request(pending_input.id, pending_input.attempt, request, now)
    assert hasattr(bound_retry, "state"), bound_retry
    assert bound_retry.state.value == "running"
    await followups.fail_check(pending_input.id, "temporary", "可重试故障", now)
    retried = await followups.prepare_check("retry-task", now + timedelta(seconds=61))
    assert retried.id == pending_input.id
    assert retried.attempt == 2
    assert retried.input.schema_version == 1
