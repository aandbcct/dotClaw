"""通过真实宿主、调度器、运行时、工具和 HTTP 验证后台闭环，仅替换模型边界。"""

import asyncio
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from dotclaw.bootstrap import application_host
from dotclaw.channel.web.app import create_app
from dotclaw.config.settings import Config, ModelConfig, RouterConfig, load_config
from dotclaw.llm.base import ChatChunk, ChatTextDelta, TextDeltaKind, ToolCall
from dotclaw.runtime.domain.tool_recovery import ToolOutcomeStatus


def call(name, **arguments):
    """脚本中的每个步骤只产生一次调用，操作结果由真实工具返回。"""
    return ChatChunk(tool_calls=(ToolCall(name.replace(".", "-"), name, json.dumps(arguments)),), finish_reason="tool_calls")


def answer(text):
    return ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, text),), finish_reason="stop")


class ScriptedModel:
    """确定性模型替身：真实执行工具，并根据工具回执生成最终结果。"""

    router_config = RouterConfig(models={"e2e-model": ModelConfig(model_id="e2e-model", tokenizer_encoding="cl100k_base", context_window=64000)})

    def __init__(self):
        self.requests = []
        self.scenario = None

    def models_for_purpose(self, purpose="chat"):
        return ("e2e-model",) if purpose == "chat" else ()

    def preferred_model(self, purpose="chat"):
        return "e2e-model"

    async def chat(self, messages, tools=None, **kwargs):
        user_text = next(message.content for message in reversed(messages) if message.role == "user")
        results = [message for message in messages if message.role == "tool"]
        names = {tool.name for tool in tools or ()}
        outputs = [result.content for result in results]
        self.requests.append((user_text, names, outputs))
        if self.scenario is not None:
            step = self.scenario(user_text, outputs)
            if step is not None:
                yield step
                return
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
        yield answer(text)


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
    config.tools.policy.rules = {"workspace.write": "ask", "background.artifact.create": "allow"}
    config.rbac.role_for("background-default").rules["background.artifact.create"] = "allow"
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


async def test_assistant_history_to_reminder_loads_only_for_current_run(live_client, monkeypatch):
    client, host = live_client
    task = await host.personal_task_service.create(title="季度复盘")
    reminder = "builtin.assistant.reminders.create"
    model = host._llm_proxy
    at = (datetime.now(UTC) + timedelta(days=2)).isoformat(timespec="seconds")

    def scenario(user, outputs):
        if "设置提醒" not in user:
            return answer("已了解季度复盘安排。")
        if not outputs:
            return call("builtin.assistant.history_search", query="季度复盘", kind="raw")
        if len(outputs) == 1:
            return call("builtin.assistant.tasks.query", keyword="季度复盘")
        if len(outputs) == 2:
            return call("builtin.tools.discover", query="reminders.create")
        if len(outputs) == 3:
            return call("builtin.tools.load", names=[json.loads(outputs[-1])[0]["name"]])
        if len(outputs) == 4:
            target = json.loads(outputs[1])["data"]["items"][0]
            return call(reminder, task_id=target["id"], expected_task_version=target["version"], rule={"kind": "at", "at": at})
        return answer("已创建提醒")

    model.scenario = scenario
    await client.post("/api/v1/assistant/messages", json={"client_request_id": "discuss", "content": "讨论季度复盘安排"})
    context = host.assistant_entry_service._context
    prepare = AsyncMock(wraps=context.build)
    monkeypatch.setattr(context, "build", prepare)
    request = {"content": f"为之前讨论的事项设置提醒，时间 {at}", "client_request_id": "remind"}
    response = await client.post("/api/v1/assistant/messages", json=request)
    assert "已创建提醒" in response.text, response.text
    calls = [(names, outputs) for user, names, outputs in model.requests if "设置提醒" in user]
    prepare.assert_awaited_once()
    initial = {item.name for item in prepare.await_args.kwargs["tools"]}
    assert reminder not in initial
    assert [names for names, _ in calls] == [initial] * 4 + [initial | {reminder}] * 2
    outputs = calls[-1][1]
    assert json.loads(outputs[0])["items"]
    assert json.loads(outputs[2])[0]["loaded"] is False
    assert json.loads(outputs[3]) == {"loaded": [reminder], "already_loaded": [], "unavailable": []}
    assert json.loads(outputs[4])["outcome"] == "succeeded"
    turn = await host.assistant_history_service.repository.find_turn("personal", client_request_id="remind")
    ledger = await host._runtime_services.run_repository.load_tool_ledger(host.assistant_entry_service.foreground_scope, turn.run_id)
    assert [record.call.name for record in ledger.calls] == [
        "builtin.assistant.history_search", "builtin.assistant.tasks.query", "builtin.tools.discover", "builtin.tools.load", reminder,
    ]
    assert all(record.result.status is ToolOutcomeStatus.COMPLETED for record in ledger.calls)
    await client.post("/api/v1/assistant/messages", json=request)
    assert len((await host.personal_task_service.get_detail(task.task.id))[1]) == 1
    await client.post("/api/v1/assistant/messages", json={"content": "下一轮只讨论", "client_request_id": "next"})
    assert model.requests[-1][:2] == ("下一轮只讨论", initial)


