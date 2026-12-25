"""任务首查、快照重放、独立补查及上下文超限回归。"""

from dataclasses import replace
import json

import httpx
import pytest

from dotclaw.config.settings import SharedMemoryConfig
from dotclaw.context.defaults import build_context_provider
from dotclaw.context.ports import ContextDependencies
from dotclaw.runtime.adapters.tiktoken_token_counter import TiktokenTokenCounter
from dotclaw.runtime.application.context_budget import TokenCountResult
from dotclaw.runtime.application.execution import RunBudget, RunExecution
from dotclaw.runtime.domain.context import context_version_from_dict, new_context_version
from dotclaw.runtime.domain.facts import MessageRole, RunMessage, RunMessageKind, ToolCall
from dotclaw.runtime.domain.scope import RunProfile
from dotclaw.runtime.domain.state import AgentRunState, Running, RunOutcome, RunStage
from dotclaw.shared_memory.capture import build_auto
from dotclaw.shared_memory.delivery import target_for
from dotclaw.shared_memory.task import encode_batch, task_recall
from dotclaw.shared_memory.use import MemoryInputError, MemoryUse, displayed, visible_memory
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.shared_memory import Change, Lookup
from tests.runtime_v2.test_e4_runtime_safety import (
    BudgetPolicy, FinalLLM, FlakyLLM, ScriptedCompactor, ScriptedCounter, _engine, _request,
)


LOOKUP = "builtin.memory.lookup"
CONFIG = SharedMemoryConfig("http://hub.test/v1/hub", "test", "default", "default", "desk", "TOKEN")
GOAL = "请查部署事项" + "。" * 250 + "青禾试用"
DATA = {"target": target_for(CONFIG), "task": GOAL, "role": "developer", "conditions": {"site": "synthetic"}}


class Policy(BudgetPolicy):
    async def resolve(self, request):
        policy = await super().resolve(request)
        policy.policy_data["tools"][0]["name"] = LOOKUP
        return policy


def task_request():
    return replace(_request(), memory_input=DATA, profile=RunProfile(
        ("tools", "history_compressions", "conversation", "memory", "run_messages"), "", 4, True,
    ))


def setup_task(tmp_path, fake_hub, counter, llm, grants=None):
    compactor = ScriptedCompactor()
    engine, runs = _engine(tmp_path, counter, compactor, llm, policy_port=Policy())
    use = MemoryUse(fake_hub[0], CONFIG, runs, secrets=["synthetic"])
    engine._context_port = build_context_provider(ContextDependencies(memory_use=use, granted_tool_names=grants))
    return engine, runs, use, compactor


@pytest.mark.parametrize("empty", [False, True])
async def test_compression_and_interruption_do_not_recall_twice(tmp_path, fake_hub, hub_examples, empty):
    _, responses, calls = fake_hub
    batch = hub_examples["recall"]
    if empty:
        batch["memories"]["normal"].clear()
        batch["objects"].clear()
    responses.append(batch)
    engine, runs, use, compactor = setup_task(tmp_path, fake_hub, ScriptedCounter(100), FlakyLLM())
    request = task_request()
    interrupted = await engine.execute(request)
    assert isinstance(interrupted.state.mode, Running), interrupted.error
    assert len(compactor.requests) == 1
    assert [call.url.path for call in calls] == ["/v1/hub/identity", "/v1/hub/recall"]
    body = json.loads(calls[-1].content)
    assert body["query"] == GOAL and body["context"]["task"] == GOAL
    assert body["context"]["conditions"] == {"site": "[redacted]"}
    assert body["raw_limit"] == 0 and body["purpose"] == "auto"
    assert "当前问题" not in str(body)
    engine._context_port = build_context_provider(ContextDependencies(memory_use=use))
    finished = await engine.resume_run(interrupted.run_id, None)
    assert finished.state.outcome() == RunOutcome.COMPLETED, finished.error
    assert len(calls) == 2
    versions = await runs.load_context_versions(request.scope, interrupted.run_id)
    assert len(versions) == 1
    memory = next(slot for slot in versions[0].slots if slot.slot_id == "memory")
    normal = json.loads(memory.content.text)["memories"]["normal"]
    assert bool(normal) != empty
    if normal:
        assert "青禾" in normal[0]["content"]


