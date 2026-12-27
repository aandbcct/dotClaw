"""工具正文外置、旧数据和文件投影恢复。"""

import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from dotclaw.runtime.adapters import RunRepositoryAdapter
from dotclaw.runtime.application.ports import RunPersistenceError
from dotclaw.runtime.domain.events import RunEvent, RunEventType
from dotclaw.runtime.domain.facts import (
    AgentPolicySnapshot, AgentRun, MessageRole, RunCheckpoint, RunError, RunErrorCode, RunMessage, RunMessageKind, ToolCall,
)
from dotclaw.runtime.domain.state import AgentRunState, Ended, RunOutcome, Running, RunStage
from dotclaw.runtime.domain.tool_recovery import (
    ToolCallKind, ToolCallLedger, ToolCallRecord, ToolCallState, ToolEffectCertainty,
    ToolOutcomeSnapshot, ToolOutcomeStatus, ToolProjectionIntent,
)
from tests.runtime_v2.pa5_test_support import runtime_scope
from tests.runtime_v2.tool_recovery_testkit import file_tool_recovery

_TIME = "2026-01-01T00:00:00+00:00"
_BODY = "正文\r\n" * 3000
_DIGEST = sha256(_BODY.encode()).hexdigest()
_FAKE = {"_tool_payloads_v1": {"x": _DIGEST}, "sha256": _DIGEST, "path": "../other"}


@pytest.fixture
def run() -> AgentRun:
    return AgentRun("run", runtime_scope("session"), "agent", AgentRunState(Running(RunStage.EXECUTING_TOOLS)),
                    _TIME, AgentPolicySnapshot("agent", "v1", "model", 5), "input", projection_session_id="session")


@pytest.fixture
def ledger(run: AgentRun) -> ToolCallLedger:
    call = ToolCall("../../unsafe", "read", {"nested": [_FAKE, {"0": _BODY}], "null": None})
    source = RunMessage("source", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "", tool_calls=(call,))
    result = RunMessage("result", 2, RunMessageKind.TOOL_RESULT, MessageRole.TOOL, _BODY, call.call_id, call.name)
    error = RunError(RunErrorCode.TOOL_FAILURE, _BODY)
    outcome = ToolOutcomeSnapshot(ToolOutcomeStatus.FAILED, _BODY, error, "result", _TIME, ToolEffectCertainty.KNOWN)
    record = ToolCallRecord(run.run_id, call, "source", 0, ToolCallKind.ORDINARY, ToolCallState.FAILED,
                            result=outcome, last_error=error)
    event = RunEvent(run.run_id, run.scope, 1, RunEventType.TOOL_COMPLETED, _TIME, ("result",),
                     data={"error_summary": _BODY, "call_id": call.call_id})
    intent = ToolProjectionIntent("commit", 1, (source, result), (event,), None, run, run, None)
    return ToolCallLedger(run.scope, run.run_id, 1, (record,), intent)


async def test_interrupted_commit_then_recover_and_delete(tmp_path: Path, run: AgentRun, ledger: ToolCallLedger):
    repo = RunRepositoryAdapter(tmp_path)
    await repo.create_run(run)
    directory = tmp_path / "runs" / run.run_id
    body = directory / "results" / _DIGEST
    with patch("dotclaw.runtime.adapters.run_repository.write_json_atomic", side_effect=OSError("中断")):
        with pytest.raises(OSError, match="中断"):
            await repo.save_tool_ledger(ledger, expected_revision=0)
    assert body.read_bytes() == _BODY.encode()
    assert await repo.load_tool_ledger(run.scope, run.run_id) is None
    with patch("dotclaw.runtime.adapters.tool_payloads.write_text_atomic", side_effect=AssertionError("重复写入")):
        await repo.save_tool_ledger(ledger, expected_revision=0)
        assert ledger.calls[0].call.arguments["nested"][1]["0"] == _BODY
        assert await repo.load_tool_ledger(run.scope, run.run_id) == ledger
        assert "正文" not in (directory / "tool_calls.json").read_text("utf-8")
        recovery = file_tool_recovery(tmp_path)
        await recovery.recover_projection(run.scope, run.run_id)
        await recovery.recover_projection(run.scope, run.run_id)
        assert await repo.load_tool_ledger(run.scope, run.run_id) == replace(ledger, revision=2, pending_projection=None)
        assert await repo.load_messages(run.scope, run.run_id) == ledger.pending_projection.messages
        assert await repo.load_events(run.scope, run.run_id) == ledger.pending_projection.events
        await repo.save_messages(run.scope, run.run_id, ledger.pending_projection.messages)
        await repo.append_event(run.scope, replace(ledger.pending_projection.events[0], sequence=2))
        assert (await repo.load_events(run.scope, run.run_id))[1].data["error_summary"] == _BODY
    for name in ("tool_calls.json", "messages.json", "events.jsonl"):
        assert "正文" not in (directory / name).read_text("utf-8")
    assert list(body.parent.iterdir()) == [body]
    await repo.save_run(replace(run, state=AgentRunState(Ended(RunOutcome.COMPLETED)), ended_at=_TIME))
    await repo.delete_projected_run("session", run.run_id)
    assert not directory.exists()


