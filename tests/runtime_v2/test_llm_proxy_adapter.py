"""LLMProxyAdapter 对旧流式 LLM 的转换测试。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest
from tests.runtime_v2.pa5_test_support import followup_scope, runtime_scope

from dotclaw.llm.base import ChatChunk, ChatTextDelta, TextDeltaKind, TokenUsage, ToolCall as LegacyToolCall
from dotclaw.llm.proxy import LLMProxy
from dotclaw.runtime.adapters import LLMProxyAdapter
from dotclaw.runtime.application.dto import ContextBundle, ContextMetadata, LLMOutputEvent, LLMOutputKind, RunAcceptedEvent, ToolDefinition
from dotclaw.runtime.application.execution import RunBudget, RunExecutionView
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, MessageRole, RunMessage, RunMessageKind
from dotclaw.runtime.domain.state import AgentRunState, Created, Running, Suspended, Ended, RunStage, SuspendReason, RunOutcome
from dotclaw.runtime.domain.cancellation import CancellationEffect


class StreamingProxy:
    """记录旧代理输入并返回混合文本与工具调用的替身。"""

    def __init__(self) -> None:
        self.messages = []
        self.tools = []
        self.model = ""
        self.allow_fallback = True

    async def chat(self, messages, tools, model, stream, allow_fallback=True) -> AsyncIterator[ChatChunk]:
        """模拟旧 LLMProxy.chat 的流式输出。"""
        self.messages = messages
        self.tools = tools
        self.model = model
        self.allow_fallback = allow_fallback
        yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, "你好，"),))
        yield ChatChunk(tool_calls=(LegacyToolCall("call-1", "weather", '{"city":"上海"}'),))
        yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, "请稍候"),), finish_reason="stop", usage=TokenUsage(12, 4))


class MixedProxy:
    """先思考后回复的替身，覆盖 reasoning 与 response 双通道。"""

    async def chat(self, messages, tools, model, stream) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.REASONING, "让我想想"),))
        yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, "查到了"),))
        yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.REASONING, "再确认一下"),))
        yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, "上海晴"),), finish_reason="stop", usage=TokenUsage(20, 6))


class ReasoningOnlyProxy:
    """只输出思考过程、不输出 response 的替身。"""

    async def chat(self, messages, tools, model, stream) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.REASONING, "思考中"),))
        yield ChatChunk(finish_reason="stop", usage=TokenUsage(8, 2))


class CollectingLLMOutputPort:
    """收集入口层应立即收到的语义化增量事件。"""

    def __init__(self) -> None:
        self.events: list[LLMOutputEvent] = []
        self.accepted: list[RunAcceptedEvent] = []

    async def on_run_accepted(self, event: RunAcceptedEvent) -> None:
        """将接收确认与文本增量分别保存。"""
        self.accepted.append(event)

    async def emit(self, event: LLMOutputEvent) -> None:
        """记录转发的增量事件。"""
        self.events.append(event)


def _make_execution(run_id: str, scope) -> RunExecutionView:
    """用调用方给定的真实归属构造执行视图。"""
    return RunExecutionView(
        run_id,
        scope,
        AgentPolicySnapshot("agent", "v1", "model-x", 3),
        AgentRunState(mode=Running(RunStage.CALLING_LLM)),
        RunBudget(3),
        0,
        None,
        projection_session_id=None,
    )


def _make_context() -> ContextBundle:
    """构造最小可用上下文。"""
    return ContextBundle(
        messages=(RunMessage("m1", 1, RunMessageKind.LLM_REQUEST, MessageRole.USER, "查天气"),),
        tools=(ToolDefinition("weather", "查询天气", {"type": "object"}),),
        metadata=ContextMetadata(1),
    )


async def test_frozen_background_policy_disables_model_fallback() -> None:
    """受限检查把冻结选路要求传给代理，普通调用保持原默认行为。"""
    proxy = StreamingProxy()
    execution = _make_execution("background", followup_scope("proxy-background"))
    execution = replace(execution, policy=replace(execution.policy, policy_data={"allow_model_fallback": False}))
    await LLMProxyAdapter(proxy).complete(_make_context(), execution)
    assert proxy.allow_fallback is False


async def test_llm_proxy_adapter_converts_context_and_aggregates_chunks() -> None:
    """完整上下文、工具定义、工具调用、token 与 response 文本流均转换到 v2 模型。"""
    proxy = StreamingProxy()
    collector: CollectingLLMOutputPort = CollectingLLMOutputPort()
    port: LLMProxyAdapter = LLMProxyAdapter(proxy)
    context = _make_context()
    execution = _make_execution("run-1", runtime_scope("proxy-session"))

    message = await port.complete(context, execution, collector)

    assert proxy.messages[0].content == "查天气"
    assert proxy.tools[0].name == "weather"
    assert proxy.model == "model-x"
    assert message.content == "你好，请稍候"
    assert message.tool_calls[0].arguments == {"city": "上海"}
    assert message.metadata == {"input_tokens": 12, "output_tokens": 4, "has_streamed_response": True}
    # 仅 response delta 进入聚合内容，且每个事件携带 session/run/kind/content。
    assert [(event.kind.value, event.content) for event in collector.events] == [
        ("response_delta", "你好，"),
        ("response_delta", "请稍候"),
    ]
    assert all(event.scope == execution.scope for event in collector.events)
    assert all(event.run_id == "run-1" for event in collector.events)


async def test_llm_proxy_adapter_emits_reasoning_but_excludes_from_message() -> None:
    """reasoning delta 必须发射给入口，但既不进入最终消息内容也不计入聚合。"""
    collector: CollectingLLMOutputPort = CollectingLLMOutputPort()
    port: LLMProxyAdapter = LLMProxyAdapter(MixedProxy())
    context = _make_context()
    execution = _make_execution("run-2", runtime_scope("proxy-session"))

    message = await port.complete(context, execution, collector)

    # 思考文本绝不进入最终消息，只有 response 参与聚合。
    assert message.content == "查到了上海晴"
    assert "让我想想" not in message.content
    assert "再确认一下" not in message.content
    assert message.metadata["has_streamed_response"] is True
    assert [(event.kind.value, event.content) for event in collector.events] == [
        ("reasoning_delta", "让我想想"),
        ("response_delta", "查到了"),
        ("reasoning_delta", "再确认一下"),
        ("response_delta", "上海晴"),
    ]


async def test_llm_proxy_adapter_reasoning_only_keeps_message_empty() -> None:
    """仅 reasoning 输出时最终消息为空，且未向入口标记 response 已流式输出。"""
    collector: CollectingLLMOutputPort = CollectingLLMOutputPort()
    port: LLMProxyAdapter = LLMProxyAdapter(ReasoningOnlyProxy())
    context = _make_context()
    execution = _make_execution("run-3", runtime_scope("proxy-session"))

    message = await port.complete(context, execution, collector)

    assert message.content == ""
    assert message.metadata["has_streamed_response"] is False
    assert [(event.kind.value, event.content) for event in collector.events] == [
        ("reasoning_delta", "思考中"),
    ]


class BlockingProxy:
    """按模型名阻塞调用，用于验证按 Run 标识取消。"""

    def __init__(self) -> None:
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.release: dict[str, asyncio.Event] = {}

    async def chat(self, messages, tools, model, stream) -> AsyncIterator[ChatChunk]:
        release = self.release.setdefault(model, asyncio.Event())
        await self.started.put(model)
        await release.wait()
        yield ChatChunk(finish_reason="stop", usage=TokenUsage(1, 1))


async def test_llm_proxy_adapter_cancel_only_stops_target_run() -> None:
    """取消一个 Run 必须中断其在途流，不影响另一个 Run，并在退出后清理登记。"""
    proxy = BlockingProxy()
    adapter = LLMProxyAdapter(proxy)
    first_execution = _make_execution("run-cancel-1", runtime_scope("proxy-session"))
    second_execution = _make_execution("run-cancel-2", runtime_scope("proxy-session"))
    first_task = asyncio.create_task(adapter.complete(_make_context(), first_execution))
    second_task = asyncio.create_task(adapter.complete(_make_context(), second_execution))

    await proxy.started.get()
    await proxy.started.get()
    first_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await first_task
    assert not second_task.done()
    assert not hasattr(adapter, "cancel")
    proxy.release["model-x"].set()
    await second_task
    assert not hasattr(adapter, "_active_calls")


class ParameterRecordingClient:
    """记录最终客户端收到的调用条件。"""

    def __init__(self) -> None:
        self.timeout_seconds: float | None = None
        self.retry_count: int | None = None

    async def chat(
        self,
        messages,
        tools=None,
        stream=True,
        timeout_seconds=None,
        retry_count=None,
    ) -> AsyncIterator[ChatChunk]:
        self.timeout_seconds = timeout_seconds
        self.retry_count = retry_count
        yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, "正常回答"),), finish_reason="stop", usage=TokenUsage(1, 1))


class ParameterRecordingRouter:
    """为真实代理提供固定客户端的最小路由替身。"""

    def __init__(self, client: ParameterRecordingClient) -> None:
        self._client = client

    def select(self, purpose="chat", forced_model=None):
        return ["model-x"]

    def get_provider_name(self, model_name):
        return "provider-x"

    def get_client(self, model_name):
        return self._client

    async def try_acquire(self, provider, timeout):
        return None

    def report_success(self, model_name):
        return None

    def report_failure(self, model_name):
        return None

    def _get_retry_config(self, model_name):
        return 1

    def _get_backoff_config(self, model_name):
        return 0.01


async def test_llm_proxy_adapter_passes_call_conditions_to_client() -> None:
    """Adapter 调用条件必须经真实代理完整到达最终客户端。"""
    client = ParameterRecordingClient()
    adapter = LLMProxyAdapter(LLMProxy(ParameterRecordingRouter(client)))

    await adapter.complete(
        _make_context(),
        _make_execution("run-conditions", runtime_scope("proxy-session")),
        timeout_seconds=0.25,
        retry_count=2,
    )

    assert client.timeout_seconds == 0.25
    assert client.retry_count == 2


@pytest.mark.parametrize("kind", ["llm", "context", "mcp.remote.wait", "third_party.unknown", "builtin.process.execute"])
async def test_cancellation_effect_uses_resource_scope_and_survives_settlement(tmp_path, kind):
    """外部停止未知不能降为本地证据；明确本地命令保留本地清理范围。"""
    from types import SimpleNamespace
    from tests.runtime_v2.test_runtime_engine import _engine, _request
    from dotclaw.runtime.domain.facts import ToolCall
    from dotclaw.runtime.application.dto import ToolRecoveryContract, ToolResult, ToolResultStatus
    from dotclaw.common.tool_replay import ToolExecutionEvidence
    engine = _engine(tmp_path, context_tool_names=(kind,))
    entered = asyncio.Event()
    async def blocked(*args):
        entered.set()
        await asyncio.Event().wait()
    if kind == "llm":
        engine._llm_port = SimpleNamespace(complete=blocked)
    elif kind == "context":
        engine._context_port.build = blocked
    else:
        async def model(*args):
            return RunMessage("call", 0, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "",
                tool_calls=(ToolCall("resource", kind, {}),))
        engine._llm_port = SimpleNamespace(complete=model)
        async def preflight(invocation, execution):
            return ToolResult(invocation.call.call_id, ToolResultStatus.COMPLETED,
                execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        async def describe_recovery(call, execution):
            return ToolRecoveryContract()
        engine._tool_port = SimpleNamespace(execute=blocked, preflight=preflight, describe_recovery=describe_recovery)
    driver = asyncio.create_task(engine.execute(_request("scope")))
    await asyncio.wait_for(entered.wait(), 2)
    run = await engine.active_run(runtime_scope("scope"))
    await engine.request_cancel(run.run_id, "停止当前请求")
    pending = await driver
    assert pending.control_status == "cancelling" and not pending.state.is_ended()
    assert (await engine.complete_cancellation(run.run_id)).state.outcome() is RunOutcome.CANCELLED
    record = await engine._run_repository.load_cancellation(runtime_scope('scope'), run.run_id)
    expected = CancellationEffect.LOCAL_ONLY if kind == "builtin.process.execute" else CancellationEffect.REMOTE_UNKNOWN
    assert record.effect is expected
    await engine.request_cancel(run.run_id, "再次停止")
    assert (await engine._run_repository.load_cancellation(runtime_scope('scope'), run.run_id)).effect is expected


async def test_no_provider_usage_stays_unknown_in_adapter_metadata() -> None:
    """供应商没有usage时不能生成看似实际收费为零的元数据。"""
    class NoUsageProxy:
        async def chat(self, **kwargs):
            yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, "收到"),))
    message = await LLMProxyAdapter(NoUsageProxy()).complete(_make_context(), _make_execution("unknown-usage", runtime_scope("usage")))
    assert message.metadata["input_tokens"] is None
    assert message.metadata["output_tokens"] is None
