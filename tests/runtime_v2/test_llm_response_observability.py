"""被拒绝/空模型响应仍记录真实调用，禁止变成工具执行授权。"""

from unittest.mock import AsyncMock
import json

import pytest

from dotclaw.runtime.adapters import LLMProxyAdapter
from dotclaw.runtime.application.engine import ContextBudgetRejected
from dotclaw.runtime.domain.events import RunEventType
from dotclaw.runtime.domain.facts import MessageRole, RunErrorCode, RunMessage, RunMessageKind, ToolCall
from tests.llm.test_empty_model_response import _proxy
from tests.runtime_v2.test_runtime_engine import _engine, _request


@pytest.mark.parametrize("kind", ["unbound_tools", "empty_response"])
@pytest.mark.parametrize("usage", [{"input_tokens": 17, "output_tokens": 5}, {}, {"input_tokens": 0, "output_tokens": 0}, {"input_tokens": 17}])
async def test_rejected_response_records_call_usage_and_safe_evidence_without_tool_execution(tmp_path, kind, usage):
    engine = _engine(tmp_path)
    calls = (ToolCall("rejected-call", "unbound-tool", {"credential": "SECRET_ARGUMENT"}),) if kind == "unbound_tools" else ()
    response = RunMessage("provider-response", 0, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT,
        "SECRET_RESPONSE" if calls else "", tool_calls=calls, metadata=usage)
    engine._llm_port.complete = AsyncMock(return_value=response)
    engine._tool_port.execute = AsyncMock(side_effect=AssertionError("未绑定工具不能执行"))
    result = await engine.execute(_request("observation"))
    assert result.error.code is (RunErrorCode.INVALID_STATE if calls else RunErrorCode.EMPTY_MODEL_RESPONSE)
    repository = engine._run_repository
    run = await repository.find_run(result.run_id)
    assert run.statistics.llm_call_count == 1
    assert (run.statistics.tokens_in, run.statistics.tokens_out) == (usage.get("input_tokens", 0), usage.get("output_tokens", 0))
    events = await repository.load_events(run.scope, run.run_id)
    completed = [event for event in events if event.event_type is RunEventType.LLM_COMPLETED]
    assert len(completed) == 1 and completed[0].data["completion_kind"] == kind
    assert completed[0].data["input_tokens"] == usage.get("input_tokens")
    assert completed[0].data["output_tokens"] == usage.get("output_tokens")
    assert completed[0].data["usage_complete"] is all(key in usage for key in ("input_tokens", "output_tokens"))
    assert completed[0].data["context_version"] == run.active_context_version
    messages = await repository.load_messages(run.scope, run.run_id)
    saved = next(message for message in messages if message.message_id in completed[0].message_ids)
    if calls:
        assert [(call.call_id, call.name, call.arguments) for call in saved.tool_calls] == [("rejected-call", "unbound-tool", {})]
        assert saved.content == ""
    assert "SECRET_ARGUMENT" not in json.dumps(saved.to_dict())
    assert "SECRET_RESPONSE" not in json.dumps(saved.to_dict())
    assert not any(event.event_type is RunEventType.TOOL_STARTED for event in events)
    assert await repository.load_tool_ledger(run.scope, run.run_id) is None
    engine._tool_port.execute.assert_not_awaited()
    engine._llm_port.complete.assert_awaited_once()
    assert "SECRET" not in json.dumps([event.to_dict() for event in events])


async def test_actual_empty_provider_attempt_is_counted_with_unknown_usage(tmp_path):
    engine = _engine(tmp_path)
    proxy, _, client = _proxy([])
    engine._llm_port = LLMProxyAdapter(proxy)
    result = await engine.execute(_request("empty-provider"))
    client.chat.assert_called_once()
    run = await engine._run_repository.find_run(result.run_id)
    assert run.statistics.llm_call_count == 1
    completed = [event for event in await engine._run_repository.load_events(run.scope, run.run_id) if event.event_type is RunEventType.LLM_COMPLETED]
    assert len(completed) == 1
    assert completed[0].data["input_tokens"] is None and completed[0].data["output_tokens"] is None
    assert completed[0].data["usage_complete"] is False


async def test_context_budget_failure_does_not_invent_provider_attempt(tmp_path):
    engine = _engine(tmp_path)
    engine._prepare_context = AsyncMock(side_effect=ContextBudgetRejected("输入超预算"))
    engine._llm_port.complete = AsyncMock(side_effect=AssertionError("预算拒绝不能调用模型"))
    result = await engine.execute(_request("budget-before-provider"))
    assert result.error.code is RunErrorCode.CONTEXT_BUDGET
    run = await engine._run_repository.find_run(result.run_id)
    assert run.statistics.llm_call_count == 0
    assert not any(event.event_type is RunEventType.LLM_COMPLETED for event in await engine._run_repository.load_events(run.scope, run.run_id))
    engine._llm_port.complete.assert_not_awaited()
