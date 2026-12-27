"""恢复必须在任何自动驱动之前，依据两端的事实排除重放。"""

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from zoneinfo import ZoneInfo

import pytest

from dotclaw.bootstrap.storage_lock import acquire_storage
from dotclaw.connectors.store import Store
from dotclaw.operations import backup, restore
from dotclaw.operations.inventory import MaintenanceError, digest
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.models import TaskDeadline
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.runtime.adapters import RunRepositoryAdapter
from dotclaw.runtime.adapters.approval_repository import ApprovalRepositoryAdapter
from dotclaw.runtime.domain.facts import ApprovalRecord, ApprovalStatus, ToolCall
from dotclaw.runtime.domain.tool_recovery import ToolCallKind, ToolCallLedger, ToolCallRecord, ToolCallState
from tests.awareness.test_review_store import reviews as reviews
from tests.operations.test_backup import _create, _stage, _write
from tests.operations.test_web import _linked_work
from tests.trace.helpers import make_run
from tests.trace.test_service import _populate

AT = datetime(2030, 1, 1, tzinfo=UTC)
STAMP = AT.isoformat()


async def test_applied_retry_must_not_become_auto_runnable_again(reviews, installation, tmp_path):
    from tests.awareness.test_decision import _decision
    from tests.awareness.test_review_store import NOW, _complete, parse_awareness_decision

    repository, _, _, store = reviews
    installation = replace(installation, database=repository._db_path)
    check = await store.prepare_next(NOW)
    await store.fail_check(check.id, "transient", "临时错误", NOW, attempt=1)
    staged = _stage(installation, tmp_path)
    now = NOW + timedelta(minutes=2)
    retry = await store.prepare_next(now)
    assert retry.id == check.id and retry.attempt == 2
    await _complete(store, retry)
    decision = parse_awareness_decision(json.dumps(_decision()), retry.input)
    assert (await store.apply_check(retry.id, decision, now, attempt=2)).check.state == "applied"
    with acquire_storage(installation.database) as owner:
        review = restore.review(installation, owner, staged=staged, now=now)
    assert review["status"] == "blocked" and "confirm" not in review
    assert {"kind": "followup", "id": check.id} in review["diff"]["actions"]


async def test_old_event_would_rediscover_a_stopped_attention(current, installation, tmp_path):
    from tests.personal_tasks.test_proactive_attention_discovery import _event

    zone = ZoneInfo(installation.timezone)
    service = PersonalTaskService(current, timezone=zone, clock=lambda: AT)
    event = await _event(service, "已停止关注的事件", TaskDeadline("date", AT.date() - timedelta(days=1)))
    staged = _stage(installation, tmp_path)
    repository = SqliteFollowupRepository(installation.database)
    assert await repository.discover_observations(now=AT, timezone=zone) == (event.task.id,)
    with closing(current._connect()) as db:
        db.execute("""UPDATE attentions SET status='stopped',waiting='none',checkpoints_json='[]',
                      next_check_at=NULL WHERE task_id=?""", (event.task.id,))
    assert not await repository.discover_observations(now=AT, timezone=zone)
    with acquire_storage(installation.database) as owner:
        review = restore.review(installation, owner, staged=staged, now=AT)
    assert "confirm" not in review
    assert {"kind": "event_review", "id": event.task.id} in review["diff"]["actions"]


async def test_startup_overdue_summary_without_any_reminder_is_not_replayed(current, installation, tmp_path):
    zone = ZoneInfo(installation.timezone)
    with closing(current._connect()) as db:
        db.execute("""INSERT INTO personal_tasks(id,title,description,status,deadline_kind,deadline_value,
                      created_at,updated_at,version) VALUES('expired','截止','','pending','datetime',?,?,?,1)""",
                   (STAMP, STAMP, STAMP))
    await current.process_due(now=AT - timedelta(minutes=1), timezone=zone, startup=True)
    staged = _stage(installation, tmp_path)
    now = AT + timedelta(minutes=1)
    await current.process_due(now=now, timezone=zone, startup=True)
    with closing(current._connect()) as db:
        key = db.execute("SELECT id FROM notifications WHERE kind='recovery_summary'").fetchone()[0]
        db.execute("""INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at)
                      VALUES(?,'windows','once','accepted',?,?)""", (key, STAMP, STAMP))
    with acquire_storage(installation.database) as owner:
        review = restore.review(installation, owner, staged=staged, now=now)
    assert "confirm" not in review
    assert review["diff"]["actions"] == [{"kind": "overdue_summary", "id": "expired"}]


