"""后台执行冻结、派发与结果归属的契约测试源码。"""

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from dotclaw.background.models import (
    BackgroundJobSnapshot,
    ExecutionOutcome,
    ExecutionState,
    JobQuery,
    ResultCompletion,
    ResultEnvelope,
    SourceEntry,
    SourceRef,
    StopReason,
)
from dotclaw.background.artifacts import BackgroundArtifactService
from dotclaw.background.schemas import CreateJobInput
from dotclaw.background.service import BackgroundService
from dotclaw.background.coordinator import BackgroundCoordinator
from dotclaw.background.sqlite_repository import SqliteBackgroundRepository
from dotclaw.background.runtime_adapter import BackgroundRuntimeAdapter, RunInspection
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.runtime.application.dto import ConversationMessage, InputSnapshot, RunRequest
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, AgentRun, MessageRole, RunOrigin, RunOriginKind
from dotclaw.runtime.domain.state import AgentRunState, Created
from dotclaw.runtime.domain.scope import ExecutionBinding, RunProfile, RunScope, RunScopeKind


def _request(execution, *, scope=None):
    return RunRequest(
        scope=scope or RunScope(RunScopeKind.BACKGROUND, execution.job_id, execution.id),
        lease_id=f"background:{execution.id}",
        agent_id="background-default",
        user_message=ConversationMessage("input-1", MessageRole.USER, "执行任务", datetime.now(UTC).isoformat()),
        input_snapshot=InputSnapshot((), execution.context_epoch),
        profile=RunProfile(("identity", "tools", "conversation", "run_messages"), "", 20, False),
        projection_session_id=None,
        execution_binding=ExecutionBinding("workspace", "artifacts", ("builtin.files.read_text",), (), True),
        run_id=execution.run_id,
        model_id="chat-model",
        origin=RunOrigin(RunOriginKind.SCHEDULED, execution.id),
    )


async def _claim_immediate(tmp_path, notification_mode="each"):
    tasks = SqlitePersonalTaskRepository(tmp_path / "tasks.sqlite3")
    await tasks.initialize()
    repository = SqliteBackgroundRepository(tasks)
    service = BackgroundService(repository, workspace_root=tmp_path)
    command = CreateJobInput.model_validate({
        "title": "交付说明", "objective": "整理目标材料", "instructions": "读取后给出结论",
        "schedule": {"kind": "immediate"}, "notification_mode": notification_mode,
    })
    receipt = await service.create_job(
        command, SourceRef(SourceEntry.WORKBENCH, "session-1", "run-1", "call-1"), "run-1:call-1",
    )
    now = datetime.now(UTC) + timedelta(seconds=1)
    await repository.enqueue_due_job(receipt.id, now, False)
    execution = await repository.claim_execution(receipt.id, now)
    assert execution is not None
    return tasks, repository, execution


