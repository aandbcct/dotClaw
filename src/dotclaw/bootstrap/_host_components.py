"""Host 私有的组件装配辅助（阶段 2）。

从原 ``agent/factory.py`` 迁入，作为 ``ApplicationHost`` 的私有构建块。
集中配置读取、关键/可降级初始化策略与各类基础设施的构造，不承载对话业务规则。
"""

from __future__ import annotations

import glob
import logging
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable, TypeVar
from ..common.logging_setup import exception_diagnostic
from ..runtime.application.sandbox import SANDBOX_TOOLS
from ..tools.sandbox.service import SandboxService
from ..tools.sandbox.tools import SandboxHandler

if TYPE_CHECKING:
    from dotclaw.channel.base import Channel
    from dotclaw.config.settings import Config, RouterConfig
    from dotclaw.llm.proxy import LLMProxy
    from dotclaw.context.ports import AgentDirectoryPort, SkillRegistryPort
    from dotclaw.runtime.application.ports import ContextPort
    from dotclaw.skills.registry import SkillRegistry
    from dotclaw.tools.http_client import HttpClient
    from dotclaw.shared_memory.use import MemoryUse
    from dotclaw.assistant.service import AssistantService
    from dotclaw.assistant.history.service import AssistantHistoryService
    from dotclaw.background.artifacts import BackgroundArtifactService

logger = logging.getLogger("dotclaw.bootstrap.components")

ComponentType = TypeVar("ComponentType")
"""初始化辅助函数返回的具体组件类型。"""


# ============================================================================
# 初始化失败策略
# ============================================================================

CRITICAL = "critical"
DEGRADE = "degrade"


def _init_sync(
    name: str,
    fn: Callable[[], ComponentType],
    on_fail: str = DEGRADE,
) -> ComponentType | None:
    """同步初始化一个组件，失败时按策略处理。"""
    try:
        return fn()
    except Exception as e:
        if on_fail == CRITICAL:
            raise
        logger.warning("%s 初始化失败（已降级）: %s", name, exception_diagnostic(e))
        return None


async def _init_async(
    name: str,
    coro: Awaitable[ComponentType],
    on_fail: str = DEGRADE,
) -> ComponentType | None:
    """异步初始化一个组件，失败时按策略处理。"""
    try:
        return await coro
    except Exception as e:
        if on_fail == CRITICAL:
            raise
        logger.warning("%s 初始化失败（已降级）: %s", name, exception_diagnostic(e))
        return None


# ============================================================================
# 组件构建
# ============================================================================

def _build_llm(config: Config, project_root: Path):
    """构建 LLMProxy ← ModelRouter（内持 RateLimiter + CircuitBreaker）。"""
    from dotclaw.config import load_router_config, _build_router_config_from_legacy

    router_config_path = project_root / "model_router_config.yaml"
    if router_config_path.exists():
        router_config = load_router_config(str(router_config_path))
    else:
        router_config = _build_router_config_from_legacy(config.llm)
    return _create_llm(router_config)


def _create_llm(router_config: RouterConfig) -> LLMProxy:
    """文件配置和桌面内存配置共用限流、熔断及模型路由装配。"""
    from dotclaw.llm.model_router import ModelRouter
    from dotclaw.llm.rate_limiter import RateLimiter, RateLimitConfig
    from dotclaw.llm.circuit_breaker import CircuitBreaker, BreakerConfig
    from dotclaw.llm.proxy import LLMProxy

    rate_limit_configs = {}
    breaker_configs = {}
    for prov_name, prov_cfg in router_config.providers.items():
        rl_raw = prov_cfg.rate_limit
        rate_limit_configs[prov_name] = RateLimitConfig(
            requests_per_minute=rl_raw.get("requests_per_minute", 0),
        )
        cb_raw = prov_cfg.circuit_breaker
        breaker_configs[prov_name] = BreakerConfig(
            failure_threshold=cb_raw.get("failure_threshold", 5),
            cooldown_seconds=cb_raw.get("cooldown_seconds", 30),
            half_open_max=cb_raw.get("half_open_max", 1),
        )

    rate_limiter = RateLimiter(rate_limit_configs)
    circuit_breaker = CircuitBreaker(breaker_configs)
    model_router = ModelRouter(router_config, rate_limiter, circuit_breaker)

    return LLMProxy(model_router=model_router)


