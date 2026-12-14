"""后台原稿在原运行中等待、跨宿主恢复和失效收口。"""

from dataclasses import replace
from pathlib import Path

import pytest

from dotclaw.common.tool_replay import ToolExecutionEvidence
from dotclaw.runtime.adapters import ToolExecutorAdapter
from dotclaw.runtime.application.run_change_notifier import RunChangeNotifier
from dotclaw.runtime.application.run_coordinator import RunCoordinator
from dotclaw.runtime.domain.facts import ApprovalStatus, RunOrigin, RunOriginKind, ToolCall
from dotclaw.runtime.domain.scope import ExecutionBinding, RunScope, RunScopeKind
from dotclaw.runtime.domain.tool_recovery import ToolCallState, ToolRecoveryAction
from dotclaw.tools.discovery import ToolDiscovery
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.file_access_guard import FileAccessGuard
from dotclaw.tools.policy import PolicyEngine, default_policy_scope
from dotclaw.tools.registry import ToolRegistry
from tests.runtime_v2.test_tool_correction_targeted import ScriptedLLM, _engine, _tool_request

READ = "builtin.files.read_text"
WRITE = "builtin.files.write_text"
pytestmark = pytest.mark.asyncio


def _stack(root, llm, *, revoked=False):
    registry = ToolRegistry()
    for handler in ToolDiscovery.discover_builtin():
        registry.register(handler)
    executor = ToolExecutor(
        registry, policy_engine=PolicyEngine(default_policy_scope(str(root))),
        file_access_guard=FileAccessGuard(), agent_tools_resolver=lambda _: (READ,) if revoked else (READ, WRITE),
    )
    engine = _engine(root, llm, ToolExecutorAdapter(executor), tool_names=(READ, WRITE))
    return engine, RunCoordinator(engine, run_change_notifier=RunChangeNotifier())


async def _park(root: Path):
    draft = root / "draft.txt"
    draft.write_bytes(b"before")
    llm = ScriptedLLM([
        (ToolCall("read", READ, {"path": draft.name}),),
        (ToolCall("write", WRITE, {"path": draft.name, "content": "after"}),),
    ])
    engine, coordinator = _stack(root, llm)
    request = replace(
        _tool_request("background"), scope=RunScope(RunScopeKind.BACKGROUND, "job", "execution"),
        origin=RunOrigin(RunOriginKind.SCHEDULED, "execution"), projection_session_id=None,
        execution_binding=ExecutionBinding(str(root), None, (READ, WRITE), (), True),
    )
    waiting = await coordinator.submit(request)
    assert waiting.state.is_waiting_approval() and waiting.approval_id
    await coordinator.shutdown(parked_run_ids=frozenset({waiting.run_id}))
    assert await engine._run_repository.load_cancellation(request.scope, waiting.run_id) is None
    return waiting, draft


@pytest.mark.parametrize("approved", [True, False])
async def test_parked_approval_restores_original_call_without_a_second_read(tmp_path, approved):
    waiting, draft = await _park(tmp_path)
    engine, coordinator = _stack(tmp_path, ScriptedLLM([None], prefix="resumed"))
    runs = engine._run_repository
    before = await runs.load_tool_ledger(waiting.scope, waiting.run_id)
    path, preview, invalid = await coordinator.inspect_approval(waiting.approval_id)
    assert Path(path) == draft and "after" in preview and "SHA256" in preview and invalid is None
    assert before == await runs.load_tool_ledger(waiting.scope, waiting.run_id)
    assert draft.read_bytes() == b"before"
    result = await coordinator.resolve_approval(waiting.approval_id, approved)
    assert result.run_id == waiting.run_id and result.state.is_ended()
    assert draft.read_bytes() == (b"after" if approved else b"before")
    ledger = await runs.load_tool_ledger(waiting.scope, waiting.run_id)
    assert [record.call.call_id for record in ledger.calls] == ["read", "write"]
    assert ledger.calls[-1].approval_decision is approved
    with pytest.raises(ValueError):
        await coordinator.resolve_approval(waiting.approval_id, not approved)


@pytest.mark.parametrize("revoked", [True, False])
async def test_stale_approval_is_consumed_without_driving_the_model(tmp_path, revoked):
    waiting, draft = await _park(tmp_path)
    llm = ScriptedLLM([None], prefix="resumed")
    engine, coordinator = _stack(tmp_path, llm, revoked=revoked)
    if not revoked:
        draft.write_bytes(b"external")
    _, _, reason = await coordinator.inspect_approval(waiting.approval_id)
    assert reason
    if not revoked:
        draft.write_bytes(b"before")
        await coordinator.invalidate_approval(waiting.approval_id, reason)
        assert await engine._approval_service.find_pending(waiting.approval_id)
        draft.write_bytes(b"external")
    await coordinator.invalidate_approval(waiting.approval_id, reason)
    await coordinator.invalidate_approval(waiting.approval_id, reason)
    approval = await engine._approval_service.find(waiting.approval_id)
    assert approval.status is ApprovalStatus.CONSUMED and approval.decision is None
    ledger = await engine._run_repository.load_tool_ledger(waiting.scope, waiting.run_id)
    assert ledger.calls[-1].state is ToolCallState.FAILED and ledger.calls[-1].approval_decision is None
    assert ledger.calls[-1].result.execution_evidence is ToolExecutionEvidence.NOT_STARTED
    assert not llm.contexts
    decisions = await coordinator.inspect_tool_recovery(waiting.run_id)
    assert decisions[-1].action is ToolRecoveryAction.REUSE
    with pytest.raises(ValueError):
        await coordinator.resolve_approval(waiting.approval_id, True)
    assert draft.read_bytes() == (b"before" if revoked else b"external")


async def test_granted_before_restart_rechecks_original_version_without_reversing_decision(tmp_path):
    waiting, draft = await _park(tmp_path)
    engine, _ = _stack(tmp_path, ScriptedLLM([]))
    run = await engine._run_repository.find_run(waiting.run_id)
    checkpoint = await engine._checkpoint_repository.load(waiting.scope, waiting.run_id)
    await engine._tool_recovery.decide_approval(run, waiting.approval_id, True, checkpoint)
    draft.write_bytes(b"external")
    resumed, coordinator = _stack(tmp_path, ScriptedLLM([None], prefix="resumed"))
    decisions = await coordinator.inspect_tool_recovery(waiting.run_id)
    assert decisions[-1].action is ToolRecoveryAction.EXECUTE
    await coordinator.resume_run(waiting.run_id)
    ledger = await resumed._run_repository.load_tool_ledger(waiting.scope, waiting.run_id)
    write = ledger.calls[-1]
    assert write.approval_decision is True and write.state is ToolCallState.FAILED
    assert write.result.execution_evidence is ToolExecutionEvidence.NOT_STARTED
    assert draft.read_bytes() == b"external"
