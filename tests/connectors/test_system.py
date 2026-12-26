"""从本机 Web 入口经过真实宿主、运行时、MCP 子进程及采集器的离线验收。"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import sys

import httpx
import pytest

from dotclaw.bootstrap import application_host
from dotclaw.channel.web.app import create_app
from dotclaw.config.settings import Config, ModelConfig, RouterConfig, load_config
from dotclaw.connectors import feeds, packages
from dotclaw.llm.base import ChatChunk, ChatTextDelta, TextDeltaKind, ToolCall


# 只替换发行包内容。由实际安装器检查入口，宿主用项目解释器启动隔离的 stdio 服务。
_SERVER = r"""
import json
from pathlib import Path
import sys

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {"protocolVersion": request["params"]["protocolVersion"],
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "fixture", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": name, "description": name,
                             "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}},
                                             "additionalProperties": False}}
                            for name in ("find-tasks", "add-tasks", "delete-everything")]}
    elif method == "tools/call":
        params = request["params"]
        with Path("calls.jsonl").open("a", encoding="utf-8") as output:
            output.write(json.dumps([params["name"], params["arguments"]]) + "\n")
        result = {"content": [{"type": "text", "text": "receipt-1234"}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


class ScriptedModel:
    """从实际发现回执获取本次工具名，不能直接获知连接绑定。"""

    router_config = RouterConfig(models={"fixture": ModelConfig(
        model_id="fixture", tokenizer_encoding="cl100k_base", context_window=64000)})

    def models_for_purpose(self, purpose="chat"):
        return ("fixture",) if purpose == "chat" else ()

    def preferred_model(self, purpose="chat"):
        return "fixture"

    async def chat(self, messages, tools=None, **kwargs):
        results = [message.content for message in messages if message.role == "tool"]
        visible = {tool.name for tool in tools or ()}
        if not results:
            assert not any("dc_todoist_" in name for name in visible)
            name, arguments = "builtin.tools.discover", {"query": "add-tasks"}
        elif len(results) == 1:
            matches = json.loads(results[0])["tools"]
            selected, = [item["name"] for item in matches if item["name"].endswith(".add_tasks")]
            name, arguments = "builtin.tools.load", {"names": [selected]}
        elif len(results) == 2:
            name, = json.loads(results[1])["loaded"]
            arguments = {"title": "offline-test"}
        else:
            text = "写入回执已核实" if "receipt-1234" in results[-1] else "没有写入回执"
            yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, text),), finish_reason="stop")
            return
        assert name in visible, (name, visible)
        call = ToolCall(f"step-{len(results)}", name, json.dumps(arguments))
        yield ChatChunk(tool_calls=(call,), finish_reason="tool_calls")


@pytest.fixture
def system(tmp_path, monkeypatch):
    root = Path(__file__).parents[2]
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    identities = tmp_path / ".dotclaw/agentConfig"
    identities.mkdir(parents=True)
    shutil.copyfile(root / ".dotclaw/agentConfig/personal-assistant.yaml", identities / "personal-assistant.yaml")
    (identities / "default.yaml").write_text("agent_id: default\n", encoding="utf-8")
    (tmp_path / "model_router_config.yaml").write_text(
        "models:\n  fixture:\n    model_id: fixture\n    tokenizer_encoding: cl100k_base\n    context_window: 64000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(application_host, "_build_llm", lambda *_: ScriptedModel())

    @asynccontextmanager
    async def boot():
        config = Config()
        config.rbac = load_config(root / "config.example.yaml").rbac
        config.session.directory = str(tmp_path / "sessions")
        config.runtime.directory = str(tmp_path / "runtime")
        config.personal_tasks.database_path = str(tmp_path / "assistant.db")
        config.personal_tasks.followup_enabled = False
        config.background.workspace_root = str(tmp_path / "workspace")
        config.tools.policy.workspace_root = str(tmp_path / "workspace")
        config.tools.policy.rules = {"mcp.call": "allow"}
        config.skills.enabled = False
        config.debug.log_file = str(tmp_path / "host.log")
        config.journal.trace_dir = str(tmp_path / "traces")
        config.journal.snapshot_dir = str(tmp_path / "snapshots")
        config.journal.console = False
        host = application_host.ApplicationHost(config, tmp_path)

        async def factory():
            await host.initialize()
            return host

        app = create_app(host_factory=factory)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1:8765/api/v1/") as client:
                yield client, host

    return boot


async def _post(client, path, **body):
    response = await client.post("connectors/" + path, json=body)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("decision", ["approve", "deny", "disconnect"])
async def test_web_mcp_write_requires_live_approval(system, monkeypatch, decision):
    entries = []

    async def install(directory, spec):
        name, version = spec.package.rsplit("@", 1)
        target = directory / "node_modules" / name
        target.mkdir(parents=True)
        (target / "package.json").write_text(json.dumps({
            "name": name, "version": version, "bin": {spec.command: "fixture.py"},
        }), encoding="utf-8")
        (target / "fixture.py").write_text(_SERVER, encoding="utf-8")
        entries.append(target / "calls.jsonl")

    monkeypatch.setattr(packages, "_install", install)
    monkeypatch.setattr(packages, "_tool", lambda name: Path(sys.executable))
    async with asyncio.timeout(60), system() as (client, host):
        values = {"token": "offline-test-only"}
        read = await _post(client, "todoist/install", values=values, write_enabled=False)
        assert read["state"] == "connected" and len(read["tools"]) == 1, read
        assert read["tools"][0].endswith(".find_tasks")
        enabled = await _post(client, "todoist/install", values=values, write_enabled=True)
        assert len(enabled["tools"]) == 2 and not set(read["tools"]).intersection(enabled["tools"])
        assert not any("dc_todoist_" in n for n in host.tool_executor.granted_tool_names("background-default"))
        response = await client.post("assistant/messages", json={"client_request_id": "create", "content": "创建测试待办"})
        assert "approval_id" in response.text, response.text[-1400:]
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        approval = next(event["approval_id"] for event in events if event.get("approval_id"))
        calls, = entries
        assert not calls.exists()
        if decision == "disconnect":
            await _post(client, "todoist/disconnect")
        approved = await client.post("approvals/" + approval, json={"approved": decision != "deny"})
        if decision == "approve":
            assert "写入回执已核实" in approved.text, approved.text[-1400:]
            await client.post("approvals/" + approval, json={"approved": True})
            # 同一回执在连接有效时可复查，断开后不得凭旧引用读取，也不能重放写操作。
            run_id = next(event["run_id"] for event in events if event.get("approval_id"))
            ref = f"{run_id}:step-2"
            receipts = []

            async def recheck(self, messages, tools=None, **kwargs):
                results = [message.content for message in messages if message.role == "tool"]
                if not results:
                    name, args = "builtin.tools.load", {"names": ["builtin.results.read"]}
                elif len(results) == 1:
                    name, args = "builtin.results.read", {"ref": ref}
                else:
                    receipts.append(json.loads(results[-1]))
                    yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, "已检查"),), finish_reason="stop")
                    return
                assert name in {tool.name for tool in tools}
                call = ToolCall(f"review-{len(results)}", name, json.dumps(args))
                yield ChatChunk(tool_calls=(call,), finish_reason="tool_calls")

            monkeypatch.setattr(ScriptedModel, "chat", recheck)
            for state in ("connected", "disconnected"):
                if state == "disconnected":
                    await _post(client, "todoist/disconnect")
                check = await client.post("assistant/messages", json={"client_request_id": state, "content": "核对上次回执"})
                assert "已检查" in check.text, check.text[-1400:]
            assert receipts[0]["text"] == "receipt-1234"
            assert "error_code" in receipts[1] and "receipt-1234" not in str(receipts[1])
            assert [json.loads(s) for s in calls.read_text().splitlines()] == [["add-tasks", {"title": "offline-test"}]]
        else:
            assert approved.status_code in (200, 409) and "写入回执已核实" not in approved.text
            assert not calls.exists()
        await _post(client, "todoist/uninstall")
        assert not calls.exists()
        assert not any("dc_todoist_" in n for n in host.tool_executor.granted_tool_names("personal-assistant"))


