"""Runtime v2 的组合根，只在此处组装基础设施适配器。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from ..shared_memory.use import MemoryUse

from ..agent.identity import AgentIdentity
from ..config.settings import Config, RouterConfig, load_router_config
from ..context.ports import KnowledgeSearchPort
from ..context import (
    ContextDependencies,
    build_context_provider,
    build_context_plan_from_registry,
)
from ..runtime.adapters import (
    AgentPolicyResolver,
    ApprovalRepositoryAdapter,
    CheckpointRepositoryAdapter,
    RunRepositoryAdapter,
    TiktokenTokenCounter,
    LLMContextCompactor,
    LLMProxyAdapter,
    SessionConversationProjector,
    ToolExecutorAdapter,
)
from ..runtime.application.approval_service import ApprovalService
from ..runtime.application.cancellation_service import CancellationService
from ..runtime.application.engine import RuntimeEngine
from ..runtime.application.tool_recovery import ToolRecoveryService
from ..runtime.application.tool_correction import ConsecutiveFailurePolicy
from ..runtime.application.run_change_notifier import RunChangeNotifier
from ..runtime.application.run_watch_service import RunWatchService
from ..runtime.application.run_coordinator import RunCoordinator
from ..runtime.application.ports import ContextPort
from ..session.session import SessionManager
from ..llm.proxy import LLMProxy
from ..tools.executor import ToolExecutor
from ..tools.sandbox.service import SandboxService
from ..skills.registry import SkillRegistry
from ..orchestration.registry import AgentRegistry
from ..orchestration.dispatcher import AgentDispatcher
from ..orchestration.message_broker import TaskMessageBroker
from ..orchestration.runtime_delegation_adapter import RuntimeDelegationAdapter


@dataclass(frozen=True)
class RuntimeServices:
    """Host 私有的 Runtime 装配服务，仅暴露 Runtime 装配与恢复所需依赖。

    工具、MCP、Skills、记忆等展示资源不再经此传递，改由 ApplicationHost 统一持有。
    """

    engine: RuntimeEngine
    context_port: ContextPort
    coordinator: RunCoordinator
    run_repository: RunRepositoryAdapter
    """启动阶段用于补偿未决成功提交的本地运行仓储。"""
    approval_repository: ApprovalRepositoryAdapter
    """应用级 Session 删除协调流程按 Session 清理审批记录所需。"""
    agent_registry: AgentRegistry
    """所有可用 Identity 的目录，供 SessionInteractionService 路由与校验。"""
    run_watch_service: RunWatchService | None = None
    cancellation_service: CancellationService | None = None
    tool_recovery: ToolRecoveryService | None = None
    checkpoint_repository: CheckpointRepositoryAdapter | None = None


def build_runtime_services(
    *,
    config: Config,
    project_root: Path,
    identity: AgentIdentity,
    llm_proxy: LLMProxy,
    tool_executor: ToolExecutor,
    session_manager: SessionManager,
    skill_registry: SkillRegistry | None,
    agent_registry: AgentRegistry,
    preferred_model: str,
    router_config: RouterConfig | None = None,
    knowledge_base: KnowledgeSearchPort | None = None,
    memory_use: MemoryUse | None = None,
    sandbox: SandboxService | None = None,
) -> RuntimeServices:
    """按 Port 边界装配 RuntimeEngine 与 RunCoordinator。"""
    if tool_executor is None:
        raise RuntimeError("Runtime v2 普通入口需要 ToolExecutor")
    storage_root: Path = _storage_root(project_root, config.runtime.directory)
    approval_repository: ApprovalRepositoryAdapter = ApprovalRepositoryAdapter(storage_root)
    run_repository: RunRepositoryAdapter = RunRepositoryAdapter(
        storage_root,
        SessionConversationProjector(session_manager),
        approval_repository=approval_repository,
    )
    if sandbox is not None:
        sandbox.run_repository = run_repository
    tool_port = ToolExecutorAdapter(tool_executor, agent_registry=agent_registry, run_repository=run_repository)
    context_port = build_context_provider(ContextDependencies(
        skill_registry=skill_registry,
        knowledge_base=knowledge_base,
        memory_use=memory_use,
        memory_requires_approval=memory_use is not None and tool_executor.requires_approval("builtin.memory.lookup"),
        agent_registry=agent_registry,
        plan_configuration=build_context_plan_from_registry(agent_registry),
        granted_tool_names=tool_executor.granted_tool_names,
        hidden_tool_calls=tool_port.hidden_tool_calls,
    ))
    dispatcher: AgentDispatcher = AgentDispatcher(TaskMessageBroker())
    delegation_port: RuntimeDelegationAdapter = RuntimeDelegationAdapter(
        agent_registry,
        dispatcher,
        preferred_model,
        run_repository=run_repository,
        shared_memory_config=config.shared_memory,
        granted_tool_names=tool_executor.granted_tool_names,
    )
    notifier = RunChangeNotifier()
    cancellation_service = CancellationService()
    checkpoint_repository = CheckpointRepositoryAdapter(storage_root)
    approval_service = ApprovalService(approval_repository)
    tool_recovery = ToolRecoveryService(run_repository, checkpoint_repository, approval_service)
    engine = RuntimeEngine(
        run_repository=run_repository,
        checkpoint_repository=checkpoint_repository,
        context_port=context_port,
        llm_port=LLMProxyAdapter(llm_proxy),
        tool_port=tool_port,
        release_run_tools=tool_executor.browser_sessions.release if tool_executor.browser_sessions else None,
        confirm_run_tools=tool_executor.browser_sessions.confirm_cleanup if tool_executor.browser_sessions else None,
        policy_port=AgentPolicyResolver(
            identity,
            config,
            tool_executor,
            project_root,
            agent_registry,
            router_config if router_config is not None else load_router_config(project_root / "model_router_config.yaml"),
            run_repository=run_repository,
        ),
        approval_service=approval_service,
        cancellation_service=cancellation_service,
        run_change_notifier=notifier,
        delegation_port=delegation_port,
        token_counter=TiktokenTokenCounter(),
        history_compactor=LLMContextCompactor(llm_proxy),
        tool_recovery=tool_recovery,
        repeat_policy=ConsecutiveFailurePolicy(),
        release_sandbox=sandbox.release if sandbox is not None else None,
        confirm_sandbox=sandbox.confirm_cleanup if sandbox is not None else None,
        sandbox_commit_guard=sandbox.commit_guard if sandbox is not None else None,
        background_guard=tool_executor.background_service.release_guard if tool_executor.background_service else None,
        recovered_sandboxes=frozenset(sandbox.recovered) if sandbox is not None else frozenset(),
    )
    coordinator: RunCoordinator = RunCoordinator(engine, run_change_notifier=notifier)
    watch_service = RunWatchService(run_repository, cancellation_service, notifier, uuid4().hex,
                                    inspect_approval=coordinator.inspect_approval)
    delegation_port.bind_coordinator(coordinator)
    return RuntimeServices(
        engine=engine,
        context_port=context_port,
        coordinator=coordinator,
        run_repository=run_repository,
        approval_repository=approval_repository,
        agent_registry=agent_registry,
        run_watch_service=watch_service,
        cancellation_service=cancellation_service,
        tool_recovery=tool_recovery,
        checkpoint_repository=checkpoint_repository,
    )


def _storage_root(project_root: Path, configured_directory: str) -> Path:
    """将 Session 存储目录解析为与 SessionManager 相同的绝对根目录。"""
    directory = Path(configured_directory)
    return directory if directory.is_absolute() else project_root / directory
