"""真实宿主启动时分开校验角色授权、首轮常驻和预算。"""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from dotclaw.bootstrap import application_host
from dotclaw.config.settings import Config, ModelConfig, RouterConfig, load_config
from dotclaw.runtime.adapters.agent_policy_resolver import AgentPolicyResolver


class _HostModel:
    router_config = RouterConfig(models={"host-test-model": ModelConfig(model_id="host-test-model")})

    def models_for_purpose(self, purpose="chat"):
        return ("host-test-model",)

    def preferred_model(self, purpose="chat"):
        return "host-test-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("omit_default", [False, True])
async def test_host_separates_default_tools_from_role_grants(tmp_path: Path, monkeypatch, caplog, omit_default: bool) -> None:
    project_root = Path(__file__).parents[2]
    identity_dir = tmp_path / ".dotclaw" / "agentConfig"
    identity_dir.mkdir(parents=True)
    for name in ("default.yaml", "personal-assistant.yaml", "background-default.yaml"):
        shutil.copyfile(project_root / ".dotclaw" / "agentConfig" / name, identity_dir / name)

    # 添加越权常驻项、移除有权常驻项都不改变角色授权。
    assistant_path = identity_dir / "personal-assistant.yaml"
    content = assistant_path.read_text(encoding="utf-8").replace(
        "default_tools:\n", "default_tools:\n  - builtin.math.calculate\n"
    )
    if omit_default:
        content = content.replace("  - builtin.assistant.tasks.query\n", "")
    assistant_path.write_text(content, encoding="utf-8")

    config = Config()
    sample = load_config(project_root / "config.example.yaml")
    config.rbac = sample.rbac
    if omit_default:
        # 模拟仍使用旧工作台权限，但已换为新版默认角色卡。
        old = config.rbac.role_for("default")
        config.rbac.roles["workbench"] = replace(old, tools=tuple(t for t in old.tools if t not in {
            "builtin.tools.discover", "builtin.tools.load",
        }))
    config.tools.task_templates = sample.tools.task_templates
    config.session.directory = str(tmp_path / "sessions")
    config.runtime.directory = str(tmp_path / "runtime")
    config.personal_tasks.database_path = str(tmp_path / "tasks.sqlite3")
    config.personal_tasks.followup_enabled = False
    config.background.workspace_root = str(tmp_path / "workspace")
    config.tools.policy.workspace_root = str(tmp_path / "workspace")
    config.tools.mcp_enabled = False
    config.tools.network.tavily.enabled = False
    config.skills.enabled = False
    config.scheduler.enabled = False
    config.debug.log_file = str(tmp_path / "host.log")
    monkeypatch.setattr(application_host, "_build_llm", lambda *_: _HostModel())
    host = application_host.ApplicationHost(config, tmp_path)

    await host.initialize()
    try:
        assert ("身份 default 缺少按需加载入口" in caplog.text) is omit_default
        granted = host.tool_executor.granted_tool_names("default")
        assert ("builtin.tools.load" in granted) is not omit_default
        assert "builtin.files.read_text" in granted
        identity = host._agent_registry.get("background-default")
        assert set(identity.default_tools) == {
            "builtin.tools.discover", "builtin.tools.load", "builtin.files.read_text", "builtin.background.save_artifact",
            "builtin.memory.lookup",
        }
        grants = set(host.tool_executor.granted_tool_names(identity.agent_id))
        # 常驻偏好不构成授权，未配置共享记忆时没有档案工具。
        assert {"delegate", "builtin.files.list_directory", *identity.default_tools} - {"builtin.memory.lookup"} <= grants
        assert not {"builtin.memory.lookup", "builtin.memory.change"} & grants
        assert host._tool_executor.registry.get("builtin.web.search") is not None
        assert "tavily" not in host._tool_executor.policy_engine.scope.network_services
        assistant = host._agent_registry.get("personal-assistant")
        resolver = AgentPolicyResolver(assistant, config, host._tool_executor, tmp_path)
        frozen = tuple(resolver._allowed_definitions(assistant))
        names = {item.name for item in frozen}
        assert "builtin.assistant.tasks.query" in names
        assert ("builtin.assistant.tasks.query" in assistant.default_tools) is not omit_default
        assert not {"builtin.web.search", "builtin.math.calculate"} & names
        assert "builtin.process.execute" not in names
        budget = {item.name for item in host.assistant_entry_service._default_tools()}
        assert {"builtin.files.read_text", "builtin.files.write_text", "builtin.results.read",
                "builtin.tools.authorize", "builtin.web.read"} <= names - budget
        assert budget == names.intersection(assistant.default_tools)
        assert "builtin.assistant.reminders.create" in names - budget
        assert {"builtin.tools.discover", "builtin.tools.load"} <= budget
        host._tool_executor.registry.set_enabled("builtin.assistant.tasks.query", False)
        assert "builtin.assistant.tasks.query" not in {item.name for item in host.assistant_entry_service._default_tools()}
        assert "builtin.assistant.tasks.query" not in {item.name for item in resolver._allowed_definitions(assistant)}
        assert "builtin.assistant.tasks.query" in {item.name for item in frozen}
    finally:
        await host.shutdown()
