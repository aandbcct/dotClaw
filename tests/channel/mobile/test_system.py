"""仅在回环监听的完整隔离宿主：扫码、消息接入、原有真实工具和电脑回查。"""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest

from dotclaw.bootstrap import application_host
from dotclaw.channel.web.app import create_app
from dotclaw.config.settings import BrowserConfig, Config, ModelConfig, RouterConfig, load_config
from dotclaw.llm.base import ChatChunk, ChatTextDelta, TextDeltaKind, ToolCall
from tests.background.test_controls import _awaiting, _dispatched

from .test_pairing import ADMIN, BEARER, CREDENTIAL, LOCAL, ROOT, _enable, _pinned

REGISTER_MESSAGE = "请登记提交材料，明天上午9点提醒我。"


class LocalAssistant:
    """以脚本取代外部模型，其余沿用真实工具、策略和存储。"""

    router_config = RouterConfig(models={"local": ModelConfig(
        model_id="local", tokenizer_encoding="cl100k_base", context_window=64000)})

    def __init__(self):
        self.calls = []
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.operation = "builtin.assistant.tasks.create"
        tomorrow = datetime.now(ZoneInfo("Asia/Shanghai")) + timedelta(days=1)
        self.arguments = {"title": "提交材料", "source_quote": REGISTER_MESSAGE, "reminders": [
            {"kind": "at", "at": tomorrow.replace(hour=9, minute=0, second=0, microsecond=0).isoformat()}]}

    def models_for_purpose(self, purpose="chat"):
        return ("local",) if purpose == "chat" else ()

    def preferred_model(self, purpose="chat"):
        return "local"

    async def chat(self, messages, tools=None, **kwargs):
        self.entered.set()
        await self.resume.wait()
        visible = {tool.name for tool in tools or ()}
        required = {self.operation}
        if self.arguments.get("reminders"):
            required.add("builtin.assistant.reminders.create")
        if not self.calls and required - visible:
            name, args = "builtin.tools.load", {"names": sorted(required - visible)}
        elif self.operation not in self.calls:
            name, args = self.operation, self.arguments
        else:
            yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, "已登记，请核对提醒时间。"),),
                            finish_reason="stop")
            return
        assert name in visible, (name, visible)
        self.calls.append(name)
        yield ChatChunk(tool_calls=(ToolCall(f"call-{len(self.calls)}", name, json.dumps(args)),),
                        finish_reason="tool_calls")


def isolated_host(tmp_path, monkeypatch, model, *, browser_tools=()):
    root = Path(__file__).resolve().parents[3]
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    identities = tmp_path / ".dotclaw/agentConfig"
    identities.mkdir(parents=True, exist_ok=True)
    for name in ("personal-assistant.yaml", "default.yaml"):
        shutil.copyfile(root / ".dotclaw/agentConfig" / name, identities / name)
    (tmp_path / "model_router_config.yaml").write_text(
        "models:\n  local:\n    model_id: local\n    tokenizer_encoding: cl100k_base\n    context_window: 64000\n",
        encoding="utf-8")
    config = Config()
    config.rbac = load_config(root / "config.example.yaml").rbac
    if browser_tools:
        config.tools.browser = BrowserConfig(enabled=True)
        role = config.rbac.roles["assistant"]
        config.rbac.roles["assistant"] = replace(role, tools=role.tools + browser_tools)
    config.session.directory = str(tmp_path / "sessions")
    config.runtime.directory = str(tmp_path / "runtime")
    config.personal_tasks.database_path = str(tmp_path / "tasks.sqlite3")
    config.personal_tasks.followup_enabled = False
    config.personal_tasks.native_notifications_enabled = False
    config.background.workspace_root = config.tools.policy.workspace_root = str(tmp_path / "workspace")
    config.tools.mcp_enabled = config.skills.enabled = config.scheduler.enabled = False
    config.debug.log_file = str(tmp_path / "host.log")
    config.journal.trace_dir, config.journal.snapshot_dir = str(tmp_path / "trace"), str(tmp_path / "snapshots")
    config.journal.console = False
    monkeypatch.setattr(application_host, "_build_llm", lambda *_: model)
    host = application_host.ApplicationHost(config, tmp_path)

    async def build():
        await host.initialize()
        return host

    return create_app(host_factory=build)


