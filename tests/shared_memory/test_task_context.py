"""合成受权任务走真实宿主、委派、模型工具槽与运行账本。"""

import asyncio
from dataclasses import replace
from shutil import copyfile

import pytest
import yaml

from dotclaw.config.settings import PermissionRole
from dotclaw.runtime.application.tool_permissions import effective_tool_names
from tests.background.test_execution_contract import _claim_immediate
from tests.shared_memory.live import CHANGE, LOOKUP, ROOT


def _enable_workers(live):
    agents = live.root / ".dotclaw" / "agentConfig"
    default = agents / "default.yaml"
    settings = yaml.safe_load(default.read_text(encoding="utf-8"))
    settings["default_tools"].append("delegate")
    default.write_text(yaml.safe_dump(settings, allow_unicode=True), encoding="utf-8")
    rbac = live.config.rbac
    workbench = rbac.roles["workbench"]
    rbac.roles["workbench"] = replace(workbench, tools=(*workbench.tools, "delegate"))
    rbac.roles["test-worker"] = PermissionRole(("builtin.files.read_text", LOOKUP, CHANGE), {})
    for name in ("developer", "reviewer"):
        rbac.bindings[name] = "test-worker"
        (agents / f"{name}.yaml").write_text(yaml.safe_dump({
            "agent_id": name, "agent_name": name, "default_tools": [LOOKUP, CHANGE, "builtin.files.read_text"],
            "agent_prompt": "只完成交接任务。",
        }), encoding="utf-8")


async def _claim_background(live):
    copyfile(ROOT / ".dotclaw/agentConfig/background-default.yaml",
             live.root / ".dotclaw/agentConfig/background-default.yaml")
    # 模型和代理配置已写入临时根目录。独立建库后，宿主仍需打开刚认领任务的同一个库。
    directory = live.root / "background-data"
    live.config.personal_tasks.database_path = str(directory / "tasks.sqlite3")
    _, _, execution = await _claim_immediate(directory)
    return execution


async def test_background_uses_only_goal_and_relevant_context(live, hub_examples):
    execution = await _claim_background(live)
    live.responses.extend((hub_examples["recall"], hub_examples["hops"]))
    extra = (LOOKUP, {"query": "新错误：库存服务不可用"})
    live.model.steps.extend((extra, extra, "已核查"))
    async with live.open() as host:
        runtime = host._background_coordinator._runtime
        request = runtime.build_request(execution, None)
        assert request.memory_input["task"] == "整理目标材料"
        assert request.memory_input["conditions"] == {"title": "交付说明"}
        assert "session" not in request.memory_input and "auto" not in request.memory_input
        assert LOOKUP in request.execution_binding.allowed_tool_names
        assert CHANGE not in request.execution_binding.allowed_tool_names
        result = await host._runtime_services.coordinator.submit(request)
        assert result.final_message, result
        assert [path for path, _ in live.calls] == ["identity", "recall", "recall"]
        first, second = [body for path, body in live.calls if path == "recall"]
        assert first["query"] == "整理目标材料"
        assert first["context"]["role"] == "background-default"
        assert "读取后给出结论" not in str(first)
        assert second["query"] == "新错误：库存服务不可用"
        assert any("青禾周五开始试用" in m.content for m in live.model.inputs[0][0])
        assert any("库存服务" in m.content for m in live.model.inputs[-1][0])
        assert all(LOOKUP in tools and CHANGE not in tools for _, tools in live.model.inputs)

        # 只授予查询不足以让后台身份独立取材或委派。
        live.config.rbac.roles["worker"] = PermissionRole((LOOKUP, "delegate"), {})
        denied = runtime.build_request(execution, None)
        assert denied.memory_input is None
        assert "memory" not in denied.profile.context_slots
        assert not denied.execution_binding.allowed_tool_names


async def test_background_lookup_waits_for_approval_before_first_recall(live, hub_examples):
    live.config.tools.approval_commands = [LOOKUP]
    execution = await _claim_background(live)
    live.responses.append(hub_examples["recall"])
    live.model.steps.extend([(LOOKUP, {"query": "补查另一项"}), "任务结束"])
    async with live.open() as host:
        request = host._background_coordinator._runtime.build_request(execution, None)
        coordinator = host._runtime_services.coordinator
        pending = await coordinator.submit(request)
        assert pending.approval_id
        assert [path for path, _ in live.calls] == ["identity"]
        messages, tools = live.model.inputs[0]
        assert LOOKUP in tools and not any("青禾周五开始试用" in m.content for m in messages)
        assert (await coordinator.resolve_approval(pending.approval_id, True)).final_message
        assert [path for path, _ in live.calls] == ["identity", "recall"]
        assert live.calls[-1][1]["query"] == "补查另一项"
        assert any("青禾周五开始试用" in m.content for m in live.model.inputs[-1][0])


@pytest.mark.parametrize("access", ["default", "revoked", "approval"])
async def test_delegation_freezes_child_target_without_personal_authority(live, hub_examples, access, monkeypatch):
    _enable_workers(live)
    revoke = access == "revoked"
    if access == "approval":
        live.config.tools.approval_commands = [LOOKUP]
    async with live.open() as host:
        coordinator = host._runtime_services.coordinator
        desk = host.session_interaction
        if revoke:
            delegation = host._runtime_services.engine._delegation_port
            prepare = delegation.prepare

            async def revoke_before_start(request):
                submission = await prepare(request)
                role = live.config.rbac.roles["workbench"]
                live.config.rbac.roles["workbench"] = replace(role, tools=tuple(t for t in role.tools if t != LOOKUP))
                return submission

            monkeypatch.setattr(delegation, "prepare", revoke_before_start)

        for role in ("developer", "reviewer"):
            if access == "default":
                live.responses.append(hub_examples["recall"])
            live.model.steps.extend([
                ("delegate", {"target_agent_id": role, "title": "验收", "objective": "验证青禾进度"}),
                "子任务答复", "汇总完成",
            ])
            parent = await desk.submit(await desk.create_session(), "本人原话不进入子任务查询")
            assert parent.child_run_id, parent
            async with asyncio.timeout(10):
                result = await coordinator.wait_terminal(parent.child_run_id)
            assert result.final_message, result
            child = await host.run_repository.find_run(parent.child_run_id)
            effective = effective_tool_names(child.policy, child.execution_binding, host._tool_executor.granted_tool_names)
            assert CHANGE not in effective
            assert (LOOKUP in effective) == (not revoke)
            messages, tools = live.model.inputs[-1]
            assert (LOOKUP in tools) == (not revoke)
            assert CHANGE not in tools
            assert any("青禾周五开始试用" in m.content for m in messages) == (access == "default")
            if child.memory:
                assert set(child.memory) == {"target", "task", "role"}
                assert child.memory["role"] == role
            assert (await coordinator.resume_delegation(parent.child_run_id)).final_message
        await host._memory_dispatch.drain()
        queries = [body for path, body in live.calls if path == "recall"]
        assert [q["context"]["role"] for q in queries] == (["developer", "reviewer"] if access == "default" else [])
        assert all("本人原话" not in str(q) and "验证青禾进度" in q["query"] for q in queries)
        assert len(live.automatic) == 2
