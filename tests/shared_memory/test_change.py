"""用实际工具注册、执行器和运行仓储验证共享记忆调用。"""

from dataclasses import replace
import json

import httpx
import pytest

from dotclaw.config.settings import SharedMemoryConfig
from dotclaw.runtime.adapters.in_memory_run_repository import InMemoryRunRepository
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, AgentRun, MessageRole, RunMessage, RunMessageKind
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.runtime.domain.state import AgentRunState, Ended, Running, RunOutcome, RunStage
from dotclaw.shared_memory.delivery import deliver, target_for
from dotclaw.shared_memory.port import HubError, WriteRequest
from dotclaw.shared_memory.use import MemoryUse, displayed
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.registry import ToolRegistry
from dotclaw.tools.shared_memory import register_shared_memory_tools


LOOKUP = "builtin.memory.lookup"
CHANGE = "builtin.memory.change"
REMEMBER = {"mode": "remember", "instruction": "记住青禾周五试用。", "statement": "青禾周五试用。"}
INPUT = "token 预算。😀 password=secret123，密钥synthetic。记住青禾周五试用。采购也完成。"
CONFIG = SharedMemoryConfig("http://hub.test/v1/hub", "test", "default", "default", "desk", "TOKEN")


@pytest.fixture
async def runtime(fake_hub):
    hub, _, _ = fake_hub
    scope = RunScope(RunScopeKind.SESSION, "desk", "S")
    runs = InMemoryRunRepository()
    use = MemoryUse(hub, CONFIG, lambda: runs, secrets=("synthetic",))
    run = AgentRun(
        "run", scope, "helper", AgentRunState(Running(RunStage.EXECUTING_TOOLS)),
        "2026-12-21T12:00:00+00:00", AgentPolicySnapshot("helper", "v1", "test", 4), "input",
        memory={"target": target_for(CONFIG), "session": "S", "auto": True, "redactions": use.redactions(INPUT)},
    )
    await runs.create_run(run)
    await runs.save_messages(scope, "run", (
        RunMessage("input", 1, RunMessageKind.USER_INPUT, MessageRole.USER, INPUT),
    ))
    registry = ToolRegistry()
    register_shared_memory_tools(registry, use, set())
    executor = ToolExecutor(registry)
    context = ToolExecutionContext(
        agentrun_id="run", scope=scope, agent_id="helper", session_id="S",
        tool_call_id="call", idempotency_key="key", input_message_id="input",
        available_tool_names=(LOOKUP, CHANGE),
    )
    return executor, context, runs, run


def _tool(content, sequence=2):
    return RunMessage(
        f"lookup-{sequence}", sequence, RunMessageKind.TOOL_RESULT, MessageRole.TOOL,
        content, f"call-{sequence}", LOOKUP,
    )


async def test_first_write_and_reentry(runtime, fake_hub, hub_examples):
    executor, context, _, _ = runtime
    _, responses, calls = fake_hub
    receipt = dict(hub_examples["saved"], request_id="desk:run:key")
    responses.extend([httpx.ReadTimeout("offline"), receipt])
    result = await executor.execute_for_runtime(CHANGE, REMEMBER, context, approved=False)
    assert not result.is_error and not result.approval_required, result.output
    assert json.loads(result.output)["status"] == "unknown"
    body = json.loads(calls[1].content)
    assert body["content"].startswith("token 预算。😀")
    assert "secret123" not in body["content"] and "synthetic" not in body["content"]
    assert body["content"][slice(*body["span"])] == REMEMBER["statement"]
    assert body["source"]["message"] == "run:input"
    retry = replace(context, attempt=2)
    recovered = await executor.execute_for_runtime(CHANGE, REMEMBER, retry, approved=False)
    assert json.loads(recovered.output)["outcome"] == "saved"
    assert [c.method for c in calls] == ["GET", "POST", "GET", "GET"]
    responses.extend([httpx.Response(404), receipt])
    await executor.execute_for_runtime(CHANGE, REMEMBER, retry, approved=False)
    assert calls[-2].method == "GET" and calls[-1].content == calls[1].content