def _build_skills(config: Config, project_root: Path) -> "SkillRegistry | None":
    """构建 SkillRegistry，技能未启用时返回 None。"""
    if not config.skills.enabled:
        return None

    from dotclaw.skills.scanner import SkillScanner
    from dotclaw.skills.registry import SkillRegistry

    skill_dirs = config.skills.directory
    if isinstance(skill_dirs, str):
        skill_dirs = [skill_dirs]

    skill_paths = []
    for d in skill_dirs:
        p = Path(d)
        skill_paths.append(str(p) if p.is_absolute() else str(project_root / d))

    scanner = SkillScanner(skill_paths, skip_prefix=config.skills.skip_prefix)
    metas = scanner.scan()

    registry: SkillRegistry = SkillRegistry()
    for meta in metas:
        registry.register(meta)

    logger.info("已加载 %d 个 Skill", len(metas))
    return registry


def _build_http_client() -> "HttpClient | None":
    """构建受控 HTTP 客户端（阶段二）。

    仅供内置 Provider 使用；作为共享只读依赖注入 Tool 执行上下文，并在
    ApplicationHost 关闭流程中被关闭。构造失败视为可降级（网络工具不可用但不
    阻断整体启动）。
    """
    from dotclaw.tools.http_client import HttpxHttpClient

    try:
        return HttpxHttpClient()
    except Exception as e:  # 极少发生（构造期仅创建 AsyncClient）
        logger.warning("受控 HTTP 客户端初始化失败（已降级）: %s", exception_diagnostic(e))
        return None


