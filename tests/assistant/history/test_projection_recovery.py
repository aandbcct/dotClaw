"""落盘后补投影不重执行业务。"""

from dataclasses import replace
import pytest

from dotclaw.runtime.domain.context import SuccessCommitIntent
from dotclaw.runtime.domain.state import AgentRunState, Running, RunStage, Suspended, SuspendReason, RunOutcome
from .entry_support import entry_case


@pytest.mark.asyncio
async def test_created_recovers_first_drive_but_started_run_is_not_replayed(history):
    case = entry_case(history)
    accepted = await case.entry.accept("输入", "one")
    await case.entry.recover()
    await case.entry.recover()
    assert case.runtime.scheduled == [accepted.run_id]
    case.runtime.runs[accepted.run_id] = replace(case.runtime.runs[accepted.run_id], state=AgentRunState(Running(RunStage.CALLING_LLM)))
    case.runtime.scheduled.clear()
    await case.entry.recover()
    assert case.runtime.scheduled == []


@pytest.mark.asyncio
@pytest.mark.parametrize("timestamp", ["2026-12-08T01:00:00.000000Z", "2026-12-08T01:00:00+00:00"])
async def test_final_result_projects_original_end_time_without_model(history, timestamp):
    case = entry_case(history)
    accepted = await case.entry.accept("输入", "one")
    case.runtime.finish(accepted.run_id)
    case.runtime.runs[accepted.run_id] = replace(case.runtime.runs[accepted.run_id], ended_at=timestamp)
    await case.entry.reconcile(accepted.run_id)
    await case.entry.reconcile(accepted.run_id)
    turn = await history.find_turn("personal", run_id=accepted.run_id)
    assert turn.phase == "ended" and turn.raw_revision == 2
    assert turn.finished_at == "2026-12-08T01:00:00.000000Z"
    assert case.runtime.runs[accepted.run_id].ended_at == timestamp
    assert case.runtime.starts == []


@pytest.mark.asyncio
async def test_sql_projection_failure_retries_without_new_run(history, monkeypatch):
    case = entry_case(history)
    accepted = await case.entry.accept("输入", "one")
    case.runtime.finish(accepted.run_id)
    original = history.project_result
    async def fail(*args, **kwargs):
        raise OSError("投影写入故障")
    monkeypatch.setattr(history, "project_result", fail)
    with pytest.raises(OSError):
        await case.entry.reconcile(accepted.run_id)
    monkeypatch.setattr(history, "project_result", original)
    await case.entry.reconcile(accepted.run_id)
    assert len(case.runtime.prepares) == 1 and case.runtime.starts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [SuspendReason.APPROVAL, SuspendReason.DELEGATION])
async def test_suspended_run_keeps_frontend_busy_and_is_not_replayed(history, reason):
    case = entry_case(history)
    accepted = await case.entry.accept("输入", "one")
    case.runtime.runs[accepted.run_id] = replace(case.runtime.runs[accepted.run_id], state=AgentRunState(Suspended(reason, "control", RunStage.EXECUTING_TOOLS)))
    await case.entry.recover()
    await case.entry.drive(accepted.run_id)
    assert case.runtime.scheduled == [] and case.runtime.starts == []
    assert (await history.find_turn("personal", run_id=accepted.run_id)).phase == "active"


@pytest.mark.asyncio
async def test_pending_success_commit_finishes_without_model(history):
    case = entry_case(history)
    accepted = await case.entry.accept("输入", "one")
    case.runtime.runs[accepted.run_id] = replace(case.runtime.runs[accepted.run_id], success_commit_intent=SuccessCommitIntent("conversation", None, RunOutcome.COMPLETED, run_id=accepted.run_id))
    await case.entry.reconcile(accepted.run_id)
    assert (await history.find_turn("personal", run_id=accepted.run_id)).outcome == "completed"
    assert case.runtime.starts == []