@pytest.mark.parametrize("found", [True, False])
async def test_old_inflight_write_without_redactions_only_reads_receipt(runtime, fake_hub, hub_examples, found):
    executor, context, runs, run = runtime
    _, responses, calls = fake_hub
    original = dict(run.memory)
    del original["redactions"]
    await runs.save_run(replace(run, memory=original))
    responses.append(dict(hub_examples["saved"], request_id="desk:run:key") if found else httpx.Response(404))
    result = await executor.execute_for_runtime(CHANGE, REMEMBER, replace(context, attempt=2), approved=False)
    assert [r.method for r in calls] == ["GET", "GET"]
    assert calls[-1].url.path.endswith("/writes/desk:run:key")
    if found:
        assert json.loads(result.output)["outcome"] == "saved"
    else:
        assert result.is_error and "redaction_unknown" in result.output


async def test_cancel_and_changed_target(runtime, fake_hub):
    executor, context, runs, run = runtime
    _, responses, calls = fake_hub
    await runs.save_run(replace(run, state=AgentRunState(Ended(RunOutcome.CANCELLED))))
    responses.append(httpx.Response(404))
    result = await executor.execute_for_runtime(CHANGE, REMEMBER, replace(context, attempt=2), approved=False)
    assert result.is_error and [r.method for r in calls] == ["GET", "GET"]
    target = {**run.memory["target"], "instance_id": "other"}
    await runs.save_run(replace(run, memory={**run.memory, "target": target}))
    result = await executor.execute_for_runtime(CHANGE, REMEMBER, context, approved=False)
    assert result.is_error and len(calls) == 2


@pytest.mark.parametrize("status,retryable,allow,should_post", [
    ("pending", None, True, False), ("running", None, True, False),
    ("failed", False, True, False), ("failed", True, False, False), ("failed", True, True, True),
])
async def test_delivery_budget(fake_hub, hub_examples, status, retryable, allow, should_post):
    hub, responses, calls = fake_hub
    request = WriteRequest(**hub_examples["auto"])
    receipt = dict(hub_examples["saved"], result=None, status=status, error="offline", retryable=retryable)
    responses.extend([receipt, receipt])
    await deliver(hub, CONFIG, target_for(CONFIG), request, sent=True, retry_failed=allow)
    assert sum(r.method == "POST" for r in calls) == int(should_post)


async def test_unknown_outcome_is_not_missing(fake_hub, hub_examples):
    hub, responses, calls = fake_hub
    responses.append(httpx.Response(503))
    with pytest.raises(HubError, match="unavailable"):
        await deliver(hub, CONFIG, target_for(CONFIG), WriteRequest(**hub_examples["auto"]), sent=True)
    assert all(r.method == "GET" for r in calls)


@pytest.mark.parametrize("args", [
    {"query": "我的个人助理项目进度"},
    {"query": "我的个人助理项目进度", "view": "current", "raw": False},
    {"ref": "M1"},
    {"ref": "M1", "view": "current"},
])
async def test_lookup_current(runtime, fake_hub, hub_examples, args):
    executor, context, runs, run = runtime
    _, responses, calls = fake_hub
    previous = [{"ref": "M1", "memory_id": "V1", "fact_id": "F1", "use": "normal"}]
    await runs.save_run(replace(run, memory={**run.memory, "previous": previous}))
    recall = hub_examples["recall"]
    responses.append(recall if "query" in args else recall["memories"]["normal"][0])
    result = await executor.execute_for_runtime(LOOKUP, args, context, approved=False)
    assert not result.is_error, result.output
    identity, request = calls
    assert identity.url.path == "/v1/hub/identity"
    if "query" in args:
        assert request.url.path == "/v1/hub/recall"
        assert json.loads(request.content) == {
            "query": args["query"], "purpose": "auto", "limit": 5, "raw_limit": 0,
        }
    else:
        assert request.url.path == "/v1/hub/memories/V1"
        assert dict(request.url.params) == {"purpose": "auto", "view": "current"}