def _build_tools(
    config: Config,
    skill_registry: "SkillRegistryPort | None",
    http_client: "HttpClient | None" = None,
    assistant_service: "AssistantService | None" = None,
    background_service: "BackgroundService | None" = None,
    background_artifact_service: "BackgroundArtifactService | None" = None,
    assistant_history_service: "AssistantHistoryService | None" = None,
    memory_use: MemoryUse | None = None,
    workspace_root: Path | None = None,
    private_directories: tuple[Path, ...] = (),
    task_database: Path | None = None,
    sandbox: SandboxService | None = None,
):
    """构建 ToolExecutor + ToolRegistry + ApprovalManager。

    基础 PolicyScope 只保留全局上限与资源约束。所有 Agent（含主 Agent）的
    收窄规则均通过 agent_policy_resolver(agent_id) 在每次 Run 冻结独立作用域，
    不写入共享 scope，避免 delegation 子 Agent 继承主 Agent 规则（四次审计修复）。
    """
    from dotclaw.tools.registry import ToolRegistry
    from dotclaw.tools.executor import ToolExecutor
    from dotclaw.tools.approval import ApprovalManager
    from dotclaw.tools.discovery import ToolDiscovery, register_discovery_tools
    from dotclaw.tools.parser import SkillParser
    from dotclaw.tools.policy import (
        PolicyEngine,
        PolicyDecision,
        default_policy_scope,
    )
    from dotclaw.tools.capability import CapabilityBroker
    from dotclaw.tools.network import KNOWN_NETWORK_HOSTS
    from dotclaw.tools.file_access_guard import FileAccessGuard

    registry = ToolRegistry()
    file_access_guard = sandbox.guard if sandbox is not None else FileAccessGuard()
    browser_sessions = None

    # 阶段二：通过可信包 Discovery 自动发现并注册 builtin，不再手工 register_all。
    # Discovery 完成后才应用 disabled_tools（使用迁移后的新规范名）。
    if config.tools.builtin_enabled:
        for handler in ToolDiscovery.discover_builtin():
            registry.register(handler)
        register_discovery_tools(registry)
        if config.tools.browser.enabled:
            from dotclaw.tools.browser_tools import register_browser_tools

            browser_sessions = register_browser_tools(registry, config.tools.browser.sites)
        if memory_use is not None:
            from dotclaw.tools.shared_memory import register_shared_memory_tools

            register_shared_memory_tools(registry, memory_use, set(config.tools.disabled_tools))

    if assistant_service is not None:
        from dotclaw.tools.assistant_tools import register_assistant_tools

        register_assistant_tools(registry, assistant_service)

    if assistant_history_service is not None:
        from dotclaw.tools.assistant_history_tools import register_assistant_history_tools
        register_assistant_history_tools(registry, assistant_history_service)

    if background_service is not None:
        from dotclaw.tools.background_tools import register_background_tools
        from dotclaw.tools.background_artifact_tool import register_background_artifact_tool

        register_background_tools(registry, background_service)
        if background_artifact_service is None:
            raise ValueError("后台产物服务未装配")
        register_background_artifact_tool(registry, file_access_guard, background_artifact_service)

    for tool_name in config.tools.disabled_tools:
        registry.unregister(tool_name)

    # 阶段三：构造策略作用域（全局上限 + 资源约束），合并配置覆盖后回退设计默认值。
    scope = default_policy_scope(workspace_root=str(workspace_root or config.tools.policy.workspace_root))
    if browser_sessions is not None:
        scope.global_rules.update({"browser.read": PolicyDecision.ALLOW, "browser.write": PolicyDecision.ALLOW})
    for profile, decision in config.tools.policy.rules.items():
        scope.global_rules[profile] = PolicyDecision(decision)
    scope.denied_paths = list(config.tools.policy.denied_paths or scope.denied_paths)
    # 结果、审批、会话与助理数据库只能通过各自的受控入口访问。
    root = Path(scope.workspace_root).expanduser().resolve()
    if sandbox is not None:
        private = sandbox.root.resolve()
        if root.is_relative_to(private):
            raise ValueError("工作区不能指向沙箱控制目录或其子目录")
        private_directories = (*private_directories, private)
    for directory in private_directories:
        if directory.is_relative_to(root):
            relative = glob.escape(directory.relative_to(root).as_posix())
            scope.denied_paths.append(f"{relative}/**" if directory != root else "**")
    if task_database and task_database.is_relative_to(root):
        database = glob.escape(task_database.relative_to(root).as_posix())
        scope.denied_paths.extend(database + suffix for suffix in ("", "-wal", "-shm", "-journal"))
    scope.allowed_mcp_servers = list(config.tools.policy.allowed_mcp_servers)

    # 阶段一：固定网络服务约束——仅把“已启用”的服务投影为
    # service -> 精确主机集合，供 Policy 纵深防御（开发计划 §2.2 / §2.4）。
    # 端点/主机由代码固定（KNOWN_NETWORK_HOSTS），不读取 YAML 或 Agent 参数。
    enabled_services: dict[str, list[str]] = {}
    for svc_name, svc_cfg in (
        ("tavily", config.tools.network.tavily),
        ("open_meteo", config.tools.network.open_meteo),
    ):
        if svc_cfg.enabled:
            enabled_services[svc_name] = list(KNOWN_NETWORK_HOSTS.get(svc_name, []))
    scope.network_services = enabled_services

    # 阶段一：派生 network.http 全局规则（开发计划 §2.3）。
    # 仅在用户未显式写出 network.http 时生效：任一服务启用 → allow，否则 deny。
    # 用户显式 allow/ask/deny 始终优先（上方已写入 scope.global_rules）。
    if "network.http" not in config.tools.policy.rules:
        scope.global_rules["network.http"] = (
            PolicyDecision.ALLOW if enabled_services else PolicyDecision.DENY
        )

    if browser_sessions is not None and browser_sessions.sites:
        scope.network_services["browser"] = [
            rule["origin"].removeprefix("https://") for rule in browser_sessions.sites.values()
        ]
    policy_engine = PolicyEngine(scope)
    capability_broker = CapabilityBroker()
    approval_mgr = ApprovalManager()

    for name, role in config.rbac.roles.items():
        unknown = set(role.rules) - scope.global_rules.keys() - {"background.artifact.create", "browser.read", "browser.write"}
        if unknown:
            raise ValueError(f"rbac.roles.{name}.rules 未知资源策略: {sorted(unknown)}")

    skill_parser = SkillParser(skill_registry) if skill_registry else None
    executor = ToolExecutor(
        registry=registry,
        approval_manager=approval_mgr,
        policy_engine=policy_engine,
        capability_broker=capability_broker,
        skill_parser=skill_parser,
        approval_commands=set(config.tools.approval_commands),
        task_templates=config.tools.task_templates,
        read_grants=lambda: config.awareness.read_grants,
        unattended_allow_profiles=set(config.tools.unattended_allow_profiles),
        agent_policy_resolver=lambda agent_id: config.rbac.role_for(agent_id).rules,
        agent_tools_resolver=lambda agent_id: tuple(
            name for name in config.rbac.role_for(agent_id).tools if name not in config.tools.disabled_tools
        ),
        http_client=http_client,
        file_access_guard=file_access_guard,
        browser_sessions=browser_sessions,
    )
    if sandbox is not None and config.tools.builtin_enabled:
        for name in SANDBOX_TOOLS:
            if name not in config.tools.disabled_tools:
                registry.register(SandboxHandler(name, sandbox, executor))
    return executor


