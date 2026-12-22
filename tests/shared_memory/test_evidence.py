"""验证运行结束后的来源保真、交错重建和回执可见性。"""

from dataclasses import replace
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from dotclaw.common.tool_replay import ToolExecutionEvidence
from dotclaw.context.provider import _memory_text
from dotclaw.runtime.adapters.in_memory_run_repository import InMemoryRunRepository
from dotclaw.runtime.application.dto import ConversationMessage, InputSnapshot
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, AgentRun, MessageRole, RunMessage, RunMessageKind, ToolCall
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.runtime.domain.state import AgentRunState, Ended, RunOutcome
from dotclaw.runtime.domain.tool_recovery import (
    ToolCallKind, ToolCallLedger, ToolCallRecord, ToolCallState, ToolEffectCertainty,
    ToolOutcomeOrigin, ToolOutcomeSnapshot, ToolOutcomeStatus,
)
from dotclaw.shared_memory.capture import build_auto, pending_writes, rebuild_write
from dotclaw.shared_memory.delivery import deliver, target_for
from dotclaw.shared_memory.input import direct_input
from dotclaw.shared_memory.port import HubError, WriteRequest
from dotclaw.shared_memory.use import MemoryInputError, MemoryUse, displayed
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.shared_memory import Change, Lookup

from dotclaw.config.settings import SharedMemoryConfig

CONFIG = SharedMemoryConfig("http://hub.test/v1/hub", "test", "default", "default", "desk", "TOKEN")


STAMP = "2026-12-21T12:00:00+00:00"
TEXT = "😀 密钥synthetic。记住部署完成。请不要再主动提这件事。"


@pytest.fixture
def turn():
    scope = RunScope(RunScopeKind.SESSION, "desk", "S")
    run = AgentRun(
        "run", scope, "helper", AgentRunState(Ended(RunOutcome.COMPLETED)), STAMP,
        AgentPolicySnapshot("helper", "v1", "test", 4), "input", final_message_id="final",
        memory={"target": target_for(CONFIG), "session": "S", "auto": True, "at": 100},
    )
    return run, RunMessage("input", 1, RunMessageKind.USER_INPUT, MessageRole.USER, TEXT)


def _lookup(sequence, version, use, ref="M1"):
    item = dict(ref=ref, memory_id=version, fact_id="F1", content="部署完成。", use=use, state="current")
    return RunMessage(f"lookup{sequence}", sequence, RunMessageKind.TOOL_RESULT, MessageRole.TOOL,
                      json.dumps({"memories": {"normal": [item]}}), name="builtin.memory.lookup")


def _change(sequence, args, status="pending"):
    key = f"key-{sequence}"
    call = ToolCall(str(sequence), "builtin.memory.change", args)
    payload = dict(request_id=f"desk:run:{key}", status=status, ref=f"R{sequence}")
    msg = RunMessage(f"result{sequence}", sequence, RunMessageKind.TOOL_RESULT, MessageRole.TOOL,
                     json.dumps(payload), tool_call_id=call.call_id, name=call.name)
    record = ToolCallRecord(
        "run", call, f"request{sequence}", 0, ToolCallKind.ORDINARY, ToolCallState.SUCCEEDED,
        attempt=1, idempotency_key=key,
        result=ToolOutcomeSnapshot(
            ToolOutcomeStatus.COMPLETED, msg.content, None, msg.message_id, STAMP, ToolEffectCertainty.KNOWN,
            origin=ToolOutcomeOrigin.EXECUTION, execution_evidence=ToolExecutionEvidence.RETURNED,
        ),
    )
    return msg, record


def _final(sequence, answer):
    return RunMessage("final", sequence, RunMessageKind.FINAL_RESPONSE, MessageRole.ASSISTANT, answer)