async def test_lookup_display_and_evidence(runtime, fake_hub, hub_examples):
    executor, context, runs, run = runtime
    _, responses, calls = fake_hub
    responses.extend([hub_examples["recall"], hub_examples["conversation"], hub_examples["hops"]])
    query = {"query": "token 预算 synthetic", "named": "青禾"}
    result = await executor.execute_for_runtime(LOOKUP, query, context, approved=False)
    assert not result.is_error, result.output
    assert json.loads(calls[-1].content)["query"] == "token 预算 [redacted]"
    messages = (*await runs.load_messages(run.scope, run.run_id), _tool(result.output))
    await runs.save_messages(run.scope, run.run_id, messages)
    assert not displayed(messages, "查到了一条")
    assert displayed(messages, "周五试用〔M1〕")[0]["memory_id"] == "V1"
    assert displayed(messages, "青禾周五开始试用。")[0]["ref"] == "M1"
    await executor.execute_for_runtime(LOOKUP, query, context, approved=False)
    assert len(calls) == 2
    await executor.execute_for_runtime(LOOKUP, {"ref": "M1", "view": "source"}, context, approved=False)
    assert dict(calls[-1].url.params) == {"purpose": "auto", "start": "2", "end": "9", "context_turns": "0"}
    other = await executor.execute_for_runtime(LOOKUP, {"query": "其他"}, context, approved=False)
    links = json.loads(other.output)["links"]
    assert [link["refs"] for link in links] == [["M2"], ["M3"]]


@pytest.mark.parametrize("tool,args", [
    (LOOKUP, {}),
    (LOOKUP, {"query": "查", "ref": "M1"}),
    (LOOKUP, {"ref": "M999"}),
    *((LOOKUP, {"query": "查", "view": view}) for view in ("history", "source", "file", "receipt", "exact")),
    (LOOKUP, {"query": "查", "purpose": "explicit"}),
    (LOOKUP, {"query": "查", "named": "不存在"}),
    (LOOKUP, {"query": "查", "objects": ["O999"]}),
    (LOOKUP, {"view": "source", "ref": "V1"}),
    (CHANGE, {**REMEMBER, "statement": "不存在"}),
    (CHANGE, {**REMEMBER, "statement": "。"}),
    (CHANGE, {**REMEMBER, "statement": "synthetic"}),
    (CHANGE, {"mode": "correct", "ref": "V1", "replacement": "任意", "instruction": "青禾"}),
])
async def test_invalid_inputs_never_connect(runtime, fake_hub, tool, args):
    executor, context, _, _ = runtime
    result = await executor.execute_for_runtime(tool, args, context, approved=False)
    assert result.is_error and not fake_hub[2]


async def test_task_cannot_claim_user_authority(runtime, fake_hub):
    executor, context, runs, run = runtime
    await runs.save_run(replace(run, memory={"target": run.memory["target"]}))
    for name, args in [(CHANGE, REMEMBER), (LOOKUP, {"query": "试用", "named": "青禾"})]:
        assert (await executor.execute_for_runtime(name, args, context, approved=False)).is_error
    assert not fake_hub[2]


@pytest.mark.parametrize("mode,use,extra", [
    ("quiet", "normal", {}), ("resume", "quiet", {}), ("resume", "archived", {}),
    ("archive", "normal", {}), ("outdated", "normal", {}),
    ("correct", "outdated", {"replacement": "采购已改为第二批。"}),
])
async def test_change_uses_seen_version_and_use(runtime, fake_hub, hub_examples, mode, use, extra):
    executor, context, runs, run = runtime
    _, responses, calls = fake_hub
    previous = [{"ref": "M1", "memory_id": "V1", "fact_id": "F1", "use": use}]
    await runs.save_run(replace(run, memory={**run.memory, "previous": previous, "redactions": []}))
    text = "请按我的原话更新这条"
    await runs.save_messages(run.scope, run.run_id, (
        RunMessage("input", 1, RunMessageKind.USER_INPUT, MessageRole.USER, text),
    ))
    responses.append(dict(hub_examples["reused"], request_id="desk:run:key"))
    args = {"mode": mode, "ref": "M1", "instruction": text, **extra}
    result = await executor.execute_for_runtime(CHANGE, args, context, approved=False)
    assert not result.approval_required and not result.is_error, result.output
    body = json.loads(calls[-1].content)
    assert body["expected_use"] == use and body["target"] == "V1"
    assert body["content"] == text and len(calls) == 2


