"""阶段 2：ApplicationHost 作为唯一组合根与资源生命周期的验证。

覆盖开发计划 §5 的验证门槛：
- RuntimeServices 收缩为只暴露 Runtime 装配与恢复所需依赖（工具/MCP/Skills/记忆移出）；
- ApplicationHost.shutdown() 等待/取消后台 MCP 初始化并释放 Context 缓存；
- 关键依赖（Identity 注册）缺失时启动必须明确失败。
"""

from __future__ import annotations

import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from dotclaw.agent.identity import AgentIdentity
from dotclaw.bootstrap import application_host as app_host_mod
from dotclaw.bootstrap.application_host import ApplicationHost
from dotclaw.bootstrap.runtime_factory import RuntimeServices
from dotclaw.bootstrap.storage_lock import acquire_storage
from dotclaw.connectors.access import ConnectorAccess
from dotclaw.assistant.service import ASSISTANT_TOOL_OPERATIONS
from dotclaw.tools.assistant_history_tools import ASSISTANT_HISTORY_TOOL_NAMES
from dotclaw.tools.discovery import DISCOVERY_TOOL_NAMES
from dotclaw.tools.registry import ToolRegistry
from dotclaw.config.settings import KnowledgeConfig, ModelConfig, RouterConfig, SandboxSettings, load_config
from dotclaw.connectors.access import ConnectorAccess
from dotclaw.session.session import SessionManager


_ASSISTANT_DEFAULTS = [
    *DISCOVERY_TOOL_NAMES, *ASSISTANT_HISTORY_TOOL_NAMES, "builtin.assistant.tasks.query",
    "builtin.background.jobs.create", "builtin.background.executions.get",
]
_ASSISTANT_TOOL_NAMES = list(dict.fromkeys([*ASSISTANT_TOOL_OPERATIONS, *_ASSISTANT_DEFAULTS]))


def _assistant_identity() -> AgentIdentity:
    return AgentIdentity(agent_id="personal-assistant", default_tools=list(_ASSISTANT_DEFAULTS))


def _write_assistant_identity_config(project_root: Path) -> None:
    config = project_root / ".dotclaw" / "agentConfig" / "personal-assistant.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("agent_id: personal-assistant\n", encoding="utf-8")


# ============================================================================
# 测试替身
# ============================================================================

class _FakeRunRepository:
    def __init__(self) -> None:
        self.recovered = False

    async def recover_pending_success_commits(self) -> None:
        self.recovered = True

    async def recover_pending_cancellation_commits(self) -> None:
        """模拟启动意图恢复。"""
        self.cancel_recovered = True

    async def list_active_runs(self, scope):
        return ()

    async def list_runs(self):
        return ()


class _FakeContextPort:
    def __init__(self) -> None:
        self.released = False

    async def release_all(self) -> None:
        self.released = True


class _FakeCoordinator:
    def is_run_driving(self, run_id):
        return False

    async def recover_cancellations(self) -> None:
        """模拟开放观察前登记取消作业。"""
        self.recovered = True

    async def shutdown(self, grace_seconds: float = 5.0, *, parked_run_ids: frozenset[str] = frozenset()) -> None:
        """模拟关闭前拒绝提交并请求停止。"""
        self.stopped = True


class _FakeLLM:
    router_config = RouterConfig(models={
        "preferred-model": ModelConfig(model_id="preferred-model", tokenizer_encoding="cl100k_base"),
        "fallback-model": ModelConfig(model_id="fallback-model", tokenizer_encoding="cl100k_base"),
    })

    def preferred_model(self, purpose: str = "chat") -> str:
        return "preferred-model"

    def models_for_purpose(self, purpose: str = "chat") -> tuple[str, ...]:
        return ("preferred-model", "fallback-model") if purpose == "chat" else ()


class _FakeMCP:
    def __init__(self) -> None:
        self.shutdown_called = False

    async def shutdown(self) -> None:
        self.shutdown_called = True


class _FakeTools:
    browser_sessions = None

    def granted_tool_names(self, agent_id: str) -> tuple[str, ...]:
        return tuple(_ASSISTANT_TOOL_NAMES) if agent_id == "personal-assistant" else ()

    class _Registry(ToolRegistry):
        def all_names(self) -> list[str]:
            return [*_ASSISTANT_TOOL_NAMES, *super().all_names()]

    def __init__(self) -> None:
        self.registry = self._Registry()
        self.connectors = ConnectorAccess()
        self.policy_engine = None
        self.capability_broker = None


