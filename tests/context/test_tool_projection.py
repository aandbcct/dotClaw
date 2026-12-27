"""用合成事实验证工具投影及生产上下文构建、恢复。"""

import json
from copy import deepcopy
from dataclasses import replace

import pytest

from dotclaw.context import ContextDependencies, build_context_provider
from dotclaw.context.tool_projection import project_tool_messages
from dotclaw.runtime.application.execution import RunBudget, RunExecutionView
from dotclaw.runtime.domain.context import ContextVersion
from dotclaw.runtime.domain.events import RunEvent, RunEventType
from dotclaw.runtime.domain.facts import MessageRole, RunMessage, RunMessageKind, ToolCall
from dotclaw.runtime.domain.state import AgentRunState, Running, RunStage
from tests.runtime_v2.test_tool_correction_targeted import _BudgetPolicy, _tool_request


def _messages(*pairs):
    assistant = RunMessage("context-run-a-1", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT,
                           "保留说明", tool_calls=tuple(call for call, _ in pairs))
    return (assistant, *(RunMessage(f"context-run-a-{i}", i, RunMessageKind.TOOL_RESULT,
                                    MessageRole.TOOL, text, call.call_id, call.name)
                         for i, (call, text) in enumerate(pairs, 2)))


def _size(messages):
    return sum(len(json.dumps(call.arguments, ensure_ascii=False, separators=(",", ":")))
               for call in messages[0].tool_calls) + sum(len(m.content) for m in messages[1:])


@pytest.mark.parametrize("width", [0, 8000])
def test_task_page_does_not_claim_there_are_no_reminders(width):
    page = {"operation": "tasks.query", "outcome": "succeeded", "reminder_refs": [],
            "data": {"kind": "task_page", "items": [{"id": "t1", "title": "事项" + "甲" * width}]}}
    detail = {"operation": "tasks.get", "outcome": "succeeded", "reminder_refs": [],
              "data": {"kind": "task_detail", "reminders": []}}
    messages = _messages(
        (ToolCall("a", "builtin.assistant.tasks.query", {}), json.dumps(page, ensure_ascii=False)),
        (ToolCall("b", "builtin.assistant.tasks.get", {"task_id": "t1"}), json.dumps(detail)),
    )
    projected = project_tool_messages(messages)
    for result in (projected, project_tool_messages(projected, compact=True)):
        current = json.loads(result[1].content)
        assert "reminder_refs" not in current
        assert "未查询提醒" in current["message"] and "builtin.assistant.tasks.get" in current["message"]
        assert json.loads(result[2].content) == detail
        if not width:
            assert current["data"]["items"][0]["id"] == "t1"
    assert json.loads(messages[1].content) == page


def test_sandbox_truncation_does_not_offer_unavailable_lookup():
    messages = _messages((ToolCall("a", "builtin.sandbox.execute", {"code": "x" * 9000}), "y" * 9000))
    call, result = project_tool_messages(messages)
    for value in (call.tool_calls[0].arguments, json.loads(result.content)):
        assert value["truncated"] and "ref" not in value


def test_multi_call_recent_first_bounded_pair_and_compact():
    messages = _messages(*(
        (ToolCall(str(i), "mcp.fake.op", {"path": str(i), "body": "参" * 9000}), "正文" * 5000)
        for i in range(9)
    ))
    original = deepcopy(messages)
    projected = project_tool_messages(messages)
    compact = project_tool_messages(projected, compact=True)
    assert messages == original
    assert projected == project_tool_messages(messages)
    assert _size(projected) <= 24000 and _size(compact) <= 6000
    assert _size(compact) < _size(projected)
    for batch in (projected, compact):
        assert batch[0].content == "保留说明"
        assert [call.call_id for call in batch[0].tool_calls] == [m.tool_call_id for m in batch[1:]]
        for call, message in zip(batch[0].tool_calls, batch[1:], strict=True):
            assert call.arguments["path"] == call.call_id
            assert call.arguments["ref"] == json.loads(message.content)["ref"] == f"run-a:{call.call_id}"
            assert json.loads(message.content)["truncated"]
        assert "body" not in batch[0].tool_calls[0].arguments
        assert "正文" not in batch[1].content
        assert "正文" in batch[-1].content and "参" in batch[0].tool_calls[-1].arguments["body"]
        assert "status" not in json.loads(batch[-1].content)