async def test_repeated_phrase_location(runtime, fake_hub, hub_examples):
    executor, context, _, _ = runtime
    _, responses, calls = fake_hub
    responses.append(dict(hub_examples["reused"], request_id="desk:run:key"))
    args = {**REMEMBER, "statement": {"text": "。", "before": "试用", "after": "采购"}}
    result = await executor.execute_for_runtime(CHANGE, args, context, approved=False)
    assert not result.is_error, result.output
    body = json.loads(calls[-1].content)
    assert body["span"][0] == body["content"].index("。采购")


async def test_pending_reference_queries_only_its_own_receipt(runtime, fake_hub, hub_examples):
    executor, context, runs, run = runtime
    _, responses, calls = fake_hub
    done = dict(hub_examples["saved"], request_id="desk:run:key")
    responses.extend([dict(done, result=None, status="running"), done])
    change = await executor.execute_for_runtime(CHANGE, REMEMBER, context, approved=False)
    ref = json.loads(change.output)["ref"]
    messages = (*await runs.load_messages(run.scope, run.run_id), replace(_tool(change.output), name=CHANGE))
    await runs.save_messages(run.scope, run.run_id, messages)
    invalid = await executor.execute_for_runtime(
        LOOKUP, {"view": "receipt", "ref": "desk:run:key"}, context, approved=False,
    )
    assert invalid.is_error
    query = {"view": "receipt", "ref": ref}
    result = await executor.execute_for_runtime(LOOKUP, query, context, approved=False)
    assert json.loads(result.output)["outcome"] == "saved"
    await runs.save_messages(run.scope, run.run_id, (*messages, _tool(result.output, 3)))
    again = await executor.execute_for_runtime(LOOKUP, query, context, approved=False)
    assert again.output == result.output
    assert [r.method for r in calls] == ["GET", "POST", "GET"]


async def test_history_cursor_and_file_are_bound_to_seen_evidence(runtime, fake_hub, hub_examples):
    executor, context, runs, run = runtime
    _, responses, calls = fake_hub
    item = hub_examples["recall"]["memories"]["normal"][0]
    item["evidence"] = [{"file_version": "F2", "page": 2, "span": [0, 8]}]
    responses.extend([hub_examples["recall"], hub_examples["file"],
                      {"items": [item], "truncated": True, "next_cursor": "next"}])
    messages = await runs.load_messages(run.scope, run.run_id)
    for args in [
        {"query": "试用"},
        {"ref": "M1", "view": "file", "named": "青禾"},
        {"ref": "M1", "view": "history", "history_quote": "青禾"},
    ]:
        result = await executor.execute_for_runtime(LOOKUP, args, context, approved=False)
        assert not result.is_error, result.output
        messages += (_tool(result.output, len(messages) + 1),)
        await runs.save_messages(run.scope, run.run_id, messages)
    assert calls[2].url.path.endswith("/files/F2/passages")
    assert dict(calls[2].url.params) == {"page": "2", "start": "0", "end": "8", "purpose": "explicit"}
    invalid = await executor.execute_for_runtime(LOOKUP, {**args, "cursor": "unknown"}, context, approved=False)
    assert invalid.is_error and len(calls) == 4
    assert displayed(messages, "青禾周五开始试用。")[0]["ref"] == "M1"
