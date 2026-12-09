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