def test_only_rereadable_results_get_a_reference_and_excerpts_keep_the_source():
    original = _messages(
        (ToolCall("a", "builtin.awareness.events.get", {"event_id": "event"}), "合成证据" * 3000),
        (ToolCall("b", "builtin.results.read", {"ref": "older:original"}),
         json.dumps({"ref": "older:original", "text": "正文" * 6000}, ensure_ascii=False)),
        (ToolCall("c", "mcp.fake.op", {}), json.dumps({"ref": "fake:ref", "text": "x" * 8000})),
    )
    projected = project_tool_messages(original)
    for messages in (projected, project_tool_messages(projected, compact=True)):
        assert "ref" not in json.loads(messages[1].content)
        assert json.loads(messages[2].content)["ref"] == "older:original"
        assert json.loads(messages[3].content)["ref"] == "run-a:c"


def test_uncertain_feedback_receipt_memory_and_redaction():
    error = {"message": "故障" * 10000, "effect_certainty": "unknown", "status": "failed",
             "constraint": "tool_blocked_uncertain", "error_code": "TOOL_OUTCOME_UNCERTAIN",
             "blocked_tool_name": "op", "execution_evidence": "unknown"}
    messages = _messages(
        (ToolCall("a", "op", {"nested": [{"api_key": "synthetic-A"}]}), json.dumps(error)),
        (ToolCall("b", "builtin.tools.load", {"names": ["op"]}), '{"loaded": ["op"]}'),
        (ToolCall("c", "builtin.memory.lookup", {}), '{"unavailable":true}'),
        (ToolCall("d", "op", {}), '{"temporary_material":"synthetic-B","text":"Bearer synthetic-C"}'),
        (ToolCall("e", "op", {}), "password=synthetic-D"),
    )
    for compact in (True, False):
        batch = project_tool_messages(messages, compact=compact)
        assert "synthetic-" not in str(batch)
        assert batch[2:4] == messages[2:4]
        actual = json.loads(batch[1].content)
        assert actual["message"].startswith("故障")
        assert all(actual[key] == error[key] for key in error if key != "message")
        assert actual["ref"] == "run-a:a"


def test_boundary_short_output_and_structured_list():
    messages = _messages(
        (ToolCall("a", "op", {}), "a" * 6000),
        (ToolCall("b", "op", {}), json.dumps({"items": list(range(5000)), "total": 5000, "has_more": False})),
        (ToolCall("c", "op", {}), "{" + "\n" * 6000),
    )
    batch = project_tool_messages(messages)
    assert batch[1] == messages[1]
    assert max(len(message.content) for message in batch) <= 6000
    data = json.loads(batch[2].content)
    assert data["total"] == 5000 and data["has_more"] is False
    assert 0 < len(data["items"]) < 5000 and data["items"][0] == 0
    assert json.loads(batch[3].content)["preview"].startswith("{")


def test_nested_mcp_preview_is_redacted_before_clipping():
    payload = {"content": [{"password": "synthetic-private", "text": "示例" * 9000}]}
    messages = _messages((ToolCall("one", "mcp.fake.read", {}), json.dumps(payload)))
    result = project_tool_messages(messages)[1].content
    assert len(result) <= 6000 and "synthetic-private" not in result
    assert "示例" in json.loads(result)["preview"]