def _fake_build_tools(
    config, skill_registry, *, http_client, assistant_service, assistant_history_service,
    memory_use, background_service, background_artifact_service, workspace_root, private_directories, task_database, sandbox,
):
    """与生产装配保持相同的资源边界入参，避免测试意外丢掉内部目录保护。"""
    assert workspace_root.is_absolute() and task_database.is_absolute()
    assert len(private_directories) == 2 and all(path.is_absolute() for path in private_directories)
    return _FakeTools()


class _FakeApprovalRepository:
    """审批仓储替身：阶段 5 新增，供 SessionInteractionService 按 Session 清理审批。"""

    async def delete_by_session(self, session_id: str) -> None:
        pass

    def load(self, approval_id: str) -> object | None:
        return None


def _fake_config(session_dir: str) -> types.SimpleNamespace:
    """构造 initialize() 实际读取的最小配置（其余组件已打桩，不再深度读取）。"""
    tools_policy = types.SimpleNamespace(
        workspace_root=".",
        rules={},
        denied_paths=[],
        allowed_mcp_servers=[],
    )
    tools = types.SimpleNamespace(
        sandbox=SandboxSettings(),
        builtin_enabled=False,
        disabled_tools=[],
        policy=tools_policy,
        approval_commands=[],
        mcp_enabled=False,
        mcp_servers={},
        mcp_global={},
    )
    skills = types.SimpleNamespace(enabled=False, directory=[], skip_prefix=[])
    session = types.SimpleNamespace(directory=session_dir)
    llm = types.SimpleNamespace()
    debug = types.SimpleNamespace(level="INFO", log_file="logs/test.log")
    personal_tasks = types.SimpleNamespace(
        database_path="./data/personal-assistant.sqlite3",
        timezone="Asia/Shanghai",
        followup_enabled=False,
        native_notifications_enabled=False,
        web_origin="http://127.0.0.1:8765",
    )
    scheduler = types.SimpleNamespace(enabled=False)
    agent = types.SimpleNamespace(system_prompt="测试系统提示")
    runtime = types.SimpleNamespace(directory="./data/runtime")
    background = types.SimpleNamespace(
        workspace_root=".", enabled=False, model_id=None, max_concurrent=1, max_run_seconds=30,
    )
    return types.SimpleNamespace(session=session, skills=skills, tools=tools, knowledge=KnowledgeConfig(), shared_memory=None, llm=llm, debug=debug,
                                 rbac=load_config(Path(__file__).parents[2] / "config.example.yaml").rbac,
                                 eval=types.SimpleNamespace(dataset_directory="./data/datasets"), personal_tasks=personal_tasks,
                                 scheduler=scheduler, runtime=runtime, background=background, agent=agent)


def _patch_registry(identities: list[AgentIdentity]):
    """将 AgentRegistry 替换为按测试注入列表加载的替身。"""

    class _Registry:
        def __init__(self) -> None:
            self._identities: dict[str, AgentIdentity] = {}

        def load_all(self, agent_config_dir: Path) -> None:
            for identity in identities:
                self._identities[identity.agent_id] = identity

        def get(self, agent_id: str):
            return self._identities.get(agent_id)

        def register(self, identity: AgentIdentity) -> None:
            self._identities[identity.agent_id] = identity

        def list_all(self) -> list[AgentIdentity]:
            return list(self._identities.values())

    return _Registry


async def _noop_mcp():
    """可降级 MCP 构建桩：返回 None（未启用/发现失败）。"""
    return None


# ============================================================================
# 测试
# ============================================================================

def test_runtime_services_has_no_diagnostic_fields() -> None:
    """RuntimeServices 只暴露 engine/context_port/coordinator/run_repository/agent_registry。"""
    rs = RuntimeServices(
        engine=_FakeLLM(),
        context_port=_FakeContextPort(),
        coordinator=_FakeCoordinator(),
        run_repository=_FakeRunRepository(),
        agent_registry=_patch_registry([])(),
        approval_repository=_FakeApprovalRepository(),
    )
    for required in ("engine", "context_port", "coordinator", "run_repository", "agent_registry",
                     "approval_repository"):
        assert hasattr(rs, required), f"缺失必需字段 {required}"
    for removed in ("tool_executor", "mcp_provider", "skill_registry", "memory_dream"):
        assert not hasattr(rs, removed), f"诊断字段 {removed} 不应再出现在 RuntimeServices"