async def test_task_lookup_reuses_snapshot_and_distinguishes_new_clue(tmp_path, fake_hub, hub_examples):
    _, responses, calls = fake_hub
    responses.extend([hub_examples["recall"], hub_examples["hops"]])
    engine, runs, use, _ = setup_task(tmp_path, fake_hub, ScriptedCounter(8), FinalLLM())
    request = task_request()
    result = await engine.execute(request)
    context = ToolExecutionContext(agentrun_id=result.run_id, scope=request.scope, input_message_id="input-1")
    original = await use.lookup(Lookup(query=GOAL), context)
    assert original["memories"]["normal"][0]["ref"] == "M1"
    assert len(calls) == 2
    followup = await use.lookup(Lookup(query="新线索：服务超时"), context)
    assert followup["links"][0]["refs"] == ["M2"]
    assert len(calls) == 3
    assert json.loads(calls[-1].content)["context"]["role"] == "developer"


async def test_offline_is_not_cached_as_empty(tmp_path, fake_hub, hub_examples):
    _, responses, calls = fake_hub
    responses.extend([httpx.Response(503), hub_examples["recall"]])
    engine, _, use, _ = setup_task(tmp_path, fake_hub, ScriptedCounter(8), FinalLLM())
    request = task_request()
    result = await engine.execute(request)
    assert result.state.outcome() == RunOutcome.COMPLETED
    context = ToolExecutionContext(agentrun_id=result.run_id, scope=request.scope, input_message_id="input-1")
    assert (await use.lookup(Lookup(query=GOAL), context))["objects"]
    assert [r.url.path for r in calls] == ["/v1/hub/identity", "/v1/hub/recall"] * 2


async def test_revoke_before_replay_removes_snapshot(tmp_path, fake_hub, hub_examples):
    _, responses, calls = fake_hub
    responses.append(hub_examples["recall"])
    allowed = [LOOKUP]
    engine, runs, _, _ = setup_task(tmp_path, fake_hub, ScriptedCounter(8), FlakyLLM(), lambda _: allowed)
    request = task_request()
    interrupted = await engine.execute(request)
    allowed.clear()
    finished = await engine.resume_run(interrupted.run_id, None)
    assert finished.state.outcome() == RunOutcome.COMPLETED
    versions = await runs.load_context_versions(request.scope, interrupted.run_id)
    assert all(slot.slot_id != "memory" for slot in versions[-1].slots)
    assert len(calls) == 2


@pytest.mark.parametrize("parent", [False, True])
async def test_frozen_approval_blocks_prefetch_after_policy_relaxed(tmp_path, fake_hub, parent):
    engine, _, _, _ = setup_task(tmp_path, fake_hub, ScriptedCounter(8), FinalLLM())
    request = task_request()
    policy = await Policy().resolve(request)
    frozen = {"global_rules": {}, "approval_commands": [LOOKUP]}
    policy.policy_data["resource_policy"] = {"parents": [frozen]} if parent else frozen
    execution = RunExecution("task", request, policy, AgentRunState(Running(RunStage.CALLING_LLM)), RunBudget(4))
    await engine._context_port.build(request, execution.view())
    assert not fake_hub[2]


async def test_no_task_or_permission_no_prefetch(tmp_path, fake_hub):
    engine, _, _, _ = setup_task(tmp_path, fake_hub, ScriptedCounter(8), FinalLLM(), lambda _: ())
    for data in (DATA, {"target": target_for(CONFIG), "session": "S"}):
        request = replace(task_request(), memory_input=data)
        result = await engine.execute(request)
        assert result.state.outcome() == RunOutcome.COMPLETED
    assert not fake_hub[2]


