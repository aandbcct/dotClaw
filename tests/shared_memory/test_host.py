"""共享记忆组合根回归。全部持久数据与模型、Hub 传输隔离。"""

from pathlib import Path
from shutil import copyfile
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from dotclaw.bootstrap import application_host
from dotclaw.bootstrap._host_components import _build_knowledge
from dotclaw.config.settings import Config, _raw_to_config
from tests.runtime_v2.test_phase2_application_host import _FakeLLM


ROOT = Path(__file__).parents[2]
SHARED = dict(
    base_url="http://test.invalid/v1/hub", instance_id="synthetic", app_id="default",
    user_id="default", client_id="dotclaw-test", token_env="SYNTHETIC_HUB_TOKEN",
)


def test_shared_settings_require_partition():
    with pytest.raises(ValueError, match="shared_memory.user_id"):
        _raw_to_config({"shared_memory": {**SHARED, "user_id": " "}})


def test_never_open_mixed_index(tmp_path):
    config = Config()
    config.knowledge.db_path = "./old/../data/memory/memory.db"
    with pytest.raises(ValueError, match="memory.db_path"):
        _build_knowledge(config, None, tmp_path)
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("mode", ["disabled", "offline", "missing_token"])
async def test_isolated_host(tmp_path, monkeypatch, mode):
    raw = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    if mode != "disabled":
        raw["shared_memory"] = SHARED
    config = _raw_to_config(raw)
    config.session.directory = str(tmp_path / "sessions")
    config.runtime.directory = str(tmp_path / "runtime")
    config.personal_tasks.database_path = str(tmp_path / "tasks.sqlite3")
    config.personal_tasks.followup_enabled = config.personal_tasks.native_notifications_enabled = False
    config.background.workspace_root = config.tools.policy.workspace_root = str(tmp_path / "workspace")
    config.tools.mcp_enabled = config.skills.enabled = config.background.enabled = False
    config.debug.log_file = str(tmp_path / "host.log")
    config.knowledge.embedding_dimensions = 2
    (tmp_path / "model_router_config.yaml").write_text(
        "models:\n  preferred-model:\n    model_id: preferred-model\n    tokenizer_encoding: cl100k_base\n",
        encoding="utf-8",
    )
    agents = tmp_path / ".dotclaw" / "agentConfig"
    agents.mkdir(parents=True)
    for name in ("personal-assistant.yaml", "default.yaml"):
        copyfile(ROOT / ".dotclaw" / "agentConfig" / name, agents / name)
    knowledge = tmp_path / "skills" / "knowledge"
    knowledge.mkdir(parents=True)
    (knowledge / "guide.md").write_text("syntheticguide 操作步骤", encoding="utf-8")
    model = _FakeLLM()
    model.embed = AsyncMock(return_value=[[1.0, 0.0]])
    monkeypatch.setattr(application_host, "_build_llm", lambda *_: model)
    monkeypatch.delenv(SHARED["token_env"], raising=False)
    if mode == "offline":
        monkeypatch.setenv(SHARED["token_env"], "fixture-token")
    requests = []

    async def offline(self, request, **kwargs):
        requests.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer fixture-token"
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx.AsyncClient, "send", offline)
    host = application_host.ApplicationHost(config, tmp_path)
    try:
        await host.initialize()
        assert host.assistant_history_service is not None
        assert host.assistant_service is not None
        assert requests == (["/v1/hub/identity"] if mode == "offline" else [])
        if mode == "disabled":
            assert host._shared_memory is None
            return
        assert host.memory_dream is None
        assert not config.memory.get_db_path(tmp_path).exists()
        assert not {"builtin.memory.read", "builtin.memory.write"} & set(host.tool_executor.registry.all_names())
        assert host.assistant_history_service._dimensions == 2
        dependencies = host._context_port._dependencies
        assert dependencies.memory_manager is None
        assert "操作步骤" in await dependencies.knowledge_base.search("syntheticguide")
        assert config.knowledge.get_db_path(tmp_path).is_file()
        assert "fixture-token" not in Path(config.debug.log_file).read_text(encoding="utf-8")
    finally:
        await host.shutdown()
    assert host._shared_memory is host._knowledge_base is None