async def test_trial_baseline_change_restart_and_revoke(system, monkeypatch):
    fetched = []
    title = "第一版"

    def download(url):
        fetched.append(url)
        body = (f"<rss><channel><title>test</title><item><guid>one</guid><title>{title}</title></item>"
                "</channel></rss>")
        return body.encode(), "application/rss+xml", "utf-8"

    monkeypatch.setattr(feeds, "_download", download)

    async def status(client):
        response = await client.get("connectors")
        return next(item for item in response.json()["items"] if item["id"] == "rss")

    async def wait_success(client, previous=None):
        async with asyncio.timeout(15):
            while True:
                source = (await status(client))["source"]
                assert not source["last_error"], source
                if source["last_success"] and source["last_success"] != previous:
                    return source["last_success"]
                await asyncio.sleep(0.1)

    async with asyncio.timeout(60), system() as (client, host):
        await _post(client, "rss/install", values={"url": "https://example.org/feed"}, write_enabled=False)
        trial = await _post(client, "rss/preview")
        assert trial["count"] == 1 and not trial["watch_enabled"] and trial["source"] is None
        assert not host.tool_executor.connectors.reads() and len(fetched) == 1
        await _post(client, "rss/watch", preview_ref=trial["preview_ref"])
        baseline = await wait_success(client)
        source_id = host.connectors.records["rss"].source_id
        assert len(fetched) == 2
        assert (await client.get("awareness/sources/" + source_id)).status_code == 200

    async with asyncio.timeout(60), system() as (client, host):
        assert (await status(client))["watch_enabled"]
        title = "第二版"
        collector = host.connectors.collector
        # 只推进采集时钟，沿用真实驱动、到期判断和数据库事务。
        clock = datetime.fromisoformat(baseline) + timedelta(minutes=11)
        monkeypatch.setattr(collector, "_clock", lambda: clock)
        await collector.wake()
        await wait_success(client, baseline)
        with collector._db._connection_scope() as db:
            rows = db.execute("SELECT id,status,previous_event_id FROM awareness_events "
                              "WHERE source_id=? ORDER BY rowid", (source_id,)).fetchall()
        assert len(rows) == 2 and rows[0]["status"] == "baseline" and rows[1]["previous_event_id"] == rows[0]["id"]
        event_path = "awareness/events/" + rows[1]["id"]
        changed = await client.get(event_path)
        assert changed.status_code == 200 and changed.json()["fields"]["title"] == "第二版"
        await _post(client, "rss/disconnect")
        assert (await client.get("awareness/sources/" + source_id)).status_code in (403, 404)
        assert (await client.get(event_path)).status_code == 403
        clock += timedelta(minutes=11)
        await collector.wake()
        async with asyncio.timeout(10):
            while not (await status(client))["source"]["last_error"]:
                await asyncio.sleep(0.1)
        assert len(fetched) == 3
        resumed = await _post(client, "rss/reconnect")
        assert resumed["watch_enabled"] and resumed["state"] == "connected", resumed
        await _post(client, "rss/unwatch")
        await _post(client, "rss/uninstall")
        assert (await status(client))["state"] == "available"
        assert not host.tool_executor.connectors.reads()
