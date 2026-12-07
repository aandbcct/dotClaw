"""ApplicationHost —— 唯一公开组合根与资源生命周期宿主（阶段 2）。

负责读取配置、加载全部 Identity、按关键/可降级策略创建基础设施、装配 Runtime、
执行启动恢复，并在 ``shutdown()`` 中按依赖逆序关闭资源。Host 不承载对话业务规则、
渲染逻辑或 Runtime 状态机；``runtime_factory`` 与 ``_host_components`` 作为其私有
装配实现（总体设计 §4.1、§5.3）。
"""

from __future__ import annotations

import asyncio
import logging
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import TYPE_CHECKING

from ..common.logging_setup import configure_logging

from ._host_components import (
    CRITICAL,
    _build_http_client,
    _build_llm,
    _build_mcp,
    _build_memory,
    _build_skills,
    _build_tools,
    _init_async,
    _init_sync,
)
from .runtime_factory import RuntimeServices, build_runtime_services, _storage_root
from ..runtime.adapters import RunRepositoryAdapter
from .session_interaction import SessionInteractionService
from ..eval.draft_service import EvalCaseDraftService
from ..eval.playback import PlaybackRunner
from ..eval.reexecution import ReexecutionRunner
from ..orchestration.registry import AgentRegistry
from ..session.session import SessionManager
from ..trace.service import TraceService
from ..personal_tasks.service import PersonalTaskService
from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from ..personal_tasks.reminder_service import ReminderService
from ..personal_tasks.notification_service import NotificationService
from ..personal_tasks.followup_repository import SqliteFollowupRepository
from ..personal_tasks.followup_service import FollowupService
from ..personal_tasks.native_notification_dispatcher import NativeNotificationDispatcher
from ..scheduler.reminder_scheduler import ReminderScheduler

if TYPE_CHECKING:
    from ..assistant.followup_coordinator import FollowupCoordinator
    from ..assistant.followup_ports import NativeNotificationPort
    from dotclaw.channel.base import Channel
    from dotclaw.assistant.entry_service import AssistantEntryService
    from dotclaw.assistant.service import AssistantService
    from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository
    from dotclaw.config.settings import Config
    from dotclaw.context.ports import ContextPort
    from dotclaw.llm.proxy import LLMProxy
    from dotclaw.mcp.provider import MCPToolProvider
    from dotclaw.memory.dream import DeepDream
    from dotclaw.skills.registry import SkillRegistry
    from dotclaw.tools.executor import ToolExecutor

logger = logging.getLogger("dotclaw.bootstrap.host")

AGENT_CONFIG_DIRNAME = ".dotclaw/agentConfig"


