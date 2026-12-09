"""真实宿主启动时校验后台身份包含虚拟委派与受策略限制的搜索工具。"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from dotclaw.bootstrap import application_host
from dotclaw.config.settings import Config, ModelConfig, RouterConfig
from dotclaw.runtime.adapters.agent_policy_resolver import AgentPolicyResolver


class _HostModel:
    router_config = RouterConfig(models={"host-test-model": ModelConfig(model_id="host-test-model")})

    def models_for_purpose(self, purpose="chat"):
        return ("host-test-model",)

    def preferred_model(self, purpose="chat"):
        return "host-test-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_required", [False, True])
async def test_host_accepts_explicit_assistant_tools_and_requires_business_tools(tmp_path: Path, monkeypatch, missing_required: bool) -> None:
    project_root = Path(__file__).parents[2]
    identity_dir = tmp_path / ".dotclaw" / "agentConfig"
    identity_dir.mkdir(parents=True)
    for name in ("default.yaml", "personal-assistant.yaml", "background-default.yaml"):
        shutil.copyfile(project_root / ".dotclaw" / "agentConfig" / name, identity_dir / name)

    # 普通工具由身份显式绑定，不应由宿主重复限定工具名单。
    assistant_path = identity_dir / "personal-assistant.yaml"
    content = assistant_path.read_text(encoding="utf-8").replace(
        "allowed_tools:\n", "allowed_tools:\n  - builtin.math.calculate\n"
    )
    if missing_required:
        content = content.replace("  - builtin.assistant.tasks.query\n", "")
    assistant_path.write_text(content, encoding="utf-8")

    config = Config()
    config.session.directory = str(tmp_path / "sessions")
    config.runtime.directory = str(tmp_path / "runtime")
    config.personal_tasks.database_path = str(tmp_path / "tasks.sqlite3")
    config.personal_tasks.followup_enabled = False
    config.background.workspace_root = str(tmp_path / "workspace")
    config.tools.policy.workspace_root = str(tmp_path / "workspace")
    config.tools.mcp_enabled = False
    config.tools.network.tavily.enabled = False
    config.skills.enabled = False
    config.memory = None
    config.scheduler.enabled = False
    config.debug.log_file = str(tmp_path / "host.log")
    monkeypatch.setattr(application_host, "_build_llm", lambda *_: _HostModel())
    host = application_host.ApplicationHost(config, tmp_path)

    if missing_required:
        try:
            with pytest.raises(RuntimeError, match="固定助理工具注册与白名单不匹配"):
                await host.initialize()
        finally:
            await host.shutdown()
        return

    await host.initialize()
    try:
        identity = host._agent_registry.get("background-default")
        assert "delegate" in identity.allowed_tools
        assert "builtin.web.search" in identity.allowed_tools
        assert host._tool_executor.registry.get("builtin.web.search") is not None
        assert "tavily" not in host._tool_executor.policy_engine.scope.network_services
        assistant = host._agent_registry.get("personal-assistant")
        resolver = AgentPolicyResolver(assistant, config, host._tool_executor, tmp_path)
        frozen = tuple(resolver._allowed_definitions(assistant))
        names = {item.name for item in frozen}
        assert {"builtin.web.search", "builtin.math.calculate"} <= names
        assert not {"builtin.files.read_text", "builtin.process.execute"} & names
        host._tool_executor.registry.set_enabled("builtin.web.search", False)
        assert "builtin.web.search" not in {item.name for item in resolver._allowed_definitions(assistant)}
        assert "builtin.web.search" in {item.name for item in frozen}
    finally:
        await host.shutdown()
