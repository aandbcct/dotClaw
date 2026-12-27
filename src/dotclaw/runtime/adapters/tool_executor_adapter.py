"""将旧 ToolExecutor 适配为无 Channel 副作用的 Runtime v4 ToolPort。"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace

from ...common.tool_replay import ToolExecutionEvidence
from ...common.utils import validate_path_segment
from ...tools.result_tools import RESULT_TOOLS, StoredResult
from ...tools.schema import ToolValidationError
from ...tools.task_grants import AUTHORIZE
from ...trace.tool_redaction import clean_tool_output

from ...orchestration.registry import AgentRegistry
from ...tools.base import ToolExecutionContext
from ...tools.executor import ToolExecutor
from ...tools.sandbox.tools import SandboxHandler
from ..application.sandbox import SANDBOX_TOOLS
from ..application.dto import ToolInvocation, ToolResult, ToolResultStatus, ToolRecoveryContract
from ..application.ports import RunPersistenceError, RunRepository, ToolPort
from ..application.tool_permissions import can_delegate_to, effective_tool_names, supports_result_reference
from dotclaw.runtime.application.execution import RunExecutionView
from ..domain.context import ContextSlotStatus, ToolDefinitionsSlotContent
from ..domain.facts import AgentRun, RunError, RunErrorCode, ToolCall
from ..domain.scope import RunScopeKind
from ..domain.tool_recovery import ToolCallLedger, ToolCallRecord, ToolCallState, ToolOutcomeStatus


class ToolExecutorAdapter(ToolPort):
    """以 run_id 与 call_id 隔离审批状态，并只执行获准工具一次的适配器。"""

    def __init__(
        self, executor: ToolExecutor, *, agent_registry: AgentRegistry | None = None,
        run_repository: RunRepository | None = None,
    ) -> None:
        """绑定既有工具执行器。"""
        self._executor: ToolExecutor = executor
        self._agent_registry = agent_registry
        self._runs = run_repository

    async def execute(self, invocation: ToolInvocation, execution: RunExecutionView) -> ToolResult:
        """返回审批需求或执行已获准的调用，不向 Channel 提问。

        审批恢复权威来自持久化 checkpoint：当 ``invocation.approved`` 为真时，
        该调用已由上层审批状态确认，适配器直接执行。
        """
        context = await self._context(invocation, execution)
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
                approval_preview=legacy_result.approval_preview,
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
        context = await self._context(invocation, execution)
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
                approval_operation_keys=result.approval_operation_keys, approval_preview=result.approval_preview)
        return ToolResult(invocation.call.call_id,
            ToolResultStatus.FAILED if result.is_error else ToolResultStatus.COMPLETED,
            output=result.output, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
            error=RunError(RunErrorCode.TOOL_FAILURE, result.output) if result.is_error else None,
            tool_error_code=result.error_code, tool_error_type=result.error_type,
            approval_operation_keys=result.approval_operation_keys, approval_preview=result.approval_preview)

    async def _context(self, invocation: ToolInvocation, execution: RunExecutionView) -> ToolExecutionContext:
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
        context = ToolExecutionContext(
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
            granted_tool_parameters={
                tool["name"]: tool["parameters"] for tool in policy.get("tools", []) if tool["name"] in granted
            } if invocation.call.name == "builtin.tools.discover" else {},
            default_tool_names=tuple(sorted(granted.intersection(policy.get("default_tool_names", granted)))),
            frozen_policy=execution.policy.policy_data.get("resource_policy"),
            read_result=lambda ref: self._read_result(execution, ref, granted),
        )
        if self._runs is None:
            return context
        templates = self._executor.task_templates(context)
        if not templates:
            return context
        ledger = await self._runs.load_tool_ledger(execution.scope, execution.run_id)
        active = set()
        for record in ledger.calls if ledger else ():
            if (record.call.name == AUTHORIZE and record.state is ToolCallState.SUCCEEDED
                    and record.result and record.result.status is ToolOutcomeStatus.COMPLETED
                    and record.call.arguments.get("template") in templates):
                receipt = json.loads(record.result.output)
                if receipt["run_id"] == execution.run_id and receipt["template"] == record.call.arguments["template"]:
                    active.add(receipt["version"])
        return replace(context, task_templates=templates, active_task_grants=frozenset(active))

    async def hidden_tool_calls(self, execution: RunExecutionView) -> set[str]:
        """恢复和下一次送模时重验真实资源，引用副本同时受来源权限约束。"""
        relevant = {
            call.call_id for message in execution.run_messages for call in message.tool_calls
            if call.name.startswith(("builtin.files.", "builtin.awareness."))
            or call.name == "builtin.web.download" or call.name in RESULT_TOOLS
        }
        if not relevant or not self._runs:
            return set()
        ledger = execution.context_tool_ledger or await self._runs.load_tool_ledger(execution.scope, execution.run_id)
        if not ledger:
            return relevant
        granted = effective_tool_names(execution.policy, execution.execution_binding, self._executor.granted_tool_names)
        context = ToolExecutionContext(
            agentrun_id=execution.run_id, agent_id=execution.policy.agent_id, scope=execution.scope,
            execution_binding=execution.execution_binding, frozen_policy=execution.policy.policy_data.get("resource_policy"),
            granted_tool_descriptions={name: "" for name in granted},
        )
        scopes = list(self._executor.resource_scopes(context))
        for record in ledger.calls:
            call = record.call
            if call.call_id not in relevant:
                continue
            if record.state is ToolCallState.SUCCEEDED:
                try:
                    if call.name not in RESULT_TOOLS:
                        direct = _stored_result(record, execution, include_output=False)
                        self._executor.check_result_access(direct, context, scopes)
                    ref = call.arguments.get("ref" if call.name in RESULT_TOOLS else "content_ref")
                    if ref:
                        source = await self._read_result(execution, ref, granted, current=ledger)
                        self._executor.check_result_access(source, context, scopes)
                except (ValueError, ToolValidationError):
                    # 无法确认原授权时只遮挡本次投影，保留不可变运行事实。
                    continue
            relevant.discard(call.call_id)
        return relevant

    async def _read_result(
        self, execution: RunExecutionView, ref: str, granted: set[str], *, current: ToolCallLedger | None = None,
    ) -> StoredResult:
        """先按受信归属定位，后核对原身份、当前权限和提交状态。"""
        run_id, _, call_id = ref.partition(":")
        validate_path_segment(run_id, "run_id")
        unavailable = "结果不存在或当前运行无权读取"
        if not self._runs or not call_id:
            raise ValueError(unavailable)
        if run_id != execution.run_id and (
            execution.scope.kind is RunScopeKind.BACKGROUND or execution.root_run_id not in (None, execution.run_id)
        ):
            raise ValueError(unavailable)
        try:
            if current is not None and run_id == execution.run_id:
                run, ledger = execution, current
            else:
                run = await self._runs.load_run_snapshot(execution.scope, run_id)
                if (not run or run.scope != execution.scope or run.agent_id != execution.policy.agent_id
                        or run_id != execution.run_id and (run.parent_run_id or not run.state.is_ended())):
                    raise ValueError(unavailable)
                ledger = await self._runs.load_tool_ledger(execution.scope, run_id)
        except PermissionError as error:
            raise ValueError(unavailable) from error
        except RunPersistenceError as error:
            raise ValueError("结果存储不可用，请检查运行记录，勿自动重复原操作") from error
        if not ledger or ledger.pending_projection is not None:
            raise ValueError(unavailable)
        record = next((item for item in ledger.calls if item.call.call_id == call_id), None)
        if not record or not record.result:
            raise ValueError(unavailable)
        name = record.call.name
        if (name not in granted or not supports_result_reference(name, same_run=run_id == execution.run_id)
                or name not in effective_tool_names(run.policy, run.execution_binding, self._executor.granted_tool_names)):
            raise ValueError(unavailable)
        return _stored_result(record, run, include_output=current is None)

    async def describe_recovery(self, call: ToolCall, execution: RunExecutionView) -> ToolRecoveryContract:
        """从已注册工具读取冻结前恢复契约，未知工具按禁止重试处理。"""
        return self._executor.describe_recovery(call.name, ToolExecutionContext(
            agentrun_id=execution.run_id, scope=execution.scope, session_id=execution.projection_session_id,
            execution_binding=execution.execution_binding, root_run_id=execution.root_run_id,
            agent_id=execution.policy.agent_id,
            input_message_id=execution.input_message_id,
            input_created_at=execution.input_created_at,
        ))



def _stored_result(record: ToolCallRecord, run: AgentRun | RunExecutionView, *, include_output: bool) -> StoredResult:
    """回查才读取脱敏正文，投影鉴权只取原调用的资源依据。"""
    resource = run.policy.policy_data.get("resource_policy") or {}
    root = run.execution_binding.workspace_root if run.execution_binding else None
    raw = record.result.output if include_output else ""
    text, _ = clean_tool_output(raw)
    return StoredResult(
        record.call.name, record.call.arguments, record.result.status.value, text, root or resource.get("workspace_root"),
        redacted=text != raw, policy_root=resource.get("workspace_root"),
        denied_paths=tuple(resource.get("denied_paths", ())), operation_keys=record.approval_operation_keys,
    )


def _approval_id(run_id: str, call_id: str) -> str:
    """为同一运行工具调用生成稳定且文件安全的审批标识。"""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"dotclaw:approval:{run_id}:{call_id}").hex
