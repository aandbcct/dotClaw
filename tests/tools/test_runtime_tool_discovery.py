"""前后台共用工具发现、加载和本轮授权边界。"""

import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from dotclaw.common.tool_replay import ToolReplayPolicy, ToolSideEffect
from dotclaw.runtime.domain.scope import ExecutionBinding, RunScope, RunScopeKind
from dotclaw.tools.base import ToolExecutionContext, ToolResult
from dotclaw.tools.discovery import register_discovery_tools
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.policy import PolicyDecision, PolicyEngine, default_policy_scope
from dotclaw.tools.registry import ToolRegistry
from tests.tools.test_tools_registry import _StubHandler

DISCOVER = "builtin.tools.discover"
LOAD = "builtin.tools.load"
DEFAULTS = (DISCOVER, LOAD, "resident")
TARGET = "tools.query"


@pytest.fixture(params=[RunScopeKind.ASSISTANT, RunScopeKind.BACKGROUND])
def catalog(request, tmp_path):
    registry = ToolRegistry()
    register_discovery_tools(registry)
    descriptions = {
        DISCOVER: "发现", LOAD: "加载", "resident": "常驻查询", TARGET: "Search 查询",
        "hidden": "禁止公开", "disabled": "已经禁用", "denied": "全局拒绝",
        "restricted": "父级限制", "delegate": "委派给其他身份",
    }
    for name in descriptions.keys() - {DISCOVER, LOAD, "delegate"}:
        handler = _StubHandler(name)
        handler.definition().description = "未冻结的新描述"
        handler.execute = AsyncMock(return_value=ToolResult(output="已执行"))
        registry.register(handler)
    registry.get("denied").definition().policy_profile = "workspace.write"
    registry.get("restricted").definition().policy_profile = "workspace.read"
    registry.set_enabled("disabled", False)
    scope = default_policy_scope(str(tmp_path))
    scope.global_rules["workspace.write"] = PolicyDecision.DENY
    grants = {"worker": tuple(name for name in descriptions if name != "hidden"), "parent": tuple(descriptions)}
    executor = ToolExecutor(
        registry, policy_engine=PolicyEngine(scope), agent_tools_resolver=grants.__getitem__,
        agent_policy_resolver=lambda _: {},
    )
    frozen = executor.policy_snapshot("worker")
    parent = executor.policy_snapshot("parent")
    parent["agent_rules"]["workspace.read"] = "deny"
    frozen["parents"] = [parent]
    binding = ExecutionBinding(str(tmp_path), None, tuple(descriptions), (), True) if request.param is RunScopeKind.BACKGROUND else None
    context = ToolExecutionContext(
        agent_id="worker", agentrun_id="run", scope=RunScope(request.param, "owner", "context"),
        execution_binding=binding, available_tool_names=DEFAULTS, default_tool_names=DEFAULTS,
        granted_tool_descriptions=descriptions, frozen_policy=frozen,
    )
    return executor, context, grants


def test_discovery_tools_are_registered_with_only_public_arguments():
    registry = ToolRegistry()
    register_discovery_tools(registry)
    for name, field in ((DISCOVER, "query"), (LOAD, "names")):
        definition = registry.get(name).definition()
        assert definition.side_effect is ToolSideEffect.NONE
        assert definition.replay_policy is ToolReplayPolicy.SAFE_RETRY
        assert set(definition.parameters["properties"]) == ({"query", "limit", "offset", "load"} if name == DISCOVER else {field})
        assert definition.parameters["additionalProperties"] is False
        assert definition.parameters["required"] == [field]


@pytest.mark.asyncio
async def test_discover_uses_frozen_descriptions_and_filters_permissions(catalog):
    executor, context, _ = catalog
    for query in ("sEArCH", "TOOLS.QUERY", "查询", "hidden 禁止公开 disabled denied restricted 常驻查询 查询"):
        result = await executor.execute_for_runtime(DISCOVER, {"query": query}, context, approved=False)
        assert json.loads(result.output)["tools"] == [{"name": TARGET, "description": "Search 查询", "loaded": False}]
    for query in ("", " \t\n "):
        result = await executor.execute_for_runtime(DISCOVER, {"query": query}, context, approved=False)
        assert [item["name"] for item in json.loads(result.output)["tools"]] == ["delegate", TARGET]
    result = await executor.execute_for_runtime(DISCOVER, {"query": "未冻结"}, context, approved=False)
    assert json.loads(result.output)["tools"] == []
    executor.registry.get(TARGET).execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_discover_matches_any_whitespace_separated_keyword():
    registry = ToolRegistry()
    register_discovery_tools(registry)
    name = "builtin.files.list_directory"
    registry.register(_StubHandler(name))
    executor = ToolExecutor(registry)
    context = ToolExecutionContext(
        available_tool_names=(DISCOVER, LOAD), default_tool_names=(DISCOVER, LOAD),
        granted_tool_descriptions={name: "列出目录内容。"},
    )
    for query in ("workspace filesystem list directory enumerate files", "附件\t目录\n报告"):
        result = await executor.execute_for_runtime(DISCOVER, {"query": query}, context, approved=False)
        assert [item["name"] for item in json.loads(result.output)["tools"]] == [name]
    result = await executor.execute_for_runtime(DISCOVER, {"query": "附件 报告"}, context, approved=False)
    assert json.loads(result.output)["tools"] == []


