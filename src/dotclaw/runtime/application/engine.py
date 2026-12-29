"""仅依赖 Ports 的 Runtime v4 执行引擎。"""

from __future__ import annotations

import asyncio
import json
import time
import logging
import re
import uuid
from contextlib import AbstractAsyncContextManager, AsyncExitStack, nullcontext
from datetime import UTC, datetime
from copy import deepcopy
from dataclasses import dataclass, replace
from collections.abc import Awaitable, Callable
from hashlib import sha256

from ...common.logging_setup import exception_diagnostic
from ...common.resource_errors import ResourceCleanupError
from ...common.tool_replay import ToolExecutionEvidence
from .sandbox import SANDBOX_TOOLS, approval_preview
from ...trace.tool_redaction import FULL_ARGUMENT_APPROVALS, clean_tool_value, display_tool_arguments
from .tool_permissions import checked_approval_preview, needs_approval_preview, supports_result_reference, writes_reference

logger = logging.getLogger(__name__)

_JOINT_CLEANUP = "browser_and_sandbox_cleanup_unverified"
_SANDBOX_PROCESS_CLEANUP = "sandbox_process_cleanup_unverified"
_JOINT_PROCESS_CLEANUP = "browser_and_sandbox_process_cleanup_unverified"
_MANUAL_CLEANUP = {
    "orphaned_tool_cleanup_unverified", "browser_cleanup_unverified", _JOINT_CLEANUP,
    _SANDBOX_PROCESS_CLEANUP, _JOINT_PROCESS_CLEANUP,
}
_UNVERIFIED_CLEANUP = _MANUAL_CLEANUP | {"sandbox_cleanup_unverified"}

from ..domain.events import (
    AbandonRequested,
    CancelRequested,
    DelegationCompleted,
    DelegationSubmitted,
    LLMCallFailed,
    LLMResponseProduced,
    RunEvent,
    RunEventType,
    RunStarted,
    ToolAuditStatus,
    ToolBatchFailed,
    is_terminal_tool_event,
)
from ..domain.context import (
    ContextContributionKind,
    ContextOwner,
    ContextPersistenceMode,
    ContextSlotSnapshot,
    ContextSlotStatus,
    ConversationMessagesSlotContent,
    ConversationSlotMessage,
    TextSlotContent,
    ToolDefinitionSlotContent,
    ToolDefinitionsSlotContent,
    ContextVersion,
    StagedHistoryCompression,
    StagedHistoryCompressionStatus,
    SuccessCommitIntent,
    new_context_version,
)
from dotclaw.runtime.application.execution import PendingDelegation, RunBudget, RunExecution, RunExecutionView
from ..domain.facts import (
    AgentPolicySnapshot,
    AgentRun,
    ApprovalStatus,
    HistoryCompressionSnapshot,
    JSONMap,
    JSONValue,
    MessageRole,
    RunCheckpoint,
    RunError,
    RunErrorCode,
    RunMessage,
    RunMessageKind,
    RunStatistics,
    ToolCall,
    utc_now_iso,
    require_json_map,
)
from ..domain.state import (
    AgentRunState,
    Created,
    Ended,
    InvalidTransition,
    RunOutcome,
    RunStage,
    Running,
    Suspended,
    SuspendReason,
    transition,
)
from ..domain.control import AgentAction
from .approval_service import ApprovalService
from .tool_recovery import ToolRecoveryService
from .cancellation_service import CancellationService
from .operation import RunOperationKind, RunOperationCancelled, RunOperationCleanupError
from .run_change_notifier import RunChangeNotifier
from ..domain.cancellation import (CancellationRequest, CancellationRecord, CancellationOrigin, CancellationPhase,
    CancellationEffect, CancellationDisposition, CancellationReceipt, CancellationCommitIntent)
from .context_budget import ContextBudgetDecision, ContextBudgetPlanner, ContextBudgetStatus, TokenCountRequest
from .dto import (
    ContextBundle,
    ConversationMessage,
    InputSnapshot,
    DelegationRequest,
    DelegationSubmission,
    RunRequest,
    run_request_from_dict,
    RunAcceptedEvent,
    RunResult,
    ToolInvocation,
    ToolResultStatus,
    ToolActivityScan,
    ToolRecoveryContract,
    ToolRecoveryDecision,
    ToolStepKind,
    ToolStepResult,
)
from ..domain.tool_recovery import (
    ToolCallKind,
    ToolCallLedger,
    ToolCallState,
    ToolEffectCertainty,
    ToolOutcomeSnapshot,
    ToolOutcomeOrigin,
    ToolOutcomeStatus,
    ToolRecoveryAction,
)
from ..domain.scope import RunScope, RunScopeKind, WorkFrozen
from .tool_correction import ConsecutiveFailurePolicy, ToolRepeatPolicy, ToolGuardDecision, build_correction_context, canonical_call_key
from .history_compaction import ConversationBatch, HistoryCompactorUnavailable, compact_in_batches, select_oldest_conversations
from .ports import CheckpointRepository, ContextPort, DelegationPort, HistoryCompactorPort, InvalidLLMResponseError, LLMPort, LLMOutputPort, LLMUnavailableError, RunPersistenceError, RunPolicyPort, RunRepository, TokenCounterPort, ToolPort


class ContextBudgetRejected(RuntimeError):
    """真实输入无法满足上下文窗口时携带失败枚举的确定性错误。"""

    def __init__(self, message: str, code: RunErrorCode = RunErrorCode.CONTEXT_BUDGET) -> None:
        """保存供失败结果使用的精确错误类别。"""
        super().__init__(message)
        self.code: RunErrorCode = code


@dataclass(frozen=True)
class _PreparedContext:
    """预算安全点准备出的实际输入与可选待持久化候选。"""

    context: ContextBundle
    candidate: StagedHistoryCompression | None = None


