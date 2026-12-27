"""后台接管、等待预算、无驱动恢复及通知去重。"""

import asyncio
import hashlib
import json
import sqlite3

from tests.upgrade_support import prepare_upgrade
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.background.artifacts import BackgroundArtifactService
from dotclaw.background.coordinator import BackgroundCoordinator
from dotclaw.background.models import BackgroundConflict, BackgroundNotFound, ExecutionOutcome, StopReason
from dotclaw.background.runtime_adapter import BackgroundRuntimeAdapter, RunInspection, deadline_for, tree_blocked
from dotclaw.background.service import BackgroundService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.runtime.application.dto import ToolRecoveryDecision
from dotclaw.runtime.domain.control import AgentAction
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, AgentRun, ApprovalRecord, ApprovalStatus, RunCheckpoint, RunError, RunErrorCode, ToolCall
from dotclaw.runtime.domain.state import AgentRunState, Ended, RunOutcome, Running, RunStage, Suspended, SuspendReason
from dotclaw.runtime.domain.tool_recovery import (
    ToolCallKind, ToolCallLedger, ToolCallRecord, ToolCallState, ToolRecoveryAction,
    ToolEffectCertainty, ToolOutcomeSnapshot, ToolOutcomeStatus,
)

from .test_execution_contract import _claim_immediate, _request


@pytest.mark.asyncio
async def test_v9_upgrade_rolls_back_on_failure_and_reopens(tmp_path, monkeypatch):
    from dotclaw.assistant.history import schema
    from dotclaw.personal_tasks.repository import PersonalTaskStorageError

    path = tmp_path / "upgrade.sqlite3"
    repository = SqlitePersonalTaskRepository(path)
    repository._initialize_to_v10_sync()
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE background_control_requests")
        db.execute("ALTER TABLE notifications DROP COLUMN background_event_key")
        db.execute("ALTER TABLE background_executions DROP COLUMN approval_wait_started_at")
        db.execute("ALTER TABLE background_executions DROP COLUMN auto_resume_version")
        db.execute("PRAGMA user_version=9")

    def fail(db):
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        raise sqlite3.OperationalError("校验失败")

    prepare_upgrade(path)
    with monkeypatch.context() as patch:
        patch.setattr(schema, "validate_history_schema", fail)
        with pytest.raises(PersonalTaskStorageError):
            await repository.initialize()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 9
        assert "approval_wait_started_at" not in {r[1] for r in db.execute("PRAGMA table_info(background_executions)")}
    await repository.initialize()
    await repository.initialize()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 13
        assert not db.execute("PRAGMA foreign_key_check").fetchall()



@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
@pytest.mark.parametrize("during_preview", [False, True])
async def test_deadline_crossing_during_control_inspection_cancels_instead_of_parking_or_interrupting(
    tmp_path, monkeypatch, shutdown, during_preview,
):
    repo, _, coordinator, execution, runtime = await _dispatched(tmp_path)
    runtime.tree = (_awaiting(runtime.tree[0]),)
    instant = datetime.now(UTC)
    deadline = instant + timedelta(seconds=1)
    with sqlite3.connect(tmp_path / "tasks.sqlite3") as db:
        db.execute("UPDATE background_executions SET effective_deadline=? WHERE id=?", (deadline.isoformat(), execution.id))

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return instant.astimezone(tz)

    monkeypatch.setattr("dotclaw.background.coordinator.datetime", Clock)
    monkeypatch.setattr("dotclaw.background.runtime_adapter.datetime", Clock)
    inspect = runtime.control_state

    async def cross_deadline(current, tree):
        # 两种真实竞态分别返回无控制卡和刚过期的控制卡。
        nonlocal instant
        if not during_preview:
            instant = deadline
        state = await inspect(current, tree)
        instant = deadline
        return state

    runtime.control_state = cross_deadline
    if shutdown:
        assert await coordinator.stop() == frozenset()
    else:
        await coordinator.tick()
        runtime.cancel.assert_awaited_once()
    stored = await repo.load_execution_record(execution.id)
    assert stored.stop_reason is StopReason.EXPIRED and stored.cancel_requested_at == deadline
    assert stored.outcome is None
    runtime._coordinator.resolve_approval.assert_not_awaited()



