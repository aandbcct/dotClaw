"""以父子运行关系准备和投影同进程委派。"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from typing import Protocol

from ..runtime.application.dto import ConversationMessage, DelegationRequest, DelegationResult, DelegationSubmission, InputSnapshot, RunRequest, RunResult
from ..runtime.application.ports import DelegationPort, RunRepository
from ..runtime.domain.cancellation import CancellationOrigin, CancellationReceipt
from ..runtime.domain.facts import AgentRun, MessageRole, RunOrigin, RunOriginKind
from ..runtime.domain.scope import ExecutionBinding, RunProfile, RunScope
from ..runtime.domain.context import ContextOwner
from ..tools.policy import PolicyDecision
from ..runtime.domain.state import Created, Running, Suspended
from ..context.defaults import default_context_plan_configuration
from .dispatcher import AgentDispatcher
from .registry import AgentRegistry
from .task import TaskSpecification


class DelegationSubmissionPort(Protocol):
    async def _prepare_child_run_locked(self, request: RunRequest) -> str: ...
    async def is_prepared(self, run_id: str) -> bool: ...
    def schedule_prepared(self, run_id: str) -> None: ...
    def schedule_resume(self, run_id: str) -> None: ...
    async def wait_terminal(self, run_id: str) -> RunResult: ...
    async def cancel(self, run_id: str, reason: str, *, origin: CancellationOrigin = CancellationOrigin.USER, parent_request_id: str | None = None) -> CancellationReceipt: ...


class RuntimeDelegationAdapter(DelegationPort):
    """通过通用 Runtime 创建无会话投影的委派子运行。"""

    def __init__(self, agent_registry: AgentRegistry, dispatcher: AgentDispatcher,
                 preferred_model: str, *, run_repository: RunRepository) -> None:
        self._coordinator: DelegationSubmissionPort | None = None
        self._agent_registry = agent_registry
        self._dispatcher = dispatcher
        self._preferred_model = preferred_model
        self._run_repository = run_repository

    def bind_coordinator(self, coordinator: DelegationSubmissionPort) -> None:
        if self._coordinator is not None:
            raise RuntimeError("委派协调器不可重复绑定")
        self._coordinator = coordinator

    async def prepare(self, request: DelegationRequest) -> DelegationSubmission:
        """先保存 Created 子运行；相同工具调用重试使用相同子标识。"""
        if request.input_message.role is not MessageRole.USER:
            raise ValueError("委派输入必须为用户消息契约")
        parent = await self._run_repository.find_run(request.parent_run_id)
        if parent is None or (parent.agent_id, parent.scope) != (request.source_agent_id, request.scope):
            raise ValueError("委派来源与持久父运行不一致")
        if request.root_run_id != (parent.root_run_id or parent.run_id):
            raise ValueError("委派根运行不一致")
        if parent.profile is None:
            raise ValueError("父运行缺少冻结 profile，不能安全委派")
        identity = self._agent_registry.get(request.target_agent_id)
        if identity is None:
            raise ValueError("委派目标 Agent 不存在")
        if parent.execution_binding is not None:
            parent_tool_names = {
                item.get("name") for item in parent.policy.policy_data.get("tools", [])
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            }
            parent_tool_names &= set(parent.execution_binding.allowed_tool_names)
            target_tool_names = set(identity.allowed_tools) if identity.allowed_tools else parent_tool_names
            child_tool_names = parent_tool_names & target_tool_names
            if not (child_tool_names - {"delegate"}):
                raise ValueError("委派目标与父运行没有可用工具交集")
        key = json.dumps(["dotclaw-delegation-v1", request.parent_run_id,
                          request.source_tool_call_id or request.input_message.message_id], ensure_ascii=False)
        child_id = uuid.uuid5(uuid.NAMESPACE_URL, key).hex
        child_scope = RunScope(parent.scope.kind, parent.scope.owner_id, f"delegation:{child_id}")
        existing = await self._run_repository.find_run(child_id)
        if existing is not None:
            messages = await self._run_repository.load_messages(existing.scope, child_id)
            initial = next((message for message in messages if message.message_id == existing.input_message_id), None)
            if (existing.scope, existing.parent_run_id, existing.root_run_id, existing.agent_id) != (child_scope, parent.run_id, request.root_run_id, request.target_agent_id) or initial is None or (initial.role, initial.content) != (request.input_message.role, request.input_message.content) or not existing.delegation_task_id:
                raise ValueError("相同委派标识的目标、来源或输入契约冲突")
            await self._restore_projection(existing)
            return DelegationSubmission(child_id, existing.delegation_task_id)

        parent_projection = parent.projection_session_id
        task = await self._dispatcher.start_v2_delegation(
            parent.agent_id, parent.scope, parent_projection, parent.run_id,
            identity.agent_id, child_scope, None,
            TaskSpecification("Runtime v2 delegation", request.input_message.content),
        )
        plan = default_context_plan_configuration()
        target_slots = tuple(dict.fromkeys(
            slot
            for owner, owner_key in (
                (ContextOwner.AGENT, identity.agent_id),
                (ContextOwner.GLOBAL, "global"),
                (ContextOwner.SCOPE, child_scope.key),
                (ContextOwner.RUN, "pending-run"),
            )
            for slot in (
                identity.context_slot_ids if owner is ContextOwner.AGENT and identity.context_slot_ids is not None
                else plan.enabled_slot_ids(owner, owner_key)
            )
            if slot != "assistant_context"
        ))
        restricted = parent.execution_binding is not None or parent.scope.kind.value == "background"
        if restricted:
            permitted_slots = {"identity", "tools", "conversation", "run_messages", "available_agents"}
            target_slots = tuple(slot for slot in target_slots
                                 if slot in permitted_slots and slot in parent.profile.context_slots)
        profile = RunProfile(
            target_slots,
            identity.resolve_system_prompt(),
            identity.max_loop_steps,
            parent.profile.allow_model_fallback,
        )
        binding: ExecutionBinding | None = parent.execution_binding
        if binding is not None:
            ceiling = {policy_profile: PolicyDecision(value) for policy_profile, value in binding.policy_ceiling}
            parent_identity = self._agent_registry.get(parent.agent_id)
            if parent_identity is not None and parent_identity.policy_rules:
                for policy_profile, value in parent_identity.policy_rules.items():
                    decision = PolicyDecision(value)
                    current = ceiling.get(policy_profile, PolicyDecision.ALLOW)
                    if decision.severity > current.severity:
                        ceiling[policy_profile] = decision
            binding = replace(
                binding,
                allowed_tool_names=tuple(sorted(child_tool_names)),
                policy_ceiling=tuple(sorted((profile, decision.value) for profile, decision in ceiling.items())),
            )
        child_request = RunRequest(
            scope=child_scope,
            lease_id=f"delegation-{child_id}",
            agent_id=identity.agent_id,
            user_message=ConversationMessage(f"delegation-input-{child_id}", request.input_message.role,
                                             request.input_message.content, request.input_message.created_at),
            input_snapshot=InputSnapshot((), 0),
            profile=profile,
            projection_session_id=None,
            execution_binding=binding,
            parent_run_id=parent.run_id,
            root_run_id=request.root_run_id,
            run_id=child_id,
            model_id=self._preferred_model,
            delegation_task_id=task.task_id,
            origin=RunOrigin(RunOriginKind.DELEGATION, request.source_tool_call_id or request.input_message.message_id),
        )
        try:
            await self._require_coordinator()._prepare_child_run_locked(child_request)
        except Exception as error:
            child = await self._run_repository.find_run(child_id)
            if child is None:
                await self._dispatcher.fail_v2_preparation(task.task_id, child_id, str(error))
                raise
            await self._verify_child_fact(child, parent, request, child_id, child_scope, task.task_id, request.root_run_id)
            complete = await self._require_coordinator().is_prepared(child_id)
            try:
                await self._require_coordinator()._prepare_child_run_locked(child_request)
            except ValueError:
                complete = False
                child = await self._run_repository.find_run(child_id)
                if child is None:
                    raise
                await self._verify_child_fact(child, parent, request, child_id, child_scope, task.task_id, request.root_run_id)
                if not isinstance(child.state.mode, Created) or child.state.is_ended():
                    raise
            if not complete:
                # 补齐持久事实仅为安全收尾；首次准备已失败，不能把补偿重试当作启动授权。
                coordinator = self._require_coordinator()
                await coordinator.cancel(child_id, "委派子运行准备不完整", origin=CancellationOrigin.PARENT)
                await coordinator.wait_terminal(child_id)
                child = await self._run_repository.find_run(child_id)
                if child is None:
                    raise ValueError("取消不完整委派子运行后记录不存在")
            await self._restore_projection(child)
        return DelegationSubmission(child_id, task.task_id)

    async def _verify_child_fact(self, child, parent, request, child_id, child_scope, task_id, root_run_id) -> None:
        messages = await self._run_repository.load_messages(child.scope, child.run_id)
        initial = next((message for message in messages if message.message_id == child.input_message_id), None)
        if ((child.run_id, child.scope, child.parent_run_id, child.root_run_id, child.agent_id,
             child.delegation_task_id) != (child_id, child_scope, parent.run_id, root_run_id,
                                            request.target_agent_id, task_id)
                or initial is None
                or (initial.role, initial.content) != (request.input_message.role, request.input_message.content)):
            raise ValueError("持久子运行与稳定委派契约冲突")

    async def start(self, child_run_id: str) -> None:
        self._require_coordinator().schedule_prepared(child_run_id)

    async def resume(self, child_run_id: str) -> None:
        child = await self._run_repository.find_run(child_run_id)
        if child is None:
            raise ValueError("待恢复委派子运行不存在")
        await self._restore_projection(child)
        coordinator = self._require_coordinator()
        if child.state.is_ended():
            return
        parent = await self._run_repository.find_run(child.parent_run_id) if child.parent_run_id else None
        if parent is not None and await self._run_repository.load_cancellation(parent.scope, parent.run_id) is not None:
            await coordinator.cancel(child.run_id, "父运行已请求停止", origin=CancellationOrigin.PARENT)
            return
        if await self._run_repository.load_cancellation(child.scope, child.run_id) is not None:
            await coordinator.cancel(child.run_id, "恢复发现子运行已有取消请求", origin=CancellationOrigin.PARENT)
            return
        if isinstance(child.state.mode, Created):
            coordinator.schedule_prepared(child_run_id)
        elif isinstance(child.state.mode, Running):
            coordinator.schedule_resume(child_run_id)
        elif isinstance(child.state.mode, Suspended):
            return

    async def result(self, child_run_id: str) -> DelegationResult | None:
        run = await self._run_repository.find_run(child_run_id)
        if run is None:
            return None
        await self._restore_projection(run)
        if (await self._run_repository.has_pending_cancellation_commit(run.scope, run.run_id)
                or await self._run_repository.has_pending_success_commit(run.scope, run.run_id)
                or not run.state.is_ended()):
            return None
        messages = await self._run_repository.load_messages(run.scope, run.run_id)
        final = next((message for message in messages if message.message_id == run.final_message_id), None)
        output = final.content if final else ""
        if run.delegation_task_id:
            await self._dispatcher.settle_v2_delegation(run.delegation_task_id, run.run_id, run.state.mode.outcome,
                output or (run.error.message if run.error else "委派运行已结束"))
        return DelegationResult(run.run_id, run.state.mode.outcome, output, run.error)

    async def wait_terminal(self, child_run_id: str) -> DelegationResult:
        await self._require_coordinator().wait_terminal(child_run_id)
        result = await self.result(child_run_id)
        if result is None:
            raise RuntimeError("等待完成后未读取到已提交子终态")
        return result

    async def cancel(self, child_run_id: str, reason: str, parent_request_id: str | None) -> CancellationReceipt:
        return await self._require_coordinator().cancel(child_run_id, reason, origin=CancellationOrigin.PARENT,
                                                        parent_request_id=parent_request_id)

    async def _restore_projection(self, run: AgentRun) -> None:
        if not run.delegation_task_id:
            return
        parent = await self._run_repository.find_run(run.parent_run_id) if run.parent_run_id else None
        if parent is None:
            raise ValueError("委派子运行缺少持久父运行")
        messages = await self._run_repository.load_messages(run.scope, run.run_id)
        initial = next((message for message in messages if message.message_id == run.input_message_id and message.role is MessageRole.USER), None)
        if initial is None:
            raise ValueError("委派子运行缺少持久输入")
        await self._dispatcher.restore_v2_delegation(
            run.delegation_task_id, parent.agent_id, parent.scope, parent.projection_session_id,
            run.agent_id, run.scope, run.projection_session_id, initial.content,
        )

    def _require_coordinator(self) -> DelegationSubmissionPort:
        if self._coordinator is None:
            raise RuntimeError("委派端口未绑定协调器")
        return self._coordinator
