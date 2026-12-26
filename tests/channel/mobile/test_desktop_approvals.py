"""专属审批沿用真实宿主或运行协调器。只用离线连接器、样例站点及受控工具。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from mcp_types import CallToolResult
import pytest

from dotclaw.agent.identity import AgentIdentity
from dotclaw.background.artifacts import BackgroundArtifactService
from dotclaw.background.coordinator import BackgroundCoordinator
from dotclaw.background.models import ExecutionOutcome
from dotclaw.background.runtime_adapter import BackgroundRuntimeAdapter
from dotclaw.bootstrap.session_interaction import SessionInteractionService
from dotclaw.channel.web.app import create_app
from dotclaw.connectors import packages
from dotclaw.connectors.google_confirmation import GoogleConfirmations
from dotclaw.llm.base import ChatChunk, ChatTextDelta, TextDeltaKind, ToolCall
from dotclaw.runtime.application.run_watch_service import RunWatchService
from dotclaw.runtime.domain.facts import ApprovalStatus, MessageRole, RunMessage, RunMessageKind, ToolCall as RuntimeCall
from dotclaw.runtime.domain.scope import RunScopeKind
from tests.background.test_execution_contract import _request
from tests.connectors.test_google_confirmation import _challenge, _pending
from tests.connectors.test_system import _SERVER, _post, system as connector_system
from tests.runtime_v2.test_delegation_lifecycle import _stack
from tests.runtime_v2.test_runtime_engine import ApprovalLLM, ApprovalTool, PolicyPort

from .test_pairing import LOCAL
from .test_system import LocalAssistant, isolated_host
from .test_tasks_and_inbox import business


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


async def test_google_secondary_confirmation_stays_on_desktop(mobile):
    confirmations = GoogleConfirmations()
    session = AsyncMock()
    denied = CallToolResult(content=[], is_error=True)
    session.call_tool.side_effect = [_challenge(), denied]
    pending = asyncio.create_task(confirmations.call(session, "google_gmail", "send_message", {"body": "离线样例"}))
    form = await _pending(confirmations)
    mobile.host.connectors = SimpleNamespace(confirmations=confirmations, clients={"google_gmail": session})
    app = create_app(host_factory=AsyncMock(return_value=mobile.host))
    suffix = "connectors/google/confirmation"
    path = "/api/v1/" + suffix
    body = {"id": form["id"], "choice": "ALLOW_ONCE"}
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=LOCAL,
    ) as desktop:
        assert (await desktop.get(path)).json()["pending"] == form
        for route in (suffix, "https://127.0.0.1" + path):
            assert (await mobile.phone.get(route)).status_code == 404
            assert (await mobile.phone.post(route, json=body)).status_code == 404
        assert (await desktop.post(path, json=body, headers={"Origin": "https://other.invalid"})).status_code == 403
        assert confirmations.current() == form and not pending.done() and session.call_tool.await_count == 1
        assert (await desktop.post(path, json={**body, "choice": "DENY_ONCE"})).json()["ok"]
        assert await asyncio.wait_for(pending, 5) is denied
        assert session.call_tool.await_count == 2 and confirmations.current() is None
        assert (await desktop.post(path, json=body)).status_code == 409


@pytest.mark.skipif(os.environ.get("DOTCLAW_RUN_BROWSER_TESTS") != "1", reason="仅显式开启后启动离线浏览器")
@pytest.mark.parametrize("batch", [True, False], ids=["batch", "single"])
async def test_browser_waits_for_desktop_approval(mobile, tmp_path, monkeypatch, batch):
    from tests.browser.test_runtime_browser_e2e import _act, _steps, _TOOLS

    def single():
        yield RuntimeCall("load", "builtin.tools.load", {"names": list(browser_tools)})
        page = yield RuntimeCall("open", "builtin.browser.open", {"url": "fixture"})
        page = yield _act(page, "filter")
        row = next(target for target in page["targets"] if "delete" in target["actions"])
        result = yield RuntimeCall("one", "builtin.browser.confirm", {
            "site": page["site"], "revision": page["revision"], "action": "delete",
            "target_id": row["target_id"], "summary": row["summary"],
        })
        assert "delete:" not in result

    model = LocalAssistant()
    browser_tools = _TOOLS if batch else ("builtin.browser.open", "builtin.browser.act", "builtin.browser.confirm")
    steps = _steps() if batch else single()
    answer = "已收藏两项" if batch else "本次未执行"

    async def chat(messages, tools=None, **kwargs):
        results = [message.content for message in messages if message.role == "tool"]
        try:
            # 单次操作在电脑端拒绝，最后一条为拒绝说明。
            if "builtin.browser.confirm" in model.calls:
                call = steps.send(results[-1])
            else:
                call = steps.send(json.loads(results[-1]) if results else None)
        except StopIteration:
            yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, answer),), finish_reason="stop")
            return
        assert call.name in {tool.name for tool in tools}
        model.calls.append(call.name)
        yield ChatChunk(tool_calls=(ToolCall(call.call_id, call.name, json.dumps(call.arguments)),),
                        finish_reason="tool_calls")

    model.chat = chat
    app = isolated_host(tmp_path, monkeypatch, model, browser_tools=browser_tools)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=LOCAL + "/api/v1/",
    ) as desktop:
        mobile.app.state.host = app.state.host
        gate = "builtin.browser.authorize" if batch else "builtin.browser.confirm"
        approval = await _desktop_only(mobile, desktop, gate, "样例站点按批收藏" if batch else "样例站点删除一项")
        assert "builtin.browser.submit" not in model.calls
        response = await desktop.post("approvals/" + approval, json={"approved": batch})
        assert answer in response.text and model.calls.count(gate) == 1
        assert model.calls.count("builtin.browser.submit") == (2 if batch else 0)


class BackgroundScript:
    """根运行真实委派，子运行调用需审批的受控工具，最后根运行提交结构化结果。"""

    def __init__(self):
        self.child = ApprovalLLM()
        self.requested = False

    async def complete(self, context, execution, output_port=None):
        if execution.policy.agent_id == "target-agent":
            return await self.child.complete(context, execution, output_port)
        if not self.requested:
            self.requested = True
            call = RuntimeCall("call-delegate", "delegate", {
                "target_agent_id": "target-agent", "title": "核对", "objective": "受控操作",
            })
            return RunMessage("delegate", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "", tool_calls=(call,))
        text = json.dumps({"schema_version": 1, "completion": "completed", "answer": "已核实",
                           "completed_items": ["一次操作"], "remaining_items": [], "conclusions": [],
                           "artifact_ids": [], "made_progress": True})
        return RunMessage("answer", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, text)


async def test_real_background_child_pending_approval_is_not_a_foreground_decision(mobile, business, tmp_path):
    task = (await business.tasks.create(title="核对报告")).task
    job = await business.create(task.id)
    repo, service = business.jobs, mobile.host.background_service
    await repo.enqueue_due_job(job, business.later, False)
    execution = await repo.claim_execution(job, business.later)
    parent = _request(execution)
    grants = ("delegate", "dangerous")
    parent = replace(parent, execution_binding=replace(parent.execution_binding, allowed_tool_names=grants))
    raw = json.dumps(parent.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    await repo.save_execution_request(execution.id, raw, sha256(raw.encode()).hexdigest())

    engine, runs, coordinator, delegation, _ = _stack(tmp_path / "runs", BackgroundScript(), grants)
    engine._tool_port = ApprovalTool()
    engine._policy_port = PolicyPort(grants)
    approvals = engine._approval_service._repository
    mobile.host.session_interaction = SessionInteractionService(
        None, None, coordinator, run_repository=runs, approval_repository=approvals,
        run_watch_service=RunWatchService(runs, engine._cancellation_service, engine._run_change_notifier, "child"),
    )
    adapter = BackgroundRuntimeAdapter(
        run_repository=runs, checkpoint_repository=engine._checkpoint_repository, approval_repository=approvals,
        coordinator=coordinator, cancellation_service=engine._cancellation_service, tool_recovery=engine._tool_recovery,
        agent_registry=delegation._agent_registry, background_identity=AgentIdentity(parent.agent_id),
        granted_tool_names=lambda _: grants, model_id=parent.model_id, workspace_root=tmp_path,
    )
    jobs = BackgroundCoordinator(repo, service, adapter, artifact_service=BackgroundArtifactService(repo, tmp_path),
                                 max_concurrent=1, max_run_seconds=120)
    try:
        assert await coordinator.prepare_run(parent) == parent.run_id
        now = datetime.now(UTC)
        await repo.mark_execution_dispatched(execution.id, now, now + timedelta(minutes=3))
        await asyncio.wait_for(coordinator.start_prepared(parent.run_id), 20)
        async with asyncio.timeout(20):
            while True:
                tree = await adapter.inspect_tree(parent.run_id)
                if len(tree) == 2 and not any(node.has_driver for node in tree):
                    break
                await asyncio.sleep(0.05)
        _, child = tree
        assert child.run.parent_run_id == parent.run_id and child.run.scope.kind == RunScopeKind.BACKGROUND
        assert child.approval.status is ApprovalStatus.PENDING
        key, run = child.approval.approval_id, child.run.run_id
        await jobs.tick()
        control, = (await service.get_execution(execution.id, include_preview=True)).controls
        assert control.approval_id == key and control.run_id == run
        assert (await mobile.host.session_interaction.get_approval_run(key)).run_id == run

        # 助理来源的执行可见。即使已知真实子运行、审批和版本，手机仍无权提交。
        path = "executions/" + execution.id
        phone = mobile.phone
        visible = (await phone.get(path)).raise_for_status().json()
        assert visible["control_hint"] == "请在电脑处理审批" and key not in str(visible) and run not in str(visible)
        assert (await phone.get(f"runs/{run}/activity")).status_code == 404
        assert (await phone.get(f"runs/{run}/approval")).status_code == 404
        assert (await phone.post(f"runs/{run}/approvals/{key}",
                                 json=_decision(key, child.approval.call_id))).status_code == 404
        body = {"request_id": uuid4().hex, "target_version": control.target_version, "approved": True}
        direct = path + "/approvals/" + key
        original = "/api/v1/background/" + direct
        for route in (direct, "https://127.0.0.1" + original, path + "/resume"):
            assert (await phone.post(route, json=body)).status_code == 404
        with mobile.history.connection_scope() as db:
            assert not db.execute("SELECT 1 FROM background_control_requests").fetchone()
        assert engine._tool_port._call_count == 0 and (await approvals.load(key)).status is ApprovalStatus.PENDING

        app = create_app(host_factory=AsyncMock(return_value=mobile.host))
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=LOCAL,
        ) as desktop:
            detail = (await desktop.get("/api/v1/background/" + path)).raise_for_status().json()
            assert detail["controls"][0]["approval_id"] == key
            assert (await desktop.post(original, json=body)).status_code == 202
            async with asyncio.timeout(20):
                while not (settled := await repo.load_execution_record(execution.id)).outcome:
                    await jobs.tick()
                    if service.drivers:
                        await asyncio.gather(*service.drivers.values())
                    await asyncio.sleep(0.05)
            assert settled.outcome is ExecutionOutcome.COMPLETED
            assert (await approvals.load(key)).decision is True
            assert (await desktop.post(original, json=body)).json()["status"] == "applied"
            assert engine._tool_port._call_count == 1
            with mobile.history.connection_scope() as db:
                assert db.execute("SELECT COUNT(*) FROM background_control_requests").fetchone()[0] == 1
            assert (await phone.get(path)).raise_for_status().json()["control_hint"] is None
    finally:
        await coordinator.shutdown()