def test_interleaved_recovery_preserves_input_and_seen_use(turn):
    run, user = turn
    use = MemoryUse(None, CONFIG, None, secrets=("synthetic",))
    first, a = _change(3, dict(mode="quiet", ref="M1", instruction="请不要再主动提这件事。"))
    second, b = _change(5, dict(mode="remember", instruction="记住部署完成。", statement="部署完成。"))
    third, c = _change(6, b.call.arguments, "done")
    messages = (user, _lookup(2, "V1", "normal"), first, _lookup(4, "V1", "quiet"), second,
                third, _final(7, "密钥synthetic。部署完成。"))
    ledger = ToolCallLedger(run.scope, run.run_id, 1, (a, b, c))
    pending = pending_writes(run, messages, ledger)
    assert len(pending) == 2 and "部署" not in json.dumps(pending, ensure_ascii=False)
    quiet, remember = [rebuild_write(use, run, messages, ledger, p) for p in pending]
    assert quiet.target == "V1" and quiet.expected_use == "normal"
    assert remember == use.build_write(run, messages[:4], Change(**b.call.arguments), "key-5")
    auto = build_auto(use, run, messages, finished_at=110)
    assert auto.request_id not in (quiet.request_id, remember.request_id)
    assert "synthetic" not in auto.model_dump_json()
    original, answer = auto.messages
    assert original.message == quiet.source.message == remember.source.message == "run:input"
    assert original.at == quiet.source.at == remember.source.at == 100
    assert original.content == quiet.content == remember.content == "😀 密钥[redacted]。记住部署完成。请不要再主动提这件事。"
    assert original.content[slice(*remember.span)] == "部署完成。"
    assert answer.at == 110 and answer.actor == "helper" and answer.message == "run:final"
    assert answer.content[slice(*answer.references[0].span)] == "部署完成。"
    assert answer.references[0].memory_id == "V1"
    with pytest.raises(MemoryInputError):
        rebuild_write(use, run, messages, ledger, {**pending[0], "request_id": "changed"})
    with pytest.raises(MemoryInputError):
        rebuild_write(use, run, messages[1:], ledger, pending[0])


def test_unmarked_restricted_paraphrase_is_not_a_displayed_target(turn):
    run, user = turn
    messages = (user, _lookup(2, "V1", "quiet"), _lookup(3, "V2", "normal", "M2"),
                _final(4, "已经按时办好。"))
    assert not displayed(messages, messages[-1].content)
    auto = build_auto(MemoryUse(None, CONFIG, None), run, messages, finished_at=110)
    assert auto.model_dump(exclude_none=True)["messages"][1]["references"] == [{"memory_id": "V1"}]


async def test_adjacent_receipt_is_local_and_contains_no_second_copy(turn):
    run, user = turn
    runs = InMemoryRunRepository()
    op, _ = _change(2, dict(mode="remember", instruction="记住部署完成。", statement="部署完成。"))
    final = _final(3, "待确认。")
    entry = dict(mode="remember", ref="R2", request_id="desk:run:key-2", status="done", outcome="saved")
    run = replace(run, memory={**run.memory, "delivery": [entry]})
    await runs.create_run(run)
    await runs.save_messages(run.scope, "run", (user, op, final))
    snapshot = InputSnapshot((ConversationMessage("final", MessageRole.ASSISTANT, final.content, STAMP),), 1)
    data = await direct_input(CONFIG, runs, run.scope, "S", snapshot, "run")
    assert data["receipts"] == [entry] and "部署" not in json.dumps(data, ensure_ascii=False)
    next_run = replace(run, run_id="next", memory=data)
    await runs.create_run(next_run)
    use = MemoryUse(None, CONFIG, runs)
    context = ToolExecutionContext(agentrun_id="next", input_message_id="input", scope=run.scope)
    assert await use.lookup(Lookup(view="receipt", ref="R2"), context) == entry
    prompt = await _memory_text(None, AsyncMock(memory_input=data))
    assert "saved" in prompt and "R2" in prompt and "desk:run:key-2" not in prompt
    other = await direct_input(CONFIG, runs, run.scope, "other", snapshot, "run")
    assert "receipts" not in other


async def test_resubmit_rechecks_deleted_source_after_receipt_lookup(fake_hub, hub_examples):
    hub, responses, calls = fake_hub
    responses.append(httpx.Response(404))
    request = WriteRequest(**hub_examples["auto"])
    before = AsyncMock(side_effect=MemoryInputError("原会话已删除"))
    with pytest.raises(MemoryInputError):
        await deliver(hub, CONFIG, target_for(CONFIG), request.request_id, sent=True, before_submit=before)
    before.assert_awaited_once()
    assert [r.method for r in calls] == ["GET", "GET"]
    responses.append(httpx.Response(404))
    with pytest.raises(HubError, match="not_found"):
        await deliver(hub, CONFIG, target_for(CONFIG), request.request_id, sent=True, cancelled=True, before_submit=before)
    before.assert_awaited_once()