async def test_oversized_tool_result_preserves_pair_and_original(tmp_path, fake_hub, hub_examples):
    class Counter(ScriptedCounter):
        async def count(self, request):
            self.requests.append(request)
            return TokenCountResult(100 if any("青禾" in m.content for m in request.run_messages) else 5)

    counter = Counter(100)
    engine, runs, use, _ = setup_task(tmp_path, fake_hub, counter, FinalLLM())
    request = replace(task_request(), memory_input={"target": target_for(CONFIG), "session": "S"})
    call = ToolCall("lookup", LOOKUP, {"query": "青禾"})
    hub_examples["recall"]["memories"]["normal"][0].update(ref="M1", use="quiet")
    text = encode_batch({**hub_examples["recall"], "notice": "过去材料", "lookup_key": "known"})
    messages = (
        RunMessage("input-1", 1, RunMessageKind.USER_INPUT, MessageRole.USER, "当前问题"),
        RunMessage("ask", 2, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "", tool_calls=(call,)),
        RunMessage("answer", 3, RunMessageKind.TOOL_RESULT, MessageRole.TOOL, text, "lookup", LOOKUP),
    )
    execution = RunExecution("task", request, await Policy().resolve(request),
                             AgentRunState(Running(RunStage.CALLING_LLM)), RunBudget(4), run_messages=messages)
    bundle = await engine._context_port.build(request, execution.view())
    reduced, decision = await engine._measure_context(bundle, request, execution.policy.policy_data, list(messages))
    assert len(counter.requests) == 2 and decision.input_tokens == 5
    assert counter.requests[-1].run_messages[-1].content == reduced.messages[-1].content
    assert reduced.messages[-1].tool_call_id == reduced.messages[-2].tool_calls[0].call_id
    assert json.loads(reduced.messages[-1].content) == {"truncated": True}
    assert reduced.messages[-3].content == "当前问题"
    assert messages[-1].content == text
    version = new_context_version(1, reduced.metadata.slot_snapshots, "context", "tools")
    execution.active_context_version = context_version_from_dict(version.to_dict())
    execution.replay_active_context = True
    replay = await engine._context_port.build(request, execution.view())
    assert replay.messages == reduced.messages
    execution.replay_active_context = False
    later = await engine._context_port.build(request, execution.view())
    assert later.messages == reduced.messages
    assert fake_hub[2] == []
    run_id = await engine.prepare_run(request)
    run = await runs.find_run(run_id)
    await runs.append_context_version(run.scope, run_id, version)
    await runs.set_active_context_version(run.scope, run_id, 1)
    run = replace(await runs.find_run(run_id), final_message_id="final")
    final = RunMessage("final", 4, RunMessageKind.FINAL_RESPONSE, MessageRole.ASSISTANT, "已处理〔M1〕")
    visible, _ = await visible_memory(runs, run, (*messages, final))
    assert not displayed(visible, final.content)
    with pytest.raises(MemoryInputError, match="未见"):
        use.build_write(run, visible, Change(mode="quiet", instruction="当前问题", ref="M1"), "key")
    auto = build_auto(use, run, (*messages, final), finished_at=123, visible=visible)
    assert auto.messages[1].references[0].memory_id == "V1"
    assert auto.messages[1].references[0].span is None


async def test_followup_char_limit_drops_unprovable_path(fake_hub, hub_examples):
    hub, responses, _ = fake_hub
    responses.append(hub_examples["hops"])
    result = await task_recall(MemoryUse(hub, CONFIG, None), DATA, max_chars=600)
    assert result["truncated"] and not result.get("links")
    assert len(encode_batch(result)) <= 600


async def test_real_token_count_collapses_only_overflowing_memory(tmp_path, fake_hub, hub_examples):
    _, responses, calls = fake_hub
    oversized = hub_examples["recall"]
    oversized["memories"]["normal"][0]["content"] = "超长证据" * 2000
    responses.append(oversized)
    engine, runs, _, compactor = setup_task(tmp_path, fake_hub, TiktokenTokenCounter(), FinalLLM())
    engine._policy_port = Policy(context_window=300)
    request = task_request()
    result = await engine.execute(request)
    assert result.state.outcome() == RunOutcome.COMPLETED, result.error
    versions = await runs.load_context_versions(request.scope, result.run_id)
    slot = next(slot for slot in versions[0].slots if slot.slot_id == "memory")
    assert json.loads(slot.content.text)["truncated"] is True
    assert "超长证据" not in slot.content.text and not compactor.requests
    assert len(calls) == 2
