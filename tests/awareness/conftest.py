"""在临时库沿用 PA4、PA7 写路径，生成迁移前后均可核对的历史。"""

from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from tests.upgrade_support import prepare_upgrade
from zoneinfo import ZoneInfo

import pytest

from dotclaw.background.models import (
    ControlReceipt, ControlRequest, ExecutionOutcome, ResultCompletion, ResultEnvelope, SourceEntry, SourceRef,
)
from dotclaw.background.schemas import CreateJobInput
from dotclaw.background.service import BackgroundService
from dotclaw.background.sqlite_repository import SqliteBackgroundRepository
from dotclaw.personal_tasks.followup_models import (
    FollowupCheck, FollowupCheckpointInput, FollowupFeedbackInput, FollowupNextContact, FollowupNodeKind,
    FollowupReportKind, FollowupSetInput, FollowupSource, FollowupSourceKind, FollowupStopInput,
)
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.models import PersonalTaskKind, TaskDeadline, TaskPlanning
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from tests.background.test_execution_contract import _request
from tests.personal_tasks.test_proactive_attention_checks import _run_check
from tests.personal_tasks.test_proactive_attention_migration import _create_v5_database, _v1_check_input


NOW = datetime(2030, 1, 2, 10, tzinfo=UTC)
ZONE = ZoneInfo("Asia/Shanghai")


async def populate_tasks(path: Path, repository: SqlitePersonalTaskRepository):
    tasks = PersonalTaskService(repository, timezone=ZONE, clock=lambda: NOW)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZONE, clock=lambda: NOW)
    source = FollowupSource(FollowupSourceKind.WEB_INPUT, NOW, input_message_id="input-a")
    ids = {}
    for key in ("feedback", "stop", "deleted", "failed", "running"):
        task = (await tasks.create(
            title="核对录用结果", deadline=TaskDeadline("date", date(2030, 1, 10)),
            reminders=({"kind": "at", "at": "2030-01-07T10:00:00Z"},) if key == "stop" else (),
        )).task
        await followups.set(FollowupSetInput(
            task_id=task.id, expected_task_version=task.version, expected_followup_version=None,
            agreement="关注录用进度", source_quote="请跟进",
            first_checkpoint=FollowupCheckpointInput(kind=FollowupNodeKind.PROGRESS,
                at=NOW - timedelta(minutes=1), purpose="检查进展", explicit_time=False),
        ), source, f"set-{key}")
        check = await followups.prepare_check(task.id, NOW)
        assert isinstance(check, FollowupCheck) and check.input is not None
        assert check.input.schema_version == 2 and check.input.timezone == ZONE.key
        if key in ("failed", "running"):
            request = {"run_id": check.run_id, "prompt": "冻结的录用进度"}
            await followups.bind_request(check.id, check.attempt, request, NOW)
            assert (await followups.load_check(check.id)).request == request
            if key == "failed":
                await followups.fail_check(check.id, "transient", "稍后重试", NOW)
                retry_at = (await followups.load_check(check.id)).retry_at
                assert retry_at is not None and retry_at > NOW
            continue

        applied = await _run_check(followups, check, NOW, contact=True)
        notification = applied.notification_id
        assert notification is not None
        ids[key] = notification
        current = (await followups.get(task.id)).arrangement
        assert current is not None
        if key == "feedback":
            contact = datetime(2030, 1, 4, 14, tzinfo=ZONE)
            changed = await followups.record_feedback(FollowupFeedbackInput(
                task_id=task.id, expected_task_version=task.version, expected_followup_version=current.version,
                report=FollowupReportKind.UPDATED, source_quote="还在等，后天下午两点问我",
                summary="等待录用", contact_after=NOW + timedelta(days=1),
                next_contact=FollowupNextContact(at=contact, purpose="明确询问结果"),
            ), source, "feedback")
            assert changed.progress is not None and changed.arrangement is not None
            assert changed.task.deadline == "2030-01-10" and changed.progress.sequence == 1
            nodes = {node.kind: node for node in changed.arrangement.checkpoints}
            assert nodes[FollowupNodeKind.USER_TIME].at == contact.astimezone(UTC)
            assert FollowupNodeKind.REVIEW in nodes and FollowupNodeKind.DEADLINE_RESULT in nodes
        elif key == "stop":
            stopped = await followups.stop(FollowupStopInput(
                task_id=task.id, expected_task_version=task.version,
                expected_followup_version=current.version, source_quote="停止跟进",
            ), source, "stop")
            assert stopped.arrangement is not None and stopped.arrangement.status.value == "stopped"
            with sqlite3.connect(path) as db:
                assert db.execute("SELECT count(*) FROM task_reminders WHERE task_id=?", (task.id,)).fetchone() == (1,)
        else:
            await repository.bind_input_link("old-reply", "personal", notification, now=NOW)
            delivery = await repository.claim_notification_delivery(
                notification, channel="browser", claim_id="old-delivery", now=NOW)
            assert delivery is not None
            await repository.report_notification_delivery(
                notification, claim_id="old-delivery", status="accepted", error=None, now=NOW)
            await repository.mark_notification_read(notification, now=NOW)
            ids["delete_task"] = task.id

    event = await tasks.create(title="面试", planning=TaskPlanning(
        PersonalTaskKind.EVENT, event_time=TaskDeadline("date", date(2030, 1, 1))))
    assert await followups.discover_observations(NOW) == (event.task.id,)
    assert await followups.discover_observations(NOW) == ()
    observed = await followups.prepare_check(event.task.id, NOW)
    assert isinstance(observed, FollowupCheck)
    silent = await _run_check(followups, observed, NOW)
    assert silent.check.state.value == "applied" and silent.notification_id is None
    return ids


