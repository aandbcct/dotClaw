"""专属审批沿用真实宿主或运行协调器。只用离线连接器、样例站点及受控工具。"""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

import httpx
import pytest

from dotclaw.bootstrap.session_interaction import SessionInteractionService
from dotclaw.connectors import packages
from dotclaw.llm.base import ChatChunk, ChatTextDelta, TextDeltaKind, ToolCall
from dotclaw.runtime.application.dto import DelegationRequest
from dotclaw.runtime.application.run_watch_service import RunWatchService
from dotclaw.runtime.domain.facts import ApprovalStatus
from dotclaw.runtime.domain.scope import RunScopeKind
from tests.background.test_controls import _dispatched
from tests.background.test_execution_contract import _request
from tests.connectors.test_system import _SERVER, _post, system as connector_system
from tests.runtime_v2.test_delegation_lifecycle import _stack
from tests.runtime_v2.test_runtime_engine import ApprovalLLM, ApprovalTool, PolicyPort

from .test_pairing import LOCAL
from .test_system import LocalAssistant, isolated_host


def _decision(approval_id, call_id):
    return {"approval_id": approval_id, "call_id": call_id, "request_id": "other",
            "expected_version": 1, "proposal_hash": "0" * 64, "approved": True}


async def _desktop_only(mobile, desktop, tool, content):
    response = await mobile.phone.post("messages", json={"content": content, "client_request_id": str(uuid4())})
    assert response.status_code == 200
    run = json.loads(response.text.splitlines()[1][6:])["run_id"]
    await asyncio.wait_for(asyncio.gather(*mobile.tasks), 45)
    path = f"runs/{run}"
    original = (await desktop.get(path + "/activity")).raise_for_status().json()
    assert original["status"] == "waiting_approval"
    approval_id = original["approval_id"]
    call = original["approval_call_id"]
    assert any(item["name"] == tool and item["call_id"] == call for item in original["tools"])
    snapshot = (await mobile.phone.get(path + "/activity")).json()
    assert snapshot["approval_kind"] == "desktop" and approval_id not in str(snapshot) and tool not in str(snapshot)
    assert (await mobile.phone.get(path + "/approval")).status_code == 403
    assert (await mobile.phone.post(path + "/approvals/" + approval_id,
                                    json=_decision(approval_id, call))).status_code == 403
    assert (await mobile.phone.post("approvals/" + approval_id, json={"approved": True})).status_code == 404
    assert (await mobile.phone.post("messages", json={"content": "同意", "client_request_id": str(uuid4())})).status_code == 409
    current = (await desktop.get(path + "/activity")).json()
    assert current["approval_id"] == approval_id and current["status"] == "waiting_approval"
    return approval_id


async def test_connector_write_waits_for_original_desktop_confirmation(mobile, connector_system, monkeypatch):
    calls = []

    async def install(directory, spec):
        name, version = spec.package.rsplit("@", 1)
        target = directory / "node_modules" / name
        target.mkdir(parents=True)
        (target / "package.json").write_text(json.dumps({
            "name": name, "version": version, "bin": {spec.command: "fixture.py"},
        }), encoding="utf-8")
        (target / "fixture.py").write_text(_SERVER, encoding="utf-8")
        calls.append(target / "calls.jsonl")

    monkeypatch.setattr(packages, "_install", install)
    monkeypatch.setattr(packages, "_tool", lambda name: Path(sys.executable))
    async with connector_system() as (desktop, host):
        mobile.app.state.host = host
        enabled = await _post(desktop, "todoist/install", values={"token": "offline-test-only"}, write_enabled=True)
        tool, = [item for item in enabled["tools"] if item.endswith(".add_tasks")]
        approval = await _desktop_only(mobile, desktop, tool, "创建测试待办")
        log, = calls
        assert not log.exists()
        response = await desktop.post("approvals/" + approval, json={"approved": True})
        assert "写入回执已核实" in response.text
        assert [json.loads(line) for line in log.read_text().splitlines()] == [["add-tasks", {"title": "offline-test"}]]
        await _post(desktop, "todoist/uninstall")