class _Runtime:
    """只替换底层存储与实际模型驱动，保留运行树的控制判定。"""

    control_state = BackgroundRuntimeAdapter.control_state
    drive = BackgroundRuntimeAdapter.drive

    def __init__(self, tree):
        self.tree = tree
        self._coordinator = SimpleNamespace(
            inspect_approval=AsyncMock(return_value=("report.md", "原稿与拟写全文", None)),
            resolve_approval=AsyncMock(), resume_run=AsyncMock(), resume_delegation=AsyncMock(),
        )
        self.invalidate = AsyncMock()
        self.cancel = AsyncMock()

    async def inspect_tree(self, run_id):
        assert self.tree[0].run.run_id == run_id
        return self.tree


async def _dispatched(tmp_path):
    _, repository, execution = await _claim_immediate(tmp_path, "silent")
    request = _request(execution)
    raw = json.dumps(request.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    await repository.save_execution_request(execution.id, raw, hashlib.sha256(raw.encode()).hexdigest())
    now = datetime.now(UTC)
    execution = await repository.mark_execution_dispatched(execution.id, now, now + timedelta(minutes=5))
    run = AgentRun(
        execution.run_id, request.scope, request.agent_id, AgentRunState(Running(RunStage.CALLING_LLM)), now.isoformat(),
        AgentPolicySnapshot(request.agent_id, "v1", "model", 5), request.user_message.message_id,
        active_context_version=1, profile=request.profile, execution_binding=request.execution_binding,
    )
    checkpoint = RunCheckpoint("checkpoint", run.run_id, run.scope, 1, 1, 1, {}, {}, active_context_version=1)
    inspection = RunInspection(run, (), None, (), None, False, 0, False, False, checkpoint=checkpoint, context_valid=True)
    runtime = _Runtime((inspection,))
    service = BackgroundService(repository, workspace_root=tmp_path)
    coordinator = BackgroundCoordinator(repository, service, runtime, artifact_service=BackgroundArtifactService(repository, tmp_path),
                                        max_concurrent=1, max_run_seconds=30)
    return repository, service, coordinator, execution, runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
async def test_crash_after_decision_reconciles_receipt_without_second_decision(tmp_path, approved):
    repo, service, coordinator, execution, runtime = await _dispatched(tmp_path)
    waiting = _awaiting(runtime.tree[0])
    runtime.tree = (waiting,)
    target, = (await service.get_execution(execution.id)).controls
    await service.request_approval(execution.id, target.approval_id, "original", approved, target.target_version)
    pending = await repo.active_control(execution.id)
    assert await repo.update_control(pending, "claimed")
    decided = replace(waiting.ledger.calls[0], approval_decision=approved)
    runtime.tree = (replace(
        waiting, approval=None, ledger=replace(waiting.ledger, calls=(decided,)),
        checkpoint=replace(waiting.checkpoint, action=AgentAction.EXECUTE_TOOLS if approved else AgentAction.SUSPEND),
        recovery=(ToolRecoveryDecision("call", ToolRecoveryAction.EXECUTE if approved else ToolRecoveryAction.WAIT_APPROVAL, ""),),
    ),)
    await coordinator.startup()
    await coordinator.wait_drivers()
    assert (await repo.get_execution(execution.id)).last_control.status == "applied"
    runtime._coordinator.resolve_approval.assert_not_awaited()
    runtime._coordinator.resume_run.assert_awaited_once_with(execution.run_id)



def _awaiting(item, approval_id="approval-1"):
    run = replace(item.run, state=AgentRunState(Suspended(SuspendReason.APPROVAL, approval_id, RunStage.EXECUTING_TOOLS)))
    record = ToolCallRecord(run.run_id, ToolCall("call", "builtin.files.write_text", {}), "response", 0,
                            ToolCallKind.ORDINARY, ToolCallState.WAITING_APPROVAL,
                            approval_id=approval_id, approval_operation_keys=("version-one",))
    approval = ApprovalRecord(approval_id, run.run_id, run.scope, ApprovalStatus.PENDING,
                              datetime.now(UTC).isoformat(), call_id="call")
    return replace(item, run=run, ledger=ToolCallLedger(run.scope, run.run_id, 2, (record,)), approval=approval,
                   checkpoint=replace(item.checkpoint, action=AgentAction.SUSPEND,
                                      pending={"approval_id": approval_id}, tool_ledger_revision=1))


@pytest.mark.asyncio
async def test_approval_is_private_idempotent_and_revalidated_on_claim(tmp_path):
    repo, service, coordinator, execution, runtime = await _dispatched(tmp_path)
    runtime.tree = (_awaiting(runtime.tree[0]),)
    detail = await service.get_execution(execution.id, include_preview=True)
    control, = detail.controls
    assert control.preview == "原稿与拟写全文"
    assert (await service.get_execution(execution.id)).controls[0].preview is None
    assert (await repo.load_execution_record(execution.id)).approval_wait_started_at is None
    with pytest.raises(BackgroundNotFound):
        await service.request_approval(execution.id, "foreign", "absent", True, control.target_version)
    with pytest.raises(BackgroundConflict):
        await service.request_resume(execution.id, "invalid", control.target_version)
    with pytest.raises(BackgroundConflict):
        await service.request_approval(execution.id, control.approval_id, "old", True, "old-version")
    receipt = await service.request_approval(execution.id, control.approval_id, "once", True, control.target_version)
    assert receipt.status == "pending"
    assert await service.request_approval(execution.id, control.approval_id, "again", True, control.target_version) == receipt
    with pytest.raises(BackgroundConflict):
        await service.request_approval(execution.id, control.approval_id, "opposite", False, control.target_version)
    runtime._coordinator.inspect_approval.return_value = (None, None, "原件已变化")
    await coordinator.tick()
    runtime.invalidate.assert_awaited_once_with(control.approval_id, "原件已变化")
    runtime._coordinator.resolve_approval.assert_not_awaited()
    assert (await service.get_execution(execution.id)).last_control.status == "stale"


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "status"), [
    (None, "applied"),
    (RunError(RunErrorCode.INVALID_STATE, "状态已变化"), "stale"),
    (RunError(RunErrorCode.PERSISTENCE_FAILURE, "写入失败"), "failed"),
])
async def test_auto_resume_once_then_manual_retry_outside_job_lock(tmp_path, error, status):
    repo, service, coordinator, execution, runtime = await _dispatched(tmp_path)
    await coordinator.tick()
    await coordinator.wait_drivers()
    await coordinator.tick()
    assert runtime._coordinator.resume_run.await_count == 1
    control, = (await service.get_execution(execution.id)).controls
    receipt = await service.request_resume(execution.id, "resume", control.target_version)
    assert await service.request_resume(execution.id, "resume", control.target_version) == receipt
    with pytest.raises(BackgroundConflict):
        await service.request_resume(execution.id, "other", control.target_version)
    ready, release = asyncio.Event(), asyncio.Event()

    async def resume(run_id):
        assert run_id == execution.run_id and not service.job_lock(execution.job_id).locked()
        ready.set()
        await release.wait()
        return SimpleNamespace(control_status=None, error=error)

    runtime._coordinator.resume_run.side_effect = resume
    await coordinator.tick()
    await asyncio.wait_for(ready.wait(), 1)
    assert (await service.get_execution(execution.id)).controls == ()
    release.set()
    await coordinator.wait_drivers()
    assert (await repo.get_execution(execution.id)).last_control.status == status
    await coordinator.tick()
    assert runtime._coordinator.resume_run.await_count == 2