async def test_shutdown_reports_browser_and_sandbox_failures(tmp_path: Path) -> None:
    host = ApplicationHost(_fake_config(str(tmp_path / "sessions")), tmp_path)
    browser = ExceptionGroup("关页失败", [RuntimeError("浏览器未关闭")])
    sandbox = ExceptionGroup("沙箱未释放", [RuntimeError("容器未退出")])
    host._tool_executor = types.SimpleNamespace(browser_sessions=types.SimpleNamespace(
        shutdown=AsyncMock(side_effect=browser)))
    host._sandbox.shutdown = AsyncMock(side_effect=sandbox)
    with pytest.raises(RuntimeError, match="资源关闭未完整成功") as failed:
        await host.shutdown()
    assert failed.value.__cause__.exceptions == (browser, sandbox)


async def test_application_host_shutdown_releases_context_and_closes_mcp(tmp_path: Path) -> None:
    """Host 关闭：关闭已就绪的 MCP Provider、释放 Context 缓存（启动就绪语义，幂等）。"""
    host = ApplicationHost(_fake_config(str(tmp_path / "sessions")), tmp_path)

    fake_context = _FakeContextPort()
    fake_mcp = _FakeMCP()

    host._context_port = fake_context
    host._mcp_provider = fake_mcp
    host._session_manager = SessionManager(str(tmp_path / "sessions"))
    host._agent_registry = _patch_registry([AgentIdentity(agent_id="default")])()
    host._session_interaction = object()  # type: ignore[assignment]
    host._runtime_services = RuntimeServices(
        engine=_FakeLLM(),
        context_port=fake_context,
        coordinator=_FakeCoordinator(),
        run_repository=_FakeRunRepository(),
        agent_registry=host._agent_registry,
        approval_repository=_FakeApprovalRepository(),
    )

    await host.shutdown()
    assert fake_mcp.shutdown_called, "MCP Provider 应被关闭"
    assert fake_context.released, "Context 缓存应被释放"

    # 幂等：二次关闭不应报错，且已置空的资源不再重复操作。
    await host.shutdown()


async def test_application_host_build_fails_without_identities(tmp_path: Path, monkeypatch) -> None:
    """固定助理身份存在但缺少普通默认身份时，启动必须明确失败。"""
    import dotclaw.config as config_mod

    _write_assistant_identity_config(tmp_path)
    monkeypatch.setattr(config_mod, "get_config", lambda: _fake_config(str(tmp_path / "sessions")))
    monkeypatch.setattr(config_mod, "_find_project_root", lambda: tmp_path)
    monkeypatch.setattr(app_host_mod, "_build_llm", lambda config, root: _FakeLLM())
    monkeypatch.setattr(app_host_mod, "_build_skills", lambda config, root: None)
    monkeypatch.setattr(app_host_mod, "_build_tools", _fake_build_tools)
    monkeypatch.setattr(app_host_mod, "_build_mcp", lambda config, tool_executor: _noop_mcp())

    def _fake_build_runtime_services(*, config, project_root, identity, llm_proxy, tool_executor,
                                      session_manager, skill_registry, knowledge_base, memory_use, agent_registry, preferred_model, router_config, sandbox=None):
        return RuntimeServices(
            engine=_FakeLLM(),
            context_port=_FakeContextPort(),
            coordinator=_FakeCoordinator(),
            run_repository=_FakeRunRepository(),
            agent_registry=agent_registry,
            approval_repository=_FakeApprovalRepository(),
            cancellation_service=object(),
            tool_recovery=object(),
        )

    monkeypatch.setattr(app_host_mod, "build_runtime_services", _fake_build_runtime_services)
    monkeypatch.setattr(app_host_mod, "AgentRegistry", _patch_registry([_assistant_identity()]))

    with pytest.raises(RuntimeError):
        await ApplicationHost.build()


