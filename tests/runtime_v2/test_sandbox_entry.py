"""合成身份和模型验证真实前后台入口、工具集切换与持久化。"""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.agent.identity import AgentIdentity
from dotclaw.background.artifacts import BackgroundArtifactService
from dotclaw.background.models import SourceEntry, SourceRef
from dotclaw.background.runtime_adapter import BackgroundRuntimeAdapter
from dotclaw.background.schemas import CreateJobInput
from dotclaw.background.service import BackgroundService
from dotclaw.background.sqlite_repository import SqliteBackgroundRepository
from dotclaw.bootstrap._host_components import _build_tools
from dotclaw.bootstrap.runtime_factory import build_runtime_services
from dotclaw.bootstrap.session_interaction import SessionInteractionService
from dotclaw.config.settings import Config, PermissionRole
from dotclaw.orchestration.registry import AgentRegistry
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.runtime.application.dto import run_request_from_dict
from dotclaw.runtime.application.sandbox import SANDBOX_TOOLS
from dotclaw.runtime.domain.facts import MessageRole, RunMessage, RunMessageKind, ToolCall
from dotclaw.session.session import SessionManager
from dotclaw.tools.file_access_guard import FileAccessGuard
from dotclaw.tools.sandbox.service import SandboxService
from dotclaw.tools.sandbox.tools import EXPORT, IMPORT
from tests.runtime_v2.test_entry_migration_contract import FinalProxy


@pytest.fixture
def setup(tmp_path):
    config = Config()
    config.runtime.directory = str(tmp_path / "state")
    config.tools.policy.workspace_root = str(tmp_path)
    config.rbac.bindings["example"] = "test"
    config.rbac.roles["test"] = PermissionRole((*SANDBOX_TOOLS, "builtin.process.execute", "delegate"), {})
    (tmp_path / "model_router_config.yaml").write_text(
        "models:\n  synthetic: {model_id: fixture, tokenizer_encoding: cl100k_base}\n", encoding="utf-8")
    identity = AgentIdentity("example", default_tools=["builtin.process.execute"])
    registry = AgentRegistry()
    registry.register(identity)
    sandbox = SandboxService(tmp_path / "state/sandbox", config.tools.sandbox, FileAccessGuard())
    executor = _build_tools(config, None, sandbox=sandbox)
    sessions = SessionManager(tmp_path / "sessions")
    proxy = FinalProxy()
    services = build_runtime_services(config=config, project_root=tmp_path, identity=identity, llm_proxy=proxy,
                                      tool_executor=executor, session_manager=sessions, skill_registry=None,
                                      agent_registry=registry, preferred_model="synthetic", sandbox=sandbox)
    return services, executor, identity, registry, sessions, proxy, config, sandbox


async def test_foreground_freezes_restricted_tools_and_next_message_returns_to_role(setup):
    services, executor, identity, registry, sessions, proxy, config, sandbox = setup
    interaction = SessionInteractionService(sessions, registry, services.coordinator,
                                            run_repository=services.run_repository)
    assert services.engine._release_sandbox == sandbox.release
    assert services.engine._sandbox_commit_guard == sandbox.commit_guard
    assert services.engine._confirm_sandbox == sandbox.confirm_cleanup
    assert sandbox.run_repository is services.run_repository
    session = await sessions.create(agent_id=identity.agent_id, model="synthetic")
    first = await interaction.submit(session, "/sandbox 仅查看环境")
    isolated = await interaction.get_run(session.id, first.run_id)
    assert isolated.execution_binding.sandbox_id
    assert {item["name"] for item in isolated.policy.policy_data["tools"]} == set(SANDBOX_TOOLS)
    assert set(isolated.policy.policy_data["default_tool_names"]) == set(SANDBOX_TOOLS)
    assert any("本地离线沙箱" in (msg.content or "") for msg in proxy.calls[0])
    second = await interaction.submit(session, "普通请求")
    ordinary = await interaction.get_run(session.id, second.run_id)
    assert ordinary.execution_binding is None
    assert [item["name"] for item in ordinary.policy.policy_data["tools"]] == ["builtin.process.execute"]
    config.tools.disabled_tools.append("builtin.sandbox.execute")
    with pytest.raises(ValueError, match="未启用隔离执行"):
        await interaction.submit(session, "/sandbox 角色已撤权")
    assert len(proxy.calls) == 2