async def test_worker_discovers_attachment_directory_in_original_run(live_client, tmp_path):
    client, host = live_client
    workspace = tmp_path / "workspace"
    (workspace / "附件").mkdir(parents=True, exist_ok=True)
    (workspace / "附件" / "日期.txt").write_text("周五", encoding="utf-8")
    (workspace / "说明.txt").write_text("附件", encoding="utf-8")
    directory = "builtin.files.list_directory"

    def scenario(user, outputs):
        if not outputs:
            return call("builtin.files.read_text", path="说明.txt")
        if len(outputs) == 1:
            return call("builtin.tools.discover", query="list_directory")
        if len(outputs) == 2:
            return call("builtin.tools.load", names=[json.loads(outputs[-1])[0]["name"]])
        if len(outputs) == 3:
            return call(directory, path=outputs[0].splitlines()[0])
        if len(outputs) == 4:
            return call("builtin.background.save_artifact", relative_path="目录.txt", content=outputs[-1], media_type="text/plain")
        return None

    host._llm_proxy.scenario = scenario
    created = await client.post("/api/v1/background/jobs", json={
        "request_id": "directory", "title": "附件清单", "objective": "生成目录", "instructions": "按说明列出附件",
        "input_refs": [{"kind": "file", "value": "说明.txt"}], "schedule": {"kind": "immediate"},
    })
    execution = await wait_execution(client, created.json()["id"])
    assert execution["outcome"] == "completed", execution
    initial = {"builtin.tools.discover", "builtin.tools.load", "builtin.files.read_text", "builtin.background.save_artifact"}
    requests = [names for user, names, _ in host._llm_proxy.requests if "附件清单" in user]
    assert requests == [initial] * 3 + [initial | {directory}] * 3
    repository = host._runtime_services.run_repository
    run = await repository.find_run(execution["run_id"])
    ledger = await repository.load_tool_ledger(run.scope, run.run_id)
    assert [record.call.name for record in ledger.calls] == [
        "builtin.files.read_text", "builtin.tools.discover", "builtin.tools.load", directory, "builtin.background.save_artifact",
    ]
    assert all(record.result.status is ToolOutcomeStatus.COMPLETED for record in ledger.calls)
    artifact = await client.get(f"/api/v1/background/artifacts/{execution['result']['artifact_ids'][0]}/download")
    assert artifact.status_code == 200 and "日期.txt" in artifact.text
    assert len((await client.get("/api/v1/background/jobs")).json()["items"]) == 1


