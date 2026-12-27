"""ApplicationHost —— 唯一公开组合根与资源生命周期宿主（阶段 2）。

负责读取配置、加载全部 Identity、按关键/可降级策略创建基础设施、装配 Runtime、
执行启动恢复，并在 ``shutdown()`` 中按依赖逆序关闭资源。Host 不承载对话业务规则、
渲染逻辑或 Runtime 状态机；``runtime_factory`` 与 ``_host_components`` 作为其私有
装配实现（总体设计 §4.1、§5.3）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from contextlib import AsyncExitStack
from dataclasses import replace
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Callable

from ..common.logging_setup import configure_logging
from ..runtime.adapters._file_support import migration_ready

from ._host_components import (
    CRITICAL,
    _build_http_client,
    _build_llm,
    _create_llm,
    _build_mcp,
    _build_knowledge,
    _build_skills,
    _build_tools,
    _init_async,
    _init_sync,
)
from .runtime_factory import RuntimeServices, build_runtime_services, _storage_root
from .storage_lock import acquire_storage
from ..runtime.adapters import RunRepositoryAdapter
from ..runtime.application.dto import ToolDefinition
from ..runtime.application.sandbox import SANDBOX_TOOLS
from ..tools.file_access_guard import FileAccessGuard
from ..tools.sandbox.service import SandboxService
from ..runtime.domain.scope import RunProfile
from ..runtime.domain.context import ContextOwner
from ..context.plan_resolver import build_context_plan_from_registry
from ..assistant.history.context import AssistantHistoryContext
from ..assistant.history.organizer import AssistantHistoryOrganizer
from ..assistant.history.repository import SqliteAssistantHistoryRepository
from ..assistant.history.service import AssistantHistoryService
from ..tools.assistant_history_tools import ASSISTANT_HISTORY_TOOL_NAMES
from ..tools.discovery import DISCOVERY_TOOL_NAMES
from ..assistant.history.work_refs import AssistantHistoryWorkRefs
from ..assistant.history.release import preflight_history_upgrade
from .session_interaction import SessionInteractionService
from ..eval.draft_service import EvalCaseDraftService
from ..eval.playback import PlaybackRunner
from ..eval.reexecution import ReexecutionRunner
from ..orchestration.registry import AgentRegistry
from ..session.session import SessionManager
from ..trace.service import TraceService
from ..personal_tasks.service import PersonalTaskService
from ..personal_tasks.repository import PersonalTaskStorageError
from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from ..personal_tasks.reminder_service import ReminderService
from ..personal_tasks.notification_service import NotificationService
from ..personal_tasks.followup_repository import SqliteFollowupRepository
from ..personal_tasks.followup_service import FollowupService
from ..personal_tasks.native_notification_dispatcher import NativeNotificationDispatcher
from ..scheduler.reminder_scheduler import ReminderScheduler
from ..operations.admission import admit, while_locked
from ..operations.inventory import Installation, checked_database
from ..operations.restore import verify_index_route
from ..operations.service import Operations, dependency_health, open_usage
from ..operations.signals import Phase, Signals
from ..operations.usage import UsageLedger
from ..operations.usage_context import usage_suspended
from ..llm.proxy import LLMProxy
from ..agent.identity import AgentIdentity, load_agent_config
from ..background.coordinator import BackgroundCoordinator
from ..background.runtime_adapter import BackgroundRuntimeAdapter
from ..background.artifacts import BackgroundArtifactService
import yaml

if TYPE_CHECKING:
    from ..background.service import BackgroundService
    from ..assistant.followup_coordinator import FollowupCoordinator
    from ..assistant.followup_ports import NativeNotificationPort
    from dotclaw.channel.base import Channel
    from dotclaw.assistant.entry_service import AssistantEntryService
    from dotclaw.assistant.service import AssistantService
    from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository
    from dotclaw.awareness.reports import ReportService
    from dotclaw.connectors.manager import ConnectorManager
    from dotclaw.awareness.work_service import WorkService
    from dotclaw.config.settings import Config, RouterConfig
    from dotclaw.context.ports import ContextPort
    from dotclaw.mcp.provider import MCPToolProvider
    from dotclaw.memory.manager import KnowledgeBase
    from dotclaw.shared_memory.port import SharedMemoryPort
    from dotclaw.shared_memory.use import MemoryUse
    from dotclaw.shared_memory.dispatch import MemoryDispatch
    from dotclaw.skills.registry import SkillRegistry
    from dotclaw.tools.executor import ToolExecutor

logger = logging.getLogger("dotclaw.bootstrap.host")

AGENT_CONFIG_DIRNAME = ".dotclaw/agentConfig"


class ApplicationHost:
    """唯一公开启动对象：创建并持有全部应用级资源，统一生命周期。"""

    def __init__(
        self, config: Config, project_root: Path, channel: "Channel | None" = None, *,
        router_config: RouterConfig | None = None, desktop_activation: bool = False,
    ) -> None:
        """绑定配置与项目根；实际资源在 ``initialize()`` 中装配。"""
        self._config: Config = config
        self._project_root: Path = project_root
        self.operations: Operations | None = None
        self._usage: UsageLedger | None = None
        self._signals: Signals
        self._channel: Channel | None = channel
        self._router_config = router_config
        self._desktop_activation = desktop_activation
        self._storage_lock: BinaryIO | None = None

        # 运行期资源（由 initialize 填充）
        self._llm_proxy: LLMProxy | None = None
        self._session_manager: SessionManager | None = None
        self._agent_registry: AgentRegistry | None = None
        self._tool_executor: ToolExecutor | None = None
        self._sandbox = SandboxService(
            _storage_root(project_root, config.runtime.directory) / "sandbox", config.tools.sandbox, FileAccessGuard(),
        )
        self._mcp_provider: MCPToolProvider | None = None
        self.connectors: ConnectorManager | None = None
        self._skill_registry: SkillRegistry | None = None
        self._knowledge_base: KnowledgeBase | None = None
        self._shared_memory: SharedMemoryPort | None = None
        self._memory_dispatch: MemoryDispatch | None = None
        self._context_port: ContextPort | None = None
        self._runtime_services: RuntimeServices | None = None
        self._session_interaction: SessionInteractionService | None = None
        self._eval_draft_service: EvalCaseDraftService | None = None
        self._trace_service: TraceService | None = None
        self._personal_task_service: PersonalTaskService | None = None
        self._reminder_service: ReminderService | None = None
        self._notification_service: NotificationService | None = None
        self._followup_service: FollowupService | None = None
        self._followup_coordinator: FollowupCoordinator | None = None
        self._native_dispatcher: NativeNotificationDispatcher | None = None
        self._native_delivery: NativeNotificationPort | None = None
        self._reminder_scheduler: ReminderScheduler | None = None
        self._background_coordinator: BackgroundCoordinator | None = None
        self._background_artifact_service: BackgroundArtifactService | None = None
        self._http_client: "HttpClient | None" = None
        self._assistant_repository: SqliteAssistantRepository | None = None
        self._report_service: ReportService | None = None
        self._work_service: WorkService | None = None
        self._assistant_service: AssistantService | None = None
        self._assistant_entry_service: AssistantEntryService | None = None
        self._assistant_history_service: AssistantHistoryService | None = None
        self._assistant_history_organizer: AssistantHistoryOrganizer | None = None
        self._assistant_tick_task: asyncio.Task[None] | None = None
        self._assistant_history_tick_task: asyncio.Task[None] | None = None

    # ── 构建 ──

    @classmethod
    async def build(cls, channel: "Channel | None" = None) -> "ApplicationHost":
        """读取配置与项目根，装配全部资源并返回就绪的 Host。

        ``initialize()`` 中途失败时，先幂等 ``shutdown()`` 回收已创建的 MCP/Context
        等部分资源，再向上抛出异常，避免半初始化资源泄漏（总体设计 §5.3）。
        """
        from dotclaw.config import _find_project_root, get_config

        config = get_config()
        project_root = _find_project_root()
        host = cls(config, project_root, channel=channel)
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(host.shutdown)
            await host.initialize()
            cleanup.pop_all()
        return host

    async def _connect_shared_memory(self) -> MemoryUse:
        """缺令牌或离线时保留独立业务，客户端负责后续连接状态。"""
        from ..shared_memory.hub import HubClient
        from ..shared_memory.port import HubError
        from ..shared_memory.use import MemoryUse

        settings = self._config.shared_memory
        token = os.environ.get(settings.token_env, "")
        self._shared_memory = HubClient(settings, token=token)
        try:
            await self._shared_memory.connect()
        except HubError as error:
            logger.warning("共享记忆连接失败：%s", error.code)
        secrets = {token, *(provider.api_key for provider in self.router_config.providers.values()),
                   *(client.api_key for client in self._config.llm.clients.values())}
        # 工具先注册，运行仓储在同一宿主稍后完成装配。
        return MemoryUse(self._shared_memory, settings, lambda: self._runtime_services.run_repository,
                         secrets=tuple(filter(None, secrets)))

    async def initialize(self, *, prepare_storage: Callable[[], None] | None = None) -> None:
        """按关键/可降级策略装配全部基础设施与 Runtime（总体设计 §5.3）。"""

        config = self._config
        root = self._project_root
        installation = Installation.from_config(config, root, binding="desktop" if self._desktop_activation else "")
        task_path = installation.database
        self._storage_lock = acquire_storage(checked_database(task_path))
        admission = await while_locked(admit, task_path, self._storage_lock, installation, prepare_storage)
        configure_logging(config.debug.level, config.debug.log_file, root)
        # 即使本次关闭所有工具，旧容器和文件仍由宿主负责回收。
        await self._sandbox.recover()

        # ── 关键组件 ──
        self._llm_proxy = _create_llm(self._router_config) if self._router_config else _build_llm(config, root)
        pending_index = verify_index_route(installation, self._storage_lock, self._llm_proxy.models_for_purpose)
        session_root = installation.sessions
        runtime_root = installation.runtime
        self._session_manager = SessionManager(session_root)
        if not migration_ready(session_root, runtime_root, original=(session_root, runtime_root)):
            raise RuntimeError(
                "旧 Session 根仍含运行目录，且缺少匹配的 Runtime 迁移完成记录；请先停用应用并运行 "
                ".venv\\Scripts\\python.exe -m dotclaw.runtime.migrate_storage --config config.yaml --check，核对后再运行 --apply。"
            )
        # 迁移/会话补写之前，只读核对旧前台已收尾；不能在升级后才发现仍有活动工作。
        await preflight_history_upgrade(task_path, RunRepositoryAdapter(runtime_root))
        chat_models = self._llm_proxy.models_for_purpose("chat")
        if not chat_models:
            raise RuntimeError("chat 用途没有 active 模型")
        preferred_model = chat_models[0]

        from ..assistant.context import AssistantContextReader
        from ..assistant.entry_service import AssistantEntryService
        from ..assistant.service import (
            ASSISTANT_AGENT_ID,
            ASSISTANT_TOOL_OPERATIONS,
            AssistantService,
        )
        from ..assistant.sqlite_repository import SqliteAssistantRepository

        assistant_config_path = root / AGENT_CONFIG_DIRNAME / f"{ASSISTANT_AGENT_ID}.yaml"
        if not assistant_config_path.is_file():
            raise FileNotFoundError(f"固定助理 Identity 配置缺失: {assistant_config_path}")
        self._agent_registry = AgentRegistry()
        self._agent_registry.load_all(root / AGENT_CONFIG_DIRNAME)
        assistant_identity = self._agent_registry.get(ASSISTANT_AGENT_ID)
        if assistant_identity is None:
            raise RuntimeError(f"固定助理 Identity 配置无效或身份标识不匹配: {assistant_config_path}")
        default_identity = self._resolve_default_agent_id()
        migrated_sessions = await self._session_manager.bind_missing_models(preferred_model)
        if migrated_sessions:
            logger.info("已为 %d 个旧 Session 补齐模型绑定: %s", migrated_sessions, preferred_model)

        task_timezone = ZoneInfo(config.personal_tasks.timezone)
        task_repository = SqlitePersonalTaskRepository(task_path, task_timezone)
        await task_repository.initialize(admission=admission)
        if not usage_suspended.get():
            self._usage = await while_locked(open_usage, installation)
            if isinstance(self._llm_proxy, LLMProxy):
                self._llm_proxy.bind_usage(self._usage)
        from ..background.service import BackgroundService
        from ..background.sqlite_repository import SqliteBackgroundRepository
        background_repository = SqliteBackgroundRepository(task_repository)

        policy_root = Path(config.tools.policy.workspace_root).expanduser()
        if not policy_root.is_absolute():
            policy_root = root / policy_root
        background_root = Path(config.background.workspace_root).expanduser()
        if not background_root.is_absolute():
            background_root = root / background_root
        policy_root = policy_root.resolve()
        background_root = background_root.resolve()
        if not background_root.is_relative_to(policy_root):
            raise ValueError("background.workspace_root 必须位于 tools.policy.workspace_root 内")
        background_service = BackgroundService(
            background_repository,
            workspace_root=background_root,
            enabled=config.background.enabled,
        )
        self._background_service = background_service
        background_artifact_service = BackgroundArtifactService(background_repository, background_root)
        self._background_artifact_service = background_artifact_service
        self._personal_task_service = PersonalTaskService(task_repository, timezone=task_timezone)
        self._reminder_service = ReminderService(task_repository, timezone=task_timezone)
        native_enabled = config.personal_tasks.native_notifications_enabled
        followup_enabled = config.personal_tasks.followup_enabled
        web_origin = config.personal_tasks.web_origin
        self._notification_service = NotificationService(task_repository, native_enabled=native_enabled)
        assistant_repository = SqliteAssistantRepository(task_path)
        self._assistant_repository = assistant_repository
        assistant_service = AssistantService(
            task_path,
            timezone=task_timezone,
            repository=assistant_repository,
        )
        self._assistant_service = assistant_service
        history_repository = SqliteAssistantHistoryRepository(task_path)
        shared = config.shared_memory
        history_service = AssistantHistoryService(history_repository, llm=self._llm_proxy,
            embedding_dimensions=config.knowledge.embedding_dimensions,
            tokenizer_encoding=self.router_config.models[preferred_model].tokenizer_encoding)
        self._assistant_history_service = history_service

        # ── 可降级组件 ──
        self._skill_registry = _init_sync("技能", lambda: _build_skills(config, root))
        # 工具缺失将明确终止启动（ToolExecutor 是 Runtime 必要依赖）。
        # 受控 HTTP 客户端作为共享只读依赖随工具一同装配（网络工具关闭时亦可降级）。
        memory_use = await self._connect_shared_memory() if shared is not None else None
        self._http_client = _build_http_client()
        self._tool_executor = _init_sync(
            "工具",
            lambda: _build_tools(
                config,
                self._skill_registry,
                http_client=self._http_client,
                assistant_service=assistant_service,
                assistant_history_service=history_service,
                memory_use=memory_use,
                background_service=background_service,
                background_artifact_service=self._background_artifact_service,
                workspace_root=policy_root,
                private_directories=(runtime_root, session_root),
                task_database=task_path.resolve(),
                sandbox=self._sandbox,
            ),
            on_fail=CRITICAL,
        )
        assistant_service.calendar_tools.executor = self._tool_executor
        assistant_tool_names = {
            name for name in self._tool_executor.registry.all_names()
            if name.startswith("builtin.assistant.")
        }
        expected = set(ASSISTANT_TOOL_OPERATIONS) | ASSISTANT_HISTORY_TOOL_NAMES
        if assistant_tool_names != expected - set(config.tools.disabled_tools):
            raise RuntimeError(f"固定助理工具注册不完整: {assistant_config_path}")
        background_identity_path = root / AGENT_CONFIG_DIRNAME / "background-default.yaml"
        if background_identity_path.exists():
            try:
                raw_background_identity = yaml.safe_load(background_identity_path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError) as error:
                raise RuntimeError(f"后台默认 Identity 配置无效: {background_identity_path}") from error
            if (not isinstance(raw_background_identity, dict)
                    or raw_background_identity.get("agent_id") != "background-default"
                    or ("context_slot_ids" in raw_background_identity and (
                        not isinstance(raw_background_identity["context_slot_ids"], list)
                        or not all(isinstance(name, str) and name for name in raw_background_identity["context_slot_ids"])
                    ))
                    or ("max_loop_steps" in raw_background_identity and (
                        type(raw_background_identity["max_loop_steps"]) is not int or raw_background_identity["max_loop_steps"] < 1
                    ))
                    or ("tool_repeat_failure_limit" in raw_background_identity and (
                        type(raw_background_identity["tool_repeat_failure_limit"]) is not int or raw_background_identity["tool_repeat_failure_limit"] < 1
                    ))
                    or any(key in raw_background_identity and not isinstance(raw_background_identity[key], str)
                           for key in ("agent_name", "workspace", "agent_prompt", "description"))
                    or any(key in raw_background_identity and (
                        not isinstance(raw_background_identity[key], list)
                        or not all(isinstance(name, str) and name for name in raw_background_identity[key])
                    ) for key in ("tags", "capabilities", "input_modes", "output_modes"))):
                raise RuntimeError(f"后台默认 Identity 配置字段无效: {background_identity_path}")
            background_identity = load_agent_config(path=background_identity_path)
            if background_identity.agent_id != "background-default":
                raise RuntimeError(f"后台默认 Identity 标识不匹配: {background_identity_path}")
            if "max_loop_steps" not in raw_background_identity:
                background_identity = replace(background_identity, max_loop_steps=20)
        else:
            names = set(self._tool_executor.registry.all_names())
            default_tools = (
                "builtin.tools.discover", "builtin.tools.load",
                "builtin.files.read_text", "builtin.background.save_artifact", "builtin.memory.lookup",
            )
            background_identity = AgentIdentity(
                agent_id="background-default",
                agent_name="后台执行",
                default_tools=[name for name in default_tools if name in names],
                agent_prompt="你负责执行已授权的后台委托。只使用本次任务提供的输入和已授权工具。档案只作背景，需要新线索时可按授权补查。",
                max_loop_steps=20,
                context_slot_ids=("identity", "tools"),
            )
            self._agent_registry.register(background_identity)
        background_model = config.background.model_id or preferred_model
        if background_model not in chat_models:
            raise RuntimeError(f"background.model_id 不属于 active chat 模型: {background_model}")
        self._knowledge_base = _build_knowledge(config, self._llm_proxy, root)

        # MCP 复用 tool_executor 的 registry / policy_engine / capability_broker。
        # 启动就绪语义：直接 await 首次发现完成（provider.start() 内部可并行发现各
        # server，失败 server 降级为 failed_servers），保证首个 Run 不遗漏 MCP 工具；
        # MCP 为可降级依赖，整体发现异常由 ``_init_async`` 降级为 None。
        self._mcp_provider = await _init_async(
            "MCP", _build_mcp(config, self._tool_executor)
        ) or None
        from ..awareness.collector import Collector
        from ..awareness.reader import AwarenessReader
        from ..awareness.sources import SourceService
        from ..awareness.review_store import ReviewStore
        from ..awareness.reports import ReportService
        from ..awareness.work_service import WorkService
        from ..tools.awareness_tools import register_awareness_tools

        # CRITICAL 工具组件构建失败已经中止启动。
        assert self._tool_executor is not None
        reader = AwarenessReader(config, self._tool_executor)
        self._report_service = ReportService(task_path, reader)
        task_repository.bind_visibility(self._report_service.visible)
        background_repository.bind_visibility(self._report_service.visible_for)
        history_service.source_visible = self._report_service.visible
        assistant_context_reader = AssistantContextReader(
            assistant_repository, timezone=task_timezone, scheduler_enabled=config.scheduler.enabled,
            notification_service=self._notification_service, reports=self._report_service,
        )
        collector = Collector(task_path, reader)
        review_store = ReviewStore(task_path, reader, collector, timezone=task_timezone)
        assistant_service.bind_review_store(review_store, self._report_service.visible_for)
        self._followup_service = FollowupService(
            SqliteFollowupRepository(task_path, review_store=review_store, visible=self._report_service.visible),
            timezone=task_timezone,
        )
        sources = SourceService(task_path, reader)
        self._work_service = WorkService(sources, self._report_service, review_store, collector)
        register_awareness_tools(self._tool_executor.registry, sources, set(config.tools.disabled_tools))
        from ..connectors.manager import ConnectorManager

        self.connectors = ConnectorManager(config, self._tool_executor, sources, collector)
        await self.connectors.start(root / "data" / "web-settings.json")
        registered = {*self._tool_executor.registry.all_names(), "delegate"}
        for role_name, role in config.rbac.roles.items():
            unknown = set(role.tools) - registered - set(config.tools.disabled_tools)
            if unknown:
                logger.warning("权限角色 %s 引用了未注册工具: %s", role_name, sorted(unknown))
        for identity in self._agent_registry.list_all():
            config.rbac.role_for(identity.agent_id)
            granted = set(self._tool_executor.granted_tool_names(identity.agent_id))
            excluded = set(identity.default_tools) - granted
            if excluded:
                logger.warning("身份 %s 的未授权或不可用常驻工具已排除: %s", identity.agent_id, sorted(excluded))
            if excluded.intersection(DISCOVERY_TOOL_NAMES) and granted.difference(identity.default_tools):
                logger.warning(
                    "身份 %s 缺少按需加载入口，部分已授权工具将不可见。请为该角色显式授权 "
                    "builtin.tools.discover 和 builtin.tools.load，或将需要的原工具保留为常驻项。",
                    identity.agent_id,
                )
        background_grants = self._tool_executor.granted_tool_names(background_identity.agent_id)
        for name in background_grants:
            if name == "delegate":
                continue
            handler = self._tool_executor.registry.get(name)
            if handler is None:
                raise RuntimeError(f"后台默认 Identity 引用了未注册工具: {name}")
            if name.startswith(("builtin.assistant.", "builtin.awareness.", "builtin.process.", "builtin.system.", "builtin.background.jobs.", "builtin.background.executions.")):
                raise RuntimeError(f"后台默认 Identity 不允许该工具: {name}")
            if handler.definition().side_effect.value != "none" and name not in {
                "builtin.files.write_text", "builtin.background.save_artifact", "builtin.files.edit",
                "builtin.files.make_directory", "builtin.files.copy", "builtin.files.move",
                "builtin.files.delete", "builtin.web.download",
                *SANDBOX_TOOLS,
            }:
                raise RuntimeError(f"后台默认 Identity 只能附加允许的写工具或只读工具: {name}")

        # ── 装配 Runtime（Host 私有组装函数）──
        # 文本流端口不再在构造期绑定到 LLMProxyAdapter；改为 CLI 每次消息构造
        # 本次的 ChannelLLMOutputAdapter 并作为运行级参数透传（总体设计 §4.4/§6）。
        self._runtime_services = build_runtime_services(
            config=config,
            project_root=root,
            identity=default_identity,
            llm_proxy=self._llm_proxy,
            tool_executor=self._tool_executor,
            session_manager=self._session_manager,
            skill_registry=self._skill_registry,
            knowledge_base=self._knowledge_base,
            memory_use=memory_use,
            agent_registry=self._agent_registry,
            preferred_model=preferred_model,
            sandbox=self._sandbox,
            router_config=self.router_config,
        )
        if self._runtime_services.cancellation_service is None or self._runtime_services.tool_recovery is None:
            raise RuntimeError("Runtime 后台恢复依赖未装配")
        self._background_coordinator = BackgroundCoordinator(
            background_repository,
            background_service,
            BackgroundRuntimeAdapter(
                run_repository=self._runtime_services.run_repository,
                checkpoint_repository=self._runtime_services.checkpoint_repository,
                approval_repository=self._runtime_services.approval_repository,
                coordinator=self._runtime_services.coordinator,
                cancellation_service=self._runtime_services.cancellation_service,
                tool_recovery=self._runtime_services.tool_recovery,
                agent_registry=self._agent_registry,
                background_identity=background_identity,
                granted_tool_names=self._tool_executor.granted_tool_names,
                shared_memory_config=shared,
                model_id=background_model,
                workspace_root=background_root,
            ),
            artifact_service=background_artifact_service,
            max_concurrent=config.background.max_concurrent,
            max_run_seconds=config.background.max_run_seconds,
            enabled=config.background.enabled,
        )
        assistant_service.bind_run_repository(self._runtime_services.run_repository)
        history_service.bind_run_repository(self._runtime_services.run_repository)
        # Host 启动时补偿未决成功提交（总体设计 §5.3）。
        await self._runtime_services.run_repository.recover_pending_success_commits()
        await self._runtime_services.run_repository.recover_pending_cancellation_commits()
        if memory_use:
            from ..shared_memory.dispatch import MemoryDispatch

            runs = self._runtime_services.run_repository
            dispatch = MemoryDispatch(memory_use, runs, self._runtime_services.coordinator,
                                      self._session_manager, history_repository, self._tool_executor)
            self._memory_dispatch = dispatch
            self._shared_memory.on_reconnected = dispatch.connected
            runs.on_ended = lambda run: dispatch.wake(run) if run.projection_session_id else None
            ended = []
            await self._runtime_services.coordinator.recover_cancellations(ended=ended)
        else:
            await self._runtime_services.coordinator.recover_cancellations()
        await assistant_service.reconcile_controls("personal")
        self._context_port = self._runtime_services.context_port

        # ── 交互入口 ──
        self._session_interaction = SessionInteractionService(
            session_manager=self._session_manager,
            agent_registry=self._agent_registry,
            coordinator=self._runtime_services.coordinator,
            default_agent_id=default_identity.agent_id,
            run_repository=self._runtime_services.run_repository,
            approval_repository=self._runtime_services.approval_repository,
            context_port=self._context_port,
            preferred_model=preferred_model,
            chat_models=chat_models,
            run_watch_service=self._runtime_services.run_watch_service,
            system_prompt=config.agent.system_prompt,
            shared_memory_config=shared,
            memory_redactions=memory_use.redactions if memory_use else None,
        )
        def assistant_default_tools() -> tuple[ToolDefinition, ...]:
            """首轮仅为当前获准的常驻工具预留预算，加载后的定义由运行上下文计费。"""
            if "tools" not in assistant_slots:
                return ()
            allowed = set(assistant_identity.default_tools) & set(self._tool_executor.granted_tool_names(assistant_identity.agent_id))
            allowed.discard("builtin.background.save_artifact")
            return tuple(ToolDefinition(item.name, item.description, item.parameters)
                         for item in self._tool_executor.snapshot_definitions() if item.name in allowed)

        def assistant_model_settings(model_id: str) -> tuple[str, int]:
            model = self.router_config.models[model_id]
            return model.tokenizer_encoding, model.context_window

        assistant_plan = build_context_plan_from_registry(self._agent_registry)
        assistant_slots = tuple(dict.fromkeys(
            slot for owner, key in ((ContextOwner.AGENT, assistant_identity.agent_id),
                                   (ContextOwner.GLOBAL, "global"),
                                   (ContextOwner.SCOPE, "pending-scope"),
                                   (ContextOwner.RUN, "pending-run"))
            for slot in assistant_plan.enabled_slot_ids(owner, key)
        ))

        self._assistant_entry_service = AssistantEntryService(
            history_repository=history_repository,
            shared_memory_config=shared,
            memory_redactions=memory_use.redactions if memory_use else None,
            on_projected=(lambda run: dispatch.wake(run)) if memory_use else None,
            coordinator=self._runtime_services.coordinator,
            run_repository=self._runtime_services.run_repository,
            assistant_service=assistant_service,
            history_context=AssistantHistoryContext(history_repository),
            context_reader=assistant_context_reader,
            work_refs=AssistantHistoryWorkRefs(assistant_repository, self._runtime_services.run_repository, background_repository),
            notification_service=self._notification_service,
            agent_id=assistant_identity.agent_id,
            profile=RunProfile(assistant_slots,
                               assistant_identity.resolve_system_prompt() or config.agent.system_prompt,
                               assistant_identity.max_loop_steps, True),
            model_ids=chat_models, preferred_model=preferred_model,
            model_settings=assistant_model_settings, timezone=task_timezone, tools=assistant_default_tools,
        )
        await self._assistant_entry_service.recover()
        if memory_use:
            await dispatch.recover(ended)
        self._assistant_history_organizer = AssistantHistoryOrganizer(
            history_repository, history_service, coordinator=self._runtime_services.coordinator,
            run_repository=self._runtime_services.run_repository, agent_id=assistant_identity.agent_id,
            preferred_model=preferred_model, model_settings=assistant_model_settings,
            admission_lock=self._assistant_entry_service.admission_lock,
        )
        await self._assistant_history_organizer.recover()
        if pending_index is not None:
            pending_index.unlink()
        self._signals = Signals()
        self._assistant_tick_task = asyncio.create_task(self._run_assistant_ticks())
        self._assistant_history_tick_task = asyncio.create_task(self._run_assistant_history_ticks())
        # ── 评测 Draft 服务（PR5：TraceToEvalCaseDraft 与目录 Dataset）──
        # 兼容测试以 SimpleNamespace 注入配置的场景：缺省回退到默认 Dataset 目录。
        eval_cfg = getattr(config, "eval", None)
        dataset_directory = (
            eval_cfg.dataset_directory if eval_cfg is not None else "./data/datasets"
        )
        dataset_root = _storage_root(root, dataset_directory)
        self._eval_draft_service = EvalCaseDraftService(dataset_root)
        self._trace_service = TraceService(self._runtime_services.run_repository)

        from ..assistant.followup_coordinator import FollowupCoordinator
        from ..assistant.followup_runner import RuntimeFollowupRunner

        runner = RuntimeFollowupRunner(
            self._runtime_services.coordinator, self._followup_service, preferred_model, review_store=review_store,
            memory_use=lambda: memory_use if (
                "builtin.memory.lookup" in self._tool_executor.granted_tool_names(assistant_identity.agent_id)
                and not self._tool_executor.requires_approval("builtin.memory.lookup")
            ) else None,
        )
        # 是否判断事务进度由协调器独立控制，来源和独立关注仍由同一个驱动处理。
        self._followup_coordinator = FollowupCoordinator(
            self._followup_service, runner, review_store=review_store, task_enabled=followup_enabled,
            signals=self._signals,
        )
        if native_enabled:
            from ..channel.windows_notifications import WindowsNotificationDelivery

            try:
                self._native_delivery = await asyncio.to_thread(
                    WindowsNotificationDelivery, web_origin, desktop_activation=self._desktop_activation,
                )
            except ImportError as error:
                raise RuntimeError("Windows 原生通知已启用，但可选依赖未安装；请安装项目 windows 依赖或关闭该配置") from error
            self._native_dispatcher = NativeNotificationDispatcher(self._notification_service, self._native_delivery, web_origin)
        self._reminder_scheduler = ReminderScheduler(
            self._reminder_service,
            collector=collector,
            followup_coordinator=self._followup_coordinator,
            background_coordinator=self._background_coordinator,
            native_dispatcher=self._native_dispatcher,
            signals=self._signals,
        )

        if config.scheduler.enabled:
            await self._reminder_scheduler.start()

        if not usage_suspended.get():
            services = self._runtime_services
            self.operations = Operations(
                installation, config, self._report_service, services.run_repository, services.run_watch_service,
                self._trace_service, self._signals, self._usage, lambda key: services.cancellation_service.has_driver(key),
                self.connectors.binding_health,
                lambda: dependency_health(self._mcp_provider, self.connectors, self._shared_memory),
            )
            self.operations.start()
        logger.info("ApplicationHost 就绪：%d 个 Identity 已注册", len(self._agent_registry.list_all()))

    def _resolve_default_agent_id(self):
        """显式优先、默认兜底的 Identity 选择（总体设计 §5.1）。"""
        registry = self._agent_registry
        assert registry is not None
        if registry.get("default") is not None:
            return registry.get("default")  # type: ignore[return-value]
        identities = [item for item in registry.list_all() if item.agent_id != "personal-assistant"]
        if len(identities) == 1:
            return identities[0]
        raise RuntimeError("无法确定默认 Identity，请确认已注册 default 或仅一个 Identity")

    # ── 对外能力 ──

    @property
    def config(self) -> Config:
        """返回当前全局配置。"""
        return self._config

    @property
    def project_root(self) -> Path:
        """返回当前应用解析配置与运行数据使用的项目根目录。"""
        return self._project_root

    @property
    def preferred_chat_model(self) -> str:
        """返回 chat 用途静态优先级最高的 active 模型。"""
        if self._llm_proxy is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._llm_proxy.preferred_model("chat")

    @property
    def chat_models(self) -> tuple[str, ...]:
        """返回 chat 用途按优先级排序的全部静态 active 模型。"""
        if self._llm_proxy is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._llm_proxy.models_for_purpose("chat")

    @property
    def llm_proxy(self) -> LLMProxy:
        """供只读媒体入口复用当前路由的限流及熔断状态。"""
        if self._llm_proxy is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._llm_proxy

    @property
    def router_config(self):
        """返回模型路由配置，敏感字段由具体展示边界负责裁剪。"""
        if self._llm_proxy is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._llm_proxy.router_config

    @property
    def session_interaction(self) -> SessionInteractionService:
        """返回按 Session 路由的交互入口。"""
        if self._session_interaction is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._session_interaction

    @property
    def session_manager(self) -> SessionManager:
        """返回 Session 管理器。"""
        if self._session_manager is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._session_manager

    @property
    def agent_registry(self) -> AgentRegistry:
        """返回全部已注册 Identity 的目录。"""
        if self._agent_registry is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._agent_registry

    @property
    def tool_executor(self) -> "ToolExecutor | None":
        """返回仅供 CLI 诊断展示的工具执行器。"""
        return self._tool_executor

    @property
    def mcp_provider(self) -> "MCPToolProvider | None":
        """返回仅供 CLI 诊断展示的 MCP 提供者。"""
        return self._mcp_provider

    @property
    def skill_registry(self) -> "SkillRegistry | None":
        """返回仅供 CLI 诊断展示的技能目录。"""
        return self._skill_registry

    @property
    def eval_draft_service(self) -> EvalCaseDraftService:
        """返回 Channel 审阅 / 确认 Draft 的窄应用入口（PR5）。"""
        if self._eval_draft_service is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._eval_draft_service

    @property
    def trace_service(self) -> TraceService:
        """返回只读的 RunTrace 查询入口（CLI /trace 与 Draft 生成使用）。"""
        if self._trace_service is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._trace_service

    @property
    def personal_task_service(self) -> PersonalTaskService:
        if self._personal_task_service is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._personal_task_service

    @property
    def work_service(self) -> WorkService:
        if self._work_service is None:
            raise RuntimeError("后台工作服务尚未初始化")
        return self._work_service

    @property
    def report_service(self) -> ReportService:
        if self._report_service is None:
            raise RuntimeError("汇报查询服务尚未初始化")
        return self._report_service

    @property
    def assistant_service(self) -> AssistantService:
        if self._assistant_service is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._assistant_service

    @property
    def assistant_entry_service(self) -> AssistantEntryService:
        if self._assistant_entry_service is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._assistant_entry_service

    @property
    def assistant_history_service(self) -> AssistantHistoryService:
        """提供统一历史查询服务，Web只读接口与工具共用同一实现。"""
        if self._assistant_history_service is None:
            raise RuntimeError("历史服务未初始化")
        return self._assistant_history_service

    @property
    def assistant_history_organizer(self) -> AssistantHistoryOrganizer:
        """提供持久整理状态及显式重试入口。"""
        if self._assistant_history_organizer is None:
            raise RuntimeError("历史整理尚未初始化")
        return self._assistant_history_organizer

    @property
    def reminder_service(self) -> ReminderService:
        if self._reminder_service is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._reminder_service

    @property
    def notification_service(self) -> NotificationService:
        if self._notification_service is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._notification_service

    @property
    def run_repository(self) -> RunRepositoryAdapter:
        """返回读取已投影运行输入关联所需的只读仓储。"""
        if self._runtime_services is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._runtime_services.run_repository

    @property
    def followup_service(self) -> FollowupService:
        if self._followup_service is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._followup_service

    @property
    def background_artifact_service(self) -> BackgroundArtifactService:
        if self._background_artifact_service is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._background_artifact_service

    @property
    def background_service(self) -> BackgroundService:
        if self._background_service is None:
            raise RuntimeError("ApplicationHost 尚未初始化")
        return self._background_service

    @property
    def scheduler_enabled(self) -> bool:
        return self._config.scheduler.enabled

    @property
    def playback_runner(self) -> PlaybackRunner:
        """返回 Playback 批量执行器（PR6）；无状态，按需构建。"""
        return PlaybackRunner()

    @property
    def reexecution_runner(self) -> ReexecutionRunner:
        """返回 Re-execution 批量执行器（PR6）；无状态，按需构建。"""
        return ReexecutionRunner()

    # ── 关闭 ──

    async def _run_assistant_ticks(self) -> None:
        """独立接入补偿任务；异常留日志，下一次只补未完成的持久事实。"""
        while True:
            await asyncio.sleep(15)
            try:
                with self._signals.observe(Phase.ASSISTANT):
                    if self._memory_dispatch:
                        self._memory_dispatch.tick()
                    await self.assistant_entry_service.tick()
            except (OSError, RuntimeError, ValueError, sqlite3.Error, PersonalTaskStorageError):
                logger.exception("助理接入补偿失败")

    async def _run_assistant_history_ticks(self) -> None:
        """整理有独立唤醒，不挂在提醒锁或前台接入补偿等待链中。"""
        while True:
            await asyncio.sleep(15)
            try:
                with self._signals.observe(Phase.HISTORY):
                    await self.assistant_history_organizer.tick()
            except (OSError, RuntimeError, ValueError, sqlite3.Error, PersonalTaskStorageError):
                logger.exception("助理历史整理推进失败")

    async def shutdown(self) -> None:
        """结束所有写入后关闭计量和宿主锁。半初始化和重复退出共用此路径。"""
        try:
            await self._shutdown_resources()
        finally:
            try:
                if self._usage is not None:
                    if isinstance(self._llm_proxy, LLMProxy):
                        self._llm_proxy.bind_usage(None)
                    self._usage.close()
                    self._usage = None
            finally:
                if self._storage_lock is not None:
                    self._storage_lock.close()
                    self._storage_lock = None

    async def _shutdown_resources(self) -> None:
        """按依赖逆序关闭资源（总体设计 §5.3，启动就绪语义）。

        顺序：拒绝新运行并等待取消 → 关闭 MCP Provider → 释放 Context 缓存
        → 释放其他可关闭资源。幂等：可重复调用，亦可在半初始化失败后回收部分资源。
        Agent 不参与资源关闭。
        """
        shutdown_error: Exception | None = None
        if self._assistant_entry_service is not None:
            self._assistant_entry_service.stop_accepting()
        if self._assistant_history_organizer is not None:
            self._assistant_history_organizer.stop_accepting()
        if self.operations is not None:
            await self.operations.stop()
            self.operations = None
        if self._assistant_history_tick_task is not None:
            self._assistant_history_tick_task.cancel()
            try:
                await self._assistant_history_tick_task
            except asyncio.CancelledError:
                pass
            self._assistant_history_tick_task = None
        if self._assistant_tick_task is not None:
            self._assistant_tick_task.cancel()
            try:
                await self._assistant_tick_task
            except asyncio.CancelledError:
                pass
            self._assistant_tick_task = None
        parked = frozenset()
        if self._reminder_scheduler is not None:
            try:
                parked = await self._reminder_scheduler.stop()
            except Exception as error:
                shutdown_error = error
                logger.exception("后台调度关闭失败，继续关闭其余资源")
            self._reminder_scheduler = None
        # 运行控制先于共享能力关闭；未知资源保持未终态，不因宿主关闭伪造停止成功。
        if self._runtime_services is not None:
            try:
                if self._background_coordinator and not parked:
                    parked = self._background_coordinator.parked_run_ids
                if parked:
                    await self._runtime_services.coordinator.shutdown(5.0, parked_run_ids=parked)
                else:
                    await self._runtime_services.coordinator.shutdown(5.0)
                if self._background_coordinator:
                    await self._background_coordinator.wait_drivers()
            except Exception as error:
                logger.error("运行关闭未完成: %s", error)
        if self._tool_executor is not None and self._tool_executor.browser_sessions is not None:
            try:
                await self._tool_executor.browser_sessions.shutdown()
            except ExceptionGroup as error:
                shutdown_error = ExceptionGroup("宿主资源关闭失败", [shutdown_error, error]) if shutdown_error else error
                logger.error("浏览器资源未完整关闭")
        try:
            await self._sandbox.shutdown()
        except ExceptionGroup as error:
            shutdown_error = ExceptionGroup("宿主资源关闭失败", [shutdown_error, error]) if shutdown_error else error
            logger.error("沙箱资源未完整关闭，已保留清理记录")
        if self._assistant_history_organizer is not None:
            try:
                await self._assistant_history_organizer.shutdown()
            except (OSError, RuntimeError, ValueError, sqlite3.Error, PersonalTaskStorageError) as error:
                shutdown_error = shutdown_error or error
                logger.exception("历史整理持久收尾失败")
        if self._native_delivery is not None:
            try:
                await asyncio.to_thread(self._native_delivery.close)
            except Exception as error:
                shutdown_error = shutdown_error or error
                logger.exception("Windows 原生通知适配器关闭失败")
            finally:
                self._native_delivery = None
        # 1) 关闭 MCP Provider（首次发现已在启动时完成；MCP 为可降级依赖）
        if self.connectors is not None:
            await self.connectors.shutdown()
            self.connectors = None
        if self._mcp_provider is not None:
            try:
                await self._mcp_provider.shutdown()
            except Exception as e:
                logger.warning("MCP Provider 关闭异常: %s", e)
            self._mcp_provider = None
        # 2) 释放 Agent/Session/Run Context 缓存
        if self._context_port is not None:
            try:
                await self._context_port.release_all()
            except Exception as e:
                logger.warning("Context 缓存释放异常: %s", e)
            self._context_port = None
        # 3) 关闭受控 HTTP 客户端（共享连接池回收）；网络工具不可用时已为 None。
        if self._http_client is not None:
            try:
                await self._http_client.close()
            except Exception as e:
                logger.warning("HTTP 客户端关闭异常: %s", e)
            self._http_client = None
        if self._memory_dispatch is not None:
            await self._memory_dispatch.close()
            self._memory_dispatch = None
        if self._shared_memory is not None:
            try:
                await self._shared_memory.close()
            except Exception as error:
                shutdown_error = shutdown_error or error
                logger.error("共享记忆客户端关闭失败")
            self._shared_memory = None
        if self._knowledge_base is not None:
            try:
                self._knowledge_base.close()
            except sqlite3.Error as error:
                shutdown_error = shutdown_error or error
                logger.error("静态知识库关闭失败")
            self._knowledge_base = None
        logger.info("ApplicationHost 已关闭")
        if shutdown_error is not None:
            raise RuntimeError("ApplicationHost 资源关闭未完整成功") from shutdown_error