async def test_encrypted_client_and_web_one_host_one_effect_after_lost_receipt(tmp_path, monkeypatch):
    model = LocalAssistant()
    app = isolated_host(tmp_path, monkeypatch, model)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=LOCAL, headers={"Origin": LOCAL, "Content-Type": "application/json"},
    ) as desktop:
        app.state.mobile_access._port = 0
        invitation = await _enable(desktop)
        qr = json.loads(invitation["payload"])
        context = await _pinned(qr)
        url = qr["url"] + ROOT + "/"
        body = {"content": REGISTER_MESSAGE, "client_request_id": str(uuid4())}
        async with httpx.AsyncClient(base_url=url, verify=context, trust_env=False) as client:
            application = (await client.post("pair", json={"invite": qr["invite"], "label": "隔离手机",
                                                           "credential": CREDENTIAL})).json()
            await desktop.post(ADMIN + f"/invites/{invitation['id']}/confirm",
                               json={"device_id": application["device_id"]})
            # 接收后直接结束连接。下一个客户端只知道自己保存的请求键。
            async with client.stream("POST", "messages", headers=BEARER, json=body) as response:
                assert response.status_code == 200
        try:
            await asyncio.wait_for(model.entered.wait(), 10)
            async with httpx.AsyncClient(base_url=url, verify=context, trust_env=False, headers=BEARER) as client:
                key = body["client_request_id"]
                pending = (await client.get(f"receipts/{key}")).json()
                assert pending["phase"] == "active"
                state = (await desktop.get("/api/v1/assistant/state")).json()
                assert pending["run_id"] == state["active_turn"]["run_id"]
                assert (await desktop.post("/api/v1/assistant/messages", json={
                    "client_request_id": "conflict", "content": "并发输入"})).status_code == 409
                model.resume.set()
                await asyncio.wait_for(asyncio.gather(*app.state.submission_tasks), 20)
                settled = (await client.get(f"receipts/{key}")).json()
                assert settled["outcome"] == "completed" and settled["turn_id"] == pending["turn_id"]
                duplicate = await client.post("messages", json=body)
                assert json.loads(duplicate.text.splitlines()[1][6:])["duplicate"]
                runs = (await client.get(f"runs/{pending['run_id']}/results")).json()
                assert any(item["operation"] == "tasks.create" and item["status"] == "succeeded"
                           for item in runs["operations"]), runs
                page = (await desktop.get("/api/v1/personal-tasks")).json()
                assert page["total"] == 1 and page["items"][0]["title"] == "提交材料"
                assert page["items"][0]["reminder_summary"]["active_count"] == 1
                assert (await client.get("tasks")).json()["items"][0]["id"] == page["items"][0]["id"]
                assert model.calls.count("builtin.assistant.tasks.create") == 1
                turns = (await desktop.get(f"/api/v1/assistant/episodes/{pending['episode_id']}/turns")).json()
                assert len(turns["items"]) == 1 and turns["items"][0]["user_text"] == body["content"]
                with app.state.host.assistant_history_service.repository.connection_scope() as c:
                    assert not c.execute("SELECT 1 FROM notification_deliveries").fetchone()
                assert (await desktop.delete(ADMIN + "/devices/" + application["device_id"])).status_code == 200
                assert (await client.get("state")).status_code == 401
        finally:
            model.resume.set()


