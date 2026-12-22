"""共享记忆组合根回归。全部持久数据与模型、Hub 传输隔离。"""

from pathlib import Path
from shutil import copyfile
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from dotclaw.bootstrap import application_host
from dotclaw.bootstrap._host_components import _build_knowledge, _build_llm
from dotclaw.config.settings import Config, _raw_to_config
from tests.runtime_v2.test_phase2_application_host import _FakeLLM


ROOT = Path(__file__).parents[2]
SHARED = dict(
    base_url="http://test.invalid/v1/hub", instance_id="synthetic", app_id="default",
    user_id="default", client_id="dotclaw-test", token_env="SYNTHETIC_HUB_TOKEN",
)


def test_docker_template_can_start_without_embedding_model(tmp_path):
    copyfile(ROOT / "docker/model_router_config.example.yaml", tmp_path / "model_router_config.yaml")
    llm = _build_llm(Config(), tmp_path)
    assert llm.models_for_purpose("embedding") == ()


def test_shared_settings_require_partition():
    with pytest.raises(ValueError, match="shared_memory.user_id"):
        _raw_to_config({"shared_memory": {**SHARED, "user_id": " "}})


def test_unresolved_installation_id_is_not_shared():
    with pytest.raises(ValueError, match="shared_memory.client_id"):
        _raw_to_config({"shared_memory": {**SHARED, "client_id": "dotclaw-${UNKNOWN_INSTALLATION}"}})


def test_never_open_mixed_index(tmp_path):
    config = Config()
    config.knowledge.db_path = "./old/../data/memory/memory.db"
    with pytest.raises(ValueError, match="旧记忆索引"):
        _build_knowledge(config, None, tmp_path)
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("mode", ["disabled", "offline", "missing_token", "legacy", "legacy_grants"])
async def test_isolated_host(tmp_path, monkeypatch, caplog, mode):
    raw = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    if mode not in ("disabled", "legacy"):
        raw["shared_memory"] = SHARED
    old = tmp_path / "private.db"
    if mode.startswith("legacy"):
        old.write_bytes(b"synthetic old data")
        raw["memory"] = {"db_path": str(old), "embedding_api_key": "old-secret"}
        raw["rbac"]["roles"]["workbench"]["tools"] = [
            "builtin.memory.read", "builtin.memory.write", "memory_read", "memory_write", "builtin.files.read_text",
        ]
    config = _raw_to_config(raw)
    if mode.startswith("legacy"):
        assert "旧 memory 配置已停用" in caplog.text and "old-secret" not in caplog.text
        assert not hasattr(config, "memory")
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
        names = set(host.tool_executor.registry.all_names())
        new_tools = {"builtin.memory.lookup", "builtin.memory.change"}
        if mode in ("disabled", "legacy"):
            assert host._shared_memory is None and not new_tools.intersection(names)
        else:
            assert new_tools <= names
        if mode.startswith("legacy"):
            assert old.read_bytes() == b"synthetic old data"
            assert host.tool_executor.granted_tool_names("default") == ("builtin.files.read_text",)
        assert not (tmp_path / "data/memory").exists()
        assert not {"builtin.memory.read", "builtin.memory.write"}.intersection(names)
        assert host.assistant_history_service._dimensions == 2
        dependencies = host._context_port._dependencies
        assert "操作步骤" in await dependencies.knowledge_base.search("syntheticguide")
        assert config.knowledge.get_db_path(tmp_path).is_file()
        assert "fixture-token" not in Path(config.debug.log_file).read_text(encoding="utf-8")
    finally:
        await host.shutdown()
    assert host._shared_memory is host._knowledge_base is None
