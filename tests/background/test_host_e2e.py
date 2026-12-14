"""通过真实宿主、调度器、运行时、工具和 HTTP 验证后台闭环，仅替换模型边界。"""

import asyncio
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from dotclaw.bootstrap import application_host
from dotclaw.channel.web.app import create_app
from dotclaw.config.settings import Config, ModelConfig, RouterConfig, load_config
from dotclaw.llm.base import ChatChunk, ChatTextDelta, TextDeltaKind, ToolCall


class ScriptedModel:
    """确定性模型替身：真实执行工具，并根据工具回执生成最终结果。"""

    router_config = RouterConfig(models={"e2e-model": ModelConfig(model_id="e2e-model", tokenizer_encoding="cl100k_base")})

    def models_for_purpose(self, purpose="chat"):
        return ("e2e-model",)

    def preferred_model(self, purpose="chat"):
        return "e2e-model"

    async def chat(self, messages, tools=None, **kwargs):
        user_text = next(message.content for message in reversed(messages) if message.role == "user")
        results = [message for message in messages if message.role == "tool"]
        if "你正在执行一项后台委托" in user_text:
            if "等待取消" in user_text:
                await asyncio.Event().wait()
            if not results:
                yield ChatChunk(tool_calls=(ToolCall("save-report", "builtin.background.save_artifact", json.dumps({
                    "relative_path": "report.md", "content": "# 后台验收\n真实工具写入。", "media_type": "text/markdown",
                })),), finish_reason="tool_calls")
                return
            receipt = json.loads(results[-1].content)
            text = json.dumps({"schema_version": 1, "completion": "completed", "answer": "报告已保存",
                               "completed_items": ["生成报告"], "remaining_items": [], "conclusions": [],
                               "artifact_ids": [receipt["artifact_id"]], "made_progress": True}, ensure_ascii=False)
        elif not results:
            yield ChatChunk(tool_calls=(ToolCall("create-job", "builtin.background.jobs.create", json.dumps({
                "title": "入口委托报告", "objective": "生成报告", "instructions": "保存报告产物",
                "schedule": {"kind": "immediate"}, "notification_mode": "each",
            })),), finish_reason="tool_calls")
            return
        else:
            text = "已登记后台任务"
        yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, text),), finish_reason="stop")


@pytest.fixture
async def live_client(tmp_path, monkeypatch):
    """隔离全部持久数据，保持真实宿主装配与每秒调度。"""
    config = Config()
    config.rbac = load_config(Path(__file__).parents[2] / "config.example.yaml").rbac
    config.session.directory = str(tmp_path / "sessions")
    config.runtime.directory = str(tmp_path / "runtime")
    config.personal_tasks.database_path = str(tmp_path / "tasks.sqlite3")
    config.personal_tasks.followup_enabled = False
    config.background.workspace_root = str(tmp_path / "workspace")
    config.tools.policy.workspace_root = str(tmp_path / "workspace")
    config.tools.policy.rules = {"workspace.write": "allow"}
    config.tools.unattended_allow_profiles = ["workspace.write"]
    config.tools.mcp_enabled = False
    config.skills.enabled = False
    config.memory = None
    config.debug.log_file = str(tmp_path / "host.log")
    (tmp_path / "model_router_config.yaml").write_text(
        "models:\n  e2e-model:\n    model_id: e2e-model\n    tokenizer_encoding: cl100k_base\n    context_window: 64000\n", encoding="utf-8",
    )
    identity_dir = tmp_path / ".dotclaw" / "agentConfig"
    identity_dir.mkdir(parents=True)
    shutil.copyfile(Path(__file__).parents[2] / ".dotclaw/agentConfig/personal-assistant.yaml", identity_dir / "personal-assistant.yaml")
    (identity_dir / "default.yaml").write_text(
        "agent_id: default\ndefault_tools:\n  - builtin.background.jobs.create\ncontext_slot_ids:\n  - identity\n  - tools\n", encoding="utf-8",
    )
    monkeypatch.setattr(application_host, "_build_llm", lambda *_: ScriptedModel())
    host = application_host.ApplicationHost(config, tmp_path)

    async def factory():
        await host.initialize()
        return host

    app = create_app(host_factory=factory)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, host


async def wait_execution(client, job_id, *, terminal=True):
    """有界等待真实调度，不从测试主动驱动协调器。"""
    async with asyncio.timeout(20):
        while True:
            response = await client.get(f"/api/v1/background/jobs/{job_id}/executions")
            assert response.status_code == 200, response.text
            items = response.json()["items"]
            if items:
                detail = await client.get(f"/api/v1/background/executions/{items[0]['id']}")
                assert detail.status_code == 200, detail.text
                value = detail.json()
                if (terminal and value["state"] == "settled") or (not terminal and value["state"] == "dispatched"):
                    return value
            await asyncio.sleep(0.1)


@pytest.mark.parametrize("entry", ["workbench", "assistant"])
async def test_chat_entry_to_background_artifact_and_notification(live_client, entry):
    client, host = live_client
    if entry == "assistant":
        session_id = None
        response = await client.post("/api/v1/assistant/messages", json={"client_request_id": "background-report", "content": "请后台生成报告"})
    else:
        response = await client.post("/api/v1/sessions", json={})
        assert response.status_code == 201, response.text
        session_id = response.json()["id"]
        response = await client.post(f"/api/v1/sessions/{session_id}/messages", json={"content": "请后台生成报告"})
    assert response.status_code == 200, response.text
    assert "已登记后台任务" in response.text, response.text
    jobs = (await client.get("/api/v1/background/jobs")).json()["items"]
    assert len(jobs) == 1
    job = jobs[0]
    assert job["source"]["entry"] == entry
    assert job["source"]["session_id"] == session_id
    execution = await wait_execution(client, job["id"])
    assert execution["outcome"] == "completed", execution
    artifact_id = execution["result"]["artifact_ids"][0]
    download = await client.get(f"/api/v1/background/artifacts/{artifact_id}/download")
    assert download.status_code == 200, download.text
    assert download.text == "# 后台验收\n真实工具写入。"
    assert download.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in download.headers["content-disposition"]
    notifications = await client.get("/api/v1/notifications")
    assert notifications.status_code == 200, notifications.text
    assert any(item["background_execution_id"] == execution["id"] for item in notifications.json()["items"])


async def test_scheduled_job_and_running_cancel(live_client):
    client, _ = live_client
    due = datetime.now(UTC) + timedelta(seconds=2)
    response = await client.post("/api/v1/background/jobs", json={
        "request_id": "timed", "title": "定时报告", "objective": "生成报告", "instructions": "保存产物",
        "schedule": {"kind": "at", "at": due.isoformat()},
    })
    assert response.status_code == 200, response.text
    job_id = response.json()["id"]
    assert (await client.get(f"/api/v1/background/jobs/{job_id}/executions")).json()["items"] == []
    result = await wait_execution(client, job_id)
    assert result["outcome"] == "completed", result
    response = await client.post("/api/v1/background/jobs", json={
        "request_id": "cancel", "title": "等待取消", "objective": "等待取消", "instructions": "等待取消",
        "schedule": {"kind": "immediate"},
    })
    assert response.status_code == 200, response.text
    job_id = response.json()["id"]
    execution = await wait_execution(client, job_id, terminal=False)
    cancelled = await client.post(f"/api/v1/background/executions/{execution['id']}/cancel", json={"request_id": "stop-now"})
    assert cancelled.status_code in (200, 202), cancelled.text
    result = await wait_execution(client, job_id)
    assert result["outcome"] == "cancelled", result