class ApplicationHost:
    """唯一公开启动对象：创建并持有全部应用级资源，统一生命周期。"""

    def __init__(self, config: Config, project_root: Path, channel: "Channel | None" = None) -> None:
        """绑定配置与项目根；实际资源在 ``initialize()`` 中装配。"""
        self._config: Config = config
        self._project_root: Path = project_root
        self._channel: Channel | None = channel

        # 运行期资源（由 initialize 填充）
        self._llm_proxy: LLMProxy | None = None
        self._session_manager: SessionManager | None = None
        self._agent_registry: AgentRegistry | None = None
        self._tool_executor: ToolExecutor | None = None
        self._mcp_provider: MCPToolProvider | None = None
        self._skill_registry: SkillRegistry | None = None
        self._memory_dream: DeepDream | None = None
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
        self._http_client: "HttpClient | None" = None
        self._assistant_repository: SqliteAssistantRepository | None = None
        self._assistant_service: AssistantService | None = None
        self._assistant_entry_service: AssistantEntryService | None = None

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
        try:
            await host.initialize()
        except Exception:
            await host.shutdown()
            raise
        return host

    async def initialize(self) -> None:
        """按关键/可降级策略装配全部基础设施与 Runtime（总体设计 §5.3）。"""
        config = self._config
        root = self._project_root
        configure_logging(config.debug.level, config.debug.log_file, root)

        # ── 关键组件 ──
        self._llm_proxy = _build_llm(config, root)
        self._session_manager = SessionManager(config.session.directory)
        chat_models = self._llm_proxy.models_for_purpose("chat")
        if not chat_models:
            raise RuntimeError("chat 用途没有 active 模型")
        preferred_model = chat_models[0]

        from ..assistant.context import AssistantContextReader
        from ..assistant.entry_service import AssistantEntryService
        from ..assistant.service import (
            ASSISTANT_AGENT_ID,
            ASSISTANT_SESSION_ID,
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

        task_path = Path(config.personal_tasks.database_path)
        if not task_path.is_absolute():
            task_path = root / task_path
        task_timezone = ZoneInfo(config.personal_tasks.timezone)
        task_repository = SqlitePersonalTaskRepository(task_path, task_timezone)
        await task_repository.initialize()
        from ..background.service import BackgroundService
        from ..background.sqlite_repository import SqliteBackgroundRepository

        background_root = Path(config.tools.policy.workspace_root).expanduser()
        if not background_root.is_absolute():
            background_root = root / background_root
        background_service = BackgroundService(
            SqliteBackgroundRepository(task_repository),
            workspace_root=background_root,
        )
        self._background_service = background_service
        self._personal_task_service = PersonalTaskService(task_repository, timezone=task_timezone)
        self._reminder_service = ReminderService(task_repository, timezone=task_timezone)
        self._followup_service = FollowupService(SqliteFollowupRepository(task_path), timezone=task_timezone)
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
        assistant_context_reader = AssistantContextReader(
            assistant_repository,
            timezone=task_timezone,
            scheduler_enabled=config.scheduler.enabled,
            notification_service=self._notification_service,
        )

        # ── 可降级组件 ──
        self._skill_registry = _init_sync("技能", lambda: _build_skills(config, root))
        # 工具缺失将明确终止启动（ToolExecutor 是 Runtime 必要依赖）。
        # 受控 HTTP 客户端作为共享只读依赖随工具一同装配（网络工具关闭时亦可降级）。
        self._http_client = _build_http_client()
        self._tool_executor = _init_sync(
            "工具",
            lambda: _build_tools(
                config,
                self._skill_registry,
                http_client=self._http_client,
                assistant_service=assistant_service,
                background_service=background_service,
            ),
            on_fail=CRITICAL,
        )
        assistant_tool_names = {
            name for name in self._tool_executor.registry.all_names()
            if name.startswith("builtin.assistant.")
        }
        background_tool_names = {
            name for name in self._tool_executor.registry.all_names()
            if name.startswith("builtin.background.")
        }
        if (
            assistant_tool_names != set(ASSISTANT_TOOL_OPERATIONS)
            or set(assistant_identity.allowed_tools) != assistant_tool_names | background_tool_names
        ):
            raise RuntimeError(
                f"固定助理工具注册与白名单不匹配: {assistant_config_path}"
            )
        memory_mgr, self._memory_dream = await _init_async(
            "记忆", _build_memory(config, self._llm_proxy, root)
        ) or (None, None)

        # MCP 复用 tool_executor 的 registry / policy_engine / capability_broker。
        # 启动就绪语义：直接 await 首次发现完成（provider.start() 内部可并行发现各
        # server，失败 server 降级为 failed_servers），保证首个 Run 不遗漏 MCP 工具；
        # MCP 为可降级依赖，整体发现异常由 ``_init_async`` 降级为 None。
        self._mcp_provider = await _init_async(
            "MCP", _build_mcp(config, self._tool_executor)
        ) or None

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
            memory_manager=memory_mgr,
            agent_registry=self._agent_registry,
            preferred_model=preferred_model,
            assistant_context_reader=assistant_context_reader,
        )
        assistant_service.bind_run_repository(self._runtime_services.run_repository)
        # Host 启动时补偿未决成功提交（总体设计 §5.3）。
        await self._runtime_services.run_repository.recover_pending_success_commits()
        await self._runtime_services.run_repository.recover_pending_cancellation_commits()
        await self._runtime_services.coordinator.recover_cancellations()
        await assistant_service.reconcile_controls(ASSISTANT_SESSION_ID)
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
        )
        self._assistant_entry_service = AssistantEntryService(
            session_interaction=self._session_interaction,
            session_manager=self._session_manager,
            assistant_service=assistant_service,
            assistant_repository=assistant_repository,
        )
        # ── 评测 Draft 服务（PR5：TraceToEvalCaseDraft 与目录 Dataset）──
        # 兼容测试以 SimpleNamespace 注入配置的场景：缺省回退到默认 Dataset 目录。
        eval_cfg = getattr(config, "eval", None)
        dataset_directory = (
            eval_cfg.dataset_directory if eval_cfg is not None else "./data/datasets"
        )
        dataset_root = _storage_root(root, dataset_directory)
        self._eval_draft_service = EvalCaseDraftService(dataset_root)
        self._trace_service = TraceService(self._runtime_services.run_repository)

        if followup_enabled:
            from ..assistant.followup_coordinator import FollowupCoordinator
            from ..assistant.followup_runner import RuntimeFollowupRunner

            runner = RuntimeFollowupRunner(self._runtime_services.coordinator, self._followup_service, preferred_model)
            self._followup_coordinator = FollowupCoordinator(self._followup_service, runner)
        if native_enabled:
            from ..channel.windows_notifications import WindowsNotificationDelivery

            try:
                self._native_delivery = await asyncio.to_thread(WindowsNotificationDelivery, web_origin)
            except ImportError as error:
                raise RuntimeError("Windows 原生通知已启用，但可选依赖未安装；请安装项目 windows 依赖或关闭该配置") from error
            self._native_dispatcher = NativeNotificationDispatcher(self._notification_service, self._native_delivery, web_origin)
        self._reminder_scheduler = ReminderScheduler(
            self._reminder_service,
            followup_coordinator=self._followup_coordinator,
            native_dispatcher=self._native_dispatcher,
            followup_enabled=followup_enabled,
        )

        if config.scheduler.enabled:
            await self._reminder_scheduler.start()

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
    def memory_dream(self) -> "DeepDream | None":
        """返回可选的记忆蒸馏服务（CLI /dream 使用）。"""
        return self._memory_dream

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

    async def shutdown(self) -> None:
        """按依赖逆序关闭资源（总体设计 §5.3，启动就绪语义）。

        顺序：拒绝新运行并等待取消 → 关闭 MCP Provider → 释放 Context 缓存
        → 释放其他可关闭资源。幂等：可重复调用，亦可在半初始化失败后回收部分资源。
        Agent 不参与资源关闭。
        """
        shutdown_error: Exception | None = None
        if self._reminder_scheduler is not None:
            try:
                await self._reminder_scheduler.stop()
            except Exception as error:
                shutdown_error = error
                logger.exception("后台调度关闭失败，继续关闭其余资源")
            self._reminder_scheduler = None
        # 运行控制先于共享能力关闭；未知资源保持未终态，不因宿主关闭伪造停止成功。
        if self._runtime_services is not None:
            try:
                await self._runtime_services.coordinator.shutdown(5.0)
            except Exception as error:
                logger.error("运行关闭未完成: %s", error)
        if self._native_delivery is not None:
            try:
                await asyncio.to_thread(self._native_delivery.close)
            except Exception as error:
                shutdown_error = shutdown_error or error
                logger.exception("Windows 原生通知适配器关闭失败")
            finally:
                self._native_delivery = None
        # 1) 关闭 MCP Provider（首次发现已在启动时完成；MCP 为可降级依赖）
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
        # 4) 其他可关闭资源（当前无进程级资源需显式释放）
        logger.info("ApplicationHost 已关闭")
        if shutdown_error is not None:
            raise RuntimeError("ApplicationHost 资源关闭未完整成功") from shutdown_error