async def test_lost_phone_preparation_recovery_after_new_host_and_new_binding(mobile, tmp_path, monkeypatch):
    original = {"client_request_id": str(uuid4()), "content": REGISTER_MESSAGE}
    path = "receipts/" + original["client_request_id"]
    app = isolated_host(tmp_path, monkeypatch, LocalAssistant())
    async with app.router.lifespan_context(app):
        mobile.app.state.host = host = app.state.host
        with monkeypatch.context() as fault:
            fault.setattr(host.assistant_entry_service._coordinator, "prepare_run",
                          AsyncMock(side_effect=OSError("测试注入准备失败")))
            assert (await mobile.phone.post("messages", json=original)).status_code == 503
        saved = (await mobile.phone.get(path)).json()
        assert saved["error_code"] == "prepare_failed"
        mobile.devices.revoke(mobile.devices.active.id)
        assert (await mobile.phone.get(path)).status_code == 401

    model = LocalAssistant()
    restored = isolated_host(tmp_path, monkeypatch, model)
    async with restored.router.lifespan_context(restored), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=restored), base_url=LOCAL, headers={"Origin": LOCAL},
    ) as desktop:
        mobile.app.state.host = host = restored.state.host
        invitation = mobile.devices.invite("https://127.0.0.1:8766")
        pending = mobile.devices.apply(json.loads(invitation["payload"])["invite"], "新手机", CREDENTIAL)
        mobile.devices.confirm(invitation["id"], pending["device_id"])
        assert (await mobile.phone.get(path, headers=BEARER)).status_code == 404
        assert (await mobile.phone.post("messages", headers=BEARER, json=original)).status_code == 409
        assert not model.calls
        current = (await desktop.get("/api/v1/assistant/state")).json()["active_turn"]
        assert current["can_retry_mobile"] and current["run_id"] == saved["run_id"]
        url = ADMIN + f"/turns/{saved['turn_id']}/retry-prepare"
        try:
            for _ in range(2):
                response = await desktop.post(url, json={"run_id": saved["run_id"]})
                assert response.status_code == 200 and response.json()["run_id"] == saved["run_id"]
            await asyncio.wait_for(model.entered.wait(), 15)
        finally:
            model.resume.set()
        await asyncio.wait_for(host.assistant_entry_service._coordinator.wait_terminal(saved["run_id"]), 30)
        assert (await desktop.get("/api/v1/assistant/state")).json()["active_turn"] is None
        # 仍是最新轮次，重复核对只返回已结束的原定位。下一轮接收后旧入口才冲突。
        replay = await desktop.post(url, json={"run_id": saved["run_id"]})
        assert replay.json() == {"turn_id": saved["turn_id"], "run_id": saved["run_id"], "phase": "ended"}
        following = await mobile.phone.post("messages", headers=BEARER, json={
            "client_request_id": str(uuid4()), "content": "下一轮"})
        assert following.status_code == 200
        assert (await desktop.post(url, json={"run_id": saved["run_id"]})).status_code == 409
        await asyncio.wait_for(asyncio.gather(*mobile.tasks), 30)
        assert model.calls.count(model.operation) == 1
        with mobile.history.connection_scope() as c:
            assert c.execute("SELECT count(*) FROM assistant_turns WHERE phase='ended'").fetchone()[0] == 2
            assert c.execute("SELECT count(*) FROM personal_tasks").fetchone()[0] == 1
            assert c.execute("SELECT count(*) FROM task_reminders").fetchone()[0] == 1


@pytest.mark.parametrize("waiting", [True, False])
async def test_only_existing_foreground_tool_may_request_resume(mobile, tmp_path, monkeypatch, waiting):
    model = LocalAssistant()
    app = isolated_host(tmp_path, monkeypatch, model)
    async with app.router.lifespan_context(app):
        mobile.app.state.host = host = app.state.host
        _, _, _, execution, runtime = await _dispatched(tmp_path)
        if waiting:
            runtime.tree = (_awaiting(runtime.tree[0]),)
        host.background_service.bind_runtime(runtime)
        control, = (await host.background_service.get_execution(execution.id)).controls
        assert control.action == ("approval" if waiting else "resume")
        model.operation = "builtin.background.executions.resume"
        model.arguments = {"execution_id": execution.id, "target_version": control.target_version}
        model.resume.set()
        phone = mobile.phone
        assert (await phone.post(f"executions/{execution.id}/resume", json=model.arguments)).status_code == 404
        assert (await phone.get(f"runs/{execution.run_id}/approval")).status_code == 404
        with mobile.history.connection_scope() as c:
            assert not c.execute("SELECT 1 FROM background_control_requests").fetchone()
        body = {"content": "继续这个后台任务 " + execution.id, "client_request_id": str(uuid4())}
        assert (await phone.post("messages", json=body)).status_code == 200
        await asyncio.wait_for(asyncio.gather(*mobile.tasks), 20)
        assert (await phone.post("messages", json=body)).status_code == 200
        assert model.calls.count(model.operation) == 1
        with mobile.history.connection_scope() as c:
            rows = c.execute("""SELECT action, execution_id, target_version, approval_id
                                 FROM background_control_requests""").fetchall()
        expected = [] if waiting else [("resume", execution.id, control.target_version, None)]
        assert [tuple(row) for row in rows] == expected
        runtime._coordinator.resolve_approval.assert_not_awaited()