async def test_application_host_build_exposes_interaction_and_manager(tmp_path: Path, monkeypatch) -> None:
    """正常启动后暴露 SessionInteractionService 与 SessionManager（关键依赖齐备）。"""
    import dotclaw.config as config_mod

    _write_assistant_identity_config(tmp_path)
    monkeypatch.setattr(config_mod, "get_config", lambda: _fake_config(str(tmp_path / "sessions")))
    monkeypatch.setattr(config_mod, "_find_project_root", lambda: tmp_path)
    monkeypatch.setattr(app_host_mod, "_build_llm", lambda config, root: _FakeLLM())
    monkeypatch.setattr(app_host_mod, "_build_skills", lambda config, root: None)
    monkeypatch.setattr(app_host_mod, "_build_tools", _fake_build_tools)
    monkeypatch.setattr(app_host_mod, "_build_mcp", lambda config, tool_executor: _noop_mcp())

    def _fake_build_runtime_services(*, config, project_root, identity, llm_proxy, tool_executor,
                                      session_manager, skill_registry, knowledge_base, memory_use, agent_registry, preferred_model, router_config, sandbox=None):
        return RuntimeServices(
            engine=_FakeLLM(),
            context_port=_FakeContextPort(),
            coordinator=_FakeCoordinator(),
            run_repository=_FakeRunRepository(),
            agent_registry=agent_registry,
            approval_repository=_FakeApprovalRepository(),
            cancellation_service=object(),
            tool_recovery=object(),
        )

    monkeypatch.setattr(app_host_mod, "build_runtime_services", _fake_build_runtime_services)
    monkeypatch.setattr(
        app_host_mod, "AgentRegistry",
        _patch_registry([_assistant_identity(), AgentIdentity(agent_id="default", agent_name="默认")]),
    )

    host = await ApplicationHost.build()
    try:
        assert host.session_interaction is not None
        assert host.session_manager is not None
        assert host.connectors.access is host.tool_executor.connectors
        assert host.agent_registry.get("default") is not None
        assert host._runtime_services.run_repository.recovered
        assert host._runtime_services.run_repository.cancel_recovered
        assert host._runtime_services.coordinator.recovered
        assert host.assistant_history_service is not None
        assert host.assistant_entry_service is not None
        assert host.tool_executor is not None
        assert host.assistant_service.calendar_tools.executor is host.tool_executor
        assert host.tool_executor.registry.get("builtin.awareness.attention.create") is not None
        assert not (tmp_path / "sessions" / "personal-assistant").exists()
    finally:
        await host.shutdown()


async def test_application_host_build_cleans_up_partial_resources_on_init_failure(tmp_path: Path, monkeypatch) -> None:
    """Runtime 装配故障发生在 MCP 已就绪后，build() 应先回收 Provider 再抛出。"""
    import dotclaw.config as config_mod

    _write_assistant_identity_config(tmp_path)
    monkeypatch.setattr(config_mod, "get_config", lambda: _fake_config(str(tmp_path / "sessions")))
    monkeypatch.setattr(config_mod, "_find_project_root", lambda: tmp_path)
    monkeypatch.setattr(app_host_mod, "_build_llm", lambda config, root: _FakeLLM())
    monkeypatch.setattr(app_host_mod, "_build_skills", lambda config, root: None)
    monkeypatch.setattr(app_host_mod, "_build_tools", _fake_build_tools)

    fake_mcp = _FakeMCP()

    async def _fake_mcp():
        return fake_mcp

    monkeypatch.setattr(app_host_mod, "_build_mcp", lambda config, tool_executor: _fake_mcp())

    def _fake_build_runtime_services(*, config, project_root, identity, llm_proxy, tool_executor,
                                      session_manager, skill_registry, knowledge_base, memory_use, agent_registry, preferred_model, router_config, sandbox=None):
        raise RuntimeError("注入 Runtime 装配故障")

    monkeypatch.setattr(app_host_mod, "build_runtime_services", _fake_build_runtime_services)
    monkeypatch.setattr(app_host_mod, "AgentRegistry", _patch_registry([
        _assistant_identity(), AgentIdentity(agent_id="default", agent_name="默认"),
    ]))

    with pytest.raises(RuntimeError, match="注入 Runtime 装配故障"):
        await ApplicationHost.build()
    assert fake_mcp.shutdown_called, "initialize 失败后应回收已构建的 MCP Provider"
    # 装配中途出错也必须释放同库锁，允许桌面重试或离线维护。
    with acquire_storage(tmp_path / "data" / "personal-assistant.sqlite3"):
        pass


async def test_host_requests_run_shutdown_before_shared_resources(tmp_path: Path) -> None:
    """共享连接关闭前，运行协调器必须已收到停止和等待命令。"""
    host = ApplicationHost(_fake_config(str(tmp_path)), tmp_path)
    order: list[str] = []
    async def stop(grace_seconds, *, parked_run_ids=frozenset()):
        assert grace_seconds > 0
        assert not parked_run_ids
        order.append("runs")
    async def mcp():
        order.append("mcp")
    async def context():
        order.append("context")
    async def http():
        order.append("http")
    host._runtime_services = types.SimpleNamespace(coordinator=types.SimpleNamespace(shutdown=stop))
    host._mcp_provider = types.SimpleNamespace(shutdown=mcp)
    host._context_port = types.SimpleNamespace(release_all=context)
    host._http_client = types.SimpleNamespace(close=http)
    await host.shutdown()
    assert order == ["runs", "mcp", "context", "http"]