@pytest.mark.parametrize("no_vector", [False, True])
def test_pre_fragment_copy_must_not_restart_processed_history(current, installation, tmp_path, no_vector):
    if no_vector:
        (installation.root / "model_router_config.yaml").write_text(
            "providers: {demo: {driver: openai_chat_completions}}\n"
            "models: {chat: {provider: demo, tokenizer_encoding: cl100k_base, context_window: 64000}}\n"
            "purposes: {chat: {priority: [{model: chat}]}, embedding: {priority: []}}\n", encoding="utf-8")
    with closing(current._connect()) as db:
        db.execute("""INSERT INTO assistant_episodes(id,assistant_id,title,title_kind,started_at,revision)
                      VALUES('ep','personal','样本','fallback',?,1)""", (STAMP,))
        db.execute("""INSERT INTO assistant_turns(id,assistant_id,episode_id,client_request_id,request_hash,
                      user_message_id,run_id,user_text,accepted_at,finished_at,phase,outcome,raw_revision,
                      tokenizer_encoding,fragment_state,context_manifest_json)
                      VALUES('turn','personal','ep','request','hash','input','turn-run','请求',?,?,
                             'ended','completed',1,'test','pending','{}')""", (STAMP, STAMP))
    staged = _stage(installation, tmp_path)
    with closing(current._connect()) as db:
        db.execute("UPDATE assistant_turns SET fragment_state='ready'")
    with acquire_storage(installation.database) as owner:
        review = restore.review(installation, owner, staged=staged)
    expected = [{"kind": "raw_turn", "id": "turn"}]
    if not no_vector:
        # 无路由凭据时，还无法排除首次分片后再次付费检索。
        expected.append({"kind": "history_search", "id": "turn", "outcome": "unknown"})
    assert "confirm" not in review and review["diff"]["actions"] == expected


@pytest.mark.parametrize("state", ["read", "missing", "unknown"])
def test_unread_notification_requires_current_delivery_evidence(current, installation, tmp_path, state):
    _write(current, 1)
    staged = _stage(installation, tmp_path)
    with closing(current._connect()) as db:
        if state == "read":
            db.execute("UPDATE notifications SET read_at=created_at")
        elif state == "missing":
            db.execute("DELETE FROM notifications")
        else:
            db.execute("""INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at)
                          VALUES(1,'windows','attempt','attempted',?)""", (STAMP,))
    with acquire_storage(installation.database) as owner:
        result = restore.review(installation, owner, staged=staged)
        assert result["status"] == "blocked" and "confirm" not in result
        assert {"kind": "delivery", "id": 1} in result["diff"]["actions"]
        with pytest.raises(MaintenanceError, match="review_required"):
            restore.switch(installation, owner, "force", staged=staged)


def test_future_action_requires_same_definition_and_current_grant(current, installation, tmp_path):
    with closing(current._connect()) as db:
        _linked_work(db)
        db.execute("UPDATE awareness_sources SET status='stopped',next_due=NULL")
        db.execute("UPDATE background_jobs SET lifecycle='active',next_fire_at='2031-01-01T00:00:00Z'")
    staged = _stage(installation, tmp_path)
    with acquire_storage(installation.database) as owner:
        report = restore.review(installation, owner, staged=staged, now=AT)
        assert report["status"] == "ready" and report["diff"]["schedules"][0]["kind"] == "job"
        with closing(current._connect()) as db:
            db.execute("UPDATE background_jobs SET instructions='已变更的指令',version=2")
        report = restore.review(installation, owner, staged=staged, now=AT)
        assert report["status"] == "blocked" and report["diff"]["actions"][0]["kind"] == "job"
        assert "已变更" not in str(report)