async def test_find_previous_report_across_topics_and_deliver_new_artifact(live_client):
    client, host = live_client
    response = await client.post("/api/v1/assistant/messages", json={"client_request_id": "first", "content": "请后台生成季度报告"})
    assert "已登记后台任务" in response.text
    original = (await client.get("/api/v1/background/jobs")).json()["items"][0]
    old = await wait_execution(client, original["id"])
    old_id = old["result"]["artifact_ids"][0]

    def scenario(user, outputs):
        if "你正在执行一项后台委托" in user:
            if not outputs:
                return call("builtin.files.read_text", path=user.split("文件位置=", 1)[1].splitlines()[0])
            if len(outputs) == 1:
                content = outputs[0].split("\n\n[本次读取版本", 1)[0]
                return call("builtin.background.save_artifact", relative_path="report.md", content=content + "\n补充结论", media_type="text/markdown")
            return None
        if "旅行" in user:
            return answer("这轮只讨论旅行。")
        if not outputs:
            return call("builtin.assistant.history_search", query="季度报告", kind="raw")
        if len(outputs) == 1:
            return call("builtin.assistant.history_read", target=json.loads(outputs[0])["items"][0]["read_target"])
        if len(outputs) == 2:
            return call("builtin.tools.load", names=["builtin.background.jobs.get"])
        if len(outputs) == 3:
            job_id = next(item["entity_id"] for item in json.loads(outputs[1])["work_refs"] if item["kind"] == "background_job")
            return call("builtin.background.jobs.get", job_id=job_id)
        if len(outputs) == 4:
            return call("builtin.background.executions.get", execution_id=json.loads(outputs[-1])["latest_execution"]["id"])
        if len(outputs) == 5:
            return call("builtin.background.jobs.create", title="补充报告", objective="补充结论", instructions="交付第二版",
                        input_refs=[{"kind": "artifact", "value": json.loads(outputs[-1])["result"]["artifact_ids"][0]}],
                        schedule={"kind": "immediate"})
        return answer("已登记补充报告")

    host._llm_proxy.scenario = scenario
    await client.post("/api/v1/assistant/messages", json={"client_request_id": "other", "content": "换个话题讨论旅行"})
    response = await client.post("/api/v1/assistant/messages", json={"client_request_id": "revise", "content": "找到之前的报告，补充结论并另存一份"})
    assert "已登记补充报告" in response.text, response.text
    turn = await host.assistant_history_service.repository.find_turn("personal", client_request_id="revise")
    ledger = await host._runtime_services.run_repository.load_tool_ledger(host.assistant_entry_service.foreground_scope, turn.run_id)
    assert [record.call.name for record in ledger.calls] == [
        "builtin.assistant.history_search", "builtin.assistant.history_read", "builtin.tools.load",
        "builtin.background.jobs.get", "builtin.background.executions.get", "builtin.background.jobs.create",
    ]
    assert all(record.result.status is ToolOutcomeStatus.COMPLETED for record in ledger.calls)
    jobs = (await client.get("/api/v1/background/jobs")).json()["items"]
    assert len(jobs) == 2
    revised = next(job for job in jobs if job["id"] != original["id"])
    assert [(item["kind"], item["value"]) for item in revised["input_refs"]] == [("artifact", old_id)]
    new = await wait_execution(client, revised["id"])
    assert new["outcome"] == "completed" and new["id"] != old["id"]
    repository = host._runtime_services.run_repository
    run = await repository.find_run(new["run_id"])
    delivery = await repository.load_tool_ledger(run.scope, run.run_id)
    assert [record.call.name for record in delivery.calls] == ["builtin.files.read_text", "builtin.background.save_artifact"]
    assert all(record.result.status is ToolOutcomeStatus.COMPLETED for record in delivery.calls)
    new_id = new["result"]["artifact_ids"][0]
    assert new_id != old_id
    original_file = await client.get(f"/api/v1/background/artifacts/{old_id}/download")
    revised_file = await client.get(f"/api/v1/background/artifacts/{new_id}/download")
    assert original_file.text == "# 后台验收\n真实工具写入。"
    assert revised_file.text == original_file.text + "\n补充结论"
    assert (await client.get(f"/api/v1/background/executions/{old['id']}")).json()["result"] == old["result"]
