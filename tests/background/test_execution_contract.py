"""后台执行冻结、派发与结果归属的契约测试源码。"""

import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from dotclaw.background.models import (
    BackgroundJobSnapshot,
    ExecutionOutcome,
    ExecutionState,
    JobQuery,
    ResultCompletion,
    ResultEnvelope,
    BackgroundArtifact,
    SourceEntry,
    SourceRef,
    StopReason,
    InputRef,
    InputRefKind,
)
from dotclaw.background.artifacts import BackgroundArtifactService
from dotclaw.background.schemas import CreateJobInput
from dotclaw.background.service import BackgroundService
from dotclaw.background.coordinator import BackgroundCoordinator
from dotclaw.background.sqlite_repository import SqliteBackgroundRepository
from dotclaw.background.runtime_adapter import BackgroundRuntimeAdapter, RunInspection
from dotclaw.background.prompt import build_background_prompt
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
async def test_partial_execution_notification_title_says_partial(tmp_path):
    tasks, repository, execution = await _claim_immediate(tmp_path)
    await repository.settle_execution(
        execution.id, ExecutionOutcome.PARTIAL,
        ResultEnvelope(ResultCompletion.PARTIAL, "完成一部分", (), ("剩余工作",), (), (), True),
        None, None, datetime.now(UTC), False,
    )
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as connection:
        row = connection.execute(
            "SELECT title FROM notifications WHERE background_execution_id=?", (execution.id,),
        ).fetchone()
    assert row[0].startswith("后台任务部分完成：")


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
    await repository.record_execution_attention(execution.id, "等待审批", "需要审批", datetime.now(UTC), event_key="approval:one")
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
    inspect_tree = BackgroundRuntimeAdapter.inspect_tree
    control_state = BackgroundRuntimeAdapter.control_state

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

    def build_request(self, execution, latest_failure, previous_progress=None, artifact_locations=()):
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
async def test_cleanup_failure_evidence_blocks_job_but_does_not_count_as_active(tmp_path):
    _, repository, execution = await _claim_immediate(tmp_path)
    now = datetime.now(UTC)
    request = _request(execution)
    run = AgentRun(
        execution.run_id, request.scope, request.agent_id, AgentRunState(Created()), now.isoformat(),
        AgentPolicySnapshot(request.agent_id, "policy-v1", request.model_id, 20), request.user_message.message_id,
        origin=request.origin,
    )
    inspection = RunInspection(run, (), None, (), None, False, 1, False, False, 0)
    runtime = _CoordinatorRuntime(inspection)
    coordinator = BackgroundCoordinator(
        repository, BackgroundService(repository, workspace_root=tmp_path), runtime,
        artifact_service=BackgroundArtifactService(repository, tmp_path), max_concurrent=1, max_run_seconds=30,
    )
    assert not await coordinator._tree_active(execution.run_id)
    assert coordinator._tree_blocked((inspection,))


@pytest.mark.asyncio
async def test_background_prompt_requires_string_arrays_and_plain_text_conclusions(tmp_path):
    _, _, execution = await _claim_immediate(tmp_path)
    prompt = build_background_prompt(execution.job_snapshot.job, None, None)
    assert "completed_items、remaining_items、conclusions、artifact_ids 均为字符串数组" in prompt
    assert '每条结论只写纯文本，不要写成对象，例如 "conclusions":["两份记录一致"]' in prompt

    result = json.loads(prompt.rsplit("最终 JSON schema: ", 1)[1])
    result.update(completion="completed", conclusions=["两份记录一致"], made_progress=True)
    assert BackgroundRuntimeAdapter.parse_result(json.dumps(result)).conclusions == ("两份记录一致",)
    for field in ("completed_items", "remaining_items", "conclusions", "artifact_ids"):
        with pytest.raises(ValueError, match=field):
            BackgroundRuntimeAdapter.parse_result(json.dumps({**result, field: [{"text": "两份记录一致"}]}))


@pytest.mark.asyncio
async def test_background_prompt_explains_how_to_request_original_file_approval(tmp_path):
    _, _, execution = await _claim_immediate(tmp_path)
    job = replace(execution.job_snapshot.job, instructions="按资料修改原稿，改写前请我审批")
    prompt = build_background_prompt(job, None, None)
    assert job.instructions in prompt
    assert "本次运行中先用 builtin.files.read_text 读取原稿" in prompt
    assert "不要在同一条模型响应中加载并调用新工具" in prompt
    assert "收到 loaded 或 already_loaded 回执后，直接调用当前已提供定义的工具继续任务" in prompt
    assert "不等待用户再发消息，不用最终答复代替调用" in prompt
    assert "builtin.tools.load 加载 builtin.files.write_text，收到回执且已有定义后直接调用" in prompt
    assert "builtin.files.write_text(path, content) 提交原路径和拟写入的完整内容" in prompt
    assert "系统会自动挂起等待审批，无需查找独立审批工具" in prompt
    assert "不得把自然语言当作批准，不得绕过拒绝" in prompt
    assert "只有收到写入成功回执才能报告修改完成" in prompt