def test_old_confirmation_cannot_replace_a_completed_request(current, installation, tmp_path):
    with closing(current._connect()) as db:
        db.execute("""INSERT INTO assistant_requests(id,assistant_id,kind,summary,status,payload_json,
                       source_refs_json,version,created_at,updated_at) VALUES
                       ('draft','personal','create_task','私有内容','awaiting_confirmation','{}','[]',1,?,?)""",
                   (STAMP, STAMP))
    staged = _stage(installation, tmp_path)
    with acquire_storage(installation.database) as owner:
        assert restore.review(installation, owner, staged=staged)["status"] == "ready"
        with closing(current._connect()) as db:
            db.execute("UPDATE assistant_requests SET status='resolved',version=2")
            db.execute("UPDATE calendar_preferences SET version=version+1")
            db.execute("""INSERT INTO assistant_operations(operation_key,assistant_id,tool_name,arguments_hash,
                           request_id,result_json,created_at,origin) VALUES
                           ('op','personal','calendar','hash','draft','{}',?,'web')""", (STAMP,))
        report = restore.review(installation, owner, staged=staged)
        assert report["status"] == "blocked" and "私有内容" not in str(report)
        assert report["diff"]["actions"] == [{"kind": "request", "id": "draft"}]
        assert report["diff"]["new_records"] == {"calendar": ["1"], "request": ["draft"], "operation": ["op"]}


def test_skill_roots_cannot_capture_authorization_files(current, installation, tmp_path):
    protected = Store(installation.database).root
    protected.mkdir(parents=True)
    token = protected / "sample.bin"
    token.write_bytes(b"synthetic")
    for root in (protected, protected.parent):
        with pytest.raises(MaintenanceError, match="overlapping_roots"):
            _create(replace(installation, skills=(root,)), tmp_path / "saved")
        assert token.read_bytes() == b"synthetic" and not (tmp_path / "saved").exists()


def test_connector_credential_replacement_invalidates_review_without_copying_secrets(current, installation, tmp_path):
    path = Store(installation.database).root / "example.bin"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"private-grant")
    staged = _stage(installation, tmp_path)
    assert not any(p.suffix == ".bin" for p in staged.rglob("*"))
    with acquire_storage(installation.database) as owner:
        report = restore.review(installation, owner, staged=staged)
        path.unlink()
        with pytest.raises(MaintenanceError, match="binding_changed"):
            restore.switch(installation, owner, report["confirm"], staged=staged)


def test_pending_turn_and_queued_job_already_completed_in_live_database(current, installation, tmp_path):
    with closing(current._connect()) as db:
        _linked_work(db)
        db.execute("UPDATE awareness_sources SET status='stopped',next_due=NULL")
        db.execute("UPDATE background_executions SET state='queued',settled_at=NULL,outcome=NULL")
        db.execute("""INSERT INTO assistant_episodes(id,assistant_id,title,title_kind,started_at,revision)
                      VALUES('ep','assistant','样本','fallback',?,1)""", (STAMP,))
        db.execute("""INSERT INTO assistant_turns(id,assistant_id,episode_id,client_request_id,request_hash,
                      user_message_id,run_id,user_text,accepted_at,phase,raw_revision,tokenizer_encoding,
                      fragment_state,frozen_request_json,context_manifest_json)
                      VALUES('turn','assistant','ep','request','hash','input','turn-run','请求',?,
                             'preparing',1,'test','pending','{}','{}')""", (STAMP,))
    staged = _stage(installation, tmp_path)
    with closing(current._connect()) as db:
        db.execute("UPDATE background_executions SET state='settled',settled_at=?,outcome='completed'", (STAMP,))
        db.execute("""UPDATE assistant_turns SET phase='ended',frozen_request_json=NULL,
                      finished_at=?,outcome='completed'""", (STAMP,))
    before = digest(installation.database)
    with acquire_storage(installation.database) as owner:
        report = restore.review(installation, owner, staged=staged)
        assert report["status"] == "blocked" and "confirm" not in report
        assert {r["kind"] for r in report["diff"]["actions"]} == {"turn", "execution"}
        assert report["diff"]["new_records"]["turn"] == ["turn-run"]
        assert report["diff"]["new_records"]["execution"] == ["execution"]
        with pytest.raises(MaintenanceError, match="review_required"):
            restore.switch(installation, owner, "force", staged=staged)
    assert digest(installation.database) == before


