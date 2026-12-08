"""后台任务与通用 Runtime 的边界适配。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ..agent.identity import AgentIdentity
from ..orchestration.registry import AgentRegistry
from ..runtime.application.cancellation_service import CancellationService
from ..runtime.application.dto import ConversationMessage, InputSnapshot, RunRequest
from ..runtime.application.run_coordinator import RunCoordinator
from ..runtime.application.tool_recovery import ToolRecoveryService
from ..runtime.adapters.run_repository import RunRepositoryAdapter
from ..runtime.domain.cancellation import CancellationOrigin, CancellationRecord
from ..runtime.domain.events import RunEvent
from ..runtime.domain.facts import AgentRun, MessageRole, RunMessage, RunOrigin, RunOriginKind
from ..runtime.domain.scope import ExecutionBinding, RunProfile, RunScope, RunScopeKind
from ..runtime.domain.tool_recovery import ToolCallLedger
from .models import BackgroundExecution, BackgroundJobSnapshot, ExecutionDetail, ResultCompletion, ResultEnvelope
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


class BackgroundRuntimeAdapter:
    """把后台冻结请求交给 Runtime，并读取其持久事实。"""

    def __init__(
        self,
        *,
        run_repository: RunRepositoryAdapter,
        coordinator: RunCoordinator,
        cancellation_service: CancellationService,
        tool_recovery: ToolRecoveryService,
        agent_registry: AgentRegistry,
        background_identity: AgentIdentity,
        allowed_tool_names: tuple[str, ...],
        registered_tool_names: tuple[str, ...],
        model_id: str,
        workspace_root: Path,
    ) -> None:
        self._runs = run_repository
        self._coordinator = coordinator
        self._cancellation = cancellation_service
        self._tool_recovery = tool_recovery
        self._agents = agent_registry
        self._identity = background_identity
        self._allowed_tool_names = allowed_tool_names
        self._registered_tool_names = registered_tool_names
        self._model_id = model_id
        self._workspace_root = workspace_root.resolve()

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
        parent_tools = set(self._allowed_tool_names) & set(self._registered_tool_names)
        parent_tools.discard("delegate")
        eligible_targets = [
            identity for identity in self._agents.list_all()
            if identity.agent_id != self._identity.agent_id
            and parent_tools & (set(identity.allowed_tools) if identity.allowed_tools else parent_tools)
        ]
        if "delegate" in self._allowed_tool_names and eligible_targets:
            slots.append("available_agents")
        allowed_tools = self._allowed_tool_names if eligible_targets else tuple(
            name for name in self._allowed_tool_names if name != "delegate"
        )
        return RunRequest(
            scope=scope,
            lease_id=f"background:{execution.id}",
            agent_id=self._identity.agent_id,
            user_message=ConversationMessage(f"background-input-{execution.id}", MessageRole.USER, prompt, datetime.now(UTC).isoformat()),
            input_snapshot=InputSnapshot((), job.context_epoch),
            profile=RunProfile(tuple(slots), self._identity.resolve_system_prompt(), self._identity.max_loop_steps, False),
            projection_session_id=None,
            execution_binding=ExecutionBinding(
                str(self._workspace_root),
                str(self._workspace_root / "jobs" / job.id / "executions" / execution.id / "artifacts"),
                allowed_tools, (), True,
            ),
            run_id=execution.run_id,
            model_id=self._model_id,
            origin=RunOrigin(RunOriginKind.SCHEDULED, execution.id),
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
            return RunInspection(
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
            )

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
