"""后台任务与通用 Runtime 的边界适配。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from ..agent.identity import AgentIdentity
from ..config.settings import SharedMemoryConfig
from ..shared_memory.delivery import target_for
from ..orchestration.registry import AgentRegistry
from ..runtime.application.cancellation_service import CancellationService
from ..runtime.application.dto import ConversationMessage, InputSnapshot, RunRequest, RunResult, ToolRecoveryDecision
from ..runtime.adapters.checkpoint_repository import CheckpointRepositoryAdapter
from ..runtime.adapters.approval_repository import ApprovalRepositoryAdapter
from ..runtime.application.run_coordinator import RunCoordinator
from ..runtime.application.sandbox import requests_sandbox, sandbox_binding
from ..runtime.application.tool_permissions import NON_BUSINESS_TOOLS, can_delegate_to
from ..runtime.application.tool_recovery import ToolRecoveryService
from ..runtime.adapters.run_repository import RunRepositoryAdapter
from ..runtime.domain.cancellation import CancellationOrigin, CancellationRecord
from ..runtime.domain.control import AgentAction
from ..runtime.domain.events import RunEvent, RunEventType
from ..runtime.domain.facts import AgentRun, ApprovalRecord, ApprovalStatus, MessageRole, RunCheckpoint, RunMessage, RunOrigin, RunOriginKind
from ..runtime.domain.scope import ExecutionBinding, RunProfile, RunScope, RunScopeKind
from ..runtime.domain.state import Suspended, SuspendReason
from ..runtime.domain.tool_recovery import ToolCallLedger, ToolCallState, ToolRecoveryAction
from .models import BackgroundExecution, BackgroundJobSnapshot, ExecutionControl, ExecutionDetail, ResultCompletion, ResultEnvelope
from .prompt import build_background_prompt
from .schemas import ResultEnvelopeInput


@dataclass(frozen=True)
class RunInspection:
    """一个运行 gate 内读取的只读运行快照。"""

    run: AgentRun
    messages: tuple[RunMessage, ...]
    cancellation: CancellationRecord | None
    events: tuple[RunEvent, ...]
    ledger: ToolCallLedger | None
    has_driver: bool
    pending_operation_count: int
    pending_success: bool
    pending_cancel: bool
    active_operation_count: int = 0
    checkpoint: RunCheckpoint | None = None
    context_valid: bool = False
    approval: ApprovalRecord | None = None
    recovery: tuple[ToolRecoveryDecision, ...] = ()


@dataclass(frozen=True)
class ControlState:
    """同一组只读事实同时供详情、受理和调度使用。"""

    control: ExecutionControl | None = None
    reason: str | None = None
    invalid_approval: str | None = None
    completed_child: str | None = None
    progress: str | None = None


def tree_blocked(tree: tuple[RunInspection, ...]) -> bool:
    """等待子运行不代表写入效果未知，必须检查子运行自身的事实。"""
    for item in tree:
        if item.pending_operation_count or (item.cancellation is not None and (
            item.cancellation.pending_operation_ids or item.cancellation.pending_child_run_ids
            or item.cancellation.phase.value == "blocked"
        )):
            return True
        if item.ledger is None:
            continue
        decisions = {decision.call_id: decision.action for decision in item.recovery}
        for call in item.ledger.calls:
            # 已取消的只读调用可能没有结果快照，但不会留下待核实的写入。
            if call.state is ToolCallState.CANCELLED and call.side_effect.value == "none":
                continue
            if call.state is ToolCallState.UNCERTAIN or (
                call.result is not None and call.result.effect_certainty.value == "unknown"
            ):
                return True
            if call.state is ToolCallState.STARTED and decisions.get(call.call.call_id) not in {
                ToolRecoveryAction.EXECUTE, ToolRecoveryAction.RETRY,
            }:
                return True
    return False


def pending_commit(item: RunInspection) -> bool:
    return item.pending_success or item.pending_cancel or (
        item.ledger is not None and item.ledger.pending_projection is not None
    )


def _version(*fields) -> str:
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def wait_start(tree: tuple[RunInspection, ...]) -> datetime | None:
    for item in tree:
        if (not item.run.state.is_ended() and item.cancellation is None
                and item.approval is not None and item.approval.status is ApprovalStatus.PENDING):
            return datetime.fromisoformat(item.approval.created_at)
    return None


def deadline_for(execution: BackgroundExecution, waiting_since: datetime | None) -> datetime | None:
    timeout = execution.timeout_at
    if timeout is not None and waiting_since is not None and waiting_since < timeout:
        timeout = None
    return min((value for value in (execution.effective_deadline, timeout) if value is not None), default=None)



class BackgroundRuntimeAdapter:
    """把后台冻结请求交给 Runtime，并读取其持久事实。"""

    def __init__(
        self,
        *,
        run_repository: RunRepositoryAdapter,
        checkpoint_repository: CheckpointRepositoryAdapter,
        approval_repository: ApprovalRepositoryAdapter,
        coordinator: RunCoordinator,
        cancellation_service: CancellationService,
        tool_recovery: ToolRecoveryService,
        agent_registry: AgentRegistry,
        background_identity: AgentIdentity,
        granted_tool_names: Callable[[str], tuple[str, ...]],
        model_id: str,
        workspace_root: Path,
        shared_memory_config: SharedMemoryConfig | None = None,
    ) -> None:
        self._runs = run_repository
        self._checkpoints = checkpoint_repository
        self._approvals = approval_repository
        self._coordinator = coordinator
        self._cancellation = cancellation_service
        self._tool_recovery = tool_recovery
        self._agents = agent_registry
        self._identity = background_identity
        self._granted_tool_names = granted_tool_names
        self._model_id = model_id
        self._workspace_root = workspace_root.resolve()
        self._memory_config = shared_memory_config

    def current_grants(self) -> frozenset[str]:
        return frozenset(self._granted_tool_names(self._identity.agent_id))

    def build_request(
        self,
        execution: BackgroundExecution,
        latest_failure: ExecutionDetail | None,
        previous_progress: ResultEnvelope | None = None,
        artifact_locations: tuple[tuple[str, str, str], ...] = (),
    ) -> RunRequest:
        snapshot: BackgroundJobSnapshot = execution.job_snapshot
        job = snapshot.job
        prompt = build_background_prompt(job, snapshot.task_title, latest_failure, previous_progress, artifact_locations)
        scope = RunScope(RunScopeKind.BACKGROUND, job.id, execution.id)
        slots = ["identity", "tools", "conversation", "run_messages"]
        if ("仅用原分享，禁止调用工具" in job.constraints
                or self._identity.context_slot_ids is not None and "tools" not in self._identity.context_slot_ids):
            slots.remove("tools")
        grants = self._granted_tool_names(self._identity.agent_id) if "tools" in slots else ()
        grants = tuple(name for name in grants if name != "builtin.memory.change")
        parent_tools = set(grants)
        memory_input = None
        if (self._memory_config and "builtin.memory.lookup" in parent_tools
                and parent_tools - NON_BUSINESS_TOOLS):
            slots.append("memory")
            conditions = {"title": job.title}
            if snapshot.task_title:
                conditions["task_title"] = snapshot.task_title
            if previous_progress and previous_progress.remaining_items:
                conditions["remaining"] = "\n".join(previous_progress.remaining_items)
            if latest_failure and latest_failure.error_code:
                conditions["error_code"] = latest_failure.error_code
            memory_input = {"target": target_for(self._memory_config), "task": job.objective,
                            "role": self._identity.agent_id, "conditions": conditions}
        else:
            grants = tuple(name for name in grants if name != "builtin.memory.lookup")
        if "delegate" in grants and any(
            can_delegate_to(parent_tools, self._identity.agent_id, target.agent_id,
                            target.context_slot_ids, self._granted_tool_names)
            for target in self._agents.list_all()
        ):
            slots.append("available_agents")
        else:
            grants = tuple(name for name in grants if name != "delegate")
        binding = ExecutionBinding(
            str(self._workspace_root),
            str(self._workspace_root / "jobs" / job.id / "executions" / execution.id / "artifacts"),
            grants, (), True,
        )
        if requests_sandbox(job.objective):
            binding = sandbox_binding(binding, execution_id=execution.id)
        return RunRequest(
            scope=scope,
            lease_id=f"background:{execution.id}",
            agent_id=self._identity.agent_id,
            user_message=ConversationMessage(f"background-input-{execution.id}", MessageRole.USER, prompt, datetime.now(UTC).isoformat()),
            input_snapshot=InputSnapshot((), job.context_epoch),
            profile=RunProfile(tuple(slots), self._identity.resolve_system_prompt(), self._identity.max_loop_steps, False),
            projection_session_id=None,
            execution_binding=binding,
            run_id=execution.run_id,
            model_id=self._model_id,
            origin=RunOrigin(RunOriginKind.SCHEDULED, execution.id),
            memory_input=memory_input,
        )

    async def prepare(self, request: RunRequest) -> str:
        return await self._coordinator.prepare_run(request)

    def schedule_prepared(self, run_id: str) -> None:
        self._coordinator.schedule_prepared(run_id)

    async def find_run(self, run_id: str) -> AgentRun | None:
        return await self._runs.find_run(run_id)

    async def abandon_without_side_effects(self, run_id: str) -> None:
        await self._coordinator.abandon_run(run_id, only_recoverable=True)

    async def inspect(self, run_id: str) -> RunInspection | None:
        async with self._cancellation.gate(run_id):
            run: AgentRun | None = await self._runs.find_run(run_id)
            if run is None:
                return None
            snapshot = await self._runs.load_run_snapshot(run.scope, run_id)
            if snapshot is None:
                return None
            messages = await self._runs.load_messages(run.scope, run_id)
            events = await self._runs.load_events(run.scope, run_id)
            cancellation = await self._runs.load_cancellation(run.scope, run_id)
            ledger = await self._runs.load_tool_ledger(run.scope, run_id)
            operations = self._cancellation.pending_operations(run_id)
            checkpoint = await self._checkpoints.load(run.scope, run_id) if not snapshot.state.is_ended() else None
            context_valid = False
            if checkpoint is not None and checkpoint.active_context_version is not None:
                versions = await self._runs.load_context_versions(run.scope, run_id)
                context_valid = (
                    (checkpoint.run_id, checkpoint.scope) == (run_id, run.scope)
                    and checkpoint.active_context_version == snapshot.active_context_version
                    and any(item.version == checkpoint.active_context_version for item in versions)
                    and snapshot.profile is not None
                    and any(message.message_id == snapshot.input_message_id for message in messages)
                    and (checkpoint.profile is None or checkpoint.profile == snapshot.profile)
                    and (checkpoint.execution_binding is None or checkpoint.execution_binding == snapshot.execution_binding)
                    and (checkpoint.tool_ledger_revision is None or (
                        ledger is not None and checkpoint.tool_ledger_revision in {ledger.revision, ledger.revision - 1}
                    ))
                )
            waiting = next((call for call in ledger.calls if call.state is ToolCallState.WAITING_APPROVAL
                            and call.approval_id and call.approval_decision is None), None) if ledger else None
            approval = await self._approvals.load(waiting.approval_id) if waiting else None
            inspection = RunInspection(
                snapshot,
                messages,
                cancellation,
                events,
                ledger,
                self._coordinator.is_run_driving(run_id) or self._cancellation.has_driver(run_id),
                len(operations),
                await self._runs.has_pending_success_commit(run.scope, run_id),
                await self._runs.has_pending_cancellation_commit(run.scope, run_id),
                sum(not operation.task.done() for operation in operations),
                checkpoint, context_valid, approval,
            )
        if (context_valid and not inspection.has_driver and not inspection.active_operation_count
                and ledger is not None and ledger.pending_projection is None
                and checkpoint.action in {AgentAction.EXECUTE_TOOLS, AgentAction.SUSPEND}):
            inspection = replace(inspection, recovery=await self._coordinator.inspect_tool_recovery(run_id))
        return inspection

    async def inspect_tree(self, root_run_id: str) -> tuple[RunInspection, ...]:
        """仅沿持久化的父子引用读取，详情查询不执行补偿或启动工作。"""
        root = await self.inspect(root_run_id)
        if root is None:
            return ()
        found = [root]
        pending = [root_run_id]
        while pending:
            parent_id = pending.pop()
            for child in await self.children(parent_id):
                if (child.parent_run_id, child.root_run_id, child.scope.kind, child.scope.owner_id) != (
                    parent_id, root_run_id, root.run.scope.kind, root.run.scope.owner_id,
                ):
                    raise ValueError("后台委派运行归属不匹配")
                inspection = await self.inspect(child.run_id)
                if inspection is not None:
                    found.append(inspection)
                    pending.append(child.run_id)
        return tuple(found)

    async def control_state(
        self, execution: BackgroundExecution, tree: tuple[RunInspection, ...], *, include_preview: bool = False,
    ) -> ControlState:
        if (not tree or tree[0].run.run_id != execution.run_id or tree[0].run.parent_run_id is not None
                or tree[0].run.scope != RunScope(RunScopeKind.BACKGROUND, execution.job_id, execution.id)):
            return ControlState(reason="缺少可核验的后台运行")
        if tree[0].run.state.is_ended() or execution.cancel_requested_at is not None or tree[0].cancellation:
            return ControlState(reason="执行已结束或正在停止")
        if any(item.has_driver or item.active_operation_count or pending_commit(item) for item in tree):
            return ControlState(reason="执行进行中，等待运行事实提交")
        if tree_blocked(tree):
            return ControlState(reason="存在未核清的操作或清理，禁止重新执行")
        waiting = wait_start(tree)
        deadline = deadline_for(execution, waiting)
        if deadline is not None and datetime.now(UTC) >= deadline:
            return ControlState(reason="已到执行期限")
        for item in tree:
            if item.run.state.is_ended() or item.ledger is None:
                continue
            for record in item.ledger.calls:
                if record.state is not ToolCallState.WAITING_APPROVAL or record.approval_decision is not None:
                    continue
                approval, checkpoint = item.approval, item.checkpoint
                mode = item.run.state.mode
                if (item.cancellation or not item.context_valid or checkpoint is None or approval is None
                        or approval.status is not ApprovalStatus.PENDING
                        or (approval.scope, approval.run_id, approval.call_id, approval.approval_id) != (
                            item.run.scope, item.run.run_id, record.call.call_id, record.approval_id)
                        or not isinstance(mode, Suspended) or mode.reason is not SuspendReason.APPROVAL
                        or mode.control_id != approval.approval_id or checkpoint.pending.get("approval_id") != approval.approval_id):
                    return ControlState(reason="审批与运行、调用或检查点不一致")
                path, preview, reason = await self._coordinator.inspect_approval(approval.approval_id)
                if reason:
                    return ControlState(reason=reason, invalid_approval=approval.approval_id)
                token = _version(execution.id, item.run.run_id, record.call.call_id, approval.approval_id,
                                 record.approval_operation_keys)
                return ControlState(ExecutionControl(
                    "approval", item.run.run_id, token, f"等待确认工具操作：{record.call.name}", deadline,
                    approval.approval_id, record.call.call_id, path if include_preview else None,
                    preview if include_preview else None,
                ))

        # 从未结束的最深子运行向父级检查，父级只能接回真实终态子运行。
        for item in reversed(tree):
            run, checkpoint = item.run, item.checkpoint
            if run.state.is_ended():
                continue
            if not item.context_valid or checkpoint is None or item.cancellation:
                return ControlState(reason="缺少匹配的运行检查点、上下文或工具账本")
            calls = item.ledger.calls if item.ledger else ()
            child = next((call for call in calls if call.state is ToolCallState.WAITING_CHILD), None)
            if child is not None:
                finished = next((other for other in tree if other.run.run_id == child.child_run_id
                                 and other.run.parent_run_id == run.run_id and other.run.state.is_ended()), None)
                if (finished is not None and checkpoint.pending.get("child_run_id") == child.child_run_id
                        and isinstance(run.state.mode, Suspended) and run.state.mode.reason is SuspendReason.DELEGATION
                        and run.state.mode.control_id == child.child_run_id):
                    token = _version(execution.id, run.run_id, checkpoint.checkpoint_id,
                                     checkpoint.checkpoint_sequence, checkpoint.tool_ledger_revision)
                    return ControlState(
                        ExecutionControl("resume", run.run_id, token, "接回已完成的子运行", deadline),
                        completed_child=child.child_run_id, progress=_version(run.run_id, child.child_run_id),
                    )
                return ControlState(reason="缺少匹配的委派结果")
            unresolved = [call for call in calls if not call.is_settled]
            if checkpoint.action is AgentAction.INVOKE_LLM:
                if unresolved or run.state.is_suspended():
                    return ControlState(reason="模型检查点仍有未完成的工具调用")
            elif checkpoint.action is AgentAction.EXECUTE_TOOLS or (
                checkpoint.action is AgentAction.SUSPEND and any(
                    call.state is ToolCallState.WAITING_APPROVAL and call.approval_decision is False for call in unresolved
                )
            ):
                decisions = {decision.call_id: decision.action for decision in item.recovery}
                if not decisions or ToolRecoveryAction.BLOCK in decisions.values() or any(
                    decisions.get(call.call.call_id) not in {ToolRecoveryAction.EXECUTE, ToolRecoveryAction.RETRY}
                    and not (call.state is ToolCallState.WAITING_APPROVAL and call.approval_decision is False
                             and decisions.get(call.call.call_id) is ToolRecoveryAction.WAIT_APPROVAL)
                    for call in unresolved
                ):
                    return ControlState(reason="工具没有安全的恢复依据")
            else:
                return ControlState(reason="当前检查点不支持继续")
            token = _version(execution.id, run.run_id, checkpoint.checkpoint_id,
                             checkpoint.checkpoint_sequence, checkpoint.tool_ledger_revision)
            last_progress = next((event.sequence for event in reversed(item.events) if event.event_type in {
                RunEventType.LLM_COMPLETED, RunEventType.TOOL_COMPLETED, RunEventType.DELEGATION_COMPLETED,
            }), 0)
            progress = _version(run.run_id, last_progress)
            return ControlState(ExecutionControl("resume", run.run_id, token, "从原运行的安全检查点继续", deadline),
                                progress=progress)
        return ControlState(reason="没有可继续的运行")

    async def drive(self, state: ControlState, approved: bool | None) -> RunResult:
        """一次派发仅进入一个运行内核入口，审批入口自身会继续执行。"""
        if state.completed_child:
            return await self._coordinator.resume_delegation(state.completed_child)
        elif state.control.action == "approval":
            return await self._coordinator.resolve_approval(state.control.approval_id, approved)
        else:
            return await self._coordinator.resume_run(state.control.run_id)

    async def invalidate(self, approval_id: str, reason: str) -> None:
        await self._coordinator.invalidate_approval(approval_id, reason)

    async def children(self, run_id: str) -> tuple[AgentRun, ...]:
        return await self._runs.list_child_runs(run_id)

    async def cancel(self, run_id: str, reason: str, origin: CancellationOrigin) -> None:
        await self._coordinator.cancel(run_id, reason, origin=origin)

    async def recover_commits(self, run_id: str) -> None:
        """仅恢复已持久提交意图，不恢复模型或工具执行。"""
        async with self._cancellation.gate(run_id):
            run = await self._runs.find_run(run_id)
            if run is None:
                return
            ledger = await self._runs.load_tool_ledger(run.scope, run_id)
            if ledger is not None and ledger.pending_projection is not None:
                await self._tool_recovery.recover_projection(run.scope, run_id)
            if await self._runs.has_pending_success_commit(run.scope, run_id):
                await self._coordinator.recover_success_commit(run_id)
            if await self._runs.has_pending_cancellation_commit(run.scope, run_id):
                await self._runs.recover_cancellation_commit(run.scope, run_id)

    @staticmethod
    def parse_result(content: str) -> ResultEnvelope:
        parsed = ResultEnvelopeInput.model_validate(json.loads(content), strict=True)
        return ResultEnvelope(
            ResultCompletion(parsed.completion), parsed.answer, tuple(parsed.completed_items), tuple(parsed.remaining_items),
            tuple(parsed.conclusions), tuple(parsed.artifact_ids), parsed.made_progress,
        )