@pytest.mark.parametrize("component", ["context", "conversation", "usage"])
async def test_source_corruption_rejected_before_publication(current, installation, tmp_path, component):
    import sqlite3
    from dotclaw.operations.usage import UsageLedger

    repo = RunRepositoryAdapter(installation.runtime)
    await _populate(repo)
    if component == "context":
        path = installation.runtime / "runs/run-1/messages.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["context_versions"] = [{"version": 3}]
        path.write_text(json.dumps(data), encoding="utf-8")
    elif component == "conversation":
        path = installation.runtime / "sess-1/conversation.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text('{"messages":{}}', encoding="utf-8")
    else:
        UsageLedger(installation.database, tmp_path / "prices").close()
        with closing(sqlite3.connect(installation.usage)) as db:
            db.execute("ALTER TABLE attempts DROP COLUMN missing_reason")
    with pytest.raises(MaintenanceError, match="invalid_dataset|usage_schema"):
        _create(installation, tmp_path / "bad")
    assert not (tmp_path / "bad").exists() and not backup.last_verified(installation)


@pytest.mark.parametrize("outcome", ["unknown", "done"])
async def test_memory_submission_is_compared_even_after_terminal_run(current, installation, tmp_path, outcome):
    repository = RunRepositoryAdapter(installation.runtime)
    await _populate(repository)

    async def mark(status):
        await repository.save_run(replace(make_run(), memory={
            "session": "sess-1", "target": {"client_id": "offline"},
            "delivery": [{"request_id": "request-1", "mode": "remember", "status": status}],
        }))

    await mark("pending" if outcome == "done" else "done")
    staged = _stage(installation, tmp_path)
    await mark(outcome)
    with acquire_storage(installation.database) as owner:
        report = restore.review(installation, owner, staged=staged)
        assert report["status"] == "blocked" and "memory_delivery" in report["diff"]["risks"]
        assert report["diff"]["new_records"]["memory"] == ["request-1"]
        assert report["diff"]["changed_runs"] == ["run-1"]


async def test_unknown_tool_result_and_unconsumed_approval_are_preserved(current, installation, tmp_path):
    repo = RunRepositoryAdapter(installation.runtime)
    await _populate(repo)
    run = make_run()
    call = ToolCallRecord(run.run_id, ToolCall("tool-1", "synthetic", {}), "msg-llm", 0,
                          ToolCallKind.ORDINARY, ToolCallState.WAITING_APPROVAL, approval_id="pending")
    await repo.save_tool_ledger(ToolCallLedger(run.scope, run.run_id, 1, (call,)), expected_revision=0)
    with pytest.raises(MaintenanceError, match="approval_reference"):
        _create(installation, tmp_path / "invalid")
    approvals = ApprovalRepositoryAdapter(installation.runtime)
    await approvals.create(ApprovalRecord("pending", run.run_id, run.scope, ApprovalStatus.PENDING,
                                          STAMP, call_id="tool-1"))
    staged = _stage(installation, tmp_path)
    await approvals.consume("pending")
    unknown = replace(call, state=ToolCallState.UNCERTAIN, uncertainty_reason="无法核验外部回执")
    await repo.save_tool_ledger(ToolCallLedger(run.scope, run.run_id, 2, (unknown,)), expected_revision=1)
    with acquire_storage(installation.database) as owner:
        report = restore.review(installation, owner, staged=staged)
    assert {"pending_approval", "tool_effect_unknown"} <= set(report["diff"]["risks"])
    assert report["diff"]["new_records"]["tool"] == ["run-1:tool-1"]
    assert report["diff"]["new_records"]["approval"] == ["pending"]
    assert "confirm" not in report


def test_registered_artifact_requires_correct_bytes_in_its_execution(current, installation, tmp_path):
    artifact = installation.jobs / "job/executions/execution/artifacts/docs/file.md"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"original")
    with closing(current._connect()) as db:
        _linked_work(db)
        db.execute("""INSERT INTO background_artifacts VALUES(
                      'file','execution','docs/file.md','file.md','text/markdown',8,?,?)""",
                   (digest(artifact), STAMP))
    result = _create(installation, tmp_path / "good")
    key = "jobs/job/executions/execution/artifacts/docs/file.md"
    assert result["members"][key]["sha256"] == digest(artifact)
    artifact.write_bytes(b"changed!")
    with pytest.raises(MaintenanceError, match="artifact_missing"):
        _create(installation, tmp_path / "different")
    artifact.unlink()
    with pytest.raises(MaintenanceError, match="artifact_missing"):
        _create(installation, tmp_path / "missing")
    assert backup.verify(tmp_path / "good") == result
