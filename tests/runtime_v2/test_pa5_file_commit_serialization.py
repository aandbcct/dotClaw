"""PA5 文件仓储的成功、取消提交和冷恢复版本边界回归。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from tests.runtime_v2.pa5_test_support import runtime_scope
from dotclaw.runtime.adapters import RunRepositoryAdapter
from dotclaw.runtime.adapters.run_repository import _run_event_from_dict
from dotclaw.runtime.application.ports import SuccessCommitFaultPort
from dotclaw.runtime.domain.cancellation import (
    CancellationCommitIntent,
    CancellationEffect,
    CancellationOrigin,
    CancellationPhase,
    CancellationRecord,
    CancellationRequest,
)
from dotclaw.runtime.domain.context import SuccessCommitFaultPoint, SuccessCommitIntent
from dotclaw.runtime.domain.events import RunEvent, RunEventType
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, AgentRun, MessageRole, RunMessage, RunMessageKind
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.runtime.domain.state import AgentRunState, Ended, RunOutcome, RunStage, Running


_NOW = "2026-12-08T00:00:00+00:00"


class _InterruptAfterEvent(SuccessCommitFaultPort):
    async def inject(self, point: SuccessCommitFaultPoint) -> None:
        if point is SuccessCommitFaultPoint.AFTER_COMPLETED_EVENT:
            raise RuntimeError("模拟完成事件持久化后进程中断")


def test_event_decoder_rejects_unknown_storage_version() -> None:
    event = RunEvent("run", runtime_scope("scope"), 1, RunEventType.RUN_STARTED, _NOW).to_dict()
    event["storage_version"] = 6
    with pytest.raises(ValueError, match="storage_version=5"):
        _run_event_from_dict(event)


def _running(run_id: str, scope: RunScope) -> AgentRun:
    return AgentRun(
        run_id, scope, "test-agent", AgentRunState(Running(RunStage.CALLING_LLM)), _NOW,
        AgentPolicySnapshot("test-agent", "policy-v1", "test-model", 2), "input-message",
    )


async def test_success_commit_event_round_trips_and_recovers_after_restart(tmp_path: Path) -> None:
    scope = RunScope(RunScopeKind.BACKGROUND, "job", "success-execution")
    running = _running("success-run", scope)
    user = RunMessage("input-message", 1, RunMessageKind.USER_INPUT, MessageRole.USER, "处理任务")
    final = RunMessage("final-message", 2, RunMessageKind.FINAL_RESPONSE, MessageRole.ASSISTANT, "已完成")
    completed = replace(
        running, state=AgentRunState(Ended(RunOutcome.COMPLETED)), ended_at=_NOW,
        final_message_id=final.message_id,
    )
    event = RunEvent(running.run_id, scope, 1, RunEventType.RUN_COMPLETED, _NOW, (final.message_id,))
    intent = SuccessCommitIntent("conversation", None, RunOutcome.COMPLETED, running.run_id, None)
    repository = RunRepositoryAdapter(tmp_path, success_commit_fault_port=_InterruptAfterEvent())
    await repository.create_run(running)
    await repository.save_messages(scope, running.run_id, (user, final))

    with pytest.raises(RuntimeError, match="进程中断"):
        await repository.commit_success(completed, final, event, intent)

    success_payload = json.loads((tmp_path / "runs" / running.run_id / "success_commit.json").read_text(encoding="utf-8"))
    assert success_payload["completed_event"]["storage_version"] == 5
    assert (tmp_path / "runs" / running.run_id / "events.jsonl").is_file()

    restarted = RunRepositoryAdapter(tmp_path)
    await restarted.recover_pending_success_commits()
    assert await restarted.load_events(scope, running.run_id) == (event,)
    assert await restarted.load_run(scope, running.run_id) == completed
    assert not await restarted.has_pending_success_commit(scope, running.run_id)


async def test_cancel_commit_nested_versions_round_trip_and_recover_after_restart(tmp_path: Path) -> None:
    scope = runtime_scope("cancel-session")
    running = _running("cancel-run", scope)
    request = CancellationRequest("cancel-request", running.run_id, scope, "停止任务", CancellationOrigin.USER, _NOW)
    record = CancellationRecord(
        request, 1, CancellationPhase.REQUESTED, (), (), CancellationEffect.LOCAL_ONLY, None, _NOW,
    )
    cancelled = replace(running, state=AgentRunState(Ended(RunOutcome.CANCELLED)), ended_at=_NOW)
    events = (
        RunEvent(running.run_id, scope, 1, RunEventType.CANCEL_REQUESTED, _NOW),
        RunEvent(running.run_id, scope, 2, RunEventType.RUN_CANCELLED, _NOW),
    )
    settled = replace(record, revision=2, phase=CancellationPhase.SETTLED, settled_at=_NOW)
    intent = CancellationCommitIntent(request.request_id, cancelled, events, (), settled)
    repository = RunRepositoryAdapter(tmp_path)
    await repository.create_run(running)
    await repository.save_messages(scope, running.run_id, ())
    await repository.save_cancellation(scope, record, expected_revision=0)
    repository._prepare_cancellation_commit_sync(intent)

    cancel_payload = json.loads((tmp_path / "runs" / running.run_id / "cancel_commit.json").read_text(encoding="utf-8"))
    assert cancel_payload["storage_version"] == 5
    assert [item["storage_version"] for item in cancel_payload["events"]] == [5, 5]
    assert cancel_payload["settled_record"]["request"]["scope"] == scope.to_dict()

    restarted = RunRepositoryAdapter(tmp_path)
    await restarted.recover_pending_cancellation_commits()
    assert await restarted.load_events(scope, running.run_id) == events
    assert await restarted.load_run(scope, running.run_id) == cancelled
    assert await restarted.load_cancellation(scope, running.run_id) == settled
    assert not await restarted.has_pending_cancellation_commit(scope, running.run_id)