def _build_knowledge(config: Config, llm_proxy, project_root: Path):
    """仅从静态文件建库，不打开旧的混合索引。"""
    from dotclaw.memory.chunker import TextChunker
    from dotclaw.memory.embedding import EmbeddingCache
    from dotclaw.memory.manager import KnowledgeBase
    from dotclaw.memory.storage import MemoryStorage

    settings = config.knowledge
    path = settings.get_db_path(project_root).resolve()
    old = (project_root / "data/memory/memory.db").resolve()
    if path == old or (path.exists() and old.exists() and path.samefile(old)):
        raise ValueError("knowledge.db_path 不得与旧记忆索引共用文件")
    storage = None
    try:
        storage = MemoryStorage(path)
        return KnowledgeBase(
            project_root, storage,
            TextChunker(max_tokens=settings.chunk_max_tokens, overlap_tokens=settings.chunk_overlap_tokens),
            # 未开通向量检索时只走关键词，不能把主动停用计成模型故障。
            llm_proxy=llm_proxy if llm_proxy and llm_proxy.models_for_purpose("embedding") else None,
            embedding_cache=EmbeddingCache(),
            embedding_dimensions=settings.embedding_dimensions,
            vector_weight=settings.vector_weight, keyword_weight=settings.keyword_weight,
            max_results=settings.max_results, min_score=settings.min_score,
        )
    except (ValueError, sqlite3.DatabaseError) as error:
        if storage is not None:
            storage.close()
        # 仅损坏的可选索引可停用；混合库和其他初始化错误继续阻断启动。
        if isinstance(error, sqlite3.DatabaseError) and error.sqlite_errorcode & 0xFF in (
            sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB,
        ):
            logger.warning("静态知识索引损坏，已停用静态知识: %s", path)
            return None
        raise


def _build_mcp(config: Config, tool_executor):
    """构建 MCPToolProvider 并完成首次发现；MCP 未启用或发现失败返回 None。

    启动就绪语义：直接 await ``provider.start()`` 完成首次发现（provider 内部可
    并行发现各 server，失败 server 降级为 failed_servers），保证首个 Run 不遗漏
    MCP 工具。MCP 为可降级依赖，整体发现异常由调用方 ``_init_async`` 降级为 None。
    ``tool_executor`` 必须先行构建，Provider 复用其 registry / policy_engine /
    capability_broker，避免重复构造安全组件。
    """

    async def _init():
        if not (config.tools.mcp_enabled and config.tools.mcp_servers):
            return None

        from dotclaw.mcp import MCPToolProvider

        provider = MCPToolProvider(
            global_config=config.tools.mcp_global,
            server_configs=config.tools.mcp_servers,
            registry=tool_executor.registry,
            policy_engine=tool_executor.policy_engine,
            capability_broker=tool_executor.capability_broker,
        )
        try:
            tool_names = await provider.start()
            logger.info("已加载 %d 个 MCP 工具", len(tool_names))
        except Exception as e:
            logger.warning("MCP 首次发现失败（已降级）: %s", exception_diagnostic(e))
            return None
        return provider

    return _init()