class RuntimeEngine:
    """创建局部 RunExecution 并以确定顺序驱动 Ports 的共享执行机。"""

    def __init__(
        self,
        run_repository: RunRepository,
        checkpoint_repository: CheckpointRepository,
        context_port: ContextPort,
        llm_port: LLMPort,
        tool_port: ToolPort,
        policy_port: RunPolicyPort,
        approval_service: ApprovalService,
        cancellation_service: CancellationService,
        delegation_port: DelegationPort | None = None,
        token_counter: TokenCounterPort | None = None,
        history_compactor: HistoryCompactorPort | None = None,
        run_change_notifier: RunChangeNotifier | None = None,
        *,
        tool_recovery: ToolRecoveryService,
        release_run_tools: Callable[[str], Awaitable[None]] | None = None,
        confirm_run_tools: Callable[[str], None] | None = None,
        repeat_policy: ToolRepeatPolicy | None = None,
        release_sandbox: Callable[[str], Awaitable[None]] | None = None,
        confirm_sandbox: Callable[[str], AbstractAsyncContextManager[None]] | None = None,
        sandbox_commit_guard: Callable[[str], AbstractAsyncContextManager[None]] | None = None,
        recovered_sandboxes: frozenset[tuple[str, str]] = frozenset(),
        background_guard: Callable[[RunScope], AbstractAsyncContextManager[None]] | None = None,
    ) -> None:
        """绑定执行所需 Ports；不保存任何单次运行的状态。"""
        self._run_repository: RunRepository = run_repository
        self._checkpoint_repository: CheckpointRepository = checkpoint_repository
        self._context_port: ContextPort = context_port
        self._llm_port: LLMPort = llm_port
        self._tool_port: ToolPort = tool_port
        self._background_guard = background_guard
        self._release_run_tools = release_run_tools
        self._confirm_run_tools = confirm_run_tools
        self._policy_port: RunPolicyPort = policy_port
        self._approval_service: ApprovalService = approval_service
        self._tool_recovery: ToolRecoveryService = tool_recovery
        self._repeat_policy: ToolRepeatPolicy = ConsecutiveFailurePolicy() if repeat_policy is None else repeat_policy
        self._cancellation_service: CancellationService = cancellation_service
        self._release_sandbox = release_sandbox
        self._confirm_sandbox = confirm_sandbox
        self._sandbox_commit_guard = sandbox_commit_guard
        self._recovered_sandboxes = recovered_sandboxes
        self._run_change_notifier = run_change_notifier or RunChangeNotifier()
        self._delegation_port: DelegationPort | None = delegation_port
        if token_counter is None or history_compactor is None:
            raise ValueError("RuntimeEngine 必须装配 TokenCounterPort 和 HistoryCompactorPort")
        self._budget_planner: ContextBudgetPlanner = ContextBudgetPlanner(token_counter)
        self._token_counter: TokenCounterPort = token_counter
        self._history_compactor: HistoryCompactorPort = history_compactor

    def _work_guard(self, scope: RunScope):
        if self._background_guard and scope.kind is RunScopeKind.BACKGROUND:
            return self._background_guard(scope)
        return nullcontext()

    async def list_runs(self) -> tuple[AgentRun, ...]:
        """读取稳定运行事实，不以驱动 Task 的结果替代仓储。"""
        return await self._run_repository.list_runs()

    async def execute(self, request: RunRequest, output_port: LLMOutputPort | None = None) -> RunResult:
        """普通提交复用准备和启动，输入与运行受理只产生一次。"""
        run_id = await self.prepare_run(request)
        return await self.start_prepared(run_id, output_port)

    async def prepare_run(self, request: RunRequest) -> str:
        """公开准备入口：子运行先获取父gate，与取消和放弃决定串行。"""
        if request.parent_run_id:
            async with self._cancellation_service.gate(request.parent_run_id):
                return await self._prepare_run(request)
        return await self._prepare_run(request)

    async def _prepare_run(self, request: RunRequest) -> str:
        """冻结请求并创建 Created 运行，只做本地控制持久化。"""
        # 委派调用方已持父gate；公开入口也在取得父gate后进入唯一创建实现。
        if request.parent_run_id:
            parent = await self._run_repository.find_run(request.parent_run_id)
            if parent is None or parent.state.is_ended():
                raise ValueError("父运行不存在或已结束，不能准备子运行")
            if await self._run_repository.load_cancellation(parent.scope, parent.run_id) is not None:
                raise ValueError("父运行已请求取消，不能准备子运行")
            root = parent.root_run_id or parent.run_id
            if request.root_run_id is not None and request.root_run_id != root:
                raise ValueError("准备子运行的根运行归属不一致")
            request = replace(request, root_run_id=root)
        if request.origin.kind.value == "user" and request.user_message.role is not MessageRole.USER:
            raise ValueError("普通运行冻结输入必须为用户消息")
        run_id = request.run_id or uuid.uuid4().hex
        request = replace(request, run_id=run_id, root_run_id=request.root_run_id or request.parent_run_id)
        prepared_request = request.to_dict()
        prepared_request_hash = _hash_json_value(prepared_request)
        async with self._cancellation_service.gate(run_id):
            existing_run = await self._run_repository.find_run(run_id)
            if existing_run is not None:
                await self._tool_recovery.recover_projection(existing_run.scope, run_id)
            async def prepare() -> str:
                existing = await self._run_repository.find_run(run_id)
                message_kind = RunMessageKind.SYSTEM_INPUT if request.user_message.role is MessageRole.SYSTEM else RunMessageKind.USER_INPUT
                message = RunMessage(request.user_message.message_id, 1, message_kind,
                    request.user_message.role, request.user_message.content,
                    metadata={"created_at": request.user_message.created_at})
                checkpoint = None
                messages: tuple[RunMessage, ...] = ()
                if existing is not None:
                    if not isinstance(existing.state.mode, Created):
                        raise ValueError("运行标识已经被使用，不能重复准备")
                    checkpoint = await self._checkpoint_repository.load(existing.scope, run_id)
                    if existing.prepared_request_hash is not None:
                        if existing.prepared_request_hash != prepared_request_hash:
                            raise ValueError("运行标识对应的冻结准备请求不一致")
                    elif checkpoint is None:
                        raise ValueError("旧 Created 运行缺少准备指纹及冻结检查点，不能补齐")
                    if checkpoint is not None and checkpoint.pending.get("prepared_request") != prepared_request:
                        raise ValueError("运行标识对应的冻结准备请求不一致")
                    if (existing.scope, existing.agent_id, existing.input_message_id,
                        existing.parent_run_id, existing.root_run_id, existing.delegation_task_id,
                        existing.projection_session_id, existing.profile, existing.execution_binding,
                        existing.origin, existing.memory) != (request.scope, request.agent_id, request.user_message.message_id,
                        request.parent_run_id, request.root_run_id, request.delegation_task_id,
                        request.projection_session_id, request.profile, request.execution_binding, request.origin, request.memory_input):
                        raise ValueError("冻结准备请求与既有运行归属不一致")
                    messages = await self._run_repository.load_messages(existing.scope, run_id)
                    if messages and messages != (message,):
                        raise ValueError("既有准备输入消息与冻结请求不一致")
                    run = existing
                else:
                    policy = await self._policy_port.resolve(request)
                    if request.recent_tool_run_ids and not request.parent_run_id and "tools" in request.profile.context_slots:
                        history = await self._recent_tool_history(request, policy)
                        if history:
                            policy = replace(policy, policy_data={**policy.policy_data, "recent_tools": history})
                    run = AgentRun(run_id, request.scope, request.agent_id, AgentRunState(Created()),
                        utc_now_iso(), policy, request.user_message.message_id, parent_run_id=request.parent_run_id,
                        root_run_id=request.root_run_id or request.parent_run_id, delegation_task_id=request.delegation_task_id,
                        latest_checkpoint_id=f"checkpoint-{run_id}", origin=request.origin,
                        projection_session_id=request.projection_session_id, profile=request.profile,
                        execution_binding=request.execution_binding, prepared_request_hash=prepared_request_hash,
                        memory=deepcopy(request.memory_input))
                    await self._run_repository.create_run(run)
                # 摘要先落盘；同一冻结请求重试只补缺少的输入与检查点，不再解析策略。
                if not messages:
                    await self._run_repository.save_messages(run.scope, run_id, (message,))
                if checkpoint is None:
                    await self._checkpoint_repository.save(RunCheckpoint(f"checkpoint-{run_id}", run_id,
                        run.scope, 1, 0, 1,
                        pending={"prepared_request": prepared_request},
                        budget=RunBudget(run.policy.max_iterations).to_dict(), action=AgentAction.INVOKE_LLM,
                        profile=request.profile, execution_binding=request.execution_binding))
                self._run_change_notifier.notify(run_id)
                return run_id
            return await _await_control(prepare())

    async def start_prepared(self, run_id: str, output_port: LLMOutputPort | None = None) -> RunResult:
        """启动已准备运行；登记、取消检查和首次迁移共享 gate。"""
        scope = await self.get_run_scope(run_id) if self._background_guard else None
        execution = None
        registered = False
        committing_result: RunResult | None = None
        guard = self._work_guard(scope) if scope else nullcontext()
        async with guard, self._cancellation_service.gate(run_id):
            async def start():
                nonlocal registered, committing_result
                run = await self._run_repository.find_run(run_id)
                if run is None:
                    raise ValueError("已准备运行不存在")
                committing_result = await self._pending_success_result_locked(run)
                if committing_result is not None:
                    return run, None, (), 0
                if run.state.is_ended():
                    return run, None, (), 0
                record = await self._run_repository.load_cancellation(run.scope, run_id)
                if record is None and run.parent_run_id:
                    parent = await self._run_repository.find_run(run.parent_run_id)
                    parent_record = await self._run_repository.load_cancellation(parent.scope, parent.run_id) if parent else None
                    if parent_record is not None:
                        await self._request_cancel_locked(run_id, "父运行已请求停止", CancellationOrigin.PARENT, parent_record.request.request_id)
                        record = await self._run_repository.load_cancellation(run.scope, run_id)
                if record is not None:
                    return run, None, (), 0
                if not isinstance(run.state.mode, Created):
                    raise ValueError("只有 Created 运行可以首次启动")
                checkpoint = await self._checkpoint_repository.load(run.scope, run_id)
                if checkpoint is None or "prepared_request" not in checkpoint.pending:
                    raise ValueError("Created 运行缺少冻结准备请求")
                request = _prepared_request_from_dict(require_json_map(checkpoint.pending["prepared_request"]))
                if (request.run_id, request.scope, request.agent_id, request.parent_run_id, request.root_run_id,
                    request.delegation_task_id, request.memory_input) != (run_id, run.scope, run.agent_id,
                    run.parent_run_id, run.root_run_id, run.delegation_task_id, run.memory):
                    raise ValueError("准备请求与运行归属不一致")
                messages = await self._run_repository.load_messages(run.scope, run_id)
                initial = next((message for message in messages if message.message_id == run.input_message_id), None)
                expected_kind = RunMessageKind.SYSTEM_INPUT if request.user_message.role is MessageRole.SYSTEM else RunMessageKind.USER_INPUT
                expected_role = MessageRole.SYSTEM if expected_kind is RunMessageKind.SYSTEM_INPUT else MessageRole.USER
                if initial is None or (request.user_message.message_id, request.user_message.role, request.user_message.content, initial.kind) != (run.input_message_id, expected_role, initial.content, expected_kind):
                    raise ValueError("准备请求输入与运行归属不一致")
                tr = transition(run.state, RunStarted(run.input_message_id))
                execution = RunExecution(run_id, request, run.policy, tr.state, RunBudget(run.policy.max_iterations), tr.action,
                    message_cursor=len(messages), run_messages=messages)
                self._cancellation_service.register_driver(run_id, execution.cancellation, None)
                registered = True
                try:
                    run = replace(run, state=tr.state)
                    await self._run_repository.save_run(run)
                    self._run_change_notifier.notify(run.run_id)
                    number = await self._event(run, checkpoint.event_sequence, RunEventType.RUN_STARTED, (run.input_message_id,))
                    await self._checkpoint_repository.save(replace(checkpoint, event_sequence=number, pending={}))
                    return run, execution, messages, number
                except BaseException:
                    self._cancellation_service.unregister_driver(run_id)
                    registered = False
                    raise
            try:
                run, execution, messages, event_number = await _await_control(start())
            except BaseException:
                if registered:
                    self._cancellation_service.unregister_driver(run_id)
                raise
        if committing_result is not None:
            return committing_result
        if execution is None:
            if run.state.is_ended():
                return await self._result_from_run(run)
            return await self.complete_cancellation(run_id)
        try:
            if output_port is not None:
                try:
                    await output_port.on_run_accepted(RunAcceptedEvent(run.scope, run_id))
                except Exception as error:
                    logger.warning("run.accepted.notify_failed diagnostic=%s", exception_diagnostic(error), extra={"session_id": run.scope, "run_id": run_id})
            result = await self._drive(execution, run, messages, (), event_number, output_port)
            await self._release_run_context_if_terminal(result)
            return result
        except RunPersistenceError as error:
            return RunResult(run_id, run.scope, run.state, error=RunError(RunErrorCode.PERSISTENCE_FAILURE, str(error)))
        finally:
            await self._unregister_driver(run_id)

    async def is_prepared(self, run_id: str) -> bool:
        """只读确认完整的 Created 准备检查点，不把补偿当作启动授权。"""
        async with self._cancellation_service.gate(run_id):
            run = await self._run_repository.find_run(run_id)
            if run is None or not isinstance(run.state.mode, Created):
                return False
            checkpoint = await self._checkpoint_repository.load(run.scope, run_id)
            return checkpoint is not None and "prepared_request" in checkpoint.pending

    async def get_run_result(self, run_id: str) -> RunResult | None:
        """目标 gate 下只投影完整事实，普通查询不补偿或写盘。"""
        async with self._cancellation_service.gate(run_id):
            run = await self._run_repository.find_run(run_id)
            if run is None:
                return None
            if await self._run_repository.has_pending_cancellation_commit(run.scope, run_id) or await self._run_repository.has_pending_success_commit(run.scope, run_id):
                state = AgentRunState(Running(RunStage.CALLING_LLM)) if run.state.is_ended() else run.state
                return RunResult(run_id, run.scope, state)
            return await self._result_from_run(run)

    async def recover_success_commit(self, run_id: str) -> RunResult | None:
        """在调用方持有归属锁时，收敛已有成功提交意图。"""
        run = await self._run_repository.find_run(run_id)
        if run is None:
            return None
        recovered = await self._run_repository.load_run(run.scope, run_id)
        if recovered is None:
            return None
        return await self._result_from_run(recovered)

    async def _result_from_run(self, run: AgentRun) -> RunResult:
        """把已提交运行摘要和消息投影为应用结果，不推进业务。"""
        messages = await self._run_repository.load_messages(run.scope, run.run_id)
        final = next((message for message in messages if message.message_id == run.final_message_id), None)
        approval_id = run.state.mode.control_id if isinstance(run.state.mode, Suspended) and run.state.mode.reason is SuspendReason.APPROVAL else None
        child_id = run.state.mode.control_id if isinstance(run.state.mode, Suspended) and run.state.mode.reason is SuspendReason.DELEGATION else None
        return RunResult(run.run_id, run.scope, run.state,
            ConversationMessage(final.message_id, final.role, final.content, run.ended_at or "") if final else None,
            run.error, approval_id, child_id)

    async def _pending_success_result_locked(self, run: AgentRun) -> RunResult | None:
        """调用方持gate；既有成功意图保留提交权，业务恢复与放弃均不能覆盖。"""
        if not await self._run_repository.has_pending_success_commit(run.scope, run.run_id):
            return None
        state = AgentRunState(Running(RunStage.CALLING_LLM)) if run.state.is_ended() else run.state
        return RunResult(run.run_id, run.scope, state, error=RunError(RunErrorCode.PERSISTENCE_FAILURE,
            "运行正在保存结果，暂不能恢复或放弃，请等待提交完成"))

    @staticmethod
    def _inspection_view(run: AgentRun, checkpoint: RunCheckpoint, version: ContextVersion) -> RunExecutionView:
        """只从持久化身份与执行绑定构造预检视图，不登记驱动。"""
        return RunExecutionView(
            run.run_id, run.scope, run.policy, run.state, RunBudget(run.policy.max_iterations),
            checkpoint.message_sequence, None, action=checkpoint.action, active_context_version=version,
            projection_session_id=run.projection_session_id, execution_binding=run.execution_binding,
            root_run_id=run.root_run_id, input_message_id=run.input_message_id,
        )

    async def inspect_tool_recovery(self, run_id: str) -> tuple[ToolRecoveryDecision, ...]:
        """只读检查工具批次。投影未补齐或缺少恢复依据时不下发继续决定。"""
        run = await self._run_repository.find_run(run_id)
        if run is None or run.state.is_ended():
            return ()
        checkpoint = await self._checkpoint_repository.load(run.scope, run_id)
        ledger = await self._run_repository.load_tool_ledger(run.scope, run_id)
        if (checkpoint is None or ledger is None or ledger.pending_projection is not None
                or (checkpoint.scope, checkpoint.run_id) != (run.scope, run_id)
                or checkpoint.action not in (AgentAction.EXECUTE_TOOLS, AgentAction.SUSPEND)
                or checkpoint.tool_ledger_revision not in (ledger.revision - 1, ledger.revision)
                or checkpoint.active_context_version is None):
            return ()
        versions = await self._run_repository.load_context_versions(run.scope, run_id)
        version = next((item for item in versions if item.version == checkpoint.active_context_version), None)
        if version is None:
            return ()
        batch_id = checkpoint.pending.get("tool_batch_id")
        batch = tuple(item for item in ledger.calls if item.source_message_id == batch_id)
        messages = await self._run_repository.load_messages(run.scope, run_id)
        source = next((item for item in messages if item.message_id == batch_id), None)
        if not batch or source is None or tuple(item.call for item in batch) != source.tool_calls:
            return ()
        view = self._inspection_view(run, checkpoint, version)
        contracts = {
            item.call.call_id: await self._tool_port.describe_recovery(item.call, view)
            for item in batch if item.kind is ToolCallKind.ORDINARY and not item.is_settled
        }
        return self._tool_recovery.recovery_decisions(batch, contracts)

    async def inspect_approval(self, approval_id: str) -> tuple[str | None, str | None, str | None]:
        """核对实际待批调用和冻结操作，不消费审批、补提交或改写文件。"""
        approval = await self._approval_service.find(approval_id)
        if approval is None or approval.status is not ApprovalStatus.PENDING:
            return None, None, "审批不存在或已处理"
        run = await self._run_repository.load_run_snapshot(approval.scope, approval.run_id)
        if (run is None or not run.state.is_waiting_approval() or run.state.mode.control_id != approval_id
                or await self._run_repository.load_cancellation(run.scope, run.run_id) is not None):
            return None, None, "运行已取消或不再等待该审批"
        checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
        ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
        if (not checkpoint or not ledger or ledger.pending_projection is not None
                or checkpoint.pending.get("approval_id") != approval_id
                or checkpoint.tool_ledger_revision not in (ledger.revision - 1, ledger.revision)):
            return None, None, "待批调用缺少一致的检查点和账本"
        matches = [item for item in ledger.calls if item.approval_id == approval_id]
        if (len(matches) != 1 or matches[0].call.call_id != approval.call_id
                or matches[0].state is not ToolCallState.WAITING_APPROVAL or matches[0].approval_decision is not None):
            return None, None, "原待批调用已变化"
        versions = await self._run_repository.load_context_versions(run.scope, run.run_id)
        version = next((item for item in versions if item.version == checkpoint.active_context_version), None)
        if version is None:
            return None, None, "待批调用缺少原响应的上下文版本"
        record = matches[0]
        if run.scope.kind is not RunScopeKind.BACKGROUND and not writes_reference(record.call):
            return None, None, "该审批不需要动态展开引用"
        if record.call.name in FULL_ARGUMENT_APPROVALS and not display_tool_arguments(record.call.name, record.call.arguments):
            return None, None, None
        result = await self._tool_port.preflight(
            ToolInvocation(run.run_id, record.call, attempt=record.attempt + 1,
                           idempotency_key=record.idempotency_key, approval_operation_keys=record.approval_operation_keys),
            self._inspection_view(run, checkpoint, version),
        )
        if result.status is ToolResultStatus.FAILED:
            return None, None, result.output or "原操作已不再允许"
        if result.approval_operation_keys != record.approval_operation_keys:
            return None, None, "审批资源已变化，请重新读取并提出新调用"
        if record.call.name in SANDBOX_TOOLS:
            return None, approval_preview(record), None
        if needs_approval_preview(record.call):
            preview = await self._checked_preview(run, approval_id, record.call, result.approval_preview)
            return record.call.arguments.get("path"), preview or None, None
        if result.approval_preview:
            return record.call.arguments.get("path"), result.approval_preview, None
        if record.call.name == "builtin.files.write_text":
            if not record.approval_operation_keys:
                return None, None, "原审批缺少文件版本依据"
            _, path, original, proposed = json.loads(record.approval_operation_keys[0])
            version = "新建文件" if original == "missing" else f"原稿 SHA256：{original}"
            action = "追加内容" if record.call.arguments.get("append") else "拟写全文"
            return path, f"{version}\n拟写 SHA256：{proposed}\n{action}：\n{record.call.arguments['content']}", None
        args = json.dumps(clean_tool_value(record.call.arguments), ensure_ascii=False)
        return record.call.arguments.get("path"), args, None

    async def invalidate_approval(self, approval_id: str, reason: str) -> None:
        """扫描发现失效时，在取消短锁内重验，保留已写入的用户决定。"""
        approval = await self._approval_service.find(approval_id)
        if approval is None or approval.scope.kind is not RunScopeKind.BACKGROUND:
            return
        async with self._cancellation_service.gate(approval.run_id):
            current = await self._approval_service.find_pending(approval_id)
            if current != approval or await self._run_repository.load_cancellation(approval.scope, approval.run_id) is not None:
                return
            run = await self._run_repository.load_run_snapshot(approval.scope, approval.run_id)
            checkpoint = await self._checkpoint_repository.load(approval.scope, approval.run_id)
            ledger = await self._run_repository.load_tool_ledger(approval.scope, approval.run_id)
            if (run is None or not run.state.is_waiting_approval() or run.state.mode.control_id != approval_id
                    or not checkpoint or checkpoint.pending.get("approval_id") != approval_id
                    or not ledger or ledger.pending_projection is not None
                    or checkpoint.tool_ledger_revision not in (ledger.revision - 1, ledger.revision)):
                return
            _, _, invalid = await self.inspect_approval(approval_id)
            if invalid is None or invalid != reason:
                return
            await self._tool_recovery.invalidate_approval(run, approval, invalid, checkpoint)
            self._run_change_notifier.notify(run.run_id)

    async def _checked_preview(self, run: AgentRun, approval_id: str, call: ToolCall, live: str | None = None) -> str:
        events = await self._run_repository.load_events(run.scope, run.run_id)
        event = next((item for item in reversed(events)
                      if item.event_type is RunEventType.WAITING_APPROVAL
                      and item.data.get("approval_id") == approval_id
                      and item.data.get("call_id") == call.call_id and item.data.get("tool_name") == call.name), None)
        return checked_approval_preview(event.data, live) if event else ""

    async def _check_approval_details(self, run: AgentRun, approval_id: str, call: ToolCall, approved: bool) -> None:
        """拒绝不依赖完整预览。审批入口与前端使用同一份待批依据。"""
        if run.scope.kind is RunScopeKind.BACKGROUND or (approved and writes_reference(call)):
            _, preview, invalid = await self.inspect_approval(approval_id)
            if invalid is not None:
                raise ValueError(invalid)
        elif approved and needs_approval_preview(call):
            preview = await self._checked_preview(run, approval_id, call)
        elif approved and call.name in FULL_ARGUMENT_APPROVALS:
            preview = display_tool_arguments(call.name, call.arguments)
        else:
            return
        if approved and not preview:
            raise ValueError("缺少操作详情，不能批准本次申请")

    async def resolve_approval(
        self,
        approval_id: str,
        approved: bool,
        output_port: LLMOutputPort | None = None,
    ) -> RunResult:
        """先持久化账本审批决定，再恢复执行或收口已受理取消。"""
        record = await self._approval_service.find(approval_id)
        if record is None:
            raise LookupError("审批记录不存在")
        run = await self._run_repository.find_run(record.run_id)
        if run is None:
            raise RunPersistenceError("审批关联运行不存在")
        cancellation = None
        async with self._work_guard(run.scope), self._cancellation_service.gate(run.run_id):
            await self._tool_recovery.recover_projection(run.scope, run.run_id)
            run = await self._run_repository.find_run(run.run_id)
            if run is None:
                raise RunPersistenceError("审批投影后运行不存在")
            checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
            cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
            ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
            if ledger is not None and cancellation is None:
                call = next((item for item in ledger.calls if item.approval_id == approval_id), None)
                if call is not None and (call.approval_decision is not None or not run.state.is_ended()):
                    if call.approval_decision is None:
                        await self._check_approval_details(run, approval_id, call.call, approved)
                    await self._tool_recovery.decide_approval(run, approval_id, approved, checkpoint)
            committing_result = await self._pending_success_result_locked(run)
            if committing_result is not None:
                return committing_result
            if run.state.is_ended():
                cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
                if cancellation is None or cancellation.phase is CancellationPhase.SETTLED:
                    return await self._result_from_run(run)
            if checkpoint is not None and ledger is None and cancellation is None:
                messages = await self._run_repository.load_messages(run.scope, run.run_id)
                events = await self._run_repository.load_events(run.scope, run.run_id)
                try:
                    ledger = await self._tool_recovery.import_legacy(run, checkpoint, messages, events)
                except ValueError as error:
                    raise RunPersistenceError(str(error)) from error
                checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                call = next((item for item in ledger.calls if item.approval_id == approval_id), None)
                if call is not None:
                    await self._check_approval_details(run, approval_id, call.call, approved)
                await self._tool_recovery.decide_approval(run, approval_id, approved, checkpoint)
            elif ledger is None and cancellation is None:
                raise RunPersistenceError("审批关联运行缺少工具账本和活动检查点")
            cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
            run = await self._run_repository.load_run(run.scope, run.run_id)
            if run is None:
                raise RunPersistenceError("审批决定后运行不存在")
        if cancellation is not None:
            return await self.complete_cancellation(run.run_id)
        if run.state.is_ended():
            return await self._result_from_run(run)
        return await self.resume_run(run.run_id, output_port)

    async def resume_delegation(
        self,
        child_run_id: str,
        output_port: LLMOutputPort | None = None,
    ) -> RunResult:
        """查询子运行结果，回灌 delegation result 消息并经 DelegationCompleted 恢复父运行。

        无论子运行成功、失败、取消或放弃，均生成父运行的 delegation result 消息并回到
        ``AgentRunState(mode=Running(CALLING_LLM))``；child_run_id 不匹配经状态机拒绝并记录
        ``STATE_TRANSITION_REJECTED``，父运行保持不变。
        """
        child_run: AgentRun | None = await self._run_repository.find_run(child_run_id)
        if child_run is None or child_run.parent_run_id is None:
            raise LookupError("子运行不存在或缺少父运行关联")
        # 子运行拥有独立上下文，通过持久父子关系定位父运行归属。
        parent_run_id: str = child_run.parent_run_id
        parent_run: AgentRun | None = await self._run_repository.find_run(parent_run_id)
        if parent_run is None:
            raise RunPersistenceError("委派父运行不存在")
        cancellation_requested = False
        async with self._cancellation_service.gate(parent_run.run_id):
            committing_result = await self._pending_success_result_locked(parent_run)
            if committing_result is not None:
                return committing_result
            await self._tool_recovery.recover_projection(parent_run.scope, parent_run_id)
            latest = await self._run_repository.find_run(parent_run_id)
            if latest is None:
                raise RunPersistenceError("委派父运行不存在")
            parent_run = latest
            committing_result = await self._pending_success_result_locked(parent_run)
            if committing_result is not None:
                return committing_result
            if parent_run.state.is_ended():
                return await self._result_from_run(parent_run)
            cancellation_requested = await self._run_repository.load_cancellation(parent_run.scope, parent_run_id) is not None
            if cancellation_requested:
                checkpoint = None
                ledger = None
                state = parent_run.state
            else:
                blocked = self._resources_blocked_result_locked(parent_run)
                if blocked is not None:
                    return blocked
                checkpoint = await self._checkpoint_repository.load(parent_run.scope, parent_run_id)
                if checkpoint is None:
                    raise RunPersistenceError("父运行或检查点不存在")
                state = parent_run.state
                ledger = await self._run_repository.load_tool_ledger(parent_run.scope, parent_run_id)
        if cancellation_requested:
            return await self.complete_cancellation(parent_run_id)
        scope = parent_run.scope
        if ledger is None and isinstance(state.mode, Suspended) and state.mode.reason is SuspendReason.DELEGATION:
            async with self._cancellation_service.gate(parent_run_id):
                await self._tool_recovery.recover_projection(parent_run.scope, parent_run_id)
                latest = await self._run_repository.load_run(parent_run.scope, parent_run_id)
                if latest is None:
                    raise RunPersistenceError("旧委派迁移时父运行不存在")
                if latest.state.is_ended():
                    return await self._result_from_run(latest)
                current_checkpoint = await self._checkpoint_repository.load(parent_run.scope, parent_run_id)
                if current_checkpoint is None:
                    raise RunPersistenceError("旧委派迁移时父运行检查点不存在")
                if await self._run_repository.load_cancellation(latest.scope, latest.run_id) is not None:
                    return RunResult(parent_run_id, latest.scope, latest.state, control_status="cancelling")
                ledger = await self._run_repository.load_tool_ledger(latest.scope, latest.run_id)
                if ledger is None:
                    if not (isinstance(latest.state.mode, Suspended) and latest.state.mode.reason is SuspendReason.DELEGATION):
                        return RunResult(parent_run_id, latest.scope, latest.state)
                    messages = await self._run_repository.load_messages(latest.scope, latest.run_id)
                    events = await self._run_repository.load_events(latest.scope, latest.run_id)
                    try:
                        await self._tool_recovery.import_legacy(latest, current_checkpoint, messages, events)
                    except ValueError as error:
                        raise RunPersistenceError(str(error)) from error
                parent_run = await self._run_repository.load_run(latest.scope, latest.run_id)
                if parent_run is None:
                    raise RunPersistenceError("旧委派迁移后父运行不存在")
                if parent_run.state.is_ended():
                    return await self._result_from_run(parent_run)
                checkpoint = await self._checkpoint_repository.load(latest.scope, latest.run_id)
                if checkpoint is None:
                    raise RunPersistenceError("旧委派迁移后父运行检查点不存在")
                ledger = await self._run_repository.load_tool_ledger(latest.scope, latest.run_id)
                if ledger is None:
                    raise RunPersistenceError("旧委派迁移后工具账本不存在")
                state = parent_run.state
        if ledger is None and not (isinstance(state.mode, Suspended) and state.mode.reason is SuspendReason.DELEGATION):
            return RunResult(parent_run_id, parent_run.scope, AgentRunState(mode=Ended(RunOutcome.FAILED)), error=RunError(RunErrorCode.INVALID_STATE, "父运行不处于 delegation 挂起"))
        expected_child_id = checkpoint.pending.get("child_run_id")
        if not isinstance(expected_child_id, str) and isinstance(state.mode, Suspended) and state.mode.reason is SuspendReason.DELEGATION:
            expected_child_id = state.mode.control_id
        if isinstance(expected_child_id, str) and child_run_id != expected_child_id:
            return RunResult(
                parent_run_id, parent_run.scope, parent_run.state,
                error=RunError(RunErrorCode.INVALID_STATE, "委派回调子运行与父检查点关联不匹配"),
            )
        batch_id = checkpoint.pending.get("tool_batch_id")
        uncertain_record = next((
            item for item in ledger.calls
            if item.source_message_id == batch_id and item.kind is ToolCallKind.DELEGATION
            and item.state is ToolCallState.UNCERTAIN
        ), None) if ledger is not None and isinstance(batch_id, str) else None
        if uncertain_record is not None:
            failed = None
            async with self._cancellation_service.gate(parent_run_id):
                await self._tool_recovery.recover_projection(parent_run.scope, parent_run_id)
                latest = await self._run_repository.load_run(parent_run.scope, parent_run_id)
                if latest is None:
                    raise RunPersistenceError("委派不确定结果收口时父运行不存在")
                if latest.state.is_ended():
                    return await self._result_from_run(latest)
                if await self._run_repository.load_cancellation(latest.scope, latest.run_id) is not None:
                    return RunResult(parent_run_id, latest.scope, latest.state, control_status="cancelling")
                current_checkpoint = await self._checkpoint_repository.load(parent_run.scope, parent_run_id)
                current_ledger = await self._run_repository.load_tool_ledger(parent_run.scope, parent_run_id)
                if current_checkpoint is None or current_ledger is None:
                    raise RunPersistenceError("委派不确定结果收口时账本或检查点不存在")
                current_record = next(item for item in current_ledger.calls if item.call.call_id == uncertain_record.call.call_id)
                if current_record.state is ToolCallState.UNCERTAIN:
                    await self._tool_recovery.block_uncertain(
                        latest, current_record.call.call_id,
                        current_record.uncertainty_reason or "uncertain_outcome", current_checkpoint,
                    )
                    failed = await self._run_repository.load_run(latest.scope, latest.run_id)
                    if failed is None:
                        raise RunPersistenceError("委派不确定结果收口后父运行不存在")
                parent_run, checkpoint, ledger, state = latest, current_checkpoint, current_ledger, latest.state
            if failed is not None:
                result = RunResult(parent_run_id, failed.scope, failed.state, error=failed.error)
                await self._release_run_context_if_terminal(result)
                return result
        child_result = await self._delegation_port.result(child_run_id) if self._delegation_port is not None else None
        if child_result is None:
            # 子运行尚未结束：父运行继续挂起，不修改任何持久化状态。
            return RunResult(parent_run_id, parent_run.scope, parent_run.state, child_run_id=child_run_id)
        if ledger is not None:
            async with self._cancellation_service.gate(parent_run_id):
                await self._tool_recovery.recover_projection(parent_run.scope, parent_run_id)
                latest = await self._run_repository.load_run(parent_run.scope, parent_run_id)
                if latest is None:
                    raise ValueError("委派结果提交时父运行不存在")
                if latest.state.is_ended():
                    return await self._result_from_run(latest)
                current_checkpoint = await self._checkpoint_repository.load(parent_run.scope, parent_run_id)
                if current_checkpoint is None:
                    raise ValueError("委派结果提交时父运行检查点不存在")
                waiting_for_child = (
                    isinstance(latest.state.mode, Suspended)
                    and latest.state.mode.reason is SuspendReason.DELEGATION
                    and latest.state.mode.control_id == child_run_id
                )
                resuming_batch = (
                    isinstance(latest.state.mode, Running)
                    and latest.state.mode.stage is RunStage.EXECUTING_TOOLS
                    and current_checkpoint.pending.get("child_run_id") == child_run_id
                )
                if not waiting_for_child and not resuming_batch:
                    return RunResult(parent_run_id, latest.scope, latest.state)
                cancellation = await self._run_repository.load_cancellation(parent_run.scope, parent_run_id)
                if cancellation is not None:
                    return RunResult(parent_run_id, latest.scope, latest.state, control_status="cancelling")
                current_ledger = await self._run_repository.load_tool_ledger(parent_run.scope, parent_run_id)
                record = next((item for item in current_ledger.calls if item.kind is ToolCallKind.DELEGATION and item.child_run_id == child_run_id), None) if current_ledger else None
                if record is None:
                    return RunResult(parent_run_id, parent_run.scope, AgentRunState(mode=Ended(RunOutcome.FAILED)), error=RunError(RunErrorCode.INVALID_STATE, "账本中不存在该子运行关联"))
                child_output = child_result.output or (child_result.error.message if child_result.error is not None else "delegation 未返回输出")
                if record.result is not None and (
                    record.result.message_kind is not RunMessageKind.DELEGATION_RESULT
                    or record.result.output != child_output
                    or record.result.child_outcome is not child_result.outcome
                ):
                    raise ValueError("重复委派回调与已提交子结果不一致")
                if record.result is None:
                    outcome = ToolOutcomeSnapshot(
                        ToolOutcomeStatus.COMPLETED, child_output, None,
                        f"delegation-{parent_run_id}-{record.call.call_id}", utc_now_iso(), ToolEffectCertainty.KNOWN,
                        message_kind=RunMessageKind.DELEGATION_RESULT, child_outcome=child_result.outcome,
                        origin=ToolOutcomeOrigin.EXECUTION,
                        execution_evidence=ToolExecutionEvidence.RETURNED,
                    )
                    await _await_control(self._tool_recovery.commit_outcome(latest, record.call.call_id, outcome, current_checkpoint))
            return await self.resume_run(parent_run_id, output_port)
        messages = list(await self._run_repository.load_messages(parent_run.scope, parent_run_id))
        input_message = next((message for message in messages if message.message_id == parent_run.input_message_id), None)
        if input_message is None:
            return RunResult(parent_run_id, parent_run.scope, AgentRunState(mode=Ended(RunOutcome.FAILED)), error=RunError(RunErrorCode.PERSISTENCE_FAILURE, "缺少运行输入消息"))
        context_versions: tuple[ContextVersion, ...] = await self._run_repository.load_context_versions(parent_run.scope, parent_run_id)
        active_context_version: ContextVersion | None = next(
            (item for item in context_versions if item.version == parent_run.active_context_version),
            None,
        )
        if active_context_version is None:
            return RunResult(parent_run_id, parent_run.scope, AgentRunState(mode=Ended(RunOutcome.FAILED)), error=RunError(RunErrorCode.PERSISTENCE_FAILURE, "父运行活动 Context Version 不存在"))
        if parent_run.profile is None:
            raise RunPersistenceError("父运行缺少冻结 RunProfile，不能恢复委派")
        request: RunRequest = RunRequest(
            scope=parent_run.scope,
            lease_id="delegation-resume",
            agent_id=parent_run.agent_id,
            user_message=ConversationMessage(input_message.message_id, input_message.role, input_message.content, _input_created_at(input_message)),
            input_snapshot=_input_snapshot_from_context_version(active_context_version),
            profile=parent_run.profile,
            projection_session_id=parent_run.projection_session_id,
            execution_binding=parent_run.execution_binding,
            model_id=parent_run.policy.model_id,
            parent_run_id=parent_run.parent_run_id, root_run_id=parent_run.root_run_id, delegation_task_id=parent_run.delegation_task_id, origin=parent_run.origin,
            memory_input=parent_run.memory,
        )
        if parent_run.profile is None:
            raise RunPersistenceError("父运行缺少冻结 RunProfile，不能恢复委派")
        execution: RunExecution = RunExecution(
            run_id=parent_run.run_id,
            request=request,
            policy=parent_run.policy,
            state=state,
            budget=RunBudget(max_iterations=parent_run.policy.max_iterations),
            message_cursor=checkpoint.message_sequence,
            run_messages=messages,
            active_context_version=active_context_version,
            staged_history_compressions=parent_run.staged_history_compressions,
            replay_active_context=True,
        )
        pending: JSONMap = checkpoint.pending if isinstance(checkpoint.pending, dict) else {}
        next_sequence: int = checkpoint.message_sequence + 1
        child_output: str = child_result.output or (
            child_result.error.message if child_result.error is not None else "delegation 未返回输出"
        )
        result_message: RunMessage = RunMessage(
            message_id=f"delegation-{parent_run.run_id}-{next_sequence}",
            sequence=next_sequence,
            kind=RunMessageKind.DELEGATION_RESULT,
            role=MessageRole.TOOL,
            content=child_output,
            tool_call_id=pending.get("source_tool_call_id") if isinstance(pending.get("source_tool_call_id"), str) else None,
            metadata={
                "child_run_id": child_run_id,
                "target_agent_id": pending.get("target_agent_id"),
            },
        )
        messages.append(result_message)
        await self._save_messages(parent_run, execution, messages)
        event_sequence: int = checkpoint.event_sequence
        # 状态机用 child_run_id 校验当前等待的委派目标。
        completion_transition = await self._apply_transition(
            execution,
            parent_run,
            DelegationCompleted(child_run_id),
            event_sequence,
        )
        if completion_transition is None:
            # 非法迁移（child_run_id 不匹配等）：父运行不变，返回失败。
            return RunResult(parent_run.run_id, parent_run.scope, AgentRunState(mode=Ended(RunOutcome.FAILED)), error=RunError(RunErrorCode.INVALID_STATE, "状态机拒绝 DelegationCompleted 迁移"))
        execution.update_state(completion_transition.state, completion_transition.action)
        source_tool_call_id = pending.get("source_tool_call_id")
        if isinstance(source_tool_call_id, str):
            await self._tool_completed_event(
                parent_run,
                event_sequence,
                ToolCall(source_tool_call_id, "delegate", {}),
                result_message.message_id,
                ToolAuditStatus.FAILED if child_result.outcome is not RunOutcome.COMPLETED else ToolAuditStatus.COMPLETED,
                child_result.error.message if child_result.error is not None else "",
            )
            event_sequence += 1
        event_sequence = await self._event(
            parent_run,
            event_sequence,
            RunEventType.DELEGATION_COMPLETED,
            (result_message.message_id,),
            "delegation 子运行已完成",
            {
                "child_run_id": child_run_id,
                "outcome": child_result.outcome.value if child_result.outcome is not None else "",
            },
        )
        resumed_run: AgentRun = replace(parent_run, state=completion_transition.state, resume_count=parent_run.resume_count + 1)
        await self._run_repository.save_run(resumed_run)
        self._run_change_notifier.notify(resumed_run.run_id)
        event_sequence = await self._event(resumed_run, event_sequence, RunEventType.RUN_RESUMED, (), "delegation 恢复运行")
        await self._register_driver(execution)
        try:
            result = await self._drive(execution, resumed_run, messages, (), event_sequence, output_port)
            await self._release_run_context_if_terminal(result)
            return result
        finally:
            await self._unregister_driver(parent_run.run_id)

    async def get_approval_scope(self, approval_id: str) -> RunScope | None:
        """返回审批关联运行的 scope。"""
        record = await self._approval_service.find(approval_id)
        return record.scope if record is not None else None

    async def get_delegation_scope(self, child_run_id: str) -> RunScope | None:
        """返回 delegation 父运行的 scope。"""
        child_run: AgentRun | None = await self._run_repository.find_run(child_run_id)
        if child_run is None or child_run.parent_run_id is None:
            return None
        parent_run: AgentRun | None = await self._run_repository.find_run(child_run.parent_run_id)
        return parent_run.scope if parent_run is not None else None

    async def get_run_scope(self, run_id: str) -> RunScope | None:
        """返回运行 scope。"""
        run: AgentRun | None = await self._run_repository.find_run(run_id)
        return run.scope if run is not None else None

    async def recover_cancellations(self, *, ended: list[AgentRun] | None = None) -> tuple[str, ...]:
        """宿主已补偿冻结意图；本阶段恢复投影并登记取消，不自动恢复业务。"""
        runs = await self._run_repository.list_runs()
        if ended is not None:
            ended.extend(run for run in runs if run.state.is_ended())
        requested = {}
        for run in runs:
            record = await self._run_repository.load_cancellation(run.scope, run.run_id)
            if record is not None and record.phase is not CancellationPhase.SETTLED:
                requested[run.run_id] = record
            if run.parent_run_id and self._delegation_port is not None:
                await self._delegation_port.result(run.run_id)
        targets = set(requested)
        targets.update(run.run_id for run in runs if run.parent_run_id and isinstance(run.state.mode, Created))
        while True:
            expanded = targets | {run.run_id for run in runs if run.parent_run_id in targets and not run.state.is_ended()}
            if expanded == targets:
                break
            targets = expanded
        for run in runs:
            if run.run_id not in targets or run.state.is_ended():
                continue
            async with self._cancellation_service.gate(run.run_id):
                async def recover_control() -> None:
                    await self._tool_recovery.recover_projection(run.scope, run.run_id)
                    record = await self._run_repository.load_cancellation(run.scope, run.run_id)
                    if record is None:
                        parent_record = requested.get(run.parent_run_id)
                        await self._request_cancel_locked(run.run_id, "宿主恢复未完成的取消或未启动子运行",
                            CancellationOrigin.PARENT if parent_record else CancellationOrigin.HOST_SHUTDOWN,
                            parent_record.request.request_id if parent_record else None)
                        record = await self._run_repository.load_cancellation(run.scope, run.run_id)
                    requested[run.run_id] = record
                    if self._cancellation_service.has_driver(run.run_id):
                        return
                    events = await self._run_repository.load_events(run.scope, run.run_id)
                    ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
                    open_llm = False
                    for event in events:
                        if event.event_type is RunEventType.LLM_STARTED:
                            open_llm = True
                        elif event.event_type is RunEventType.LLM_COMPLETED:
                            open_llm = False
                    known_io = _LOCAL_IO_TOOLS
                    remote = lambda name: isinstance(name, str) and name.startswith(("mcp.", "builtin.web.", "builtin.weather."))
                    known_local = known_io | {"builtin.process.execute", *SANDBOX_TOOLS}
                    if ledger is None:
                        activity = _scan_legacy_tool_activity(events)
                        opened = {call_id: event.data.get("tool_name", "") for call_id, event in activity.active.items()}
                    else:
                        active_records = tuple(item for item in ledger.calls if item.state in {
                            ToolCallState.STARTED, ToolCallState.UNCERTAIN,
                        })
                        opened = {item.call.call_id: item.call.name for item in active_records}
                    # 必须同时匹配运行和隔离标识，不能用其他任务的清理成功解除阻塞。
                    sandbox_id = run.execution_binding.sandbox_id if run.execution_binding else None
                    recovered = (run.run_id, sandbox_id) in self._recovered_sandboxes
                    if recovered:
                        known_io = known_io.union(SANDBOX_TOOLS)
                    only_recovered = recovered and bool(opened) and set(opened.values()).issubset(SANDBOX_TOOLS)
                    unverified = any(name not in known_io and not remote(name) for name in opened.values())
                    effect = CancellationEffect.REMOTE_UNKNOWN if open_llm or any(name not in known_local for name in opened.values()) else record.effect
                    diagnostic = record.diagnostic_code if record.diagnostic_code in _UNVERIFIED_CLEANUP else None
                    # 沙箱回收证明只解除本次沙箱阻塞，不能代替浏览器的人工确认。
                    if recovered and diagnostic == _JOINT_CLEANUP:
                        diagnostic = "browser_cleanup_unverified"
                    elif diagnostic == "sandbox_cleanup_unverified":
                        diagnostic = None if recovered else "orphaned_tool_cleanup_unverified"
                    elif only_recovered and diagnostic == "orphaned_tool_cleanup_unverified":
                        diagnostic = None
                    if unverified and diagnostic is None:
                        diagnostic = "orphaned_tool_cleanup_unverified"
                    phase = CancellationPhase.BLOCKED if diagnostic else CancellationPhase.DRAINING
                    if (record.phase, record.effect, record.diagnostic_code) != (phase, effect, diagnostic):
                        updated = replace(record, revision=record.revision + 1, phase=phase, effect=effect,
                            diagnostic_code=diagnostic, updated_at=utc_now_iso())
                        await self._run_repository.save_cancellation(run.scope, updated, expected_revision=record.revision)
                        requested[run.run_id] = updated
                    self._run_change_notifier.notify(run.run_id)
                await _await_control(recover_control())
        return tuple(run.run_id for run in runs if run.run_id in targets and not run.state.is_ended())

    async def confirm_cancellation_cleanup(self, run_id: str, reason: str) -> RunResult:
        """显式人工维护入口：先持久化确认审计，再移除已退出任务的阻塞证据。"""
        if not reason.strip() or len(reason) > 500:
            raise ValueError("人工确认原因必须非空且不超过500字")
        async with self._cancellation_service.gate(run_id):
            async def confirm() -> None:
                run = await self._run_repository.find_run(run_id)
                record = await self._run_repository.load_cancellation(run.scope, run_id) if run else None
                if run is None or run.state.is_ended() or record is None or record.phase is not CancellationPhase.BLOCKED:
                    raise ValueError("只有已请求取消且BLOCKED的非终态运行可人工确认")
                if self._cancellation_service.has_driver(run_id) or any(not handle.task.done() for handle in self._cancellation_service.pending_operations(run_id)):
                    raise ValueError("运行仍有驱动或在途能力，拒绝人工确认")
                # 先排除新的沙箱客户端，再写审计。写入失败时仍保留待核标记。
                sandbox_fault = record.diagnostic_code in {_SANDBOX_PROCESS_CLEANUP, _JOINT_PROCESS_CLEANUP}
                guard = self._confirm_sandbox(run_id) if sandbox_fault and self._confirm_sandbox is not None else nullcontext()
                async with guard:
                    events = await self._run_repository.load_events(run.scope, run_id)
                    await self._event(run, len(events), RunEventType.CANCELLATION_CLEANUP_CONFIRMED, (),
                        "人工确认资源已经停止", {"request_id": record.request.request_id, "manual": True, "reason": reason})
                self._cancellation_service.confirm_cleanup(run_id)
                await self._run_repository.save_cancellation(run.scope, replace(record, revision=record.revision + 1,
                    phase=CancellationPhase.DRAINING, diagnostic_code=None, pending_operation_ids=(), updated_at=utc_now_iso()), expected_revision=record.revision)
                if self._confirm_run_tools is not None and record.diagnostic_code != _SANDBOX_PROCESS_CLEANUP:
                    self._confirm_run_tools(run_id)
                self._run_change_notifier.notify(run_id)
            await _await_control(confirm())
        return await self.complete_cancellation(run_id)

    async def active_run(self, scope: RunScope) -> AgentRun | None:
        """返回唯一未完整提交终态的 scope 占用 Run。"""
        runs: tuple[AgentRun, ...] = await self._run_repository.list_active_runs(scope)
        if len(runs) > 1:
            raise RuntimeError("同一 scope 存在多个未终态 Run")
        return runs[0] if runs else None

    async def resume_run(
        self,
        run_id: str,
        output_port: LLMOutputPort | None = None,
        frozen_request: RunRequest | None = None,
    ) -> RunResult:
        """依据 checkpoint 和活动 Context Version 恢复未结束 Run（同一 run_id）。

        前置条件：Run 未 ``Ended`` 且存在有效的 LLM checkpoint；具体节点恢复继续委托
        checkpoint/resume，不会产生新的初始 Context Version。
        """
        async with self._cancellation_service.gate(run_id):
            if self._cancellation_service.has_driver(run_id):
                run = await self._run_repository.find_run(run_id)
                if run is None:
                    raise LookupError("运行不存在")
                return RunResult(run_id, run.scope, AgentRunState(mode=Ended(RunOutcome.FAILED)), error=RunError(RunErrorCode.INVALID_STATE, "运行已有活动驱动"))
            self._cancellation_service.reserve_driver(run_id)
        run: AgentRun | None = None
        reserved = True
        cancellation_pending = False
        try:
            run = await self._run_repository.find_run(run_id)
            if run is None:
                raise LookupError("Run 不存在，无法恢复")
            async with self._work_guard(run.scope):
                pass
            if isinstance(run.state.mode, Created):
                if frozen_request is not None:
                    checkpoint = await self._checkpoint_repository.load(run.scope, run_id)
                    if checkpoint is None or checkpoint.pending.get("prepared_request") != frozen_request.to_dict():
                        raise ValueError("恢复请求与 Runtime 的完整准备请求不一致")
                await self._unregister_driver(run_id)
                reserved = False
                return await self.start_prepared(run_id, output_port)
            if frozen_request is not None:
                await self._validate_frozen_resume_request(frozen_request, run)
            result, cancellation_pending = await self._resume_reserved_run(run_id, run, output_port, frozen_request)
        except RunPersistenceError as error:
            state = run.state if run is not None else AgentRunState(mode=Ended(RunOutcome.FAILED))
            result = RunResult(run_id, run.scope, state, error=RunError(RunErrorCode.PERSISTENCE_FAILURE, str(error)))
        finally:
            if reserved:
                await self._unregister_driver(run_id)
        if cancellation_pending:
            try:
                return await self.complete_cancellation(run_id)
            except RunPersistenceError as error:
                return RunResult(run_id, run.scope, result.state, error=RunError(RunErrorCode.PERSISTENCE_FAILURE, str(error)))
        return result

    async def _resume_reserved_run(
        self,
        run_id: str,
        run: AgentRun,
        output_port: LLMOutputPort | None,
        frozen_request: RunRequest | None = None,
    ) -> tuple[RunResult, bool]:
        """在调用方已预留驱动权时补齐投影、重建执行现场并绑定恢复令牌。"""
        async with self._cancellation_service.gate(run_id):
            committing_result = await self._pending_success_result_locked(run)
            if committing_result is not None:
                return committing_result, False
            await _await_control(self._tool_recovery.recover_projection(run.scope, run_id))
            run = await _await_control(self._run_repository.find_run(run_id))
            if run is None:
                raise RunPersistenceError("恢复投影后运行不存在")
            cancellation = await self._run_repository.load_cancellation(run.scope, run_id)
            if cancellation is None:
                ledger = await self._run_repository.load_tool_ledger(run.scope, run_id)
                rejected = next(
                    (item for item in ledger.calls if item.state is ToolCallState.WAITING_APPROVAL
                     and item.approval_decision is False and item.result is None),
                    None,
                ) if ledger is not None else None
                if rejected is not None and not run.state.is_ended():
                    checkpoint = await self._checkpoint_repository.load(run.scope, run_id)
                    if checkpoint is None:
                        raise RunPersistenceError("旧拒绝审批缺少活动检查点")
                    await self._tool_recovery.materialize_rejected_approval(run, rejected.call.call_id, checkpoint)
                    run = await self._run_repository.load_run(run.scope, run_id)
                    if run is None:
                        raise RunPersistenceError("补齐拒绝审批后运行不存在")
            blocked = self._resources_blocked_result_locked(run)
            if cancellation is None and blocked is not None:
                return blocked, False
        if run.state.is_ended():
            return await self._result_from_run(run), False
        if cancellation is not None:
            return RunResult(run_id, run.scope, run.state, control_status="cancelling"), True
        checkpoint: RunCheckpoint | None = await self._checkpoint_repository.load(run.scope, run.run_id)
        # 恢复边界（阶段4）：依 checkpoint 当前 action 恢复，而非硬编码 Running(CALLING_LLM)。
        # checkpoint.action 是状态机在挂起/中断点保存的下一项动作，决定恢复后的初始动作与阶段。
        if checkpoint is None or checkpoint.active_context_version is None or checkpoint.action not in (AgentAction.INVOKE_LLM, AgentAction.EXECUTE_TOOLS):
            return RunResult(run_id, run.scope, AgentRunState(mode=Ended(RunOutcome.FAILED)), error=RunError(RunErrorCode.INVALID_STATE, "Run 缺少可恢复的 checkpoint")), False
        resume_action: AgentAction = checkpoint.action
        resume_stage: RunStage = RunStage.EXECUTING_TOOLS if resume_action is AgentAction.EXECUTE_TOOLS else RunStage.CALLING_LLM
        # EXECUTE_TOOLS 节点在持久化时把待执行工具调用写入 checkpoint.pending；恢复时取回并交给主循环重放工具轮。
        resume_pending_calls: tuple[ToolCall, ...] = (
            _calls_from_checkpoint(checkpoint)
            if resume_action is AgentAction.EXECUTE_TOOLS and checkpoint.tool_ledger_revision is None
            else ()
        )
        versions: tuple[ContextVersion, ...] = await self._run_repository.load_context_versions(run.scope, run.run_id)
        version: ContextVersion | None = next((item for item in versions if item.version == checkpoint.active_context_version), None)
        if version is None:
            return RunResult(run_id, run.scope, AgentRunState(mode=Ended(RunOutcome.FAILED)), error=RunError(RunErrorCode.PERSISTENCE_FAILURE, "checkpoint 引用的 Context Version 不存在")), False
        messages: tuple[RunMessage, ...] = await self._run_repository.load_messages(run.scope, run.run_id)
        events: tuple[RunEvent, ...] = await self._run_repository.load_events(run.scope, run.run_id)
        if resume_action is AgentAction.EXECUTE_TOOLS and checkpoint.tool_ledger_revision is None:
            existing_ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
            if existing_ledger is None:
                async with self._cancellation_service.gate(run_id):
                    current_run = await self._run_repository.load_run(run.scope, run.run_id)
                    current_checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                    if current_run is None or current_checkpoint is None:
                        raise RunPersistenceError("旧格式导入时运行或检查点不存在")
                    if current_run.state.is_ended():
                        return await self._result_from_run(current_run), False
                    try:
                        await self._tool_recovery.import_legacy(
                            current_run, current_checkpoint, messages, events,
                        )
                    except ValueError as error:
                        raise RunPersistenceError(str(error)) from error
                    run = current_run
                    checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                    if checkpoint is None or checkpoint.tool_ledger_revision is None:
                        raise RunPersistenceError("旧格式导入未生成新账本检查点")
                    messages = await self._run_repository.load_messages(run.scope, run.run_id)
                    events = await self._run_repository.load_events(run.scope, run.run_id)
                    resume_action = checkpoint.action
                    resume_stage = RunStage.EXECUTING_TOOLS
                    batch_id = checkpoint.pending.get("tool_batch_id")
                    source = next((item for item in messages if item.message_id == batch_id), None)
                    if source is None:
                        raise RunPersistenceError("旧格式导入后缺少原始工具批次")
                    resume_pending_calls = source.tool_calls
        if resume_action is AgentAction.EXECUTE_TOOLS and checkpoint.tool_ledger_revision is not None:
            batch_id = checkpoint.pending.get("tool_batch_id")
            source = next((item for item in messages if item.message_id == batch_id), None)
            if source is None or not source.tool_calls:
                return RunResult(run_id, run.scope, AgentRunState(mode=Ended(RunOutcome.FAILED)), error=RunError(RunErrorCode.PERSISTENCE_FAILURE, "账本工具批次缺少原始助手调用")), False
            resume_pending_calls = source.tool_calls
        input_message: RunMessage | None = next((item for item in messages if item.message_id == run.input_message_id), None)
        if input_message is None:
            return RunResult(run_id, run.scope, AgentRunState(mode=Ended(RunOutcome.FAILED)), error=RunError(RunErrorCode.PERSISTENCE_FAILURE, "Run 缺少用户输入消息")), False
        if frozen_request is None and run.profile is None:
            raise RunPersistenceError("运行缺少冻结 RunProfile，不能恢复")
        request: RunRequest = frozen_request or RunRequest(
            run.scope,
            "resume-run",
            run.agent_id,
            ConversationMessage(input_message.message_id, input_message.role, input_message.content, _input_created_at(input_message)),
            _input_snapshot_from_context_version(version),
            run.profile,
            run.projection_session_id,
            run.execution_binding,
            run_id=run.run_id,
            model_id=run.policy.model_id,
            parent_run_id=run.parent_run_id, root_run_id=run.root_run_id, delegation_task_id=run.delegation_task_id, origin=run.origin,
            memory_input=run.memory,
        )
        resumed: AgentRun = replace(
            run,
            state=AgentRunState(mode=Running(resume_stage), iteration=run.state.iteration, retry_count=run.state.retry_count, truncate_count=run.state.truncate_count, loop_fingerprint=run.state.loop_fingerprint),
            resume_count=run.resume_count + 1,
        )
        execution: RunExecution = RunExecution(
            run.run_id,
            request,
            run.policy,
            resumed.state,
            RunBudget(run.policy.max_iterations),
            resume_action,
            message_cursor=checkpoint.message_sequence,
            run_messages=messages,
            run_events=events,
            active_context_version=version,
            staged_history_compressions=run.staged_history_compressions,
            replay_active_context=checkpoint.replay_context is not False,
            tool_batch_id=checkpoint.pending.get("tool_batch_id") if isinstance(checkpoint.pending.get("tool_batch_id"), str) else None,
        )
        async with self._cancellation_service.gate(run.run_id):
            cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
            self._cancellation_service.bind_driver(run.run_id, execution.cancellation, cancellation.request if cancellation else None)
            if cancellation is None:
                self._cancellation_service.assert_resources_settled(run.run_id)
            # 绑定前的快照可能已因控制请求变化；保留取消与资源重读后再继续。
            run = await self._run_repository.load_run(run.scope, run.run_id) or run
        if cancellation is not None:
            return RunResult(run_id, run.scope, run.state, control_status="cancelling"), True
        resumed = replace(resumed, state=run.state, resume_count=run.resume_count + 1)
        execution.state = resumed.state
        if checkpoint.tool_ledger_revision is not None:
            ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
            if ledger is None:
                raise RunPersistenceError("新格式检查点引用的工具账本不存在")
            checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id) or checkpoint
            resume_pending_calls = tuple(
                item.call for item in ledger.calls
                if item.source_message_id == checkpoint.pending.get("tool_batch_id")
            )
        events = await self._run_repository.load_events(run.scope, run.run_id)
        if any(event.sequence != index for index, event in enumerate(events, start=1)):
            raise RunPersistenceError("恢复运行事件序号不连续")
        messages = await self._run_repository.load_messages(run.scope, run.run_id)
        if any(message.sequence != index for index, message in enumerate(messages, start=1)):
            raise RunPersistenceError("恢复运行消息序号不连续")
        execution.message_cursor = len(messages)
        execution.replace_run_messages(messages)
        await self._run_repository.save_run(resumed)
        self._run_change_notifier.notify(resumed.run_id)
        event_sequence: int = len(events)
        event_sequence = await self._event(resumed, event_sequence, RunEventType.RUN_RESUMED, (), "恢复未结束 Run")
        result: RunResult = await self._drive(execution, resumed, messages, resume_pending_calls, event_sequence, output_port)
        await self._release_run_context_if_terminal(result)
        return result, False

    async def _validate_frozen_resume_request(self, request: RunRequest, run: AgentRun) -> None:
        """核对外部持久化的完整请求与 Runtime 已创建运行事实一致。"""
        frozen_input = run.memory
        if run.state.is_ended() and frozen_input is not None:
            frozen_input = {key: value for key, value in frozen_input.items() if key != "delivery"}
        messages = await self._run_repository.load_messages(run.scope, run.run_id)
        initial = next((message for message in messages if message.message_id == run.input_message_id), None)
        if (
            request.run_id != run.run_id
            or request.scope != run.scope
            or request.agent_id != run.agent_id
            or request.parent_run_id != run.parent_run_id
            or request.root_run_id != run.root_run_id
            or request.delegation_task_id != run.delegation_task_id
            or request.model_id != run.policy.model_id
            or request.origin != run.origin
            or request.memory_input != frozen_input
            or initial is None
            or request.user_message.message_id != run.input_message_id
            or request.user_message.role != initial.role
            or request.user_message.content != initial.content
        ):
            raise ValueError("完整恢复请求与 Runtime 已创建运行事实不匹配")

    def _guard_sandbox_commit(self, run: AgentRun) -> AbstractAsyncContextManager[None]:
        """成功与放弃没有持久取消记录，须防止其他宿主在终态提交前又启动沙箱。"""
        if self._sandbox_commit_guard is not None and run.execution_binding and run.execution_binding.sandbox_id:
            return self._sandbox_commit_guard(run.run_id)
        return nullcontext()

    async def abandon_run(self, run_id: str) -> RunResult:
        """终态决定与取消受理共享同一 gate。"""
        async with AsyncExitStack() as cleanup, self._cancellation_service.gate(run_id):
            target = await _await_control(self._run_repository.find_run(run_id))
            if target is not None:
                committing_result = await self._pending_success_result_locked(target)
                if committing_result is not None:
                    return committing_result
                await self._tool_recovery.recover_projection(target.scope, run_id)
                target = await _await_control(self._run_repository.find_run(run_id))
                if target is None:
                    raise ValueError("放弃运行投影后运行不存在")
            cancellation = await self._run_repository.load_cancellation(target.scope, run_id) if target else None
            children = await self._run_repository.list_child_runs(run_id)
            if any(not child.state.is_ended() for child in children):
                raise ValueError("运行仍有未结束子运行，请先取消子树，不能直接放弃")
            if cancellation is None and self._cancellation_service.pending_operations(run_id):
                raise ValueError("运行仍有能力任务或清理失败证据，不能放弃")
            if cancellation is None:
                if (self._release_sandbox is None or target is None or target.state.is_ended()
                        or not target.execution_binding or not target.execution_binding.sandbox_id):
                    return await _await_control(self._abandon_run_locked(run_id, cleanup))
                # 锁外释放期间占用驱动权，禁止恢复执行，仍允许受理取消。
                self._cancellation_service.reserve_driver(run_id)
        if cancellation is None:
            try:
                await _await_control(self._release_before_commit(target))
                async with AsyncExitStack() as cleanup, self._cancellation_service.gate(run_id):
                    if await self._run_repository.load_cancellation(target.scope, run_id) is None:
                        async with self._guard_sandbox_commit(target):
                            # 锁外回收期间，另一宿主可能已取得成功提交权。
                            committing_result = await self._pending_success_result_locked(target)
                            if committing_result is not None:
                                return committing_result
                            return await _await_control(self._abandon_run_locked(run_id, cleanup))
            finally:
                await _await_control(self._unregister_driver(run_id))
        return await self.complete_cancellation(run_id)

    async def _abandon_run_locked(self, run_id: str, cleanup: AsyncExitStack) -> RunResult:
        """显式放弃未结束 Run：经状态机收口为 AgentRunState(mode=Ended(ABANDONED)) 并删除检查点。"""
        run: AgentRun | None = await self._run_repository.find_run(run_id)
        if run is None or run.state.is_ended():
            raise LookupError("Run 不存在或已结束，无法放弃")
        if run.execution_binding and run.execution_binding.sandbox_id:
            # 模型已回复但沙箱回收失败时，事件账本已领先于模型调用前的检查点。
            event_sequence = len(await self._run_repository.load_events(run.scope, run_id))
        else:
            checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
            event_sequence = checkpoint.event_sequence if checkpoint is not None else 0
        if run.profile is None:
            raise RunPersistenceError("运行缺少冻结 RunProfile，不能放弃")
        input_message = next(
            (message for message in await self._run_repository.load_messages(run.scope, run_id)
             if message.message_id == run.input_message_id),
            None,
        )
        if input_message is None:
            raise RunPersistenceError("运行缺少冻结输入消息，不能放弃")
        execution: RunExecution = RunExecution(
            run.run_id,
            RunRequest(
                run.scope,
                "abandon",
                run.agent_id,
                ConversationMessage(run.input_message_id, input_message.role, input_message.content, ""),
                InputSnapshot((), 0),
                run.profile,
                run.projection_session_id,
                run.execution_binding,
                origin=run.origin, memory_input=run.memory,
            ),
            run.policy,
            run.state,
            RunBudget(run.policy.max_iterations),
        )
        abandon_transition = await self._apply_transition(execution, run, AbandonRequested(), event_sequence)
        if abandon_transition is None:
            return RunResult(run_id, run.scope, AgentRunState(mode=Ended(RunOutcome.FAILED)), error=RunError(RunErrorCode.INVALID_STATE, "放弃被状态机拒绝"))
        abandoned: AgentRun = replace(
            run,
            state=abandon_transition.state,
            ended_at=utc_now_iso(),
            error=RunError(RunErrorCode.CANCELLED, "已被显式放弃"),
        )
        await self._run_repository.save_run(abandoned)
        self._run_change_notifier.notify(abandoned.run_id)
        await self._checkpoint_repository.delete(run.scope, run.run_id)
        await self._event(abandoned, event_sequence, RunEventType.RUN_ABANDONED, ())
        result = RunResult(run.run_id, run.scope, abandon_transition.state, error=abandoned.error)
        # 终态写入与登记清理不可拆开，先退出运行锁，再等待浏览器与上下文释放。
        cleanup.push_async_callback(_await_control, self._release_run_context_if_terminal(result))
        return result

    def _resources_blocked_result_locked(self, run: AgentRun) -> RunResult | None:
        """调用方已持 gate；清理失败只返回当前事实，不生成失败或成功终态。"""
        try:
            self._cancellation_service.assert_resources_settled(run.run_id)
        except RunOperationCleanupError as error:
            return RunResult(run.run_id, run.scope, run.state, error=RunError(RunErrorCode.PERSISTENCE_FAILURE, str(error)))
        return None

    async def _register_driver(self, execution: RunExecution) -> None:
        """先预留唯一驱动权，再绑定新建或恢复的执行现场。"""
        async with self._cancellation_service.gate(execution.run_id):
            record = await self._run_repository.load_cancellation(execution.request.scope, execution.run_id)
            self._cancellation_service.reserve_driver(execution.run_id)
            try:
                self._cancellation_service.bind_driver(execution.run_id, execution.cancellation, record.request if record else None)
            except Exception:
                self._cancellation_service.unregister_driver(execution.run_id)
                raise
            self._run_change_notifier.notify(execution.run_id)

    async def _unregister_driver(self, run_id: str) -> None:
        async with self._cancellation_service.gate(run_id):
            self._cancellation_service.unregister_driver(run_id)
            self._run_change_notifier.notify(run_id)

    async def request_cancel(self, run_id: str, reason: str, origin: CancellationOrigin = CancellationOrigin.USER,
                             parent_request_id: str | None = None) -> CancellationReceipt:
        """只受理持久化控制请求，不等待执行顺序锁或能力清理。"""
        async with self._cancellation_service.gate(run_id):
            receipt = await _await_control(self._request_cancel_locked(run_id, reason, origin, parent_request_id))
        # 持久父子关系覆盖准备中、挂起和运行中的所有直接子运行。
        child_ids = {child.run_id for child in await self._run_repository.list_child_runs(run_id) if not child.state.is_ended()}
        if self._delegation_port is not None:
            for child_id in child_ids:
                await self._delegation_port.cancel(child_id, reason, receipt.request_id)
        return receipt

    async def _request_cancel_locked(self, run_id: str, reason: str, origin: CancellationOrigin, parent_request_id: str | None) -> CancellationReceipt:
        """调用方已持 gate，持久化请求与发送控制信号不可被外层取消拆开。"""
        run = await self._run_repository.find_run(run_id)
        if run is None:
            return CancellationReceipt(run_id, CancellationDisposition.NOT_FOUND, None, 0, None, None)
        current = await self._run_repository.load_cancellation(run.scope, run_id)
        if await self._run_repository.has_pending_success_commit(run.scope, run_id):
            return CancellationReceipt(run_id, CancellationDisposition.COMMITTING_SUCCESS, None, 0, None, None)
        if await self._run_repository.has_pending_cancellation_commit(run.scope, run_id):
            if current is None:
                raise RuntimeError("取消提交意图缺少原请求记录，持久化事实不一致")
            self._cancellation_service.signal(current.request)
            self._run_change_notifier.notify(run_id)
            return CancellationReceipt(run_id, CancellationDisposition.ALREADY_REQUESTED,
                current.request.request_id, current.revision, None, current.request.requested_at)
        if run.state.is_ended():
            return CancellationReceipt(run_id, CancellationDisposition.ALREADY_ENDED,
                current.request.request_id if current else None, current.revision if current else 0,
                run.state.mode.outcome, current.request.requested_at if current else None)
        if current is None:
            now = utc_now_iso()
            request = CancellationRequest(uuid.uuid4().hex, run_id, run.scope, reason, origin, now, parent_request_id)
            operations = self._cancellation_service.pending_operations(run_id)
            effect = CancellationEffect.LOCAL_ONLY
            if operations:
                events = await self._run_repository.load_events(run.scope, run_id)
                names = {event.data.get("call_id"): event.data.get("tool_name") for event in events if event.event_type is RunEventType.TOOL_STARTED}
                local_tools = _LOCAL_IO_TOOLS | {"builtin.process.execute", *SANDBOX_TOOLS}
                if any(operation.kind is not RunOperationKind.TOOL or names.get(operation.call_id) not in local_tools for operation in operations):
                    # 只声明已知的本地清理范围；不承诺撤销命令已发出的远端副作用。
                    effect = CancellationEffect.REMOTE_UNKNOWN
            current = CancellationRecord(request, 1, CancellationPhase.REQUESTED, (), (), effect, None, now)
            await self._run_repository.save_cancellation(run.scope, current, expected_revision=0)
            disposition = CancellationDisposition.ACCEPTED
        else:
            disposition = CancellationDisposition.ALREADY_REQUESTED
        self._cancellation_service.signal(current.request)
        self._run_change_notifier.notify(run_id)
        receipt = CancellationReceipt(run_id, disposition, current.request.request_id, current.revision, None, current.request.requested_at)
        return receipt

    async def refresh_cancellation_progress(self, run_id: str) -> CancellationRecord | None:
        """只更新取消控制记录，不竞争审计事件序号。"""
        async with self._cancellation_service.gate(run_id):
            run = await _await_control(self._run_repository.find_run(run_id))
            if run is None:
                return None
            record = await self._run_repository.load_cancellation(run.scope, run_id)
            if record is None or record.phase is CancellationPhase.SETTLED:
                return record
            operations = self._cancellation_service.pending_operations(run_id)
            children = await self._run_repository.list_child_runs(run_id)
            diagnostic = next((handle.cleanup_error for handle in operations if handle.cleanup_error), None)
            if record.diagnostic_code in _UNVERIFIED_CLEANUP:
                diagnostic = record.diagnostic_code
            if diagnostic is None and any(time.monotonic() - handle.started_monotonic >= 5 for handle in operations):
                diagnostic = "cleanup_pending"
            phase = CancellationPhase.BLOCKED if diagnostic else CancellationPhase.DRAINING
            operation_ids = tuple(sorted(handle.operation_id for handle in operations))
            child_ids = tuple(sorted(child.run_id for child in children if not child.state.is_ended()))
            if (record.phase, record.pending_operation_ids, record.pending_child_run_ids, record.diagnostic_code) == (phase, operation_ids, child_ids, diagnostic):
                return record
            updated = replace(record, revision=record.revision + 1, phase=phase, pending_operation_ids=operation_ids,
                pending_child_run_ids=child_ids, diagnostic_code=diagnostic, updated_at=utc_now_iso())
            async def save_progress() -> None:
                await self._run_repository.save_cancellation(run.scope, updated, expected_revision=record.revision)
                self._run_change_notifier.notify(run_id)
            await _await_control(save_progress())
            return updated

    async def _release_before_commit(self, run: AgentRun, *, cancelling: bool = False) -> None:
        """在同一屏蔽区内完成释放及失败记录，避免外层反复取消丢失证据。"""
        sandbox = self._release_sandbox if run.execution_binding and run.execution_binding.sandbox_id else None
        try:
            await _release_run_resources(run.run_id, self._release_run_tools if cancelling else None, sandbox)
        except ResourceCleanupError as error:
            async with self._cancellation_service.gate(run.run_id):
                record = await self._run_repository.load_cancellation(run.scope, run.run_id)
                if record is not None and record.phase is not CancellationPhase.SETTLED and record.diagnostic_code != error.diagnostic_code:
                    blocked = replace(record, revision=record.revision + 1, phase=CancellationPhase.BLOCKED,
                                      diagnostic_code=error.diagnostic_code, updated_at=utc_now_iso())
                    await self._run_repository.save_cancellation(run.scope, blocked, expected_revision=record.revision)
                    self._run_change_notifier.notify(run.run_id)
            raise

    async def complete_cancellation(self, run_id: str) -> RunResult:
        """调用方持短状态锁；资源和直接子运行收尾后才提交终态。"""
        recovered_result: RunResult | None = None
        async with self._cancellation_service.gate(run_id):
            run = await _await_control(self._run_repository.find_run(run_id))
            if run is None:
                raise ValueError("取消运行不存在")
            if self._cancellation_service.has_driver(run_id):
                return RunResult(run_id, run.scope, run.state, error=RunError(RunErrorCode.CANCELLED, "驱动仍在收尾取消"), control_status="cancelling")
            await _await_control(self._tool_recovery.recover_projection(run.scope, run_id))
            run = await _await_control(self._run_repository.load_run(run.scope, run_id))
            if run is None:
                raise ValueError("取消投影后运行不存在")
            pending_cancel_commit = await self._run_repository.has_pending_cancellation_commit(run.scope, run_id)
            if run.state.is_ended() and not pending_cancel_commit:
                recovered_result = await self._result_from_run(run)
            else:
                record = await self._run_repository.load_cancellation(run.scope, run_id)
                if record is None:
                    raise ValueError("运行尚未请求取消")
            if pending_cancel_commit:
                ledger = await self._run_repository.load_tool_ledger(run.scope, run_id)
                if ledger is not None:
                    checkpoint = await self._checkpoint_repository.load(run.scope, run_id)
                    if checkpoint is None and any(item.state not in {
                        ToolCallState.SUCCEEDED, ToolCallState.FAILED, ToolCallState.CANCELLED,
                    } for item in ledger.calls):
                        raise RunPersistenceError("待取消提交的新格式运行缺少工具检查点")
                    if checkpoint is not None:
                        await _await_control(self._tool_recovery.cancel_unfinished(run, checkpoint))
                await _await_control(self._run_repository.recover_cancellation_commit(run.scope, run_id))
                run = await _await_control(self._run_repository.load_run(run.scope, run_id))
                record = await self._run_repository.load_cancellation(run.scope, run_id)
                if run.state.is_ended():
                    if record is not None and record.phase is CancellationPhase.SETTLED:
                        self._cancellation_service.clear_settled(run_id)
                    recovered_result = await self._result_from_run(run)
                elif record is None:
                    raise ValueError("运行尚未请求取消")
        if recovered_result is not None:
            self._run_change_notifier.notify(run_id)
            await self._release_run_context_if_terminal(recovered_result)
            return recovered_result
        await self.refresh_cancellation_progress(run_id)
        current_progress = await self._run_repository.load_cancellation(run.scope, run_id)
        operations = self._cancellation_service.pending_operations(run_id)
        # 只有已退出且仅缺沙箱释放证明的任务，才可由本次实际回收解除阻塞。
        if (any(not op.task.done() or op.cleanup_error != "sandbox_cleanup_unverified" for op in operations)
                or current_progress.diagnostic_code in _MANUAL_CLEANUP):
            return RunResult(run_id, run.scope, run.state, error=RunError(RunErrorCode.CANCELLED, "资源清理尚未完成"), control_status="cancelling")
        children = await self._run_repository.list_child_runs(run_id)
        pending_children = tuple(child for child in children if not child.state.is_ended())
        if pending_children and self._delegation_port is None:
            raise RuntimeError("存在未结束子运行但未装配委派端口")
        for child in pending_children:
            await self._delegation_port.cancel(child.run_id, record.request.reason, record.request.request_id)
            await self._delegation_port.wait_terminal(child.run_id)
        if self._release_run_tools is not None or self._release_sandbox is not None:
            try:
                await _await_control(self._release_before_commit(run, cancelling=True))
            except ResourceCleanupError as error:
                return RunResult(run_id, run.scope, run.state,
                                 error=RunError(RunErrorCode.PERSISTENCE_FAILURE, str(error)), control_status="cancelling")
        if self._release_sandbox is None and (operations or current_progress.diagnostic_code == "sandbox_cleanup_unverified"):
            return RunResult(run_id, run.scope, run.state, error=RunError(
                RunErrorCode.CANCELLED, "sandbox_cleanup_unverified"), control_status="cancelling")
        async with self._cancellation_service.gate(run_id):
            run = await _await_control(self._run_repository.load_run(run.scope, run_id))
            record = await self._run_repository.load_cancellation(run.scope, run_id)
            if self._cancellation_service.has_driver(run_id):
                return RunResult(run_id, run.scope, run.state, error=RunError(RunErrorCode.CANCELLED, "驱动仍在收尾取消"), control_status="cancelling")
            await _await_control(self._tool_recovery.recover_projection(run.scope, run_id))
            run = await _await_control(self._run_repository.load_run(run.scope, run_id))
            if run is None:
                raise ValueError("取消终态投影前运行不存在")
            if run.state.is_ended():
                return RunResult(run_id, run.scope, run.state, error=run.error)
            if record is None:
                raise ValueError("取消请求在收尾期间消失")
            if record.diagnostic_code in _MANUAL_CLEANUP:
                return RunResult(run_id, run.scope, run.state, error=RunError(
                    RunErrorCode.CANCELLED, "资源清理尚未确认"), control_status="cancelling")
            if operations:
                self._cancellation_service.confirm_cleanup(run_id)
            ledger = await self._run_repository.load_tool_ledger(run.scope, run_id)
            if ledger is not None:
                checkpoint = await self._checkpoint_repository.load(run.scope, run_id)
                if checkpoint is None:
                    raise RunPersistenceError("新格式取消运行缺少工具检查点")
                await _await_control(self._tool_recovery.cancel_unfinished(run, checkpoint))
            events = await self._run_repository.load_events(run.scope, run_id)
            pending = []
            open_llm = False
            open_tools = {}
            uncertain_legacy_calls = set()
            if ledger is None:
                activity = _scan_legacy_tool_activity(events)
                open_tools = dict(activity.active)
                open_tools.update(activity.waiting)
                uncertain_legacy_calls = set(activity.active)
            for event in events:
                if event.event_type is RunEventType.LLM_STARTED:
                    open_llm = True
                elif event.event_type is RunEventType.LLM_COMPLETED:
                    open_llm = False
            now = utc_now_iso()
            def add(event_type: RunEventType, data: JSONMap) -> None:
                pending.append(RunEvent(run_id, run.scope, len(events) + len(pending) + 1, event_type, now, data=data))
            if open_llm:
                add(RunEventType.LLM_COMPLETED, {"completion_kind": "cancelled"})
            for call_id, started in open_tools.items():
                add(RunEventType.TOOL_COMPLETED, {
                    "call_id": call_id,
                    "tool_name": started.data.get("tool_name", ""),
                    "status": "cancelled",
                    "effect_certainty": "unknown" if call_id in uncertain_legacy_calls else "known",
                    "tool_event_semantics": 2,
                })
            add(RunEventType.CANCEL_REQUESTED, {"request_id": record.request.request_id})
            pending[-1] = replace(pending[-1], occurred_at=record.request.requested_at)
            add(RunEventType.RUN_CANCELLED, {"request_id": record.request.request_id})
            cancelled_state = transition(run.state, CancelRequested(record.request.reason)).state
            cancelled = replace(run, state=cancelled_state, ended_at=now, latest_checkpoint_id=None,
                error=RunError(RunErrorCode.CANCELLED, record.request.reason))
            approvals = ()
            if isinstance(run.state.mode, Suspended) and run.state.mode.reason is SuspendReason.APPROVAL:
                approvals = (run.state.mode.control_id,)
            settled = replace(record, revision=record.revision + 1, phase=CancellationPhase.SETTLED,
                pending_operation_ids=(), pending_child_run_ids=(), diagnostic_code=None, updated_at=now, settled_at=now)
            async def commit_control() -> None:
                await self._run_repository.commit_cancellation(CancellationCommitIntent(record.request.request_id, cancelled, tuple(pending), approvals, settled))
                self._cancellation_service.clear_settled(run_id)
                self._run_change_notifier.notify(run_id)
            await _await_control(commit_control())
        result = RunResult(run_id, run.scope, cancelled_state, error=cancelled.error)
        await self._release_run_context_if_terminal(result, tools_released=True)
        return result

    async def _release_run_context_if_terminal(self, result: RunResult, *, tools_released: bool = False) -> None:
        """仅在运行终态释放私有工具资源和上下文，审批挂起时保留。"""
        if result.state.is_ended():
            try:
                if not tools_released:
                    sandbox = self._release_sandbox
                    if sandbox is not None and result.state.outcome() is not RunOutcome.FAILED:
                        sandbox = None
                    if self._release_run_tools is not None or sandbox is not None:
                        await _await_control(_release_run_resources(result.run_id, self._release_run_tools, sandbox))
            finally:
                await self._context_port.release_scope(ContextOwner.RUN, result.run_id)
                run = await self._run_repository.find_run(result.run_id)
                if run is not None and run.parent_run_id and self._delegation_port is not None:
                    await self._delegation_port.result(run.run_id)

    async def _drive(self, execution: RunExecution, run: AgentRun, initial_messages: tuple[RunMessage, ...], pending_calls: tuple[ToolCall, ...], event_sequence: int = 0, output_port: LLMOutputPort | None = None) -> RunResult:
        """驱动局部状态机，并在每个事实边界按顺序持久化。

        主循环消费 ``StateTransition.action``（存于 ``execution.action``）决定下一项动作：
        ``INVOKE_LLM`` 走模型动作、``EXECUTE_TOOLS`` 走工具动作。任一动作的副作用完成后
        回灌为 ``AgentRunEvent``，经 ``transition()`` 计算下一状态与动作（写入
        ``execution.state`` / ``execution.action``），再进入下一轮。``SUSPEND`` / ``FINALIZE``
        / ``HANDOFF_TARGET`` 由对应动作方法在迁移后内部收口或挂起，并以 ``terminal`` 返回。
        """
        messages: list[RunMessage] = list(initial_messages)
        execution.replace_run_messages(tuple(messages))
        sequence: int = len(messages)
        event_number: int = event_sequence
        if not messages:
            # 首轮无已落盘消息：写入用户输入消息（始终执行）。RunStarted 迁移仅当内存态仍为
            # Created（例如 resume 入口以 Created 构造 execution）；正常 execute 路径已在
            # 持久化前经 transition() 完成 RunStarted 迁移，此处跳过以避免重复迁移失败。
            sequence += 1
            messages.append(RunMessage(
                execution.request.user_message.message_id,
                sequence,
                RunMessageKind.SYSTEM_INPUT if execution.request.user_message.role is MessageRole.SYSTEM else RunMessageKind.USER_INPUT,
                execution.request.user_message.role,
                execution.request.user_message.content,
                metadata={"created_at": execution.request.user_message.created_at},
            ))
            await self._save_messages(run, execution, messages)
        if isinstance(execution.state.mode, Created):
            start_transition = await self._apply_transition(execution, run, RunStarted(run.input_message_id), event_number)
            if start_transition is None:
                return await self._fail(execution, run, tuple(messages), event_number, "状态机拒绝 RunStarted 迁移")
            execution.update_state(start_transition.state, start_transition.action)
            event_number = await self._event(run, event_number, RunEventType.RUN_STARTED, (run.input_message_id,))
        while not execution.state.is_ended():
            if execution.cancellation.cancelled:
                return await self._finish_cancelled(run, execution.cancellation.reason)
            action: AgentAction = execution.action
            if action is AgentAction.EXECUTE_TOOLS:
                run, sequence, event_number, pending_calls, terminal = await self._execute_tools_action(
                    execution, run, messages, sequence, event_number, pending_calls,
                )
                if terminal is not None:
                    return terminal
                continue
            if action is AgentAction.INVOKE_LLM:
                if execution.budget.max_iterations and execution.state.iteration > execution.budget.max_iterations:
                    return await self._finish_iteration_limit(execution, run)
                run, sequence, event_number, pending_calls, terminal = await self._invoke_llm_action(
                    execution, run, messages, sequence, event_number, output_port,
                )
                if terminal is not None:
                    return terminal
                continue
            if action is AgentAction.HANDOFF_TARGET:
                # 模型请求派发子运行：经状态机的 DelegationRequested→HANDOFF_TARGET 已暂存子运行上下文，
                # 此处提交子运行并回灌 DelegationSubmitted 进入 Suspended(DELEGATION)（动作方法内部收口）。
                if execution.pending_delegation is None:
                    return await self._fail(execution, run, tuple(messages), event_number, "状态机返回 HANDOFF_TARGET 但缺少待提交子运行上下文")
                terminal = await self._handoff_target_action(
                    execution,
                    run,
                    messages,
                    sequence,
                    event_number,
                    execution.pending_delegation,
                )
                if terminal is not None:
                    return terminal
                continue
            # 其余动作（FINALIZE / SUSPEND）应在动作方法迁移后内部收口，不应回到主循环分支；
            # 落入此处说明状态机返回了未预期的动作。
            return await self._fail(execution, run, tuple(messages), event_number, f"状态机返回未预期的动作：{action.value}")
        return await self._fail(execution, run, tuple(messages), event_number, "状态机意外结束")

    async def _finish_iteration_limit(
        self,
        execution: RunExecution,
        run: AgentRun,
    ) -> RunResult:
        """不再调用模型，原子保存预算终态并优先处理已受理取消。"""
        cancellation = None
        async with self._cancellation_service.gate(run.run_id):
            cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
            if cancellation is None:
                latest = await self._run_repository.load_run(run.scope, run.run_id)
                checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                if latest is None or checkpoint is None:
                    raise ValueError("预算终止前运行或检查点不存在")
                await self._tool_recovery.commit_iteration_limit(
                    latest, checkpoint, execution.budget.max_iterations, execution.state.iteration,
                )
                final = await self._run_repository.load_run(run.scope, run.run_id)
                if final is None:
                    raise ValueError("预算终态提交后运行不存在")
                execution.update_state(final.state, AgentAction.FINALIZE)
                self._run_change_notifier.notify(run.run_id)
                return RunResult(run.run_id, run.scope, final.state, error=final.error)
        return await self.complete_cancellation(run.run_id)

    async def _execute_tools_action(
        self,
        execution: RunExecution,
        run: AgentRun,
        messages: list[RunMessage],
        sequence: int,
        event_number: int,
        pending_calls: tuple[ToolCall, ...],
    ) -> tuple[AgentRun, int, int, tuple[ToolCall, ...], RunResult | None]:
        """通过调用账本规划并执行当前普通工具批次。"""
        tool_calls = pending_calls
        if not tool_calls:
            return run, sequence, event_number, (), await self._fail(
                execution, run, tuple(messages), event_number, "缺少待执行工具调用",
            )
        source_id = _source_response_message_id(messages, tool_calls[0].call_id)
        source_message = next((item for item in messages if item.message_id == source_id), None)
        if source_message is None:
            return run, sequence, event_number, (), await self._fail(
                execution, run, tuple(messages), event_number,
                "工具批次原始助手消息不存在", RunErrorCode.PERSISTENCE_FAILURE,
            )
        contracts = {
            call.call_id: await self._tool_port.describe_recovery(call, execution.view())
            for call in tool_calls
        }
        async with self._cancellation_service.gate(run.run_id):
            checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
            if checkpoint is None:
                raise ValueError("规划工具批次时检查点不存在")
            await self._tool_recovery.recover_projection(run.scope, run.run_id)
            tool_run = replace(run, state=execution.state)
            await self._tool_recovery.plan_batch(tool_run, source_message, contracts, checkpoint)
            checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
            if checkpoint is None:
                raise ValueError("工具批次投影后检查点不存在")
            latest = await self._run_repository.load_run(run.scope, run.run_id)
            if latest is None:
                raise ValueError("工具批次投影后运行不存在")
            plan = await self._tool_recovery.reconcile(latest, checkpoint, contracts)
            execution.tool_batch_id = source_message.message_id
        terminal = await self._resume_tool_batch(execution, plan, contracts)
        refreshed = await self._run_repository.load_run(run.scope, run.run_id)
        persisted_messages = await self._run_repository.load_messages(run.scope, run.run_id)
        persisted_events = await self._run_repository.load_events(run.scope, run.run_id)
        if refreshed is None:
            raise ValueError("账本工具批次结束后运行不存在")
        messages[:] = persisted_messages
        execution.replace_run_messages(persisted_messages)
        execution.replay_active_context = False
        return refreshed, len(persisted_messages), len(persisted_events), (), terminal
    async def _resume_tool_batch(
        self,
        execution: RunExecution,
        plan,
        contracts: dict[str, ToolRecoveryContract],
    ) -> RunResult | None:
        """按账本顺序恢复或执行普通工具，并在每个外部副作用后先提交账本结果。"""
        run = plan.run
        checkpoint = plan.checkpoint
        if checkpoint is None:
            raise ValueError("账本工具批次缺少检查点")
        records = {item.call.call_id: item for item in plan.ledger.calls if item.source_message_id == checkpoint.pending.get("tool_batch_id")}
        for decision in plan.decisions:
            record = records[decision.call_id]
            if decision.action is ToolRecoveryAction.BLOCK:
                async with self._cancellation_service.gate(run.run_id):
                    if decision.reason in {"recovery_contract_changed", "recovery_scope_missing"}:
                        await self._tool_recovery.commit_run_failure(
                            run, RunError(RunErrorCode.PERSISTENCE_FAILURE,
                                f"工具恢复契约与冻结记录不一致：{decision.reason}"), checkpoint,
                        )
                    else:
                        current = await self._run_repository.load_run(run.scope, run.run_id)
                        current_checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                        if current is None or current_checkpoint is None:
                            raise ValueError("收口恢复结果时运行或检查点不存在")
                        if decision.reason == "retry_budget_exhausted" or record.side_effect.value == "none":
                            error = record.last_error or RunError(RunErrorCode.TOOL_FAILURE, "工具安全恢复未能确认结果")
                            failed = ToolOutcomeSnapshot(ToolOutcomeStatus.FAILED, error.message, error,
                                f"tool-result-{uuid.uuid5(uuid.NAMESPACE_URL, run.run_id + ':' + record.call.call_id).hex}",
                                utc_now_iso(), ToolEffectCertainty.KNOWN, tool_error_code=record.last_tool_error_code or ("TOOL_RECOVERY_RETRY_EXHAUSTED" if decision.reason == "retry_budget_exhausted" else "TOOL_OUTCOME_UNCERTAIN"),
                                tool_error_type=record.last_tool_error_type, origin=ToolOutcomeOrigin.RECOVERY,
                                execution_evidence=ToolExecutionEvidence.UNKNOWN)
                            await self._tool_recovery.commit_outcome(current, record.call.call_id, failed, current_checkpoint)
                        else:
                            await self._tool_recovery.block_uncertain(current, record.call.call_id, decision.reason, current_checkpoint)
                if decision.reason not in {"recovery_contract_changed", "recovery_scope_missing"}:
                    if record.kind is ToolCallKind.DELEGATION:
                        latest = await self._run_repository.load_run(run.scope, run.run_id)
                        if latest is None:
                            raise ValueError("委派未知结果收口后运行不存在")
                        if latest.state.is_ended():
                            execution.update_state(latest.state, AgentAction.FINALIZE)
                            self._run_change_notifier.notify(run.run_id)
                            return RunResult(run.run_id, run.scope, latest.state, error=latest.error)
                    run, _, checkpoint, _ = await self._reload_tool_execution(execution, run.run_id)
                    continue
                latest = await self._run_repository.load_run(run.scope, run.run_id)
                if latest is None:
                    raise ValueError("阻断工具恢复后运行不存在")
                error = latest.error or RunError(RunErrorCode.TOOL_OUTCOME_UNCERTAIN, decision.reason)
                execution.update_state(latest.state, AgentAction.FINALIZE)
                self._run_change_notifier.notify(run.run_id)
                return RunResult(run.run_id, run.scope, latest.state, error=error)
            if decision.action is ToolRecoveryAction.WAIT_APPROVAL:
                return RunResult(run.run_id, run.scope, run.state, approval_id=record.approval_id)
            if decision.action is ToolRecoveryAction.RESUME_CHILD:
                if self._delegation_port is None or record.child_run_id is None:
                    raise ValueError("待恢复委派缺少子运行端口或稳定子 ID")
                child_result = await self._delegation_port.result(record.child_run_id)
                if child_result is None:
                    await self._delegation_port.resume(record.child_run_id)
                    child_result = await self._delegation_port.result(record.child_run_id)
                if child_result is None:
                    latest = await self._run_repository.load_run(run.scope, run.run_id)
                    if latest is None:
                        raise ValueError("恢复委派子运行后父运行不存在")
                    return RunResult(run.run_id, run.scope, latest.state, child_run_id=record.child_run_id)
                child_output = child_result.output or (
                    child_result.error.message if child_result.error is not None else "delegation 未返回输出"
                )
                outcome = ToolOutcomeSnapshot(
                    ToolOutcomeStatus.COMPLETED,
                    child_output,
                    None,
                    f"delegation-{run.run_id}-{record.call.call_id}",
                    utc_now_iso(),
                    ToolEffectCertainty.KNOWN,
                    message_kind=RunMessageKind.DELEGATION_RESULT,
                    child_outcome=child_result.outcome,
                    origin=ToolOutcomeOrigin.EXECUTION,
                    execution_evidence=ToolExecutionEvidence.RETURNED,
                )
                async with self._cancellation_service.gate(run.run_id):
                    latest = await self._run_repository.load_run(run.scope, run.run_id)
                    current_checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                    if latest is None or current_checkpoint is None:
                        raise ValueError("提交恢复到的委派结果时父运行或检查点不存在")
                    cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
                    if cancellation is not None:
                        return RunResult(run.run_id, run.scope, latest.state, control_status="cancelling")
                    current_ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
                    current_record = next(item for item in current_ledger.calls if item.call.call_id == record.call.call_id)
                    if current_record.result is None:
                        await _await_control(self._tool_recovery.commit_outcome(
                            latest, record.call.call_id, outcome, current_checkpoint,
                        ))
                    elif current_record.result != outcome and (
                        current_record.result.message_kind is not RunMessageKind.DELEGATION_RESULT
                        or current_record.result.output != child_output
                        or current_record.result.child_outcome is not child_result.outcome
                    ):
                        raise ValueError("恢复到的委派结果与账本终态不一致")
                    run = await self._run_repository.load_run(run.scope, run.run_id)
                    checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                    if run is None or checkpoint is None:
                        raise ValueError("委派结果提交后父运行或检查点不存在")
                continue
            if decision.action is ToolRecoveryAction.REUSE:
                continue
            if decision.action is ToolRecoveryAction.RETRY:
                if record.recovery_retry_not_before is None:
                    async with self._cancellation_service.gate(run.run_id):
                        latest = await self._run_repository.load_run(run.scope, run.run_id)
                        current_checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                        if latest is None or current_checkpoint is None:
                            raise ValueError("初始化工具重试期限时运行或检查点不存在")
                        if await self._run_repository.load_cancellation(run.scope, run.run_id) is not None:
                            return RunResult(run.run_id, run.scope, latest.state, control_status="cancelling")
                        await self._tool_recovery.record_interruption(
                            latest, record.call.call_id, record.last_execution_evidence,
                            record.last_error or RunError(RunErrorCode.TOOL_FAILURE, "恢复 STARTED 工具调用"),
                            current_checkpoint,
                        )
                    ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
                    record = next(item for item in ledger.calls if item.call.call_id == record.call.call_id)
                due = datetime.fromisoformat(record.recovery_retry_not_before)
                while due > datetime.now(UTC):
                    if execution.cancellation.cancelled:
                        return RunResult(run.run_id, run.scope, run.state, control_status="cancelling")
                    await asyncio.sleep(min((due - datetime.now(UTC)).total_seconds(), 0.1))
            if record.kind is ToolCallKind.DELEGATION:
                if self._delegation_port is None:
                    raise ValueError("当前 Runtime 未装配 DelegationPort")
                request = _delegation_request(
                    run.run_id, run.root_run_id or run.run_id, run.agent_id, run.scope, record.call,
                )
                if request is None:
                    raise ValueError("委派账本记录缺少 delegate 调用")
                async with self._cancellation_service.gate(run.run_id):
                    latest = await self._run_repository.load_run(run.scope, run.run_id)
                    current_checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                    cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
                    if latest is None or current_checkpoint is None:
                        raise ValueError("准备委派子运行前父运行或检查点不存在")
                    if cancellation is not None:
                        return RunResult(run.run_id, run.scope, latest.state, control_status="cancelling")
                    if record.state is ToolCallState.PENDING:
                        await self._tool_recovery.begin_attempt(latest, record.call.call_id, current_checkpoint)
                async with self._work_guard(run.scope):
                    submission = await self._delegation_port.prepare(request)
                async with self._cancellation_service.gate(run.run_id):
                    latest = await self._run_repository.load_run(run.scope, run.run_id)
                    current_checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                    if latest is None or current_checkpoint is None:
                        raise ValueError("准备委派子运行后父运行或检查点不存在")
                    cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
                    await self._tool_recovery.attach_child(latest, record.call.call_id, submission.child_run_id, current_checkpoint)
                    suspended = await self._run_repository.load_run(run.scope, run.run_id)
                    if suspended is None:
                        raise ValueError("关联委派子运行后父运行不存在")
                if cancellation is not None:
                    return RunResult(run.run_id, run.scope, suspended.state, child_run_id=submission.child_run_id, control_status="cancelling")
                await self._delegation_port.resume(submission.child_run_id)
                suspended = await self._run_repository.load_run(run.scope, run.run_id)
                if suspended is None:
                    raise ValueError("关联子运行后父运行不存在")
                return RunResult(run.run_id, run.scope, suspended.state, child_run_id=submission.child_run_id)
            if decision.reason == "approved_contract_changed":
                step = await self._commit_tool_guard(
                    execution, run, record, checkpoint,
                    ToolGuardDecision(False, "POLICY_DENIED", "已批准的工具已停用或执行契约已变化，未执行"),
                )
            else:
                step = await self._execute_one_tool(execution, run, record, checkpoint)
            if step.kind is not ToolStepKind.COMPLETED:
                return step.run_result
            run, _, checkpoint, _ = await self._reload_tool_execution(execution, run.run_id)
        batch_id = checkpoint.pending.get("tool_batch_id")
        if not isinstance(batch_id, str):
            raise ValueError("工具批次检查点缺少批次标识")
        async with self._cancellation_service.gate(run.run_id):
            await self._tool_recovery.complete_batch(run, batch_id, checkpoint)
        final_run = await self._run_repository.load_run(run.scope, run.run_id)
        if final_run is None:
            raise ValueError("工具批次完成后运行不存在")
        execution.update_state(final_run.state, AgentAction.INVOKE_LLM)
        return None

    async def _execute_one_tool(
        self,
        execution: RunExecution,
        run: AgentRun,
        record,
        checkpoint: RunCheckpoint,
    ) -> ToolStepResult:
        """执行一项普通调用，区分完成、审批挂起、阻断和取消收尾。"""
        admission = await self._check_tool_admission(run, record)
        if not admission.allowed:
            return await self._commit_tool_guard(execution, run, record, checkpoint, admission)
        needs_preflight = record.state in {ToolCallState.PENDING, ToolCallState.WAITING_APPROVAL, ToolCallState.STARTED}
        preflight_result = None
        if needs_preflight:
            preflight_result = await self._tool_port.preflight(
                ToolInvocation(run.run_id, record.call, approved=record.approval_decision is True, attempt=record.attempt + 1,
                    approval_operation_keys=record.approval_operation_keys or None,
                    idempotency_key=record.idempotency_key), execution.view(),
            )
            operation_keys = preflight_result.approval_operation_keys
            if (preflight_result.status is not ToolResultStatus.FAILED and record.state is ToolCallState.WAITING_APPROVAL
                    and record.approval_operation_keys and operation_keys != record.approval_operation_keys):
                return await self._commit_tool_guard(execution, run, record, checkpoint,
                    ToolGuardDecision(False, "POLICY_DENIED", "已批准资源与重新预检结果不一致"))
            admission = await self._check_tool_admission(run, record, operation_keys)
            if not admission.allowed:
                return await self._commit_tool_guard(execution, run, record, checkpoint, admission)
            if preflight_result.status is ToolResultStatus.APPROVAL_REQUIRED:
                approval_id = preflight_result.approval_id or uuid.uuid5(uuid.NAMESPACE_URL, f"dotclaw:approval:{run.run_id}:{record.call.call_id}").hex
                async with self._cancellation_service.gate(run.run_id):
                    await self._tool_recovery.wait_approval(
                        run, record.call.call_id, approval_id, checkpoint,
                        operation_keys=operation_keys, preview=preflight_result.approval_preview,
                    )
                latest, _, _, _ = await self._reload_tool_execution(execution, run.run_id)
                return ToolStepResult(ToolStepKind.SUSPENDED, run_result=RunResult(run.run_id, run.scope, latest.state, approval_id=approval_id))
            if preflight_result.status is ToolResultStatus.FAILED:
                if preflight_result.execution_evidence is not ToolExecutionEvidence.NOT_STARTED:
                    raise ValueError("工具预检失败必须明确 NOT_STARTED 执行证据")
                error = preflight_result.error or RunError(
                    RunErrorCode.TOOL_FAILURE, preflight_result.output or "工具预检失败",
                )
                outcome = ToolOutcomeSnapshot(
                    ToolOutcomeStatus.FAILED,
                    preflight_result.output,
                    error,
                    f"tool-result-{uuid.uuid5(uuid.NAMESPACE_URL, run.run_id + ':' + record.call.call_id).hex}",
                    utc_now_iso(),
                    ToolEffectCertainty.KNOWN,
                    tool_error_code=preflight_result.tool_error_code,
                    tool_error_type=preflight_result.tool_error_type,
                    origin=(ToolOutcomeOrigin.GUARD if preflight_result.tool_error_code == "TOOL_NOT_FOUND" else ToolOutcomeOrigin.PREFLIGHT),
                    execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                )
                async with self._cancellation_service.gate(run.run_id):
                    cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
                    if cancellation is not None:
                        return ToolStepResult(ToolStepKind.CANCEL_PENDING, run_result=RunResult(
                            run.run_id, run.scope, run.state,
                            error=RunError(RunErrorCode.CANCELLED, cancellation.request.reason),
                            control_status="cancelling",
                        ))
                    latest = await self._run_repository.load_run(run.scope, run.run_id)
                    current_checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                    if latest is None or current_checkpoint is None:
                        raise ValueError("提交预检结果前运行或检查点不存在")
                    current_ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
                    current_record = next(item for item in current_ledger.calls if item.call.call_id == record.call.call_id)
                    if current_record.state is ToolCallState.STARTED:
                        await self._tool_recovery.commit_outcome(latest, record.call.call_id, outcome, current_checkpoint)
                    else:
                        await self._tool_recovery.commit_not_started(latest, record.call.call_id, outcome, current_checkpoint)
                await self._reload_tool_execution(execution, run.run_id)
                return ToolStepResult(ToolStepKind.COMPLETED, outcome=outcome)
        async with self._cancellation_service.gate(run.run_id):
            cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
            if cancellation is not None:
                return ToolStepResult(ToolStepKind.CANCEL_PENDING,
                    run_result=RunResult(run.run_id, run.scope, run.state,
                        error=RunError(RunErrorCode.CANCELLED, cancellation.request.reason),
                        control_status="cancelling"))
            latest = await self._run_repository.load_run(run.scope, run.run_id)
            checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
            if latest is None or checkpoint is None:
                raise ValueError("开始工具调用前运行或检查点不存在")
            current_ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
            current_record = next(item for item in current_ledger.calls if item.call.call_id == record.call.call_id)
            admission = await self._check_tool_admission(latest, current_record, operation_keys)
            if not admission.allowed:
                latest_for_guard = latest
            else:
                latest_for_guard = None
            if latest_for_guard is None:
                current_contract = await self._tool_port.describe_recovery(record.call, execution.view())
                await self._tool_recovery.begin_attempt(
                    latest, record.call.call_id, checkpoint, current_contract, operation_keys=operation_keys,
                )
                started = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
                record = next(item for item in started.calls if item.call.call_id == record.call.call_id)
                run, _, checkpoint, _ = await self._reload_tool_execution(execution, run.run_id)
        if latest_for_guard is not None:
            return await self._commit_tool_guard(execution, run, current_record, checkpoint, admission)
        try:
            result = await self._cancellation_service.run_operation(
                run.run_id, RunOperationKind.TOOL,
                lambda: self._tool_port.execute(
                    ToolInvocation(run.run_id, record.call, approved=record.approval_decision is True,
                        approval_operation_keys=record.approval_operation_keys or None,
                        attempt=record.attempt, idempotency_key=record.idempotency_key), execution.view(),
                ),
                call_id=record.call.call_id,
            )
        except RunOperationCancelled:
            return ToolStepResult(ToolStepKind.CANCEL_PENDING,
                run_result=RunResult(run.run_id, run.scope, run.state, error=RunError(RunErrorCode.CANCELLED, "工具执行已取消"), control_status="cancelling"))
        except RunOperationCleanupError as error:
            if record.call.name in SANDBOX_TOOLS:
                # 超时也可能导致清理失败。保留未结操作供后续处理，不凭失败虚构取消请求。
                cancellation = await self.refresh_cancellation_progress(run.run_id)
                if cancellation is None:
                    return ToolStepResult(ToolStepKind.BLOCKED, run_result=RunResult(
                        run.run_id, run.scope, run.state, error=RunError(RunErrorCode.PERSISTENCE_FAILURE, str(error))))
            return ToolStepResult(ToolStepKind.CANCEL_PENDING,
                run_result=RunResult(run.run_id, run.scope, run.state, error=RunError(RunErrorCode.PERSISTENCE_FAILURE, str(error)), control_status="cancelling"))
        if result.status is ToolResultStatus.APPROVAL_REQUIRED:
            approval_id = result.approval_id or uuid.uuid5(uuid.NAMESPACE_URL, f"dotclaw:approval:{run.run_id}:{record.call.call_id}").hex
            async with self._cancellation_service.gate(run.run_id):
                await self._tool_recovery.wait_approval(
                    run, record.call.call_id, approval_id, checkpoint,
                    operation_keys=result.approval_operation_keys, preview=result.approval_preview,
                )
            latest, _, _, _ = await self._reload_tool_execution(execution, run.run_id)
            return ToolStepResult(ToolStepKind.SUSPENDED, run_result=RunResult(run.run_id, run.scope, latest.state, approval_id=approval_id))
        if result.execution_evidence in {None, ToolExecutionEvidence.UNKNOWN} or (
            result.status is ToolResultStatus.COMPLETED
            and result.execution_evidence is not ToolExecutionEvidence.RETURNED
        ):
            error = result.error or RunError(RunErrorCode.TOOL_OUTCOME_UNCERTAIN, result.output or "工具执行结果未知")
            if record.side_effect.value == "none":
                unknown_safe = ToolOutcomeSnapshot(ToolOutcomeStatus.FAILED, result.output or error.message, error,
                    f"tool-result-{uuid.uuid5(uuid.NAMESPACE_URL, run.run_id + ':' + record.call.call_id).hex}",
                    utc_now_iso(), ToolEffectCertainty.KNOWN, tool_error_code=result.tool_error_code or "TOOL_OUTCOME_UNCERTAIN",
                    tool_error_type=result.tool_error_type, origin=ToolOutcomeOrigin.EXECUTION,
                    execution_evidence=ToolExecutionEvidence.UNKNOWN)
                await self._commit_observed_tool_result(run, record.call.call_id, unknown_safe, checkpoint)
                return ToolStepResult(ToolStepKind.COMPLETED, outcome=unknown_safe)
            uncertain = ToolOutcomeSnapshot(ToolOutcomeStatus.UNCERTAIN, result.output or error.message, error,
                f"tool-result-{uuid.uuid5(uuid.NAMESPACE_URL, run.run_id + ':' + record.call.call_id).hex}",
                utc_now_iso(), ToolEffectCertainty.UNKNOWN, tool_error_code=result.tool_error_code or "TOOL_OUTCOME_UNCERTAIN",
                tool_error_type=result.tool_error_type, origin=ToolOutcomeOrigin.EXECUTION,
                execution_evidence=ToolExecutionEvidence.UNKNOWN)
            async with self._cancellation_service.gate(run.run_id):
                cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
                if cancellation is not None:
                    return ToolStepResult(ToolStepKind.CANCEL_PENDING, run_result=RunResult(
                        run.run_id, run.scope, run.state,
                        error=RunError(RunErrorCode.CANCELLED, cancellation.request.reason),
                        control_status="cancelling",
                    ))
                latest = await self._run_repository.load_run(run.scope, run.run_id)
                current_checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
                if latest is None or current_checkpoint is None:
                    raise ValueError("提交未知工具结果前运行或检查点不存在")
                await self._tool_recovery.block_uncertain(latest, record.call.call_id, "tool_effect_unknown", current_checkpoint, outcome=uncertain)
            return ToolStepResult(ToolStepKind.COMPLETED, outcome=uncertain)
        snapshot = ToolOutcomeSnapshot(
            ToolOutcomeStatus.COMPLETED if result.status is ToolResultStatus.COMPLETED else ToolOutcomeStatus.FAILED,
            result.output,
            None if result.status is ToolResultStatus.COMPLETED else (result.error or RunError(RunErrorCode.TOOL_FAILURE, result.output)),
            f"tool-result-{uuid.uuid5(uuid.NAMESPACE_URL, run.run_id + ':' + record.call.call_id).hex}",
            utc_now_iso(), ToolEffectCertainty.KNOWN, tool_error_code=result.tool_error_code,
            tool_error_type=result.tool_error_type,
            origin=(ToolOutcomeOrigin.PREFLIGHT if result.execution_evidence is ToolExecutionEvidence.NOT_STARTED else ToolOutcomeOrigin.EXECUTION),
            execution_evidence=result.execution_evidence,
        )
        await _await_control(self._commit_observed_tool_result(run, record.call.call_id, snapshot, checkpoint))
        return ToolStepResult(ToolStepKind.COMPLETED, outcome=snapshot)

    async def _check_tool_admission(self, run: AgentRun, record, operation_keys: tuple[str, ...] = ()) -> ToolGuardDecision:
        """按账本派生限制执行强制准入，再调用可替换重复策略。"""
        ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
        if ledger is None:
            raise ValueError("工具准入检查缺少调用账本")
        raw_policy = run.policy.policy_data.get("tool_correction")
        failure_limit = 3
        if raw_policy is not None:
            if (not isinstance(raw_policy, dict) or set(raw_policy) != {"version", "repeat_failure_limit"}
                    or not isinstance(raw_policy.get("version"), int)
                    or isinstance(raw_policy.get("version"), bool) or raw_policy["version"] != 1):
                raise ValueError("冻结工具纠错策略格式无效")
            failure_limit = raw_policy.get("repeat_failure_limit")
            if not isinstance(failure_limit, int) or isinstance(failure_limit, bool) or failure_limit < 1:
                raise ValueError("冻结重复失败阈值必须是正整数")
        context = build_correction_context(ledger, record.call, failure_limit)
        if record.kind is ToolCallKind.ORDINARY and record.call.name in context.blocked_tool_names:
            return ToolGuardDecision(False, "TOOL_BLOCKED_UNCERTAIN", f"工具 {record.call.name} 的既有执行结果未知，该工具暂被限制；其他工具仍可用。")
        key = canonical_call_key(record.call)
        if key in context.rejected_call_keys or set(operation_keys) & context.rejected_operation_keys:
            return ToolGuardDecision(False, "APPROVAL_DENIED", "本运行已拒绝相同调用或资源操作，未再次执行。")
        return self._repeat_policy.evaluate(context)

    async def _commit_tool_guard(self, execution: RunExecution, run: AgentRun, record, checkpoint: RunCheckpoint, decision: ToolGuardDecision) -> ToolStepResult:
        """将强制准入拦截作为未启动结果提交。"""
        code = decision.error_code or "TOOL_FAILURE"
        error = RunError(RunErrorCode.TOOL_FAILURE, decision.message)
        outcome = ToolOutcomeSnapshot(ToolOutcomeStatus.FAILED, decision.message, error,
            f"tool-result-{uuid.uuid5(uuid.NAMESPACE_URL, run.run_id + ':' + record.call.call_id).hex}", utc_now_iso(),
            ToolEffectCertainty.KNOWN, tool_error_code=code, origin=ToolOutcomeOrigin.GUARD,
            execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        async with self._cancellation_service.gate(run.run_id):
            cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
            if cancellation is not None:
                return ToolStepResult(ToolStepKind.CANCEL_PENDING, run_result=RunResult(
                    run.run_id, run.scope, run.state,
                    error=RunError(RunErrorCode.CANCELLED, cancellation.request.reason),
                    control_status="cancelling",
                ))
            latest = await self._run_repository.load_run(run.scope, run.run_id)
            current_checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
            if latest is None or current_checkpoint is None:
                raise ValueError("提交工具准入结果前运行或检查点不存在")
            current_ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
            current = next(item for item in current_ledger.calls if item.call.call_id == record.call.call_id)
            if current.state is ToolCallState.STARTED:
                await self._tool_recovery.commit_outcome(latest, record.call.call_id, outcome, current_checkpoint)
            else:
                await self._tool_recovery.commit_not_started(latest, record.call.call_id, outcome, current_checkpoint)
        await self._reload_tool_execution(execution, run.run_id)
        return ToolStepResult(ToolStepKind.COMPLETED, outcome=outcome)

    async def _commit_observed_tool_result(
        self,
        run: AgentRun,
        call_id: str,
        outcome: ToolOutcomeSnapshot,
        checkpoint: RunCheckpoint,
    ) -> None:
        """持运行短锁并等待已观察工具结果的完整账本投影提交。"""
        async with self._cancellation_service.gate(run.run_id):
            await self._tool_recovery.commit_outcome(run, call_id, outcome, checkpoint)

    async def _reload_tool_execution(self, execution: RunExecution, run_id: str) -> tuple[AgentRun, tuple[RunMessage, ...], RunCheckpoint, int]:
        """投影后同步真实运行、消息、检查点与下一事件序号到驱动现场。"""
        run = await self._run_repository.load_run(execution.request.scope, run_id)
        messages = await self._run_repository.load_messages(execution.request.scope, run_id)
        checkpoint = await self._checkpoint_repository.load(execution.request.scope, run_id)
        events = await self._run_repository.load_events(execution.request.scope, run_id)
        if run is None or checkpoint is None:
            raise ValueError("工具投影后运行或检查点不存在")
        execution.update_state(run.state, checkpoint.action)
        execution.budget = RunBudget(
            execution.budget.max_iterations,
            int(checkpoint.budget.get("tokens_in", execution.budget.tokens_in)),
            int(checkpoint.budget.get("tokens_out", execution.budget.tokens_out)),
            int(checkpoint.budget.get("timeout_ms", execution.budget.timeout_ms)),
        )
        execution.replace_run_messages(messages)
        self._run_change_notifier.notify(run_id)
        return run, messages, checkpoint, len(events) + 1

    async def _invoke_llm_action(
        self,
        execution: RunExecution,
        run: AgentRun,
        messages: list[RunMessage],
        sequence: int,
        event_number: int,
        output_port: LLMOutputPort | None,
    ) -> tuple[AgentRun, int, int, tuple[ToolCall, ...], RunResult | None]:
        """执行 ``CALLING_LLM`` 动作：构建上下文、调用模型、回灌 LLMResponseProduced。

        返回 (run, sequence, event_number, pending_calls, terminal)：终态（收尾 / 失败 / 取消 /
        中断）时 ``terminal`` 非 None；否则 ``pending_calls`` 为模型请求的工具调用，主循环继续。
        """
        await self._tool_recovery.recover_projection(run.scope, run.run_id)
        try:
            prepared: _PreparedContext = await self._cancellation_service.run_operation(execution.run_id, RunOperationKind.CONTEXT, lambda: self._prepare_context(execution, run, messages))
        except RunOperationCancelled:
            return run, sequence, event_number, (), await self._finish_cancelled(run, execution.cancellation.reason)
        except RunOperationCleanupError as error:
            await self.refresh_cancellation_progress(run.run_id)
            return run, sequence, event_number, (), RunResult(run.run_id, run.scope, run.state, error=RunError(RunErrorCode.PERSISTENCE_FAILURE, str(error)))
        except HistoryCompactorUnavailable as error:
            await self._checkpoint_repository.save(
                _compaction_checkpoint(run, execution, event_number, sequence),
            )
            return run, sequence, event_number, (), await self._suspend_on_unavailable(execution, run, tuple(messages), event_number, str(error))
        except ContextBudgetRejected as error:
            return run, sequence, event_number, (), await self._fail(execution, run, tuple(messages), event_number, str(error), error.code)
        except Exception as error:
            return run, sequence, event_number, (), await self._fail(execution, run, tuple(messages), event_number, f"模型上下文构建失败：{error}")
        context: ContextBundle = prepared.context
        context_version: ContextVersion = await self._append_context_version(
            run,
            execution,
            context,
            messages,
        )
        if prepared.candidate is not None:
            run = await self._persist_staged_candidate(run, execution, prepared.candidate, context_version.version)
        execution.activate_context_version(context_version)
        await self._run_repository.set_active_context_version(
            run.scope,
            run.run_id,
            context_version.version,
        )
        run = replace(run, active_context_version=context_version.version)
        checkpoint: RunCheckpoint = _llm_checkpoint(run, execution, event_number, sequence, context_version.version)
        await self._checkpoint_repository.save(checkpoint)
        event_number = await self._event(
            run,
            event_number,
            RunEventType.LLM_STARTED,
            tuple(message.message_id for message in messages),
            "模型调用开始",
            _llm_started_data(run, context_version, messages, context),
        )
        await self._checkpoint_repository.save(replace(checkpoint, event_sequence=event_number))
        try:
            # 只在派发前核对归属，不跨模型等待持有工作锁。
            async with self._work_guard(run.scope):
                pass
            response = await self._cancellation_service.run_operation(execution.run_id, RunOperationKind.LLM, lambda: self._llm_port.complete(context, execution.view(), output_port))
        except WorkFrozen as error:
            return run, sequence, event_number, (), await self._finish_cancelled(run, str(error))
        except RunOperationCancelled:
            return run, sequence, event_number, (), await self._finish_cancelled(run, execution.cancellation.reason)
        except RunOperationCleanupError as error:
            await self.refresh_cancellation_progress(run.run_id)
            return run, sequence, event_number, (), RunResult(run.run_id, run.scope, run.state, error=RunError(RunErrorCode.PERSISTENCE_FAILURE, str(error)))
        except InvalidLLMResponseError:
            # 此异常只在模型实际返回空响应后抛出；上下文/预算拒绝不进入此分支。
            run = replace(run, statistics=replace(run.statistics, llm_call_count=run.statistics.llm_call_count + 1))
            await self._run_repository.save_run(run)
            event_number = await self._event(run, event_number, RunEventType.LLM_COMPLETED, (), data={
                "completion_kind": "empty_response", "input_tokens": None, "output_tokens": None,
                "usage_complete": False, "context_version": context_version.version,
            })
            if execution.cancellation.cancelled:
                return run, sequence, event_number, (), await self._finish_cancelled(run, execution.cancellation.reason)
            return run, sequence, event_number, (), await self._fail(execution, run, tuple(messages), event_number, "模型未返回有效回答，请查看执行记录或稍后重新发送。", RunErrorCode.EMPTY_MODEL_RESPONSE)
        except LLMUnavailableError as error:
            return run, sequence, event_number, (), await self._suspend_on_unavailable(execution, run, tuple(messages), event_number, str(error))
        except Exception as error:
            return run, sequence, event_number, (), await self._fail(execution, run, tuple(messages), event_number, f"模型调用失败：{error}", RunErrorCode.LLM_FAILURE)
        if response.metadata.get("has_streamed_response") is True:
            execution.mark_response_streamed()
        empty_response = not response.content.strip() and not response.tool_calls
        bound_tools = {tool.name for tool in context.tools}
        unbound_tools = any(call.name not in bound_tools for call in response.tool_calls)
        completion_kind = "empty_response" if empty_response else "unbound_tools" if unbound_tools else "completed"
        sequence += 1
        run = _with_llm_statistics(run, response)
        # 真实调用完成先落统计与审计，响应校验失败不能抹去已发生的调用。
        await self._run_repository.save_run(run)
        final: bool = not response.tool_calls
        response_message = replace(response, message_id=f"response-{execution.run_id}-{sequence}", sequence=sequence,
            kind=RunMessageKind.FINAL_RESPONSE if final and not empty_response else RunMessageKind.LLM_RESPONSE)
        if unbound_tools:
            # 被拒响应仅保留工具名和调用标识，诊断不复制可能敏感的参数与正文。
            response_message = replace(response_message, content="", tool_calls=tuple(replace(call, arguments={}) for call in response.tool_calls),
                metadata={key: response.metadata[key] for key in ("input_tokens", "output_tokens", "has_streamed_response") if key in response.metadata})
        messages.append(response_message)
        await self._save_messages(run, execution, messages)
        usage = {}
        for key in ("input_tokens", "output_tokens"):
            value = response.metadata.get(key)
            usage[key] = value if isinstance(value, int) and not isinstance(value, bool) else None
        event_number = await self._event(run, event_number, RunEventType.LLM_COMPLETED, (response_message.message_id,), data={
            "completion_kind": completion_kind, **usage,
            "usage_complete": all(value is not None for value in usage.values()), "context_version": context_version.version,
        })
        if empty_response:
            return run, sequence, event_number, (), await self._fail(execution, run, tuple(messages), event_number, "模型未返回有效回答，请查看执行记录或稍后重新发送。", RunErrorCode.EMPTY_MODEL_RESPONSE)
        if unbound_tools:
            return run, sequence, event_number, (), await self._fail(execution, run, tuple(messages), event_number, "模型请求了冻结上下文未绑定的工具。", RunErrorCode.INVALID_STATE)
        if execution.cancellation.cancelled:
            return run, sequence, event_number, (), await self._finish_cancelled(run, execution.cancellation.reason)
        response_transition = await self._apply_transition(execution, run, LLMResponseProduced(final, response_message.message_id, len(response.tool_calls)), event_number)
        if response_transition is None:
            return run, sequence, event_number, (), await self._fail(execution, run, tuple(messages), event_number, "状态机拒绝 LLMResponseProduced 迁移")
        execution.update_state(response_transition.state, response_transition.action)
        if final:
            return run, sequence, event_number, (), await self._finalize_action(execution, run, response_message, event_number)
        # 恢复边界：Running(EXECUTING_TOOLS) 状态与 EXECUTE_TOOLS 检查点的持久化移至 _execute_tools_action，
        # 在工具开始的 tool_started 审计事件落盘之后再写入，确保 checkpoint.event_sequence 与最后落盘事件
        # 连续，崩溃恢复以 EXECUTE_TOOLS 节点重放工具轮而非退化回重调 LLM。
        return run, sequence, event_number, response.tool_calls, None

    async def _finalize_action(
        self,
        execution: RunExecution,
        run: AgentRun,
        response_message: RunMessage,
        event_number: int,
    ) -> RunResult:
        """执行 FINALIZE 动作：状态机已由 ``LLMResponseProduced(final=True)`` 迁移到 ``Ended(COMPLETED)``，
        此处直接使用 ``execution.state``（来自 ``transition()`` 的返回态）收口对话与 Run，不再重新构造终态。"""
        if self._release_sandbox is not None and run.execution_binding and run.execution_binding.sandbox_id:
            await _await_control(self._release_before_commit(run))
        async with self._cancellation_service.gate(run.run_id):
            record = await self._run_repository.load_cancellation(run.scope, run.run_id)
            if record is None:
                async with self._guard_sandbox_commit(run):
                    return await _await_control(self._finalize_action_locked(execution, run, response_message, event_number))
        return await self.complete_cancellation(run.run_id)

    async def _finalize_action_locked(self, execution: RunExecution, run: AgentRun, response_message: RunMessage, event_number: int) -> RunResult:
        """调用方已持 gate，成功意图保留提交权直到提交完成。"""
        await self._tool_recovery.recover_projection(run.scope, run.run_id)
        self._cancellation_service.assert_resources_settled(run.run_id)
        completed = replace(run, state=execution.state, ended_at=utc_now_iso(), final_message_id=response_message.message_id)
        completed_event: RunEvent = RunEvent(
            run_id=run.run_id,
            scope=run.scope,
            sequence=event_number + 1,
            event_type=RunEventType.RUN_COMPLETED,
            occurred_at=utc_now_iso(),
            message_ids=(response_message.message_id,),
        )
        success_intent: SuccessCommitIntent = SuccessCommitIntent(
            conversation_id=f"conversation-{run.run_id}",
            latest_candidate_id=_latest_staged_candidate_id(completed),
            target_outcome=RunOutcome.COMPLETED,
            run_id=run.run_id,
            projection_session_id=run.projection_session_id,
        )
        await self._run_repository.commit_success(
            completed,
            response_message,
            completed_event,
            success_intent,
        )
        self._run_change_notifier.notify(run.run_id)
        if success_intent.latest_candidate_id is not None:
            self._context_port.request_refresh("history_compressions", ContextOwner.SCOPE, run.scope.key)
        return RunResult(
            run.run_id,
            run.scope,
            execution.state,
            ConversationMessage(response_message.message_id, MessageRole.ASSISTANT, response_message.content, completed.ended_at or ""),
            has_streamed_response=execution.has_streamed_response,
        )

    async def _apply_transition(
        self,
        execution: RunExecution,
        run: AgentRun,
        event: "AgentRunEvent",
        event_sequence: int,
    ) -> "StateTransition | None":
        """调用纯状态机；若迁移非法则在 Application 边界记录审计并返回 None。

        调用方应在返回 None 时收口为失败，并据此判断 ``execution.state`` 是否已被更新。
        """
        try:
            return transition(execution.state, event)
        except InvalidTransition as error:
            logger.error(
                "AgentRun 状态机拒绝迁移：mode=%s event=%s reason=%s run_id=%s",
                error.current_mode, error.event_type, error.reason, run.run_id,
            )
            # 拒绝迁移不产生新消息，故 message_ids 为空；审计信息写入 data，避免引用未保存消息。
            await self._event(
                run, event_sequence, RunEventType.STATE_TRANSITION_REJECTED, (),
                summary=f"拒绝迁移：{error.event_type} / {error.reason}",
                data={"event_type": error.event_type, "reason": error.reason, "current_mode": error.current_mode},
            )
            return None

    async def _recent_tool_history(self, request: RunRequest, policy: AgentPolicySnapshot) -> list[JSONMap]:
        """近期执行记录只取同一归属下已完成投影的调用元数据，绝不复制正文和参数。"""
        allowed = {tool["name"] for tool in policy.policy_data.get("tools", [])}
        if "builtin.results.read" not in allowed or request.scope.kind is RunScopeKind.BACKGROUND:
            return []
        recent: list[JSONMap] = []
        for run_id in reversed(request.recent_tool_run_ids):
            try:
                run = await self._run_repository.load_run_snapshot(request.scope, run_id)
                if not run or run.parent_run_id or run.agent_id != request.agent_id or not run.state.is_ended():
                    continue
                ledger = await self._run_repository.load_tool_ledger(request.scope, run_id)
            except (RunPersistenceError, PermissionError) as error:
                # 历史摘要非执行依据。原账本保持损坏状态，显式回查仍报告错误，绝不重放。
                logger.warning("跳过不可用的历史工具记录 run_id=%s，原因 %s", run_id, type(error).__name__)
                continue
            if not ledger or ledger.pending_projection:
                continue
            for item in reversed(ledger.calls):
                name = item.call.name
                if name not in allowed or not item.result or not supports_result_reference(name):
                    continue
                ref = f"{run_id}:{item.call.call_id}"
                if not re.fullmatch(r"[\w.:-]{1,192}", ref) or not re.fullmatch(r"[\w.:-]{1,128}", name):
                    continue
                recent.append({"tool": name, "status": item.result.status.value,
                               "chars": len(item.result.output), "ref": ref})
                if len(recent) == 8:
                    return recent
        return recent

    async def _prepare_context(
        self,
        execution: RunExecution,
        run: AgentRun,
        messages: list[RunMessage],
    ) -> _PreparedContext:
        """在每次 LLM_STARTED 前构造、精确计数并必要时生成历史压缩候选。"""
        ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
        execution.loaded_tool_names = _loaded_tool_names(ledger)
        context: ContextBundle = await self._context_port.build(
            execution.request, replace(execution.view(), context_tool_ledger=ledger),
        )
        context, decision = await self._measure_context(
            context, execution.request, execution.policy.policy_data, messages,
        )
        execution.record_context_budget_decision(decision)
        if decision.status is ContextBudgetStatus.WITHIN_BUDGET:
            return _PreparedContext(context)
        if decision.status is ContextBudgetStatus.REJECTED:
            code: RunErrorCode = (
                RunErrorCode.TOKENIZER_UNAVAILABLE
                if decision.reason == "tokenizer_unavailable"
                else RunErrorCode.CONTEXT_BUDGET
            )
            raise ContextBudgetRejected(f"{code.value}：{decision.reason}", code)
        return await self._compact_and_rebuild(execution, run, messages)

    async def _measure_context(
        self, context: ContextBundle, request: RunRequest, policy: JSONMap, messages: list[RunMessage],
    ) -> tuple[ContextBundle, ContextBudgetDecision]:
        """保留原精确计数；只有超限且确有新增材料时才重算一次。"""
        async def measure(bundle: ContextBundle) -> ContextBudgetDecision:
            return await self._budget_planner.plan(
                _token_request(bundle, request, tuple(messages), _tokenizer_encoding(policy)),
                _context_window(policy),
            )

        decision = await measure(context)
        if decision.status is ContextBudgetStatus.COMPACTION_REQUIRED and any(m.tool_calls for m in context.messages):
            reduced = self._context_port.reduce_tools(context)
            if reduced is not context:
                context, decision = reduced, await measure(reduced)
        if decision.status is ContextBudgetStatus.COMPACTION_REQUIRED and request.memory_input:
            reduced = self._context_port.reduce_memory(context, tuple(messages))
            if reduced is not context:
                return reduced, await measure(reduced)
        return context, decision

    async def _compact_and_rebuild(
        self,
        execution: RunExecution,
        run: AgentRun,
        messages: list[RunMessage],
    ) -> _PreparedContext:
        """仅压缩最旧完整 Conversation，重建真实输入后必须再次精确计数。"""
        batches: tuple[ConversationBatch, ...] = await _conversation_batches(
            self._token_counter,
            _tokenizer_encoding(execution.policy.policy_data),
            execution.request.input_snapshot.messages,
        )
        selected: tuple[ConversationBatch, ...] = select_oldest_conversations(batches)
        if not selected:
            raise ContextBudgetRejected("上下文超限且至少必须保留一条最新 Conversation 原文")
        previous_summary: str = (
            execution.request.input_snapshot.compressed_history.content
            if execution.request.input_snapshot.compressed_history is not None else ""
        )
        summary_result = await compact_in_batches(
            self._history_compactor,
            self._token_counter,
            previous_summary,
            selected,
            _context_window(execution.policy.policy_data),
            _tokenizer_encoding(execution.policy.policy_data),
        )
        rebuilt_request: RunRequest = _request_with_compressed_history(
            execution.request,
            selected,
            summary_result.summary,
            execution.history_compression_version,
        )
        execution.request = rebuilt_request
        rebuilt_context: ContextBundle = await self._context_port.build(rebuilt_request, execution.view())
        rebuilt_context, rebuilt_decision = await self._measure_context(
            rebuilt_context, rebuilt_request, execution.policy.policy_data, messages,
        )
        execution.record_context_budget_decision(rebuilt_decision)
        if rebuilt_decision.status is not ContextBudgetStatus.WITHIN_BUDGET:
            raise ContextBudgetRejected("历史压缩后真实输入仍超过上下文窗口")
        source_hash: str = _hash_json_value([
            {
                "conversation_id": batch.conversation_id,
                "messages": [message.to_dict() for message in batch.messages],
            }
            for batch in selected
        ])
        candidate: StagedHistoryCompression = StagedHistoryCompression(
            candidate_id=f"history-{run.run_id}-{len(execution.staged_history_compressions) + 1}",
            status=StagedHistoryCompressionStatus.STAGED,
            session_baseline_version=execution.request.input_snapshot.version,
            covered_through_conversation_id=selected[-1].conversation_id,
            source_hash=source_hash,
            summary_hash=_hash_text(summary_result.summary),
            context_version=0,
            compression_version=execution.history_compression_version,
        )
        return _PreparedContext(rebuilt_context, candidate)

    async def _persist_staged_candidate(
        self,
        run: AgentRun,
        execution: RunExecution,
        candidate: StagedHistoryCompression,
        context_version: int,
    ) -> AgentRun:
        """以活动版本引用保存控制信息，摘要正文只保留在 Context Version 中。"""
        await self._tool_recovery.recover_projection(run.scope, run.run_id)
        finalized: StagedHistoryCompression = replace(candidate, context_version=context_version)
        candidates: list[StagedHistoryCompression] = []
        existing: StagedHistoryCompression
        for existing in execution.staged_history_compressions:
            candidates.append(
                replace(existing, status=StagedHistoryCompressionStatus.SUPERSEDED)
                if existing.status is StagedHistoryCompressionStatus.STAGED else existing
            )
        candidates.append(finalized)
        saved: tuple[StagedHistoryCompression, ...] = tuple(candidates)
        await self._run_repository.save_staged_history_compressions(run.scope, run.run_id, saved)
        execution.staged_history_compressions = saved
        return replace(run, staged_history_compressions=saved)

    async def _save_messages(
        self,
        run: AgentRun,
        execution: RunExecution,
        messages: list[RunMessage],
    ) -> None:
        """原子保存运行完整消息，并同步给下一轮 ContextPort。"""
        await self._tool_recovery.recover_projection(run.scope, run.run_id)
        stored_messages: tuple[RunMessage, ...] = tuple(messages)
        await self._run_repository.save_messages(run.scope, run.run_id, stored_messages)
        execution.replace_run_messages(stored_messages)

    async def _handoff_target_action(
        self,
        execution: RunExecution,
        run: AgentRun,
        messages: list[RunMessage],
        sequence: int,
        event_sequence: int,
        pending: PendingDelegation,
    ) -> RunResult:
        """消费 ``HANDOFF_TARGET`` 动作：提交子运行并经 DelegationSubmitted 迁移到 Suspended(DELEGATION)。

        由 ``_drive`` 的状态机动作调度器调用（DelegationRequested→HANDOFF_TARGET 之后）。
        子运行结果由独立的 ``resume_delegation`` 恢复入口回灌；持久父子关联先于启动，
        使挂起期间的父运行取消可直接查询并传播到子运行。
        """
        request: DelegationRequest = pending.request
        tool_call: ToolCall = pending.tool_call
        tool_calls: tuple[ToolCall, ...] = (tool_call,)
        execution.pending_delegation = None
        if self._delegation_port is None:
            event_number = await self._tool_completed_event(run, event_sequence, tool_call, None, ToolAuditStatus.FAILED, "未装配 DelegationPort")
            return await self._fail(execution, run, tuple(messages), event_number, "当前 Runtime 未装配 DelegationPort", RunErrorCode.INVALID_STATE)
        try:
            async with self._work_guard(run.scope), self._cancellation_service.gate(run.run_id):
                current = await self._run_repository.find_run(run.run_id)
                if current is None:
                    raise ValueError("委派父运行不存在")
                if current.state.is_ended():
                    return await self._result_from_run(current)
                cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
                if cancellation is None:
                    async def prepare_and_associate():
                        submission: DelegationSubmission = await self._delegation_port.prepare(request)
                        child_run_id: str = submission.child_run_id
                        submit_transition = await self._apply_transition(execution, run, DelegationSubmitted(child_run_id), event_sequence)
                        if submit_transition is None:
                            raise ValueError("状态机拒绝 DelegationSubmitted 迁移")
                        execution.update_state(submit_transition.state, submit_transition.action)
                        next_event_sequence: int = await self._event(
                            run,
                            event_sequence,
                            RunEventType.DELEGATION_SUBMITTED,
                            (),
                            "已提交 delegation 子运行",
                            {
                                "task_id": submission.task_id,
                                "child_run_id": child_run_id,
                                "target_agent_id": request.target_agent_id,
                            },
                        )
                        checkpoint = RunCheckpoint(
                            checkpoint_id=f"checkpoint-{run.run_id}",
                            run_id=run.run_id,
                            scope=run.scope,
                            checkpoint_sequence=1,
                            event_sequence=next_event_sequence,
                            message_sequence=sequence,
                            action=submit_transition.action,
                            pending={
                                "child_run_id": child_run_id,
                                "source_tool_call_id": tool_call.call_id,
                                "target_agent_id": request.target_agent_id,
                                "tool_calls": [],
                            },
                            budget=execution.budget.to_dict(),
                            active_context_version=(
                                execution.active_context_version.version
                                if execution.active_context_version is not None else None
                            ),
                        )
                        await self._checkpoint_repository.save(checkpoint)
                        suspended_run: AgentRun = replace(
                            run,
                            state=submit_transition.state,
                            latest_checkpoint_id=checkpoint.checkpoint_id,
                        )
                        await self._run_repository.save_run(suspended_run)
                        self._run_change_notifier.notify(suspended_run.run_id)
                        return child_run_id, RunResult(run.run_id, run.scope, submit_transition.state, child_run_id=child_run_id)
                    child_run_id, result = await _await_control(prepare_and_associate())
            if cancellation is not None:
                return await self.complete_cancellation(run.run_id)
            async with self._cancellation_service.gate(run.run_id):
                cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
                if cancellation is None:
                    await _await_control(self._delegation_port.start(child_run_id))
            if cancellation is not None:
                await self._delegation_port.cancel(child_run_id, cancellation.request.reason, cancellation.request.request_id)
                return await self.complete_cancellation(run.run_id)
            return result
        except Exception as error:
            for child in await self._run_repository.list_child_runs(run.run_id):
                if not child.state.is_ended():
                    await self._delegation_port.cancel(child.run_id, "委派准备或启动失败", None)
                    await self._delegation_port.wait_terminal(child.run_id)
            latest = await self._run_repository.load_run(run.scope, run.run_id)
            events = await self._run_repository.load_events(run.scope, run.run_id)
            if isinstance(latest.state.mode, Suspended):
                return RunResult(run.run_id, run.scope, latest.state, error=RunError(RunErrorCode.TOOL_FAILURE, f"委派启动失败：{error}"))
            execution.state = latest.state
            number = await self._tool_completed_event(latest, len(events), tool_call, None, ToolAuditStatus.FAILED, _safe_error_summary(error))
            return await self._fail(execution, latest, tuple(messages), number, f"delegation 提交失败：{error}", RunErrorCode.TOOL_FAILURE)

    async def _event(
        self,
        run: AgentRun,
        sequence: int,
        event_type: RunEventType,
        message_ids: tuple[str, ...],
        summary: str = "",
        data: JSONMap | None = None,
    ) -> int:
        """追加引用已保存消息的事件并返回下一序号。"""
        await self._tool_recovery.recover_projection(run.scope, run.run_id)
        next_sequence: int = sequence + 1
        event: RunEvent = RunEvent(
            run.run_id,
            run.scope,
            next_sequence,
            event_type,
            utc_now_iso(),
            message_ids,
            summary,
            data or {},
        )
        await self._run_repository.append_event(run.scope, event)
        self._run_change_notifier.notify(run.run_id)
        return next_sequence

    async def _tool_completed_event(self, run: AgentRun, event_sequence: int, tool_call: ToolCall, result_message_id: str | None, status: ToolAuditStatus, error_summary: str = "") -> int:
        """为真实终态写入完成审计事件。"""
        if status is ToolAuditStatus.APPROVAL_REQUIRED:
            raise ValueError("审批等待不能写入工具终态事件")
        ids: tuple[str, ...] = (result_message_id,) if result_message_id is not None else ()
        return await self._event(run, event_sequence, RunEventType.TOOL_COMPLETED, ids, "工具调用完成", {"result_message_id": result_message_id or "", "call_id": tool_call.call_id, "tool_name": tool_call.name, "status": status.value, "error_summary": error_summary, "tool_event_semantics": 2})

    async def _append_context_version(
        self,
        run: AgentRun,
        execution: RunExecution,
        context: ContextBundle,
        messages: list[RunMessage],
    ) -> ContextVersion:
        """仅在实际输入内容变化时构造并追加下一版上下文事实。"""
        existing_versions: tuple[ContextVersion, ...] = await self._run_repository.load_context_versions(
            run.scope,
            run.run_id,
        )
        slots: tuple[ContextSlotSnapshot, ...] = _context_slots_from_bundle(execution.request, context, messages)
        content_hash: str = _snapshot_content_hash(slots)
        tool_schema_hash: str = _tool_schema_hash(slots)
        active_version: ContextVersion | None = execution.active_context_version
        if active_version is not None and _is_same_context_version(
            active_version,
            slots,
            content_hash,
            tool_schema_hash,
        ):
            if not any(item.version == active_version.version for item in existing_versions):
                raise ValueError("活动 Context Version 尚未持久化")
            return active_version
        context_version: ContextVersion = new_context_version(
            version=len(existing_versions) + 1,
            slots=slots,
            content_hash=content_hash,
            tool_schema_hash=tool_schema_hash,
        )
        await self._run_repository.append_context_version(
            run.scope,
            run.run_id,
            context_version,
        )
        return context_version

    async def _finish_cancelled(self, run: AgentRun, reason: str) -> RunResult:
        """活驱动只报告取消已受理，终态由驱动与资源释放后的协调器收尾。"""
        record = await self._run_repository.load_cancellation(run.scope, run.run_id)
        if record is None:
            await self.request_cancel(run.run_id, reason or "运行已取消")
        current = await self._run_repository.load_run(run.scope, run.run_id)
        if current is None:
            raise ValueError("取消驱动退出时运行不存在")
        return RunResult(run.run_id, run.scope, current.state,
            error=RunError(RunErrorCode.CANCELLED, reason or "运行已取消"), control_status="cancelling")

    async def _suspend_on_unavailable(
        self,
        execution: RunExecution,
        run: AgentRun,
        messages: tuple[RunMessage, ...],
        event_sequence: int,
        reason: str,
    ) -> RunResult:
        """外部服务瞬时不可用：保留最后一次持久化状态与检查点，不做终态收口、不产生中断事件。

        进程重启、临时外部不可用不使 Run 进入 ``Ended``；Run 保持进入本次驱动前持久化的
        非终态（通常为 ``Running``），后续由 ``resume_run`` 基于同一 ``run_id`` 与既有
        checkpoint 继续。故不再映射为独立的伪中断状态。
        """
        if execution.cancellation.cancelled:
            return await self.complete_cancellation(run.run_id)
        error: RunError = RunError(RunErrorCode.LLM_FAILURE, reason, retryable=True)
        # 不修改 run.state：保留既有非终态与检查点，使 Run 可被 resume_run 恢复。
        return RunResult(run.run_id, run.scope, run.state, error=error)

    async def _fail(self, execution: RunExecution, run: AgentRun, messages: tuple[RunMessage, ...], event_sequence: int, message: str, code: RunErrorCode = RunErrorCode.INVALID_STATE) -> RunResult:
        """终态决定与取消受理共享同一 gate。"""
        async with self._cancellation_service.gate(run.run_id):
            await self._tool_recovery.recover_projection(run.scope, run.run_id)
            cancellation = await self._run_repository.load_cancellation(run.scope, run.run_id)
            if cancellation is None:
                return await _await_control(self._fail_locked(execution, run, messages, event_sequence, message, code))
        return await self.complete_cancellation(run.run_id)

    async def _fail_locked(
        self,
        execution: RunExecution,
        run: AgentRun,
        messages: tuple[RunMessage, ...],
        event_sequence: int,
        message: str,
        code: RunErrorCode = RunErrorCode.INVALID_STATE,
    ) -> RunResult:
        """持久化失败终态且不投影 Conversation；状态经 ``transition()`` 收口为 ``Ended(FAILED)``。"""
        ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
        if ledger is not None:
            checkpoint = await self._checkpoint_repository.load(run.scope, run.run_id)
            failure_error = RunError(code, message)
            await self._tool_recovery.commit_run_failure(run, failure_error, checkpoint)
            failed = await self._run_repository.load_run(run.scope, run.run_id)
            if failed is None:
                raise ValueError("工具失败投影后运行记录不存在")
            execution.update_state(failed.state, AgentAction.FINALIZE)
            self._run_change_notifier.notify(failed.run_id)
            return RunResult(failed.run_id, failed.scope, failed.state, error=failure_error)
        failure_event: "AgentRunEvent" = (
            ToolBatchFailed() if (isinstance(execution.state.mode, Running) and execution.state.mode.stage is RunStage.EXECUTING_TOOLS) else LLMCallFailed()
        )
        fail_transition = await self._apply_transition(execution, run, failure_event, event_sequence)
        if fail_transition is not None:
            execution.update_state(fail_transition.state, fail_transition.action)
        error = RunError(code, message)
        failed_state: AgentRunState = fail_transition.state if fail_transition is not None else AgentRunState(mode=Ended(RunOutcome.FAILED))
        failed = replace(run, state=failed_state, ended_at=utc_now_iso(), error=error)
        await self._run_repository.save_run(failed)
        self._run_change_notifier.notify(failed.run_id)
        await self._checkpoint_repository.delete(run.scope, run.run_id)
        await self._event(run, event_sequence, RunEventType.RUN_FAILED, ())
        return RunResult(run.run_id, run.scope, failed_state, error=error)

    async def _persist_running_transition(
        self,
        execution: RunExecution,
        run: AgentRun,
        state: AgentRunState,
        action: AgentAction,
        event_sequence: int,
        message_sequence: int,
        pending_tool_calls: tuple[ToolCall, ...] = (),
    ) -> AgentRun:
        """在外部副作用前持久化非终态迁移：新 ``AgentRun.state`` 与 operation node 的 checkpoint action。

        实现开发计划 §92 的恢复边界：``ToolBatchCompleted``（→ ``INVOKE_LLM``）与
        ``LLMResponseProduced(not final)``（→ ``EXECUTE_TOOLS``）这两个驱动循环内部的非终态迁移
        原本只更新内存 ``execution``，必须在此显式落盘，否则崩溃恢复会回放到错误的 operation node。

        调用方负责在调用点已将其余前置事件（如工具开始的 ``tool_started`` 审计）落盘，使
        ``event_sequence`` 恰好等于最后落盘事件的序号，恢复时 ``RUN_RESUMED`` 才能以连续序号接上。
        ``EXECUTE_TOOLS`` 节点还需把待执行工具调用写入 checkpoint.pending，使恢复能重放工具轮而非
        退化回重调 LLM（旧路径在工具执行期间 checkpoint 仍是 INVOKE_LLM，恢复被迫重调 LLM）。
        """
        await self._tool_recovery.recover_projection(run.scope, run.run_id)
        persisted = replace(run, state=state)
        await self._run_repository.save_run(persisted)
        self._run_change_notifier.notify(persisted.run_id)
        pending: JSONMap = (
            {"tool_calls": [call.to_dict() for call in pending_tool_calls]}
            if pending_tool_calls else {}
        )
        checkpoint = RunCheckpoint(
            checkpoint_id=f"checkpoint-{run.run_id}",
            run_id=run.run_id,
            scope=run.scope,
            checkpoint_sequence=1,
            event_sequence=event_sequence,
            message_sequence=message_sequence,
            action=action,
            pending=pending,
            budget=_checkpoint_budget(execution),
            active_context_version=(
                execution.active_context_version.version
                if execution.active_context_version is not None else None
            ),
            staged_history_compression_ids=tuple(
                candidate.candidate_id for candidate in execution.staged_history_compressions
            ),
        )
        await self._checkpoint_repository.save(checkpoint)
        return persisted


def _calls_from_checkpoint(checkpoint: RunCheckpoint) -> tuple[ToolCall, ...]:
    """从 pending 控制字段恢复等待审批的工具调用。"""
    raw_tool_calls = checkpoint.pending.get("tool_calls")
    if isinstance(raw_tool_calls, list):
        restored_calls: list[ToolCall] = []
        raw_tool_call: JSONValue
        for raw_tool_call in raw_tool_calls:
            if not isinstance(raw_tool_call, dict):
                return ()
            call_id = raw_tool_call.get("call_id")
            call_name = raw_tool_call.get("name")
            arguments = raw_tool_call.get("arguments")
            if not isinstance(call_id, str) or not isinstance(call_name, str) or not isinstance(arguments, dict):
                return ()
            restored_calls.append(ToolCall(call_id, call_name, arguments))
        return tuple(restored_calls)
    call_id = checkpoint.pending.get("call_id")
    call_name = checkpoint.pending.get("call_name")
    arguments = checkpoint.pending.get("arguments")
    if not isinstance(call_id, str) or not isinstance(call_name, str) or not isinstance(arguments, dict):
        return ()
    return (ToolCall(call_id, call_name, arguments),)


def _llm_started_data(
    run: AgentRun,
    context_version: ContextVersion,
    messages: list[RunMessage],
    context: ContextBundle,
) -> JSONMap:
    """构造可复原模型输入的审计字段，而不将完整输入重复写入消息流。"""
    return {
        "call_index": run.statistics.llm_call_count + 1,
        "model_id": run.policy.model_id,
        "context_version": context_version.version,
        "incremental_message_ids": list(context.metadata.fact_reference_message_ids),
        "context_hash": context_version.content_hash,
        "tool_schema_hash": context_version.tool_schema_hash,
    }


def _llm_checkpoint(
    run: AgentRun,
    execution: RunExecution,
    event_sequence: int,
    message_sequence: int,
    context_version: int,
) -> RunCheckpoint:
    """在业务模型调用前保存可恢复安全点，不记录重复上下文正文。"""
    return RunCheckpoint(
        checkpoint_id=f"checkpoint-{run.run_id}",
        run_id=run.run_id,
        scope=run.scope,
        checkpoint_sequence=1,
        event_sequence=event_sequence,
        message_sequence=message_sequence,
        action=AgentAction.INVOKE_LLM,
        pending={},
        budget=_checkpoint_budget(execution),
        active_context_version=context_version,
        replay_context=True,
        staged_history_compression_ids=tuple(
            candidate.candidate_id for candidate in execution.staged_history_compressions
        ),
    )


def _compaction_checkpoint(
    run: AgentRun,
    execution: RunExecution,
    event_sequence: int,
    message_sequence: int,
) -> RunCheckpoint:
    """在压缩服务不可用时保存可重建输入的 checkpoint，且不生成半成品版本。"""
    return RunCheckpoint(
        checkpoint_id=f"checkpoint-{run.run_id}",
        run_id=run.run_id,
        scope=run.scope,
        checkpoint_sequence=1,
        event_sequence=event_sequence,
        message_sequence=message_sequence,
        action=AgentAction.INVOKE_LLM,
        pending={},
        budget=_checkpoint_budget(execution),
        staged_history_compression_ids=tuple(
            candidate.candidate_id for candidate in execution.staged_history_compressions
        ),
    )


def _checkpoint_budget(execution: RunExecution) -> JSONMap:
    """合并运行资源预算与本次真实输入预算结论，不保存上下文正文。"""
    budget: JSONMap = execution.budget.to_dict()
    decision: ContextBudgetDecision | None = execution.context_budget_decision
    if decision is not None:
        budget["context_budget"] = decision.to_dict()
    return budget


def _context_window(policy_data: JSONMap) -> int:
    """读取冻结的模型上下文窗口，缺失时以确定性错误拒绝。"""
    value: JSONValue | None = policy_data.get("context_window")
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ContextBudgetRejected("Agent 策略缺少有效 context_window")
    return value


def _tokenizer_encoding(policy_data: JSONMap) -> str:
    """读取冻结 Tokenizer 编码，禁止回退到字符估算。"""
    value: JSONValue | None = policy_data.get("tokenizer_encoding")
    if not isinstance(value, str) or not value:
        raise ContextBudgetRejected("Agent 策略缺少 tokenizer_encoding")
    return value


def _token_request(
    context: ContextBundle,
    request: RunRequest,
    run_messages: tuple[RunMessage, ...],
    tokenizer_encoding: str,
) -> TokenCountRequest:
    """从实际 ContextBundle 还原精确计数的全部输入组成。"""
    compressed: HistoryCompressionSnapshot | None = request.input_snapshot.compressed_history
    summary_message: str = _history_summary_message(compressed.content) if compressed is not None else ""
    if context.metadata.slot_snapshots:
        # Provider会为运行事实重新编号；按贡献类型读取系统资料，避免SYSTEM输入重复计数。
        system_contents: tuple[str, ...] = tuple(
            slot.content.text
            for slot in context.metadata.slot_snapshots
            if slot.contribution_kind is ContextContributionKind.SYSTEM_CONTENT
            and slot.status is ContextSlotStatus.INCLUDED
            and isinstance(slot.content, TextSlotContent)
        )
    else:
        system_contents = tuple(
            message.content
            for message in context.messages
            if message.role is MessageRole.SYSTEM and message.content != summary_message
            and message.message_id != request.user_message.message_id
        )
    history_messages: tuple[ConversationMessage, ...] = tuple(
        message for message in request.input_snapshot.messages if message.role is not MessageRole.SYSTEM
    )
    input_run_messages: tuple[RunMessage, ...] = tuple(
        message for message in run_messages if message.message_id != request.user_message.message_id
    )
    # 事实保留原始数据，计数使用本次实际送模的参数、结果和省略标记。
    displayed = {m.tool_call_id: m for m in context.messages if m.role is MessageRole.TOOL}
    calls = {c.call_id: c for m in context.messages for c in m.tool_calls}
    input_run_messages = tuple(
        replace(m, content=displayed[m.tool_call_id].content) if m.role is MessageRole.TOOL
        else replace(m, tool_calls=tuple(calls[c.call_id] for c in m.tool_calls if c.call_id in calls))
        if m.tool_calls else m
        for m in input_run_messages if m.role is not MessageRole.TOOL or m.tool_call_id in displayed
    )
    return TokenCountRequest(
        tokenizer_encoding=tokenizer_encoding,
        system_contents=system_contents,
        history_summary="" if compressed is None else compressed.content,
        history_messages=history_messages,
        current_user_message=request.user_message,
        run_messages=input_run_messages,
        tools=context.tools,
        protocol_overhead_tokens=0,
    )


async def _conversation_batches(
    token_counter: TokenCounterPort,
    tokenizer_encoding: str,
    messages: tuple[ConversationMessage, ...],
) -> tuple[ConversationBatch, ...]:
    """按用户消息及其后续回答切分完整 Conversation，并使用同一 TokenPort 计数。"""
    batches: list[ConversationBatch] = []
    current_messages: list[ConversationMessage] = []
    current_id: str = ""
    message: ConversationMessage
    for message in messages:
        if message.role is MessageRole.SYSTEM:
            continue
        if message.role is MessageRole.USER:
            if current_messages:
                batches.append(await _count_conversation_batch(token_counter, tokenizer_encoding, current_id, tuple(current_messages)))
            current_id = message.message_id
            current_messages = [message]
            continue
        if current_messages:
            current_messages.append(message)
    if current_messages:
        batches.append(await _count_conversation_batch(token_counter, tokenizer_encoding, current_id, tuple(current_messages)))
    return tuple(batches)


async def _count_conversation_batch(
    token_counter: TokenCounterPort,
    tokenizer_encoding: str,
    conversation_id: str,
    messages: tuple[ConversationMessage, ...],
) -> ConversationBatch:
    """使用精确 TokenCounter 得到一条完整 Conversation 的压缩成本。"""
    result = await token_counter.count(TokenCountRequest(
        tokenizer_encoding=tokenizer_encoding,
        system_contents=(),
        history_summary="",
        history_messages=messages,
        current_user_message=ConversationMessage("budget-empty", MessageRole.USER, "", ""),
        run_messages=(),
        tools=(),
        protocol_overhead_tokens=0,
    ))
    if result.error_code is not None:
        raise ContextBudgetRejected(f"{result.error_code.value}：无法计算 Conversation Token")
    return ConversationBatch(conversation_id, messages, result.input_tokens)


def _request_with_compressed_history(
    request: RunRequest,
    selected: tuple[ConversationBatch, ...],
    summary: str,
    compression_version: int,
) -> RunRequest:
    """以候选摘要替换已覆盖 Conversation，原 Session 绝不在此时被写入。"""
    selected_ids: frozenset[str] = frozenset(batch.conversation_id for batch in selected)
    remaining: list[ConversationMessage] = []
    current_conversation_id: str = ""
    message: ConversationMessage
    for message in request.input_snapshot.messages:
        if message.role is MessageRole.SYSTEM:
            continue
        if message.role is MessageRole.USER:
            current_conversation_id = message.message_id
        if current_conversation_id not in selected_ids:
            remaining.append(message)
    compressed: HistoryCompressionSnapshot = HistoryCompressionSnapshot(
        compression_version=compression_version,
        covered_through_conversation_id=selected[-1].conversation_id,
        content=summary,
        content_hash=_hash_text(summary),
    )
    snapshot: InputSnapshot = InputSnapshot(
        tuple(remaining),
        request.input_snapshot.version,
        compressed,
        request.input_snapshot.assistant_context_text,
    )
    return replace(request, input_snapshot=snapshot)


def _history_summary_message(summary: str) -> str:
    """统一摘要注入文本，保证预算输入与实际消息一致。"""
    return f"以下是此前对话的压缩摘要：\n{summary}"


_LOCAL_IO_TOOLS = {
    "builtin.files.read_text", "builtin.files.write_text", "builtin.files.list_directory",
    "builtin.files.info", "builtin.files.find", "builtin.files.search", "builtin.files.edit",
    "builtin.files.copy", "builtin.files.move", "builtin.files.delete", "builtin.files.make_directory",
    "builtin.results.read", "builtin.results.search", "builtin.tools.authorize",
    "builtin.tools.discover", "builtin.tools.load",
    "builtin.math.calculate", "builtin.system.get_info", "builtin.system.get_time",
}


def _loaded_tool_names(ledger: ToolCallLedger | None) -> tuple[str, ...]:
    """账本按运行和调用标识保证唯一，重复加载的同名定义只保留一次。"""
    if ledger is None:
        return ()
    loaded: dict[str, None] = {}
    for record in ledger.calls:
        if record.call.name in loaded:
            loaded[record.call.name] = loaded.pop(record.call.name)
        if (record.call.name not in {"builtin.tools.load", "builtin.tools.discover"} or record.state is not ToolCallState.SUCCEEDED
                or record.result is None or record.result.status is not ToolOutcomeStatus.COMPLETED):
            continue
        if record.call.name == "builtin.tools.discover" and not record.call.arguments.get("load"):
            continue
        receipt = json.loads(record.result.output)
        names = receipt["loaded"]
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError("工具加载回执的 loaded 必须是名称列表")
        for name in names:
            loaded.pop(name, None)
            loaded[name] = None
    return tuple(loaded)


def _context_slots_from_bundle(
    request: RunRequest,
    context: ContextBundle,
    run_messages: list[RunMessage],
) -> tuple[ContextSlotSnapshot, ...]:
    """将当前有效 system、Session 和 Run 贡献转换为可审计 Slot 快照。"""
    if not context.metadata.slot_snapshots:
        system_content: str = "\n\n".join(message.content for message in context.messages if message.role is MessageRole.SYSTEM)
        history_text: str = request.input_snapshot.compressed_history.content if request.input_snapshot.compressed_history is not None else ""
        conversation_content: ConversationMessagesSlotContent = ConversationMessagesSlotContent(tuple(ConversationSlotMessage(message.message_id, message.role, message.content, message.created_at) for message in request.input_snapshot.messages if message.role is not MessageRole.SYSTEM))
        slots = (
            ContextSlotSnapshot("context_port", ContextOwner.AGENT, ContextContributionKind.SYSTEM_CONTENT, ContextPersistenceMode.SNAPSHOT, ContextSlotStatus.INCLUDED if system_content else ContextSlotStatus.EMPTY, 0, TextSlotContent(system_content), _hash_text(system_content) if system_content else ""),
            ContextSlotSnapshot("history_compressions", ContextOwner.SCOPE, ContextContributionKind.HISTORY_COMPRESSIONS, ContextPersistenceMode.SNAPSHOT, ContextSlotStatus.INCLUDED if history_text else ContextSlotStatus.EMPTY, 1, TextSlotContent(history_text), _hash_text(history_text) if history_text else ""),
            ContextSlotSnapshot("conversation", ContextOwner.RUN, ContextContributionKind.CONVERSATION_MESSAGES, ContextPersistenceMode.SNAPSHOT, ContextSlotStatus.INCLUDED if conversation_content.messages else ContextSlotStatus.EMPTY, 2, conversation_content, _hash_json_value([message.to_dict() for message in conversation_content.messages]) if conversation_content.messages else ""),
        )
    else:
        slots = context.metadata.slot_snapshots
    if not context.tools or any(slot.slot_id == "tools" for slot in slots):
        return slots
    # 自定义上下文端口也必须记录原响应实际绑定的工具，审批恢复不能借用授权上限。
    content = ToolDefinitionsSlotContent(tuple(
        ToolDefinitionSlotContent(tool.name, tool.description, tool.parameters) for tool in context.tools
    ))
    return (*slots, ContextSlotSnapshot(
        "tools", ContextOwner.AGENT, ContextContributionKind.TOOL_DEFINITIONS, ContextPersistenceMode.SNAPSHOT,
        ContextSlotStatus.INCLUDED, 20, content, _hash_json_value([tool.to_dict() for tool in content.tools]),
    ))


def _snapshot_content_hash(slots: tuple[ContextSlotSnapshot, ...]) -> str:
    """只哈希有序快照型 Slot 的稳定审计字段与规范化正文。"""
    normalized: list[JSONMap] = []
    for slot in slots:
        if slot.persistence_mode is not ContextPersistenceMode.SNAPSHOT:
            continue
        record: JSONMap = slot.to_dict()
        normalized.append({"slot_id": slot.slot_id, "owner": slot.owner.value, "contribution_kind": slot.contribution_kind.value, "injection_order": slot.injection_order, "status": slot.status.value, "content": record["content"]})
    return _hash_json_value(normalized)


def _tool_schema_hash(slots: tuple[ContextSlotSnapshot, ...]) -> str:
    """只哈希 tools Slot 中实际筛选后的工具 Schema。"""
    tools: ContextSlotSnapshot | None = next((slot for slot in slots if slot.slot_id == "tools"), None)
    return _hash_json_value([] if tools is None else tools.to_dict()["content"])


def _is_same_context_version(
    version: ContextVersion,
    slots: tuple[ContextSlotSnapshot, ...],
    content_hash: str,
    tool_schema_hash: str,
) -> bool:
    """比较实际输入与快照，确保重试仅复用内容完全相同的活动版本。"""
    return (
        version.slots == slots
        and version.content_hash == content_hash
        and version.tool_schema_hash == tool_schema_hash
    )


def _input_snapshot_from_context_version(context_version: ContextVersion) -> InputSnapshot:
    """从 v4 的 Conversation 与摘要 Slot 重建审批恢复历史视图。"""
    assistant_slot = next((slot for slot in context_version.slots if slot.slot_id == "assistant_context"), None)
    assistant_context_text = assistant_slot.content.text if assistant_slot is not None and isinstance(assistant_slot.content, TextSlotContent) else None
    conversation_slot: ContextSlotSnapshot | None = next((slot for slot in context_version.slots if slot.contribution_kind is ContextContributionKind.CONVERSATION_MESSAGES), None)
    if conversation_slot is None or not isinstance(conversation_slot.content, ConversationMessagesSlotContent):
        return InputSnapshot((), 0, assistant_context_text=assistant_context_text)
    history_slot: ContextSlotSnapshot | None = next((slot for slot in context_version.slots if slot.contribution_kind is ContextContributionKind.HISTORY_COMPRESSIONS), None)
    summary: str = history_slot.content.text if history_slot is not None and isinstance(history_slot.content, TextSlotContent) else ""
    messages: tuple[ConversationMessage, ...] = tuple(ConversationMessage(message.message_id, message.role, message.content, message.created_at) for message in conversation_slot.content.messages)
    compression: HistoryCompressionSnapshot | None = HistoryCompressionSnapshot(1, "", summary, _hash_text(summary)) if summary else None
    return InputSnapshot(messages, 0, compression, assistant_context_text)


def _hash_text(content: str) -> str:
    """计算 UTF-8 文本的 SHA-256 摘要。"""
    return sha256(content.encode("utf-8")).hexdigest()


def _hash_json_value(value: JSONValue | list[JSONMap]) -> str:
    """以稳定 JSON 序列化计算审计 hash，避免字典顺序影响结果。"""
    serialized: str = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _hash_text(serialized)


def _latest_staged_candidate_id(run: AgentRun) -> str | None:
    """返回成功路径唯一可提交的最新历史压缩候选标识。"""
    candidates: tuple[StagedHistoryCompression, ...] = tuple(
        candidate
        for candidate in run.staged_history_compressions
        if candidate.status is StagedHistoryCompressionStatus.STAGED
    )
    return candidates[-1].candidate_id if candidates else None


def _source_response_message_id(messages: list[RunMessage], call_id: str) -> str:
    """定位产生指定 ToolCall 的唯一 LLM 响应消息。"""
    for message in reversed(messages):
        if any(call.call_id == call_id for call in message.tool_calls):
            return message.message_id
    return ""


def _safe_error_summary(error: Exception) -> str:
    """生成不包含异常栈或敏感参数的短错误摘要。"""
    return f"{type(error).__name__}: {str(error)[:200]}"


def _scan_legacy_tool_activity(events: tuple[RunEvent, ...]) -> ToolActivityScan:
    """统一解释旧事件与语义2事件中的执行、审批等待和终态。"""
    active: dict[str, RunEvent] = {}
    waiting: dict[str, RunEvent] = {}
    terminal_call_ids: set[str] = set()
    approval_calls: dict[str, str] = {}
    previous_sequence = 0
    for event in events:
        if event.sequence <= previous_sequence:
            raise ValueError("工具活动事件序号必须严格递增")
        previous_sequence = event.sequence
        call_id = event.data.get("call_id")
        if event.event_type is RunEventType.TOOL_STARTED and isinstance(call_id, str):
            waiting.pop(call_id, None)
            active[call_id] = event
        elif event.event_type is RunEventType.WAITING_APPROVAL and isinstance(call_id, str):
            active.pop(call_id, None)
            if call_id not in terminal_call_ids:
                waiting[call_id] = event
                approval_id = event.data.get("approval_id")
                if isinstance(approval_id, str):
                    approval_calls[approval_id] = call_id
        elif (
            event.event_type is RunEventType.TOOL_COMPLETED
            and event.data.get("status") == ToolAuditStatus.APPROVAL_REQUIRED.value
            and isinstance(call_id, str)
        ):
            active.pop(call_id, None)
            if call_id not in terminal_call_ids:
                waiting[call_id] = event
                approval_id = event.data.get("approval_id")
                if isinstance(approval_id, str):
                    approval_calls[approval_id] = call_id
        elif event.event_type is RunEventType.APPROVAL_RESOLVED:
            approval_id = event.data.get("approval_id")
            resolved_call_id = approval_calls.get(approval_id)
            if resolved_call_id is not None and event.data.get("approved") is not False:
                approval_calls.pop(approval_id)
                waiting.pop(resolved_call_id, None)
        elif is_terminal_tool_event(event) and isinstance(call_id, str):
            active.pop(call_id, None)
            waiting.pop(call_id, None)
            terminal_call_ids.add(call_id)
    return ToolActivityScan(active, waiting, frozenset(terminal_call_ids))


def _with_llm_statistics(run: AgentRun, response: RunMessage) -> AgentRun:
    """从标准化响应元数据累加模型调用与 token 统计。"""
    raw_input = response.metadata.get("input_tokens", 0)
    raw_output = response.metadata.get("output_tokens", 0)
    input_tokens = raw_input if isinstance(raw_input, int) and not isinstance(raw_input, bool) else 0
    output_tokens = raw_output if isinstance(raw_output, int) and not isinstance(raw_output, bool) else 0
    statistics = run.statistics
    return replace(run, statistics=RunStatistics(
        duration_ms=statistics.duration_ms,
        llm_call_count=statistics.llm_call_count + 1,
        tool_call_count=statistics.tool_call_count,
        tokens_in=statistics.tokens_in + input_tokens,
        tokens_out=statistics.tokens_out + output_tokens,
    ))


def _delegation_request(
    parent_run_id: str,
    root_run_id: str,
    source_agent_id: str,
    scope: RunScope,
    call: ToolCall,
) -> DelegationRequest | None:
    """将模型的 delegate 调用转换为 Runtime 独立的委托请求。"""
    if call.name != "delegate":
        return None
    target_agent_id = call.arguments.get("target_agent_id")
    title = call.arguments.get("title")
    objective = call.arguments.get("objective")
    if not isinstance(target_agent_id, str) or not isinstance(title, str) or not isinstance(objective, str):
        raise ValueError("delegate 调用必须包含 target_agent_id、title 和 objective")
    content: str = f"任务：{title}\n\n目标：{objective}"
    return DelegationRequest(
        parent_run_id=parent_run_id,
        root_run_id=root_run_id,
        target_agent_id=target_agent_id,
        scope=scope,
        input_message=ConversationMessage(
            message_id=f"delegation-request-{parent_run_id}-{call.call_id}",
            role=MessageRole.USER,
            content=content,
            created_at=utc_now_iso(),
        ),
        source_agent_id=source_agent_id,
        source_tool_call_id=call.call_id,
    )


async def _release_run_resources(
    run_id: str,
    browser: Callable[[str], Awaitable[None]] | None,
    sandbox: Callable[[str], Awaitable[None]] | None,
) -> None:
    """两个回收器各自完成，单独失败保留原异常，同时失败保留两份证据。"""
    releases = [release(run_id) for release in (browser, sandbox) if release is not None]
    if len(releases) == 1:
        await releases[0]
    elif releases:
        results = await asyncio.gather(*releases, return_exceptions=True)
        errors = [error for error in results if isinstance(error, BaseException)]
        if len(errors) == 1:
            raise errors[0]
        if errors:
            failures = BaseExceptionGroup("浏览器和沙箱均未完成回收", errors)
            if all(isinstance(error, ResourceCleanupError) for error in errors):
                diagnostic = _JOINT_PROCESS_CLEANUP if errors[1].resource_kind == "process_tree" else _JOINT_CLEANUP
                raise ResourceCleanupError("browser_and_sandbox", diagnostic, "浏览器与沙箱清理均未确认") from failures
            raise failures


async def _await_control[T](operation: Awaitable[T]) -> T:
    """调用方保持 gate；外层反复取消也必须等实际控制写入结束才释放锁。"""
    task = asyncio.ensure_future(operation)
    interrupted = False
    while True:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            interrupted = True
            continue
        except Exception as error:
            if interrupted:
                raise asyncio.CancelledError() from error
            raise
        if interrupted:
            raise asyncio.CancelledError()
        return result


def _prepared_request_from_dict(data: JSONMap) -> RunRequest:
    """严格读取准备检查点的冻结请求，并兼容缺失 origin 的旧完整请求。"""
    return run_request_from_dict(data)


def _input_created_at(message: RunMessage) -> str:
    """从已持久化的用户输入事实恢复原始时间；旧消息缺失时保持空值。"""
    value = message.metadata.get("created_at")
    return value if isinstance(value, str) else ""