async def populate_jobs(repository: SqlitePersonalTaskRepository, root: Path):
    jobs = SqliteBackgroundRepository(repository)
    service = BackgroundService(jobs, workspace_root=root)
    command = CreateJobInput.model_validate({
        "title": "核对录用结果", "objective": "整理材料", "instructions": "检查变更",
        "schedule": {"kind": "daily", "local_time": "10:00", "timezone": "UTC"},
        "notification_mode": "each",
    })
    source = SourceRef(SourceEntry.WORKBENCH, "session", "run", "call")
    job = await service.create_job(command, source, "run:call")
    assert await service.create_job(command, source, "run:call") == job
    other = await service.create_job(command, SourceRef(SourceEntry.WORKBENCH, "session", "run", "other"), "run:other")
    assert job.id != other.id
    assert job.next_fire_at is not None
    executions = []
    for day in range(2):
        now = job.next_fire_at + timedelta(days=day)
        await jobs.enqueue_due_job(job.id, now, False)
        execution = await jobs.claim_execution(job.id, now)
        assert execution is not None
        executions.append(execution.id)
        wrong = _request(execution, scope=RunScope(RunScopeKind.BACKGROUND, other.id, execution.id))
        invalid = json.dumps(wrong.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with pytest.raises(ValueError, match="归属不一致"):
            await jobs.save_execution_request(execution.id, invalid, sha256(invalid.encode()).hexdigest())
        encoded = json.dumps(_request(execution).to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        await jobs.save_execution_request(execution.id, encoded, sha256(encoded.encode()).hexdigest())
        await jobs.mark_execution_dispatched(execution.id, now, now + timedelta(minutes=5))
        if day == 0:
            for index in (1, 2):
                key = f"approval-{index}"
                await jobs.record_execution_attention(execution.id, "等待审批", key, now, event_key=key)
                request = ControlRequest(ControlReceipt(f"control-{index}", execution.id, "pending"),
                    execution.run_id, "approval", key, f"version-{index}", True, sha256(key.encode()).hexdigest(), now)
                await jobs.submit_control(request)
                assert await jobs.update_control(request, "claimed")
                active = await jobs.active_control(execution.id)
                assert active is not None
                assert await jobs.update_control(active, "applied")
                assert (await jobs.submit_control(request)).status == "applied"
        result = ResultEnvelope(ResultCompletion.COMPLETED, "核对完成", (), (), (), (), True)
        settled = await jobs.settle_execution(execution.id, ExecutionOutcome.COMPLETED, result, None, None, now, False)
        assert settled.result == result
    assert executions[0] != executions[1]
    return job.id, other.id, tuple(executions)


def snapshot(path: Path):
    """按稳定顺序保留原行和请求摘要，重开与升级后比较公共列。"""
    with sqlite3.connect(path) as db:
        rows = {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in (
            "personal_tasks", "task_progress", "notification_members", "notification_deliveries",
            "assistant_input_links", "background_executions", "background_control_requests",
        )}
        rows["notifications"] = db.execute("""SELECT id,kind,occurrence_id,followup_check_id,contact_keys_json,
            superseded_at,created_at,read_at,title,body,background_execution_id,deliver_after,background_event_key
            FROM notifications ORDER BY id""").fetchall()
        rows["checks"] = db.execute("""SELECT id,task_id,state,attempt,run_id,input_json,attempts_json,
            decision_json,notification_id,retry_at,error_code FROM followup_checks ORDER BY id""").fetchall()
        rows["requests"] = [(key, sha256(raw.encode()).hexdigest()) for key, raw in db.execute(
            "SELECT id,request_json FROM followup_checks WHERE request_json IS NOT NULL ORDER BY id")]
        return rows


@pytest.fixture
async def v10_history(tmp_path):
    path = tmp_path / "history.sqlite3"
    _create_v5_database(path)
    frozen = _v1_check_input("legacy-check", "legacy-task")
    with sqlite3.connect(path) as db:
        db.execute("""INSERT INTO followup_checks(
            id,task_id,node_id,due_node_ids_json,scheduled_at,task_version,followup_version,
            progress_sequence,state,attempt,input_json,attempts_json,created_at,updated_at)
            VALUES('legacy-check','legacy-task','progress-legacy-task','["progress-legacy-task"]',
            ?,4,4,0,'stale',1,?,'[]',?,?)""", (NOW.isoformat(), frozen, NOW.isoformat(), NOW.isoformat()))
    repository = SqlitePersonalTaskRepository(path, ZONE)
    repository._initialize_to_v10_sync()
    # 先走真实 PA4 服务生成合法快照，再按旧列投影到真实 v10 表，保留 v10 的外键动作。
    seed = tmp_path / "seed" / "pa4.sqlite3"
    current = SqlitePersonalTaskRepository(seed, ZONE)
    await current.initialize(new_standalone=True)
    ids = await populate_tasks(seed, current)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("ATTACH DATABASE ? AS seed", (str(seed),))
        db.execute("BEGIN")
        db.execute("PRAGMA defer_foreign_keys=ON")
        for table in ("personal_tasks", "task_reminders", "task_progress", "task_followups", "followup_checks",
                      "notifications", "notification_members", "notification_deliveries", "assistant_input_links"):
            source = "attentions" if table == "task_followups" else table
            columns = ",".join(row[1] for row in db.execute(f"PRAGMA main.table_info({table})"))
            db.execute(f"INSERT INTO main.{table}({columns}) SELECT {columns} FROM seed.{source}")
        db.commit()
        # 与 v10 的版本条件删除完全相同，不能用 UPDATE 通知模拟合法空引用。
        assert db.execute("DELETE FROM personal_tasks WHERE id=? AND version=?", (ids["delete_task"], 1)).rowcount == 1
        assert db.execute("SELECT followup_check_id,body FROM notifications WHERE id=?",
                          (ids["deleted"],)).fetchone() == (None, "结果怎么样？")
    await PersonalTaskService(current, timezone=ZONE, clock=lambda: NOW).delete(ids["delete_task"], expected_version=1)
    detached = await current.get_notification(ids["deleted"])
    assert detached.followup_check_id is not None and not detached.members
    jobs = await populate_jobs(repository, tmp_path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (10,)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert set(db.execute("SELECT mode,status FROM task_followups")) >= {
            ("explicit", "active"), ("explicit", "stopped"), ("observed", "active")}
        assert db.execute("SELECT input_json FROM followup_checks WHERE id='legacy-check'").fetchone() == (frozen,)
    prepare_upgrade(path)
    return path, ids, jobs