@pytest.mark.parametrize("mode", ["each", "silent"])
@pytest.mark.asyncio
async def test_background_prompt_separates_host_notifications_from_external_delivery(tmp_path, mode):
    _, _, execution = await _claim_immediate(tmp_path, notification_mode=mode)
    job = replace(execution.job_snapshot.job, instructions="完成后通知我，并发邮件给客户")
    prompt = build_background_prompt(job, None, None)
    assert job.instructions in prompt
    assert "站内审批和完成通知由宿主按安排自动处理" in prompt
    assert f"当前模式为 {mode}。" in prompt
    assert "each 按次通知，silent 不推送但保留站内记录" in prompt
    assert "无需为此调用通知工具" in prompt
    assert "不要将站内通知列为未完成工作" in prompt
    assert "不得声称通知已送达" in prompt
    assert "用户明确指定的外部渠道发送任务不在此范围内" in prompt


@pytest.mark.asyncio
async def test_background_prompt_lists_artifact_source_and_keeps_independent_context_clean(tmp_path):
    _, _, execution = await _claim_immediate(tmp_path)
    job = replace(execution.job_snapshot.job, input_refs=(InputRef(InputRefKind.ARTIFACT, "artifact-explicit", None),))
    result = ResultEnvelope(ResultCompletion.COMPLETED, "上轮摘要", (), (), (), ("artifact-previous",), True)
    prompt = build_background_prompt(
        job, None, None, result,
        (("artifact-explicit", "execution-input", "D:/workspace/jobs/input/artifacts/source.md"),
         ("artifact-previous", "execution-previous", "D:/workspace/jobs/old/artifacts/report.md")),
    )
    assert "artifact_id=artifact-explicit" in prompt
    assert "来源执行=execution-previous" in prompt
    assert "D:/workspace/jobs/old/artifacts/report.md" in prompt
    assert "artifact_ids 只填写本次执行中 builtin.background.save_artifact 成功新建并返回的产物 ID" in prompt
    assert "不要列入输入或历史产物，也不要列入普通文件修改" in prompt
    assert "没有新产物时填 []" in prompt
    independent = build_background_prompt(job, None, None)
    assert "artifact-previous" not in independent


@pytest.mark.parametrize("mutation", ["deleted", "changed"])
@pytest.mark.asyncio
async def test_missing_or_changed_artifact_settles_preparing_input_failure(tmp_path, mutation):
    _, repository, source = await _claim_immediate(tmp_path)
    source_root = tmp_path / "jobs" / source.job_id / "executions" / source.id / "artifacts"
    source_root.mkdir(parents=True)
    artifact_path = source_root / "report.md"
    original = b"registered artifact"
    artifact_path.write_bytes(original)
    await repository.register_artifact(BackgroundArtifact(
        "artifact-frozen", source.id, "report.md", "report.md", "text/markdown",
        len(original), hashlib.sha256(original).hexdigest(), datetime.now(UTC),
    ))
    service = BackgroundService(repository, workspace_root=tmp_path)
    receipt = await service.create_job(
        CreateJobInput.model_validate({
            "title": "继续整理", "objective": "读取产物", "instructions": "继续完成",
            "input_refs": [{"kind": "artifact", "value": "artifact-frozen"}],
            "schedule": {"kind": "immediate"},
        }),
        SourceRef(SourceEntry.WORKBENCH, "session-1", "run-1", "call-1"), "artifact-target-op",
    )
    now = datetime.now(UTC) + timedelta(seconds=1)
    await repository.enqueue_due_job(receipt.id, now, False)
    target = await repository.claim_execution(receipt.id, now)
    assert target is not None

    if mutation == "deleted":
        artifact_path.unlink()
    else:
        artifact_path.write_bytes(b"changed content")

    runtime = _CoordinatorRuntime()
    coordinator = BackgroundCoordinator(
        repository, service, runtime, artifact_service=BackgroundArtifactService(repository, tmp_path),
        max_concurrent=1, max_run_seconds=30,
    )
    assert not await coordinator._recover_preparing(target, now, allow_start=True)
    settled = await repository.load_execution_record(target.id)
    assert settled.state is ExecutionState.SETTLED
    assert settled.outcome is ExecutionOutcome.FAILED
    assert settled.error_code == "artifact_unavailable"
    assert runtime.scheduled == []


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