@pytest.mark.asyncio
async def test_load_is_only_a_receipt_and_next_request_can_use_the_tool(catalog):
    executor, context, grants = catalog
    names = [TARGET, "resident", "hidden", "unknown", "disabled", TARGET, "denied", "restricted", LOAD, "delegate"]
    result = await executor.execute_for_runtime(LOAD, {"names": names}, context, approved=False)
    assert json.loads(result.output) == {
        "loaded": [TARGET, "delegate"], "already_loaded": ["resident", LOAD],
        "unavailable": ["hidden", "unknown", "disabled", "denied", "restricted"],
    }
    assert context.available_tool_names == DEFAULTS
    preflight = await executor.preflight_for_runtime(TARGET, {}, context, approved=True)
    result = await executor.execute_for_runtime(TARGET, {}, context, approved=True)
    assert preflight.error_code == result.error_code == "POLICY_DENIED"
    executor.registry.get(TARGET).execute.assert_not_awaited()
    later = replace(context, available_tool_names=(*DEFAULTS, TARGET))
    already = await executor.execute_for_runtime(LOAD, {"names": [TARGET, TARGET]}, later, approved=False)
    assert json.loads(already.output) == {"loaded": [], "already_loaded": [TARGET], "unavailable": []}
    found = await executor.execute_for_runtime(DISCOVER, {"query": "查询"}, later, approved=False)
    assert json.loads(found.output)["tools"][0]["loaded"] is True
    assert (await executor.execute_for_runtime(TARGET, {}, later, approved=False)).output == "已执行"
    grants["parent"] = DEFAULTS
    revoked = await executor.execute_for_runtime(LOAD, {"names": [TARGET]}, later, approved=False)
    assert json.loads(revoked.output)["unavailable"] == [TARGET]
    assert (await executor.execute_for_runtime(TARGET, {}, later, approved=True)).is_error
    executor.registry.get(TARGET).execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_bound_permissions_and_approval_are_enforced_after_load(catalog):
    executor, context, _ = catalog
    executor.registry.get(TARGET).definition().policy_profile = "process.exec"
    limited = replace(context, execution_binding=ExecutionBinding(None, None, DEFAULTS, (), False))
    denied = await executor.execute_for_runtime(LOAD, {"names": [TARGET]}, limited, approved=False)
    assert json.loads(denied.output)["unavailable"] == [TARGET]
    receipt = await executor.execute_for_runtime(LOAD, {"names": [TARGET]}, context, approved=False)
    assert json.loads(receipt.output)["loaded"] == [TARGET]
    later = replace(context, available_tool_names=(*DEFAULTS, TARGET))
    result = await executor.execute_for_runtime(TARGET, {"command": "sample"}, later, approved=False)
    assert result.approval_required
    executor.registry.get(TARGET).execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_discovery_returns_ten_sorted_and_does_not_leak_across_runs():
    registry = ToolRegistry()
    register_discovery_tools(registry)
    candidates = [f"item.{n:02}" for n in reversed(range(12))]
    for name in candidates:
        registry.register(_StubHandler(name))
    executor = ToolExecutor(registry)
    context = ToolExecutionContext(
        available_tool_names=(DISCOVER, LOAD, "item.00"), default_tool_names=(DISCOVER, LOAD),
        granted_tool_descriptions={name: "候选" for name in candidates},
    )
    for query in ("item", "未命中 ITEM 候选", " \t"):
        result = await executor.execute_for_runtime(DISCOVER, {"query": query}, context, approved=False)
        items = json.loads(result.output)["tools"]
        assert [item["name"] for item in items] == sorted(candidates)[:10]
        assert [item["name"] for item in items if item["loaded"]] == ["item.00"]
    new_run = replace(context, agentrun_id="new", available_tool_names=(DISCOVER, LOAD))
    receipt = await executor.execute_for_runtime(LOAD, {"names": ["item.00"]}, new_run, approved=False)
    assert json.loads(receipt.output)["loaded"] == ["item.00"]
    forged = await executor.execute_for_runtime(LOAD, {"names": [], "granted_tool_descriptions": {}}, new_run, approved=False)
    assert forged.error_code == "INVALID_ARGUMENTS"
    denied = await executor.execute_for_runtime(LOAD, {"names": []}, replace(new_run, available_tool_names=()), approved=True)
    assert denied.error_code == "POLICY_DENIED"