async def test_background_build_pins_execution_and_persists_without_host_grants(tmp_path, setup):
    services, executor, identity, registry, *_, sandbox = setup
    tasks = SqlitePersonalTaskRepository(tmp_path / "business" / "job.sqlite3")
    await tasks.initialize(new_standalone=True)
    repository = SqliteBackgroundRepository(tasks)
    jobs = BackgroundService(repository, workspace_root=tmp_path)
    command = CreateJobInput.model_validate({
        "title": "汇总", "objective": "/sandbox 汇总数据", "instructions": "给出结果",
        "schedule": {"kind": "immediate"},
    })
    receipt = await jobs.create_job(command, SourceRef(SourceEntry.WORKBENCH, "s", "r", "c"), "r:c")
    now = datetime.now(UTC) + timedelta(seconds=1)
    await repository.enqueue_due_job(receipt.id, now, False)
    execution = await repository.claim_execution(receipt.id, now)
    adapter = BackgroundRuntimeAdapter(
        run_repository=services.run_repository, checkpoint_repository=services.checkpoint_repository,
        approval_repository=services.approval_repository, coordinator=services.coordinator,
        cancellation_service=services.cancellation_service, tool_recovery=services.tool_recovery,
        agent_registry=registry, background_identity=identity, granted_tool_names=executor.granted_tool_names,
        model_id="synthetic", workspace_root=tmp_path,
    )
    snapshot = execution.job_snapshot
    ordinary = replace(snapshot, job=replace(snapshot.job, objective="普通任务"))
    assert adapter.build_request(replace(execution, job_snapshot=ordinary), None).execution_binding.sandbox_id is None
    request = adapter.build_request(execution, None)
    binding = request.execution_binding
    assert binding.sandbox_id and set(binding.allowed_tool_names) == set(SANDBOX_TOOLS)
    assert binding == adapter.build_request(execution, None).execution_binding
    assert binding.file_guard_required and binding.credential_refs == ()
    assert dict(binding.policy_ceiling) == {"process.exec": "deny", "network.http": "deny"}
    raw = json.dumps(request.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    await repository.save_execution_request(execution.id, raw, hashlib.sha256(raw.encode()).hexdigest())
    saved = await repository.load_execution_record(execution.id)
    restored = run_request_from_dict(json.loads(saved.request_json))
    assert restored.execution_binding == binding
    sandbox.guard.artifacts = BackgroundArtifactService(repository, tmp_path)
    sandbox.backend = AsyncMock()
    sandbox.backend.image_id.return_value = "sha256:" + "f" * 64
    sandbox.backend.create.return_value = "a" * 64
    sandbox.backend.read_output.return_value = b"7"
    steps = iter([
        ToolCall("open", IMPORT, {"environment": "python", "inputs": [], "outputs": ["result.txt"],
                                  "return_output": False}),
        ToolCall("return", EXPORT, {"filename": "result.txt"}),
    ])

    async def model(*_):
        call = next(steps, None)
        return RunMessage(call.call_id if call else "end", 0, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT,
                          "" if call else "已结束", tool_calls=(call,) if call else ())

    services.engine._llm_port = SimpleNamespace(complete=model)
    try:
        waiting = await services.coordinator.submit(restored)
        assert waiting.state.is_waiting_approval(), waiting
        path, preview, reason = await services.coordinator.inspect_approval(waiting.approval_id)
        assert path is reason is None and "result.txt" in preview and "仅返回退出码" in preview
        result = await services.coordinator.resolve_approval(waiting.approval_id, True)
        inspection = await adapter.inspect(result.run_id)
        artifacts, unavailable = await sandbox.guard.artifacts.reconcile(saved, (inspection,))
        assert not unavailable and len(artifacts) == 1, inspection.ledger
        assert (await sandbox.guard.artifacts.read(artifacts[0].id))[1] == b"7"
        sandbox.backend.remove.assert_awaited_once()
    finally:
        await sandbox.shutdown()
