"""Runtime v2 Port 输入输出的最小契约测试。"""

from __future__ import annotations

from dotclaw.runtime.application.ports import ContextPort, LLMPort, LLMOutputPort, ToolPort
from dotclaw.runtime.application.execution import RunBudget, RunExecution, RunExecutionView
from dotclaw.runtime.application.dto import (
    ContextBundle,
    ContextMetadata,
    ConversationMessage,
    InputSnapshot,
    RunRequest,
    ToolInvocation,
    ToolResult,
    ToolResultStatus,
    ToolRecoveryContract,
)
from dotclaw.common.tool_replay import ToolExecutionEvidence
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, MessageRole, RunMessage, RunMessageKind, ToolCall
from dotclaw.runtime.domain.context import ContextOwner
from dotclaw.runtime.domain.state import AgentRunState, Created, Running, Suspended, Ended, RunStage, SuspendReason, RunOutcome
from tests.runtime_v2.pa5_test_support import runtime_scope
from dotclaw.runtime.domain.scope import RunProfile


class FakeContextPort:
    """用于验证 ContextPort 入参边界的内存替身。"""

    async def build(self, request: RunRequest, execution: RunExecutionView) -> ContextBundle:
        """仅使用冻结请求与只读执行字段构造上下文。"""
        user_message: RunMessage = RunMessage(
            message_id=request.user_message.message_id,
            sequence=1,
            kind=RunMessageKind.USER_INPUT,
            role=MessageRole.USER,
            content=request.user_message.content,
        )
        return ContextBundle(
            messages=(user_message,),
            tools=(),
            metadata=ContextMetadata(estimated_tokens=1),
        )

    async def release_scope(self, owner: ContextOwner, owner_key: str) -> None:
        """测试替身不缓存 Slot 实例。"""

    async def release_all(self) -> None:
        """测试替身不缓存 Slot 实例。"""


class FakeLLMPort:
    """用于验证 LLMPort 标准响应的内存替身。"""

    async def complete(self, context: ContextBundle, execution: RunExecutionView, output_port: LLMOutputPort | None = None) -> RunMessage:
        """返回不依赖具体模型客户端的标准消息。"""
        return RunMessage(
            message_id="message-assistant-1",
            sequence=2,
            kind=RunMessageKind.LLM_RESPONSE,
            role=MessageRole.ASSISTANT,
            content=context.messages[0].content,
        )



class FakeToolPort:
    """用于验证 ToolPort 标准结果的内存替身。"""

    async def execute(self, invocation: ToolInvocation, execution: RunExecutionView) -> ToolResult:
        """返回成功的标准工具结果。"""
        return ToolResult(call_id=invocation.call.call_id, status=ToolResultStatus.COMPLETED)

    async def preflight(self, invocation: ToolInvocation, execution: RunExecutionView) -> ToolResult:
        return ToolResult(invocation.call.call_id, ToolResultStatus.COMPLETED,
            execution_evidence=ToolExecutionEvidence.NOT_STARTED)

    async def describe_recovery(self, call: ToolCall, execution: RunExecutionView) -> ToolRecoveryContract:
        return ToolRecoveryContract()



def _build_execution() -> RunExecution:
    """构造交给 fake ports 的最小执行事务。"""
    user_message: ConversationMessage = ConversationMessage(
        message_id="message-user-1",
        role=MessageRole.USER,
        content="你好",
        created_at="2026-07-16T00:00:00+00:00",
    )
    request: RunRequest = RunRequest(
        scope=runtime_scope("session-1"),
        lease_id="lease-1",
        agent_id="agent-1",
        user_message=user_message,
        input_snapshot=InputSnapshot((user_message,), 1),
        profile=RunProfile((), "", 8, True),
        projection_session_id="session-1",
        execution_binding=None,
    )
    policy: AgentPolicySnapshot = AgentPolicySnapshot("agent-1", "identity-v1", "model-v1", 8)
    return RunExecution("run-1", request, policy, AgentRunState(mode=Running(RunStage.CALLING_LLM)), RunBudget(8))


async def test_fake_ports_exchange_domain_types_only() -> None:
    """fake ports 可在不启动 LLM、MCP 或文件系统时完成契约调用。"""
    execution: RunExecution = _build_execution()
    context_port: ContextPort = FakeContextPort()
    llm_port: LLMPort = FakeLLMPort()
    tool_port: ToolPort = FakeToolPort()

    context: ContextBundle = await context_port.build(execution.request, execution.view())
    response: RunMessage = await llm_port.complete(context, execution.view())

    assert context.messages[0].role is MessageRole.USER
    assert response.role is MessageRole.ASSISTANT
    assert not hasattr(tool_port, "cancel")
    assert not hasattr(llm_port, "cancel")