@pytest.mark.asyncio
async def test_ended_run_summary_with_unfinished_commit_keeps_turn_active(history, monkeypatch):
    case = entry_case(history)
    accepted = await case.entry.accept("等待真正提交", "commit-barrier")
    case.runtime.finish(accepted.run_id)
    original = case.runtime.get_run_result
    async def committing(run_id):
        result = await original(run_id)
        return replace(result, state=AgentRunState(Running(RunStage.CALLING_LLM)), final_message=None)
    monkeypatch.setattr(case.runtime, "get_run_result", committing)
    await case.entry.reconcile(accepted.run_id)
    assert (await history.find_turn("personal", run_id=accepted.run_id)).phase == "active"
    monkeypatch.setattr(case.runtime, "get_run_result", original)
    await case.entry.reconcile(accepted.run_id)
    assert (await history.find_turn("personal", run_id=accepted.run_id)).phase == "ended"


@pytest.mark.asyncio
async def test_unavailable_run_shutdown_then_rebuilt_entry_projects_without_model(history, tmp_path):
    """受控模拟供应商拒绝后的可恢复错误，不连接供应商、不改原验收现场。"""
    from datetime import UTC, datetime
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from dotclaw.runtime.application.ports import LLMUnavailableError
    from dotclaw.runtime.application.run_change_notifier import RunChangeNotifier
    from dotclaw.runtime.application.run_coordinator import RunCoordinator
    from tests.runtime_v2.test_runtime_engine import _engine

    root = tmp_path / "controlled-unavailable-runtime"
    notifier = RunChangeNotifier()
    engine = _engine(root, run_change_notifier=notifier)
    unavailable = AsyncMock(side_effect=LLMUnavailableError("受控模拟403重试耗尽后的LLMUnavailableError"))
    engine._llm_port = SimpleNamespace(complete=unavailable)
    coordinator = RunCoordinator(engine, run_change_notifier=notifier)
    case = entry_case(history)
    case.entry._coordinator = coordinator
    case.entry._runs = engine._run_repository
    accepted = await case.entry.accept("保留这条失败输入", "controlled-unavailable")
    result = await case.entry.drive(accepted.run_id)
    before = await history.find_turn("personal", run_id=accepted.run_id)
    assert not result.state.is_ended() and result.error.code.value == "llm_failure"
    assert before.phase == "active" and before.outcome is None
    stages = [{"stage": "before_shutdown", "observed_at": datetime.now(UTC).isoformat(), "turn_phase": before.phase, "run_ended": result.state.is_ended(), "error": result.error.code.value}]
    await coordinator.shutdown()
    cancelled = await engine._run_repository.find_run(accepted.run_id)
    assert cancelled.state.outcome() is RunOutcome.CANCELLED
    assert (await history.find_turn("personal", run_id=accepted.run_id)).phase == "active"
    stages.append({"stage": "after_shutdown_before_projection", "observed_at": datetime.now(UTC).isoformat(), "turn_phase": "active", "run_outcome": cancelled.state.outcome().value})

    rebuilt_notifier = RunChangeNotifier()
    rebuilt = _engine(root, run_change_notifier=rebuilt_notifier)
    forbidden = AsyncMock(side_effect=AssertionError("终态恢复不得再次调用模型"))
    rebuilt._llm_port = SimpleNamespace(complete=forbidden)
    rebuilt_coordinator = RunCoordinator(rebuilt, run_change_notifier=rebuilt_notifier)
    recovered = entry_case(history)
    recovered.entry._coordinator = rebuilt_coordinator
    recovered.entry._runs = rebuilt._run_repository
    try:
        await recovered.entry.recover()
        saved = await history.find_turn("personal", run_id=accepted.run_id)
        assert saved.phase == "ended" and saved.outcome == "cancelled"
        assert saved.user_text == before.user_text
        assert datetime.fromisoformat(saved.finished_at.replace("Z", "+00:00")) == datetime.fromisoformat(cancelled.ended_at)
        assert saved.error_code == "cancelled"
        unavailable.assert_awaited_once()
        forbidden.assert_not_awaited()
        stages.append({"stage": "rebuilt_entry_recovered", "observed_at": datetime.now(UTC).isoformat(), "turn_phase": saved.phase, "turn_outcome": saved.outcome, "model_calls_during_recovery": forbidden.await_count})
        print(json.dumps({"scenario": "controlled_unavailable_shutdown_projection", "real_provider_calls": 0, "original_vendor_sample_modified": False, "stages": stages}, ensure_ascii=False))
    finally:
        await rebuilt_coordinator.shutdown()
