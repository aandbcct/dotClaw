"""真实宿主启动时校验后台身份包含虚拟委派与受策略限制的搜索工具。"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from dotclaw.bootstrap import application_host
from dotclaw.config.settings import Config, ModelConfig, RouterConfig


class _HostModel:
    router_config = RouterConfig(models={"host-test-model": ModelConfig(model_id="host-test-model")})

    def models_for_purpose(self, purpose="chat"):
        return ("host-test-model",)

    def preferred_model(self, purpose="chat"):
        return "host-test-model"


@pytest.mark.asyncio
async def test_host_accepts_virtual_delegate_and_registered_search_when_network_disabled(tmp_path: Path, monkeypatch) -> None:
    project_root = Path(__file__).parents[2]
    identity_dir = tmp_path / ".dotclaw" / "agentConfig"
    identity_dir.mkdir(parents=True)
    for name in ("default.yaml", "personal-assistant.yaml", "background-default.yaml"):
        shutil.copyfile(project_root / ".dotclaw" / "agentConfig" / name, identity_dir / name)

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

    await host.initialize()
    try:
        identity = host._agent_registry.get("background-default")
        assert "delegate" in identity.allowed_tools
        assert "builtin.web.search" in identity.allowed_tools
        assert host._tool_executor.registry.get("builtin.web.search") is not None
        assert "tavily" not in host._tool_executor.policy_engine.scope.network_services
    finally:
        await host.shutdown()