@pytest.mark.asyncio
async def test_claim_freezes_job_and_rejects_wrong_scope_request(tmp_path):
    _, repository, execution = await _claim_immediate(tmp_path)
    assert execution.job_snapshot is not None
    assert execution.job_snapshot.job.id == execution.job_id
    assert execution.job_snapshot.job.context_epoch == execution.context_epoch
    assert execution.request_json is None

    request = _request(execution, scope=RunScope(RunScopeKind.BACKGROUND, "another-job", execution.id))
    request_json = json.dumps(request.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with pytest.raises(ValueError):
        await repository.save_execution_request(execution.id, request_json, hashlib.sha256(request_json.encode()).hexdigest())


@pytest.mark.asyncio
async def test_dispatch_keeps_request_private_and_artifacts_execution_scoped(tmp_path):
    tasks, repository, execution = await _claim_immediate(tmp_path)
    request = _request(execution)
    request_json = json.dumps(request.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    await repository.save_execution_request(execution.id, request_json, hashlib.sha256(request_json.encode()).hexdigest())
    started = datetime.now(UTC)
    await repository.mark_execution_dispatched(execution.id, started, started + timedelta(minutes=5))

    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        connection.execute(
            "INSERT INTO background_artifacts(id,execution_id,relative_path,display_name,mime_type,size_bytes,sha256,created_at) VALUES(?,?,?,?,?,?,?,?)",
            ("artifact-one", execution.id, "result.md", "结果", "text/markdown", 3, "a" * 64, started.isoformat()),
        )
    assert await repository.artifact_exists_for_execution(execution.id, "artifact-one")
    assert not await repository.artifact_exists_for_execution("other-execution", "artifact-one")

    result = ResultEnvelope(ResultCompletion.COMPLETED, "已整理", (), (), (), ("artifact-one",), True)
    settled = await repository.settle_execution(execution.id, ExecutionOutcome.COMPLETED, result, None, None, started, False)
    assert settled.result == result
    detail = await repository.get_execution(execution.id)
    assert detail is not None
    assert detail.result == result
    assert not hasattr(detail, "request_json")
    listed_jobs = await repository.list_jobs(JobQuery())
    assert listed_jobs.items[0].latest_execution is not None
    assert listed_jobs.items[0].latest_execution.id == execution.id
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        notification_id = connection.execute(
            "SELECT id FROM notifications WHERE background_execution_id=?", (execution.id,),
        ).fetchone()[0]
    notification = await tasks.get_notification(notification_id)
    assert notification.members == ()
    assert notification.background_job_id == execution.job_id
    assert notification.background_execution_id == execution.id
    pending = await tasks.list_background_pending(now=notification.deliver_after, limit=10)
    assert [item.id for item in pending] == [notification.id]

    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        assert connection.execute(
            "SELECT count(*) FROM notifications WHERE background_execution_id=?", (execution.id,),
        ).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_silent_execution_keeps_site_notification_out_of_native_queue(tmp_path):
    tasks, repository, execution = await _claim_immediate(tmp_path, notification_mode="silent")
    await repository.settle_execution(
        execution.id, ExecutionOutcome.FAILED, None, "runtime_failed", "执行失败", datetime.now(UTC), False,
    )
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        row = connection.execute(
            "SELECT kind,deliver_after FROM notifications WHERE background_execution_id=?", (execution.id,),
        ).fetchone()
        assert row == ("background", None)
    assert not await tasks.list_native_pending(limit=20)


@pytest.mark.asyncio
async def test_native_attempt_is_retracted_when_contact_window_changes(tmp_path):
    tasks, repository, execution = await _claim_immediate(tmp_path)
    await repository.settle_execution(
        execution.id, ExecutionOutcome.COMPLETED,
        ResultEnvelope(ResultCompletion.COMPLETED, "完成", (), (), (), (), True),
        None, None, datetime.now(UTC), False,
    )
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        notification_id = connection.execute(
            "SELECT id FROM notifications WHERE background_execution_id=?", (execution.id,),
        ).fetchone()[0]
        connection.execute("UPDATE notifications SET deliver_after='2030-01-01T00:00:00.000000Z' WHERE id=?", (notification_id,))
        connection.execute(
            "INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,attempt_count) VALUES(?,'windows','claim-window','attempted','2030-01-01T00:00:00.000000Z',1)",
            (notification_id,),
        )
    deferred = await tasks.defer_native_delivery(
        notification_id, claim_id="claim-window", now=datetime(2030, 1, 1, 3, tzinfo=UTC),
    )
    assert deferred is True
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        assert connection.execute("SELECT deliver_after FROM notifications WHERE id=?", (notification_id,)).fetchone()[0] == "2030-01-01T09:00:00.000000Z"
        assert connection.execute("SELECT 1 FROM notification_deliveries WHERE notification_id=?", (notification_id,)).fetchone() is None


@pytest.mark.asyncio
async def test_waiting_approval_uses_frozen_notification_mode(tmp_path):
    _, repository, execution = await _claim_immediate(tmp_path, notification_mode="silent")
    await repository.record_execution_attention(execution.id, "等待审批", "需要审批", datetime.now(UTC))
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        row = connection.execute(
            "SELECT kind,deliver_after FROM notifications WHERE background_execution_id=?", (execution.id,),
        ).fetchone()
    assert row == ("background", None)


@pytest.mark.asyncio
async def test_execution_cancel_keeps_first_reason_and_timestamp(tmp_path):
    _, repository, execution = await _claim_immediate(tmp_path)
    requested_at = datetime.now(UTC)
    first = await repository.request_execution_cancel(execution.id, StopReason.USER, requested_at)
    second = await repository.request_execution_cancel(execution.id, StopReason.TIMEOUT, requested_at + timedelta(seconds=3))
    assert first.stop_reason is StopReason.USER
    assert second.stop_reason is StopReason.USER
    assert second.cancel_requested_at == requested_at


def test_snapshot_decoder_uses_outer_task_title_and_result_parser_returns_enum():
    assert BackgroundJobSnapshot.from_dict({
        "schema_version": 1,
        "job": {
            "id": "job-1", "version": 1, "created_at": "2030-01-01T00:00:00Z", "updated_at": "2030-01-01T00:00:00Z",
            "title": "任务", "objective": "目标", "instructions": "说明", "expected_output": "", "constraints": [],
            "input_refs": [], "source": {"entry": "web", "session_id": None, "run_id": None, "call_id": None},
            "task_id": None, "schedule": {"kind": "immediate"}, "valid_until": None, "occurrence_ttl_seconds": None,
            "continuity": "independent", "context_epoch": 1, "notification_mode": "each", "lifecycle": "active",
            "next_fire_at": None, "blocked_execution_id": None,
        },
        "task_title": "关联事务",
    }).task_title == "关联事务"
    result = BackgroundRuntimeAdapter.parse_result(
        '{"schema_version":1,"completion":"completed","answer":"完成","completed_items":[],"remaining_items":[],"conclusions":[],"artifact_ids":[],"made_progress":true}'
    )
    assert result.completion is ResultCompletion.COMPLETED


class _CoordinatorRuntime:
    def __init__(self, inspection=None):
        self.inspection = inspection
        self.scheduled = []
        self.abandoned = []

    async def inspect(self, run_id):
        return self.inspection

    async def children(self, run_id):
        return ()

    async def find_run(self, run_id):
        return None

    def build_request(self, execution, latest_failure, previous_progress=None):
        return _request(execution)

    async def prepare(self, request):
        return request.run_id

    def schedule_prepared(self, run_id):
        self.scheduled.append(run_id)

    async def abandon_without_side_effects(self, run_id):
        self.abandoned.append(run_id)


@pytest.mark.asyncio
async def test_tick_never_restarts_dispatched_created_run(tmp_path):
    _, repository, execution = await _claim_immediate(tmp_path)
    request = _request(execution)
    request_json = json.dumps(request.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    await repository.save_execution_request(execution.id, request_json, hashlib.sha256(request_json.encode()).hexdigest())
    now = datetime.now(UTC)
    await repository.mark_execution_dispatched(execution.id, now, now + timedelta(minutes=5))
    run = AgentRun(
        execution.run_id, request.scope, request.agent_id, AgentRunState(Created()), now.isoformat(),
        AgentPolicySnapshot(request.agent_id, "policy-v1", request.model_id, 20), request.user_message.message_id,
        origin=request.origin,
    )
    runtime = _CoordinatorRuntime(RunInspection(run, (), None, (), None, False, 0, False, False))
    service = BackgroundService(repository, workspace_root=tmp_path)
    await BackgroundCoordinator(repository, service, runtime, artifact_service=BackgroundArtifactService(repository, tmp_path), max_concurrent=1, max_run_seconds=30).tick()
    settled = await repository.load_execution_record(execution.id)
    assert runtime.scheduled == []
    assert settled.outcome is ExecutionOutcome.INTERRUPTED


@pytest.mark.asyncio
async def test_tick_caps_recovered_preparing_runs_and_disabled_mode_does_not_start(tmp_path):
    tasks = SqlitePersonalTaskRepository(tmp_path / "tasks.sqlite3")
    await tasks.initialize()
    repository = SqliteBackgroundRepository(tasks)
    service = BackgroundService(repository, workspace_root=tmp_path)
    command = CreateJobInput.model_validate({
        "title": "任务", "objective": "目标", "instructions": "说明", "schedule": {"kind": "immediate"},
    })
    executions = []
    for index in range(2):
        receipt = await service.create_job(
            command, SourceRef(SourceEntry.WORKBENCH, f"session-{index}", f"run-{index}", f"call-{index}"),
            f"run-{index}:call-{index}",
        )
        now = datetime.now(UTC) + timedelta(seconds=1)
        await repository.enqueue_due_job(receipt.id, now, False)
        executions.append(await repository.claim_execution(receipt.id, now))
    runtime = _CoordinatorRuntime()
    artifacts = BackgroundArtifactService(repository, tmp_path)
    coordinator = BackgroundCoordinator(repository, service, runtime, artifact_service=artifacts, max_concurrent=1, max_run_seconds=30)
    await coordinator.tick()
    states = {item.state for item in await repository.list_unsettled_executions()}
    assert len(runtime.scheduled) == 1
    assert ExecutionState.DISPATCHED in states and ExecutionState.PREPARING in states

    next_runtime = _CoordinatorRuntime()
    disabled = BackgroundCoordinator(repository, service, next_runtime, artifact_service=artifacts, max_concurrent=1, max_run_seconds=30, enabled=False)
    await disabled.tick()
    assert next_runtime.scheduled == []


@pytest.mark.asyncio
async def test_cancelling_queued_one_time_execution_finishes_job(tmp_path):
    tasks = SqlitePersonalTaskRepository(tmp_path / "tasks.sqlite3")
    await tasks.initialize()
    repository = SqliteBackgroundRepository(tasks)
    service = BackgroundService(repository, workspace_root=tmp_path)
    command = CreateJobInput.model_validate({
        "title": "任务", "objective": "目标", "instructions": "说明", "schedule": {"kind": "immediate"},
    })
    receipt = await service.create_job(
        command, SourceRef(SourceEntry.WORKBENCH, "session-cancel", "run-cancel", "call-cancel"),
        "run-cancel:call-cancel",
    )
    await repository.enqueue_due_job(receipt.id, datetime.now(UTC) + timedelta(seconds=1), False)
    queued = (await repository.list_unsettled_executions())[0]
    await repository.request_execution_cancel(queued.id, StopReason.USER, datetime.now(UTC))
    assert (await repository.get_job(receipt.id)).lifecycle.value == "finished"


@pytest.mark.asyncio
async def test_expired_schedule_records_one_coalesced_missed_execution(tmp_path):
    tasks = SqlitePersonalTaskRepository(tmp_path / "tasks.sqlite3")
    await tasks.initialize()
    repository = SqliteBackgroundRepository(tasks)
    service = BackgroundService(repository, workspace_root=tmp_path)
    now = datetime.now(UTC)
    command = CreateJobInput.model_validate({
        "title": "周期任务", "objective": "目标", "instructions": "说明",
        "schedule": {"kind": "daily", "local_time": "09:00", "timezone": "UTC"},
        "valid_until": (now + timedelta(days=3)).isoformat(),
    })
    receipt = await service.create_job(
        command, SourceRef(SourceEntry.WORKBENCH, "session-expired", "run-expired", "call-expired"),
        "run-expired:call-expired",
    )
    expired_at = now + timedelta(days=5)
    execution = await repository.enqueue_due_job(receipt.id, expired_at, True)
    assert execution is not None
    assert execution.outcome is ExecutionOutcome.EXPIRED
    assert execution.trigger_kind.value == "coalesced"
    assert execution.scheduled_last_at < command.valid_until
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        assert connection.execute(
            "SELECT count(*) FROM background_executions WHERE job_id=?", (receipt.id,),
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT count(*) FROM notifications WHERE background_execution_id=?", (execution.id,),
        ).fetchone()[0] == 1