@pytest.mark.asyncio
async def test_approval_wait_survives_shutdown_and_pauses_only_soft_deadline(tmp_path):
    repo, service, coordinator, execution, runtime = await _dispatched(tmp_path)
    waiting = _awaiting(runtime.tree[0])
    start = datetime.now(UTC) - timedelta(hours=1)
    runtime.tree = (replace(waiting, approval=replace(waiting.approval, created_at=start.isoformat())),)
    await coordinator.tick()
    assert await coordinator.stop() == frozenset({execution.run_id})
    stored = await repo.load_execution_record(execution.id)
    assert stored.approval_wait_started_at == start and stored.cancel_requested_at is None
    assert deadline_for(stored, start) is None
    hard = datetime.now(UTC) - timedelta(seconds=2)
    assert deadline_for(replace(stored, effective_deadline=hard), start) == hard
    now = datetime.now(UTC)
    resumed = await repo.set_wait(execution.id, None, now)
    assert resumed.timeout_at == stored.timeout_at + (now - start)
    assert (await repo.set_wait(execution.id, None, now)).timeout_at == resumed.timeout_at
    await repo.request_execution_cancel(execution.id, StopReason.USER, now)
    assert (await service.get_execution(execution.id)).controls == ()


@pytest.mark.asyncio
async def test_waiting_child_uses_child_approval_and_joins_real_terminal_child(tmp_path):
    _, service, coordinator, execution, runtime = await _dispatched(tmp_path)
    root = runtime.tree[0]
    child = replace(root.run, run_id="child", parent_run_id=execution.run_id, root_run_id=execution.run_id,
                    scope=replace(root.run.scope, context_id="delegation:child"))
    call = ToolCallRecord(execution.run_id, ToolCall("delegate-call", "delegate", {}), "response", 0,
                          ToolCallKind.DELEGATION, ToolCallState.WAITING_CHILD, child_run_id=child.run_id)
    parent = replace(root, run=replace(root.run, state=AgentRunState(Suspended(
        SuspendReason.DELEGATION, child.run_id, RunStage.EXECUTING_TOOLS))),
        ledger=ToolCallLedger(root.run.scope, root.run.run_id, 2, (call,)),
        checkpoint=replace(root.checkpoint, action=AgentAction.EXECUTE_TOOLS, pending={"child_run_id": child.run_id}))
    runtime.tree = (parent, _awaiting(replace(root, run=child)))
    assert not tree_blocked(runtime.tree)
    assert (await service.get_execution(execution.id)).controls[0].run_id == child.run_id
    await coordinator.tick()
    runtime.tree = (parent, replace(root, run=replace(child, state=AgentRunState(Ended(RunOutcome.COMPLETED)))))
    await coordinator.tick()
    await coordinator.wait_drivers()
    await coordinator.tick()
    await coordinator.wait_drivers()
    runtime._coordinator.resume_delegation.assert_awaited_once_with("child")
    runtime._coordinator.resume_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_write_never_replayed_and_matching_local_proof_required(tmp_path):
    repo, _, coordinator, execution, runtime = await _dispatched(tmp_path)
    root = runtime.tree[0]
    call = ToolCallRecord(execution.run_id, ToolCall("write", "builtin.files.write_text", {}), "response", 0,
                          ToolCallKind.ORDINARY, ToolCallState.STARTED)
    item = replace(root, ledger=ToolCallLedger(root.run.scope, root.run.run_id, 2, (call,)))
    assert tree_blocked((replace(item, recovery=(ToolRecoveryDecision("different", ToolRecoveryAction.RETRY, ""),)),))
    runtime.tree = (item,)
    await coordinator.tick()
    assert (await repo.load_execution_record(execution.id)).outcome is ExecutionOutcome.NEEDS_ATTENTION
    await coordinator.tick()
    assert (await repo.get_job(execution.job_id)).blocked_execution_id == execution.id
    runtime._coordinator.resume_run.assert_not_awaited()
    await repo.clear_block(execution.job_id, "other", datetime.now(UTC))
    assert (await repo.get_job(execution.job_id)).blocked_execution_id == execution.id
    result = ToolOutcomeSnapshot(ToolOutcomeStatus.COMPLETED, "已写入", None, "result",
                                 datetime.now(UTC).isoformat(), ToolEffectCertainty.KNOWN)
    known = replace(call, state=ToolCallState.SUCCEEDED, result=result)
    runtime.tree = (replace(item, ledger=replace(item.ledger, calls=(known,))),)
    await coordinator.tick()
    assert (await repo.get_job(execution.job_id)).blocked_execution_id is None
    assert (await repo.load_execution_record(execution.id)).outcome is ExecutionOutcome.NEEDS_ATTENTION