@pytest.mark.skipif(os.environ.get("DOTCLAW_RUN_BROWSER_TESTS") != "1", reason="仅显式开启后启动离线浏览器")
async def test_browser_batch_waits_for_desktop_approval(mobile, tmp_path, monkeypatch):
    from tests.browser.test_runtime_browser_e2e import _steps, _TOOLS

    model = LocalAssistant()
    steps = _steps()

    async def chat(messages, tools=None, **kwargs):
        results = [message.content for message in messages if message.role == "tool"]
        try:
            call = steps.send(json.loads(results[-1]) if results else None)
        except StopIteration:
            yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, "已收藏两项"),), finish_reason="stop")
            return
        assert call.name in {tool.name for tool in tools}
        model.calls.append(call.name)
        yield ChatChunk(tool_calls=(ToolCall(call.call_id, call.name, json.dumps(call.arguments)),),
                        finish_reason="tool_calls")

    model.chat = chat
    app = isolated_host(tmp_path, monkeypatch, model, browser_tools=_TOOLS)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=LOCAL + "/api/v1/",
    ) as desktop:
        mobile.app.state.host = app.state.host
        approval = await _desktop_only(mobile, desktop, "builtin.browser.authorize", "在离线样例站点核对并收藏两项")
        assert "builtin.browser.submit" not in model.calls
        response = await desktop.post("approvals/" + approval, json={"approved": True})
        assert "已收藏两项" in response.text and model.calls.count("builtin.browser.submit") == 2


async def test_real_background_child_pending_approval_is_not_a_foreground_decision(mobile, tmp_path):
    _, service, _, execution, _ = await _dispatched(tmp_path)
    engine, runs, coordinator, delegation, _ = _stack(tmp_path / "runs", ApprovalLLM(), ("dangerous",))
    engine._tool_port = ApprovalTool()
    engine._policy_port = PolicyPort(("delegate", "dangerous"))
    mobile.host.background_service = service
    mobile.host.session_interaction = SessionInteractionService(
        None, None, coordinator, run_repository=runs, approval_repository=engine._approval_service._repository,
        run_watch_service=RunWatchService(runs, engine._cancellation_service, engine._run_change_notifier, "child"),
    )
    parent = _request(execution)
    parent = replace(parent, execution_binding=replace(parent.execution_binding,
                                                       allowed_tool_names=("delegate", "dangerous")))
    try:
        await coordinator.prepare_run(parent)
        request = DelegationRequest(parent.run_id, parent.run_id, "target-agent", parent.scope, parent.user_message,
                                    source_agent_id=parent.agent_id, source_tool_call_id="delegate-one")
        async with engine._cancellation_service.gate(parent.run_id):
            submission = await delegation.prepare(request)
        run_id = submission.child_run_id
        pending = await coordinator.start_prepared(run_id)
        child = await runs.find_run(run_id)
        assert child.parent_run_id == execution.run_id and child.scope.kind == RunScopeKind.BACKGROUND
        assert pending.state.is_waiting_approval()
        key = pending.approval_id
        approval = await engine._approval_service.find(key)
        assert approval.status is ApprovalStatus.PENDING
        assert (await mobile.host.session_interaction.get_approval_run(key)).run_id == run_id
        assert (await mobile.phone.get(f"runs/{run_id}/activity")).status_code == 404
        assert (await mobile.phone.get(f"runs/{run_id}/approval")).status_code == 404
        assert (await mobile.phone.post(f"runs/{run_id}/approvals/{key}",
                                        json=_decision(key, approval.call_id))).status_code == 404
        assert (await mobile.phone.post(f"executions/{execution.id}/approvals/{key}",
                                        json={"approved": True})).status_code == 404
        assert (await engine._approval_service.find(key)).status is ApprovalStatus.PENDING
        assert engine._tool_port._call_count == 0
        with mobile.history.connection_scope() as connection:
            assert not connection.execute("SELECT 1 FROM background_control_requests").fetchone()
    finally:
        await coordinator.shutdown()
