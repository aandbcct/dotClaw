"""将旧 ToolExecutor 适配为无 Channel 副作用的 Runtime v4 ToolPort。"""

from __future__ import annotations

import uuid

from ...common.tool_replay import ToolExecutionEvidence

from ...orchestration.registry import AgentRegistry
from ...tools.base import ToolExecutionContext
from ...tools.executor import ToolExecutor
from ...tools.sandbox.tools import SandboxHandler
from ..application.sandbox import SANDBOX_TOOLS
from ..application.dto import ToolInvocation, ToolResult, ToolResultStatus, ToolRecoveryContract
from ..application.ports import ToolPort
from ..application.tool_permissions import can_delegate_to, effective_tool_names
from dotclaw.runtime.application.execution import RunExecutionView
from ..domain.context import ContextSlotStatus, ToolDefinitionsSlotContent
from ..domain.facts import RunError, RunErrorCode, ToolCall


class ToolExecutorAdapter(ToolPort):
    """以 run_id 与 call_id 隔离审批状态，并只执行获准工具一次的适配器。"""

    def __init__(self, executor: ToolExecutor, *, agent_registry: AgentRegistry | None = None) -> None:
        """绑定既有工具执行器。"""
        self._executor: ToolExecutor = executor
        self._agent_registry = agent_registry

    async def execute(self, invocation: ToolInvocation, execution: RunExecutionView) -> ToolResult:
        """返回审批需求或执行已获准的调用，不向 Channel 提问。

        审批恢复权威来自持久化 checkpoint：当 ``invocation.approved`` 为真时，
        该调用已由上层审批状态确认，适配器直接执行。
        """
        context = self._context(invocation, execution)
        legacy_result = await self._executor.execute_for_runtime(
            invocation.call.name,
            invocation.call.arguments,
            context,
            approved=invocation.approved,
        )
        if legacy_result.approval_required:
            return ToolResult(
                call_id=invocation.call.call_id,
                status=ToolResultStatus.APPROVAL_REQUIRED,
                approval_id=_approval_id(invocation.run_id, invocation.call.call_id),
                execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                approval_operation_keys=legacy_result.approval_operation_keys,
            )
        if legacy_result.is_error:
            return ToolResult(
                call_id=invocation.call.call_id,
                status=ToolResultStatus.FAILED,
                output=legacy_result.output,
                error=RunError(RunErrorCode.TOOL_FAILURE, legacy_result.output),
                execution_evidence=legacy_result.execution_evidence,
                tool_error_code=legacy_result.error_code,
                tool_error_type=legacy_result.error_type,
                approval_operation_keys=legacy_result.approval_operation_keys,
            )
        return ToolResult(invocation.call.call_id, ToolResultStatus.COMPLETED, legacy_result.output,
            execution_evidence=legacy_result.execution_evidence,
            tool_error_code=legacy_result.error_code, tool_error_type=legacy_result.error_type,
            approval_operation_keys=legacy_result.approval_operation_keys)

    async def preflight(self, invocation: ToolInvocation, execution: RunExecutionView) -> ToolResult:
        """用真实参数和安全策略检查审批需求，不启动处理函数。"""
        context = self._context(invocation, execution)
        result = await self._executor.preflight_for_runtime(
            invocation.call.name, invocation.call.arguments, context,
            approved=invocation.approved,
        )
        if not result.is_error and invocation.call.name in SANDBOX_TOOLS:
            handler = self._executor.get_handler(invocation.call.name)
            if not isinstance(handler, SandboxHandler):
                raise RuntimeError("沙箱工具未绑定到受信处理器")
            result = await handler.preflight(invocation.call.arguments, context, result)
        if result.approval_required:
            return ToolResult(invocation.call.call_id, ToolResultStatus.APPROVAL_REQUIRED,
                approval_id=_approval_id(invocation.run_id, invocation.call.call_id),
                execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                approval_operation_keys=result.approval_operation_keys)
        return ToolResult(invocation.call.call_id,
            ToolResultStatus.FAILED if result.is_error else ToolResultStatus.COMPLETED,
            output=result.output, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
            error=RunError(RunErrorCode.TOOL_FAILURE, result.output) if result.is_error else None,
            tool_error_code=result.error_code, tool_error_type=result.error_type,
            approval_operation_keys=result.approval_operation_keys)

    def _context(self, invocation: ToolInvocation, execution: RunExecutionView) -> ToolExecutionContext:
        """把账本身份与稳定幂等键注入底层处理上下文。"""
        granted = effective_tool_names(execution.policy, execution.execution_binding, self._executor.granted_tool_names)
        if "delegate" in granted and (self._agent_registry is None or not any(
            can_delegate_to(granted, execution.policy.agent_id, target.agent_id,
                            target.context_slot_ids, self._executor.granted_tool_names)
            for target in self._agent_registry.list_all()
        )):
            granted.remove("delegate")
        # 执行同一批调用时始终以原响应的工具槽为准，中途成功加载不改变它。
        version = execution.active_context_version
        bound = {
            tool.name for slot in (version.slots if version is not None else ())
            if slot.slot_id == "tools" and slot.status is ContextSlotStatus.INCLUDED
            and isinstance(slot.content, ToolDefinitionsSlotContent)
            for tool in slot.content.tools
        }
        policy = execution.policy.policy_data
        return ToolExecutionContext(
            agentrun_id=invocation.run_id, scope=execution.scope, session_id=execution.projection_session_id,
            execution_binding=execution.execution_binding, root_run_id=execution.root_run_id,
            agent_id=execution.policy.agent_id, tool_call_id=invocation.call.call_id,
            attempt=invocation.attempt, idempotency_key=invocation.idempotency_key,
            approved=invocation.approved,
            approval_operation_keys=invocation.approval_operation_keys,
            input_message_id=execution.input_message_id,
            input_created_at=execution.input_created_at,
            available_tool_names=tuple(sorted(granted.intersection(bound))),
            granted_tool_descriptions={
                tool["name"]: tool["description"] for tool in policy.get("tools", []) if tool["name"] in granted
            },
            default_tool_names=tuple(sorted(granted.intersection(policy.get("default_tool_names", granted)))),
            frozen_policy=execution.policy.policy_data.get("resource_policy"),
        )

    async def describe_recovery(self, call: ToolCall, execution: RunExecutionView) -> ToolRecoveryContract:
        """从已注册工具读取冻结前恢复契约，未知工具按禁止重试处理。"""
        return self._executor.describe_recovery(call.name, ToolExecutionContext(
            agentrun_id=execution.run_id, scope=execution.scope, session_id=execution.projection_session_id,
            execution_binding=execution.execution_binding, root_run_id=execution.root_run_id,
            agent_id=execution.policy.agent_id,
            input_message_id=execution.input_message_id,
            input_created_at=execution.input_created_at,
        ))



def _approval_id(run_id: str, call_id: str) -> str:
    """为同一运行工具调用生成稳定且文件安全的审批标识。"""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"dotclaw:approval:{run_id}:{call_id}").hex