@pytest.mark.asyncio
async def test_provider_replay_reloads_with_current_grants_and_preserves_facts():
    request = _tool_request("projection")
    names = ("base", "a", "b", "c", "revoked")
    policy = await _BudgetPolicy(5, 3, names).resolve(request)
    policy.policy_data["default_tool_names"] = ["base"]
    for item in policy.policy_data["tools"]:
        item["description"] = "大" * (25000 if item["name"] in {"base", "c"} else 13000)
    messages = _messages((ToolCall("a", "a", {"body": "参" * 10000}), "文" * 12000))
    original = deepcopy(messages)
    execution = RunExecutionView(
        "real-run", request.scope, policy, AgentRunState(Running(RunStage.CALLING_LLM)),
        RunBudget(5), 2, None, run_messages=messages, loaded_tool_names=("a", "b", "revoked"),
        run_events=(RunEvent("real-run", request.scope, 1, RunEventType.TOOL_COMPLETED, "",
                             data={"result_message_id": messages[-1].message_id, "status": "completed"}),),
    )
    provider = build_context_provider(ContextDependencies(granted_tool_names=lambda _: names[:-1]))
    first = await provider.build(request, execution)
    assert [tool.name for tool in first.tools] == ["base", "b"]
    assert first.metadata.truncation_applied
    assert first.metadata.fact_reference_message_ids == tuple(m.message_id for m in messages)
    assert json.loads(first.messages[-1].content)["ref"] == "real-run:a"
    assert json.loads(first.messages[-1].content)["tool_status"] == "completed"
    version = ContextVersion(1, "", first.metadata.slot_snapshots, "", "")
    for loaded, expected in [(("b", "a"), "a"), (("a", "c"), "c")]:
        replay = replace(execution, active_context_version=version, replay_active_context=True,
                         loaded_tool_names=loaded)
        restored = await provider.build(request, replay)
        assert restored.messages == first.messages
        assert [tool.name for tool in restored.tools] == ["base", expected]
        assert len(restored.tools[0].description) == 25000
    no_tools = replace(request, profile=replace(request.profile, context_slots=("run_messages",)))
    assert not (await provider.build(no_tools, execution)).tools
    assert not (await provider.build(no_tools, replay)).tools
    assert execution.run_messages == original
    restricted = build_context_provider(ContextDependencies(granted_tool_names=lambda _: ("base",)))
    for view in (execution, replay):
        redacted = await restricted.build(request, view)
        assert redacted.messages[0].tool_calls[0].arguments == {}
        assert json.loads(redacted.messages[-1].content) == {"unavailable": True}
        assert redacted.messages[-1].tool_call_id == "a"
    assert execution.run_messages == original
    with pytest.raises(ValueError, match="缺少唯一真实结果"):
        await provider.build(request, replace(execution, run_messages=messages[:1]))


@pytest.mark.asyncio
async def test_pressure_replay_keeps_omissions_and_counts_actual_arguments():
    from dotclaw.runtime.adapters.tiktoken_token_counter import _countable_contents
    from dotclaw.runtime.application.engine import _token_request

    request = _tool_request("pressure")
    policy = await _BudgetPolicy(5, 3, ("op",)).resolve(request)
    messages = _messages(*(
        (ToolCall(f"c{i}", "op", {"body": str(i) * 5000}), chr(65 + i) * 5000) for i in range(3)
    ))
    execution = RunExecutionView(
        "real-run", request.scope, policy, AgentRunState(Running(RunStage.CALLING_LLM)),
        RunBudget(5), 4, None, run_messages=messages,
    )
    provider = build_context_provider(ContextDependencies())
    first = await provider.build(request, execution)
    compact = provider.reduce_tools(first)
    assert "A" * 100 not in compact.messages[1].content
    version = ContextVersion(1, "", compact.metadata.slot_snapshots, "", "")
    restored = await provider.build(request, replace(execution, active_context_version=version, replay_active_context=True))
    assert restored.messages == compact.messages
    counted = _countable_contents(_token_request(restored, request, messages, "cl100k_base"))
    for call in restored.messages[0].tool_calls:
        assert json.dumps(call.arguments, ensure_ascii=False) in counted
    assert "0" * 5000 not in "".join(counted)
    assert "C" * 5000 not in "".join(counted)