@pytest.mark.asyncio
async def test_notification_changes_only_for_new_approval_and_settlement(tmp_path):
    repo, _, _, execution, _ = await _dispatched(tmp_path)
    now = datetime.now(UTC)
    await repo.record_execution_attention(execution.id, "等待", "审批", now, event_key="approval:one")
    path = tmp_path / "tasks.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("UPDATE notifications SET read_at='2026-01-01T00:00:00Z'")
        watermark = db.execute("SELECT seq FROM sqlite_sequence WHERE name='notifications'").fetchone()
    await repo.record_execution_attention(execution.id, "等待", "审批", now, event_key="approval:one")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT seq FROM sqlite_sequence WHERE name='notifications'").fetchone() == watermark
        assert db.execute("SELECT read_at FROM notifications").fetchone()[0] is not None
    await repo.record_execution_attention(execution.id, "等待", "审批", now, event_key="approval:two")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT read_at,deliver_after FROM notifications").fetchall() == [(None, None)]
        db.execute("UPDATE notifications SET read_at='2026-01-01T00:00:00Z'")
    await repo.settle_execution(execution.id, ExecutionOutcome.INTERRUPTED, None, "missing", "缺少恢复点", now, False)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT read_at,background_event_key FROM notifications").fetchall() == [(None, "settled:interrupted")]
    await SqlitePersonalTaskRepository(path).initialize()