@pytest.mark.parametrize("damage", ["missing", "modified", "reference"])
async def test_damaged_result_blocks_projection(tmp_path: Path, run: AgentRun, ledger: ToolCallLedger, damage: str):
    repo = RunRepositoryAdapter(tmp_path)
    await repo.create_run(run)
    await repo.save_tool_ledger(ledger, expected_revision=0)
    await repo.save_messages(run.scope, run.run_id, ledger.pending_projection.messages)
    directory = tmp_path / "runs" / run.run_id
    body = directory / "results" / _DIGEST
    if damage == "missing":
        body.unlink()
    elif damage == "modified":
        body.write_bytes(b"wrong")
    else:
        for name in ("tool_calls.json", "messages.json"):
            path = directory / name
            payload = json.loads(path.read_bytes())
            refs = payload["_tool_payloads_v1"]
            refs[next(iter(refs))] = "../other"
            path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(RunPersistenceError, match="工具正文"):
        await file_tool_recovery(tmp_path).recover_projection(run.scope, run.run_id)
    with pytest.raises(RunPersistenceError, match="工具正文"):
        await repo.load_messages(run.scope, run.run_id)
    assert not (directory / "events.jsonl").exists()


async def test_inline_history_and_literal_references(tmp_path: Path, run: AgentRun, ledger: ToolCallLedger):
    repo = RunRepositoryAdapter(tmp_path)
    await repo.create_run(run)
    directory = tmp_path / "runs" / run.run_id
    old = {"storage_version": 5, **ledger.to_dict()}
    (directory / "tool_calls.json").write_text(json.dumps(old), encoding="utf-8")
    messages = ledger.pending_projection.messages
    inline = {"version": 5, "scope": run.scope.to_dict(), "run_id": run.run_id, "context_versions": [],
              "messages": [item.to_dict() for item in messages]}
    (directory / "messages.json").write_text(json.dumps(inline), encoding="utf-8")
    assert await repo.load_tool_ledger(run.scope, run.run_id) == ledger
    assert await repo.load_messages(run.scope, run.run_id) == messages
    limit = "a" * (16 * 1024)
    ordinary = RunMessage("user", 1, RunMessageKind.USER_INPUT, MessageRole.USER, _BODY,
                          metadata={"business": _BODY, **_FAKE})
    small = replace(messages[1], content=limit)
    await repo.save_messages(run.scope, run.run_id, (ordinary, small))
    assert not (directory / "results").exists()
    large = replace(small, content=limit[:-1] + "中")
    await repo.save_messages(run.scope, run.run_id, (ordinary, large))
    assert await repo.load_messages(run.scope, run.run_id) == (ordinary, large)
    raw = json.loads((directory / "messages.json").read_bytes())
    assert raw["messages"][0] == ordinary.to_dict()
    assert len(list((directory / "results").iterdir())) == 1


async def test_tool_failure_projection_restores_terminal_error(tmp_path: Path, run: AgentRun, ledger: ToolCallLedger):
    repo = RunRepositoryAdapter(tmp_path)
    await repo.create_run(run)
    failure = RunError(RunErrorCode.TOOL_OUTCOME_UNCERTAIN, _BODY)
    terminal = replace(run, state=AgentRunState(Ended(RunOutcome.FAILED)), ended_at=_TIME, error=failure)
    failed = RunEvent(run.run_id, run.scope, 2, RunEventType.RUN_FAILED, _TIME, summary=_BODY,
                      data={"error_code": failure.code.value})
    intent = replace(ledger.pending_projection, run=terminal, events=(*ledger.pending_projection.events, failed))
    await repo.save_tool_ledger(replace(ledger, pending_projection=intent), expected_revision=0)
    directory = tmp_path / "runs" / run.run_id
    assert "正文" not in (directory / "tool_calls.json").read_text("utf-8")
    await file_tool_recovery(tmp_path).recover_projection(run.scope, run.run_id)
    assert await repo.load_run(run.scope, run.run_id) == terminal
    assert await repo.find_run(run.run_id) == terminal
    assert await repo.list_runs() == (terminal,)
    assert await repo.load_events(run.scope, run.run_id) == intent.events
    for name in ("run.json", "events.jsonl"):
        assert "正文" not in (directory / name).read_text("utf-8")
    assert list((directory / "results").iterdir()) == [directory / "results" / _DIGEST]


async def test_body_write_failure_preserves_prior_revision(tmp_path: Path, run: AgentRun, ledger: ToolCallLedger):
    repo = RunRepositoryAdapter(tmp_path)
    await repo.create_run(run)
    original = ToolCallLedger(run.scope, run.run_id, 1, ())
    await repo.save_tool_ledger(original, expected_revision=0)
    with patch("dotclaw.runtime.adapters.tool_payloads.write_text_atomic", side_effect=OSError("正文写入中断")):
        with pytest.raises(OSError, match="正文写入中断"):
            await repo.save_tool_ledger(replace(ledger, revision=2, pending_projection=None), expected_revision=1)
    assert await repo.load_tool_ledger(run.scope, run.run_id) == original


async def test_pending_legacy_checkpoint_and_success_share_body(tmp_path: Path, run: AgentRun, ledger: ToolCallLedger):
    repo = RunRepositoryAdapter(tmp_path)
    await repo.create_run(run)
    old = ledger.calls[0]
    result = replace(old.result, status=ToolOutcomeStatus.COMPLETED, error=None)
    record = replace(old, state=ToolCallState.SUCCEEDED, result=result, last_error=None)
    pending = {"tool_calls": [record.call.to_dict()]}
    checkpoint = RunCheckpoint("old", run.run_id, run.scope, 1, 0, 1, pending, {})
    intent = replace(ledger.pending_projection, base_checkpoint=checkpoint, events=())
    updated = replace(ledger, calls=(record,), pending_projection=intent)
    await repo.save_tool_ledger(updated, expected_revision=0)
    assert pending["tool_calls"][0]["arguments"]["nested"][1]["0"] == _BODY
    assert await repo.load_tool_ledger(run.scope, run.run_id) == updated
    directory = tmp_path / "runs" / run.run_id
    assert "正文" not in (directory / "tool_calls.json").read_text("utf-8")
    assert list((directory / "results").iterdir()) == [directory / "results" / _DIGEST]
