"""权限配置、旧配置副本迁移及运行冻结。"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from dotclaw.agent.identity import AgentIdentity, load_agent_config
from dotclaw.config.migrate_rbac import migrate
from dotclaw.config.settings import Config, _parse_rbac, load_config
from dotclaw.orchestration.registry import AgentRegistry
from dotclaw.runtime.adapters.agent_policy_resolver import AgentPolicyResolver
from dotclaw.runtime.domain.scope import ExecutionBinding, RunProfile
from dotclaw.tools.base import ToolDefinition


@pytest.mark.parametrize("role", [
    {"tools": ["*"]}, {"tools": "read"}, {"tools": [], "rules": {"workspace.read": "maybe"}},
    {"tools": [], "inherit": "worker"},
])
def test_invalid_roles_fail(role):
    with pytest.raises(ValueError, match="rbac"):
        _parse_rbac({"roles": {"worker": role}})


def test_missing_ambiguous_or_unknown_binding_fails(tmp_path):
    with pytest.raises(ValueError, match="缺少身份"):
        _parse_rbac({}).role_for("default")
    with pytest.raises(ValueError, match="已定义角色"):
        _parse_rbac({"bindings": {"default": "missing"}})
    config = tmp_path / "duplicate.yaml"
    config.write_text("rbac:\n  bindings:\n    default: a\n    default: b\n", encoding="utf-8")
    with pytest.raises(ValueError, match="重复键"):
        load_config(config)


def test_migrate_to_new_directory_preserves_exclusions_and_rules(tmp_path):
    cards = tmp_path / ".dotclaw/agentConfig"
    cards.mkdir(parents=True)
    (tmp_path / "config.yaml").write_text("tools: {}\n", encoding="utf-8")
    inventory = tmp_path / "names.txt"
    inventory.write_text("read\nbuiltin.assistant.query\nbuiltin.background.save_artifact\n", encoding="utf-8")
    for agent, tools in (("default", []), ("personal-assistant", ["builtin.assistant.query"]), ("other", ["read_file"])):
        (cards / f"{agent}.yaml").write_text(yaml.safe_dump({
            "agent_id": agent, "allowed_tools": tools, "policy_rules": {"workspace.write": "deny"},
        }), encoding="utf-8")
    target = tmp_path / "new"
    migrate(tmp_path, inventory, target)
    roles = load_config(target / "config.yaml").rbac
    assert roles.role_for("default").tools == ("read",)
    assert roles.role_for("default").rules == {"workspace.write": "deny"}
    assert roles.role_for("other").tools == ()
    assert roles.role_for("personal-assistant").tools == ("builtin.assistant.query",)
    assert load_agent_config(path=target / ".dotclaw/agentConfig/default.yaml").default_tools == ["read"]
    with pytest.raises(ValueError, match="尚未迁移"):
        load_agent_config(path=cards / "default.yaml")
    with pytest.raises(FileExistsError):
        migrate(tmp_path, inventory, target)


@pytest.mark.asyncio
async def test_shared_role_distinct_defaults_and_parent_snapshot(tmp_path: Path):
    registry = AgentRegistry()
    a = AgentIdentity("a", default_tools=["read", "forbidden"])
    b = AgentIdentity("b", default_tools=[])
    registry.register(a)
    registry.register(b)
    roles = _parse_rbac({"bindings": {"a": "worker", "b": "worker"},
                         "roles": {"worker": {"tools": ["read", "delegate"]}}})
    executor = SimpleNamespace(
        snapshot_definitions=lambda: (ToolDefinition("read", "读取"), ToolDefinition("forbidden", "未授权")),
        granted_tool_names=lambda agent: roles.role_for(agent).tools,
        policy_snapshot=lambda agent: {"agent_id": agent, "agent_rules": {}},
    )
    parent = SimpleNamespace(agent_id="a", policy=SimpleNamespace(policy_data={"resource_policy": {
        "agent_id": "a", "agent_rules": {"workspace.write": "deny"}, "parents": [{"agent_id": "old"}],
    }}))
    resolver = AgentPolicyResolver(a, Config(), executor, tmp_path, registry,
                                   run_repository=SimpleNamespace(find_run=AsyncMock(return_value=parent)))
    request = SimpleNamespace(profile=RunProfile(("tools", "available_agents"), "", 1, False),
                              model_id="model", agent_id="a", parent_run_id=None, memory_input=None,
                              execution_binding=ExecutionBinding(".", None, ("read", "delegate"), (), False))
    first = (await resolver.resolve(request)).policy_data
    request.agent_id, request.parent_run_id = "b", "parent-run"
    second = (await resolver.resolve(request)).policy_data
    assert [item["name"] for item in first["tools"]] == ["read", "delegate"]
    assert first["tools"] == second["tools"]
    assert first["default_tool_names"] == ["read"] and second["default_tool_names"] == []
    assert second["resource_policy"]["parents"] == [
        {"agent_id": "old"}, {"agent_id": "a", "agent_rules": {"workspace.write": "deny"}},
    ]
    request.profile = RunProfile((), "", 1, False)
    assert (await resolver.resolve(request)).policy_data["tools"] == []