@pytest.mark.asyncio
async def test_discovery_prioritizes_casefold_exact_name_within_authorized_nonresident_tools():
    registry = ToolRegistry()
    register_discovery_tools(registry)
    weak_candidates = [f"weak.{n:02}" for n in reversed(range(12))]
    exact_name = "z.Exact.Tool"
    resident_name = "a.resident"
    for name in (*weak_candidates, exact_name, resident_name):
        registry.register(_StubHandler(name))
    executor = ToolExecutor(registry)
    context = ToolExecutionContext(
        available_tool_names=(DISCOVER, LOAD), default_tool_names=(DISCOVER, LOAD, resident_name),
        granted_tool_descriptions={
            **{name: "weak match" for name in weak_candidates},
            exact_name: "other description",
            resident_name: "resident match",
        },
    )

    result = await executor.execute_for_runtime(
        DISCOVER, {"query": "weak Z.EXACT.TOOL resident"}, context, approved=False,
    )

    assert [item["name"] for item in json.loads(result.output)["tools"]] == [exact_name, *sorted(weak_candidates)[:9]]


@pytest.mark.asyncio
async def test_discovery_page_receipt_and_bounds():
    registry = ToolRegistry()
    register_discovery_tools(registry)
    handler = registry.get(DISCOVER)
    context = ToolExecutionContext(
        available_tool_names=(*DEFAULTS, "b"), default_tool_names=DEFAULTS,
        granted_tool_descriptions={name: "查询" for name in ("a", "b", "c", "d", "resident")},
    )
    args = {"query": "查询", "offset": 1, "limit": 2}
    page = json.loads((await handler.execute(args, context)).output)
    assert page == {
        "total": 4, "has_more": True,
        "tools": [{"name": "b", "description": "查询", "loaded": True},
                  {"name": "c", "description": "查询", "loaded": False}],
        "loaded": [], "already_loaded": [], "unavailable": [],
    }
    args["load"] = True
    assert json.loads((await handler.execute(args, context)).output) == {
        **page, "loaded": ["c"], "already_loaded": ["b"],
    }
    limited = replace(context, available_tool_names=(DISCOVER, "b"))
    assert json.loads((await handler.execute(args, limited)).output) == page
    end = json.loads((await handler.execute({**args, "offset": 4}, context)).output)
    assert end == {**page, "has_more": False, "tools": []}
    for invalid in ({"limit": 0}, {"limit": 11}, {"offset": -1}, {"limit": True}, {"load": "false"}):
        assert (await handler.execute({**args, **invalid}, context)).error_code == "INVALID_ARGUMENTS"


@pytest.mark.asyncio
async def test_discovery_parameter_hints_are_filtered_before_ranking():
    registry = ToolRegistry()
    register_discovery_tools(registry)
    hint = {"properties": {"config": {"anyOf": [{"properties": {
        "tracking_number": {"description": "物流单号", "default": "忽略默认值"},
    }}]}}}
    context = ToolExecutionContext(
        default_tool_names=DEFAULTS,
        granted_tool_descriptions={"parcel": "包裹", "resident": "物流"},
        granted_tool_parameters={name: hint for name in ("parcel", "resident", "hidden")},
    )
    handler = registry.get(DISCOVER)
    for query in ("帮我用物流单号查一下", "TRACKING_number"):
        result = json.loads((await handler.execute({"query": query}, context)).output)
        assert result["total"] == 1
        assert result["tools"] == [{"name": "parcel", "description": "包裹", "loaded": False}]
    assert json.loads((await handler.execute({"query": "忽略默认值"}, context)).output)["total"] == 0
@pytest.mark.asyncio
async def test_load_decodes_one_array_layer_and_still_checks_permissions(catalog):
    executor, context, _ = catalog
    raw = json.dumps([TARGET, "hidden", TARGET])
    loaded = await executor.execute_for_runtime(LOAD, {"names": raw}, context, approved=False)
    assert json.loads(loaded.output) == {"loaded": [TARGET], "already_loaded": [], "unavailable": ["hidden"]}
    for malformed in ["[", TARGET, json.dumps(raw), "[1]", '[{"name":"hidden"}]']:
        result = await executor.execute_for_runtime(LOAD, {"names": malformed}, context, approved=False)
        assert result.error_code == "INVALID_ARGUMENTS"
