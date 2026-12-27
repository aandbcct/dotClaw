"""离线穿过真实注册表、权限、设置、读取和采集链。"""

from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
import httpx

from dotclaw.awareness.collector import Collector
from dotclaw.awareness.reader import AwarenessReader
from dotclaw.awareness.sources import SourceService
from dotclaw.bootstrap._host_components import _build_tools
from dotclaw.channel.web.connectors import router
from dotclaw.channel.web.app import _load_runtime_preferences, _save_runtime_preferences
from dotclaw.config.settings import _raw_to_config
from dotclaw.connectors import feeds, mail, oauth
from dotclaw.connectors.access import ACTOR
from dotclaw.connectors.client import ManagedClient
from dotclaw.connectors.contracts import ConnectorError
from dotclaw.connectors.manager import ConnectorManager, DIRECTORY
from dotclaw.mcp.client import McpClientState, McpToolInfo
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.tools.base import ToolExecutionContext

pytestmark = pytest.mark.asyncio
MAIL = {"address": "one@example.org", "password": "fake-secret", "limit": "5", "imap_host": "imap.example.org"}
FEED = {"url": "https://example.org/feed"}
PAGE = {"items": [{"id": "post", "revision": "first", "title": "私密标题", "text": "正文"}]}


@pytest.fixture
async def manager(tmp_path):
    config = _raw_to_config({
        "tools": {"builtin_enabled": False, "policy": {"rules": {"mcp.call": "allow"}}},
        "rbac": {"bindings": {ACTOR: "shared", "other": "shared"}, "roles": {
            "shared": {"tools": [], "rules": {}}}},
    })
    executor = _build_tools(config, None)
    path = tmp_path / "sources.db"
    await SqlitePersonalTaskRepository(path).initialize(new_standalone=True)
    reader = AwarenessReader(config, executor)
    service = ConnectorManager(config, executor, SourceService(path, reader), Collector(path, reader))
    service.store.root = tmp_path / "private"
    yield service
    await service.shutdown()


async def test_permissions_reauthorization_and_write_approval(manager, monkeypatch):
    call = AsyncMock(return_value={"sent": True})
    monkeypatch.setattr(mail, "call", call)
    read = await manager.change("imap", "install", values=MAIL)
    assert read["state"] == "connected" and len(read["tools"]) == 1
    assert "fake-secret" not in json.dumps(await manager.list_items())
    executor = manager.executor
    name, = read["tools"]
    assert name in executor.granted_tool_names(ACTOR)
    assert name not in executor.granted_tool_names("other")
    assert not manager.access.reads()
    enabled = await manager.change("imap", "install", values=MAIL | {"smtp_host": "smtp.example.org"},
                                   write_enabled=True)
    assert executor.registry.get(name) is None
    write, = [s for s in enabled["tools"] if s.endswith(".send_mail")]
    ctx = ToolExecutionContext(agent_id=ACTOR, available_tool_names=(write,))
    args = {"to": "two@example.org", "subject": "测试", "body": "内容"}
    assert (await executor.execute_for_runtime(write, args, ctx, approved=False)).approval_required
    call.assert_not_awaited()
    assert not (await executor.execute_for_runtime(write, args, ctx, approved=True)).is_error
    call.assert_awaited_once()
    await manager.change("imap", "disconnect")
    assert (await executor.execute_for_runtime(write, args, ctx, approved=True)).is_error
    call.assert_awaited_once()
    assert not manager.store.load("imap").enabled


async def test_trial_confirmation_baseline_and_revocation(manager, monkeypatch):
    call = AsyncMock(return_value=PAGE)
    monkeypatch.setattr(feeds, "call", call)
    await manager.change("rss", "install", values=FEED)
    preview = await manager.change("rss", "preview")
    assert preview["count"] == 1 and "私密标题" not in str(preview)
    assert not manager.access.reads()
    with pytest.raises(ConnectorError):
        await manager.change("rss", "watch", preview_ref="wrong")
    state = await manager.change("rss", "watch", preview_ref=preview["preview_ref"])
    assert state["source"]["last_success"] is None and len(manager.access.reads()) == 1
    source = manager.records["rss"].source_id
    with manager.watches.sources._db._connection_scope() as conn:
        due = conn.execute("SELECT next_due FROM awareness_sources WHERE id=?", (source,)).fetchone()[0]
    await manager.collector.collect(source, datetime.fromisoformat(due))
    assert (await manager._describe(DIRECTORY["rss"]))["source"]["last_success"]
    stopped = await manager.change("rss", "unwatch")
    assert not stopped["watch_enabled"] and not manager.access.reads()
    await manager.change("rss", "install", values=FEED)
    with pytest.raises(ConnectorError):
        await manager.change("rss", "watch", preview_ref=preview["preview_ref"])
    await manager.change("rss", "uninstall")
    assert not manager.store.load("rss") and not manager.access.names(ACTOR)


async def test_failure_never_grants_persistent_access(manager, monkeypatch):
    monkeypatch.setattr(feeds, "call", AsyncMock(return_value={"partial": True}))
    await manager.change("rss", "install", values=FEED)
    with pytest.raises(ConnectorError):
        await manager.change("rss", "preview")
    assert not manager.records["rss"].source_id and not manager.access.reads()
    manager.config.tools.mcp_enabled = False
    with pytest.raises(ConnectorError):
        await manager.change("imap", "install", values=MAIL)


async def test_restore_only_enabled_and_isolate_broken_records(manager):
    await manager.change("imap", "install", values=MAIL)
    await manager.change("rss", "install", values=FEED)
    await manager.change("imap", "disconnect")
    await manager.shutdown()
    (manager.store.root / "github.bin").write_bytes(b"broken")
    restored = ConnectorManager(manager.config, manager.executor, manager.watches.sources, manager.collector)
    restored.store.root = manager.store.root
    await restored.start()
    try:
        assert set(restored.clients) == {"rss"} and "github" in restored.errors
        assert not restored.access.reads()
        await restored.change("github", "uninstall")
        assert "github" not in restored.errors
    finally:
        await restored.shutdown()


async def test_github_fixed_repo_and_unrecognized_tools(manager, monkeypatch):
    async def discover(client):
        client._state = McpClientState.CONNECTED
        client._tools = [McpToolInfo(name, name, {"type": "object"}) for name in ("list_issues", "delete_issue")]
        return True

    monkeypatch.setattr(ManagedClient, "connect", discover)
    values = {"owner": "org", "repo": "project", "token": "fake"}
    result = await manager.change("github", "install", values=values)
    name, = result["tools"]
    assert name.endswith(".list_issues")
    client = manager.clients["github"]
    assert (await client.call_tool("list_issues", {"owner": "org", "repo": "different"})).is_error
    assert "delete_issue" not in client.allowed
    assert manager.access.servers[client.server_name].headers["X-MCP-Readonly"] == "true"


async def test_refresh_replaces_only_current_authorization(manager, monkeypatch):
    values = {"refresh_token": "old", "access_token": "before"}
    monkeypatch.setattr(oauth, "authorize", AsyncMock(return_value=values))
    monkeypatch.setattr(oauth, "refresh", AsyncMock(return_value={"refresh_token": "new", "access_token": "after"}))

    async def connect(client):
        client._tools = [McpToolInfo("get_message", "读取邮件", {"type": "object"})]
        client._state = McpClientState.CONNECTED
        return True

    monkeypatch.setattr(ManagedClient, "connect", connect)
    await manager.change("google_gmail", "install", values={"access_token": "fake"})
    client = manager.clients["google_gmail"]
    await client._authorize(httpx.Request("POST", "https://example.org"))
    assert manager.store.load("google_gmail").values["refresh_token"] == "new"
    await manager.change("google_gmail", "uninstall")
    client.save_tokens(values)
    assert not manager.store.load("google_gmail")


async def test_settings_origin_fields_and_redaction(manager):
    app = FastAPI()
    app.include_router(router)
    app.state.host = app.state
    app.state.connectors = manager
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        path = "/api/v1/connectors/imap/install"
        body = {"values": MAIL, "write_enabled": False}
        assert (await client.post(path, json=body, headers={"Origin": "https://other.example"})).status_code == 403
        assert (await client.post(path, json=body, headers={"Host": "other.example"})).status_code == 403
        assert (await client.post(path, json={**body, "values": MAIL | {"command": "bad"}})).status_code == 400
        response = await client.post(path, json=body)
        assert response.is_success and MAIL["password"] not in response.text
        assert MAIL["password"] not in (await client.get("/api/v1/connectors")).text


async def test_migrate_disconnected_disabled_source_before_reconnect(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(feeds, "call", AsyncMock(return_value=PAGE))
    read = await manager.change("rss", "install", values=FEED)
    preview = await manager.change("rss", "preview")
    await manager.change("rss", "watch", preview_ref=preview["preview_ref"])
    await manager.change("rss", "disconnect")
    path = tmp_path / "data/web-settings.json"
    path.parent.mkdir()
    absent = "mcp.dc_imap_0123456789abcdef.read_inbox"
    path.write_text(json.dumps({"disabled_tools": [*read["tools"], absent]}), encoding="utf-8")
    await manager.start(path)
    host = SimpleNamespace(project_root=tmp_path, tool_executor=manager.executor, skill_registry=None,
                           connectors=manager)
    _load_runtime_preferences(host)
    _save_runtime_preferences(host)
    assert json.loads(path.read_text(encoding="utf-8"))["disabled_tools"] == [absent]
    result = await manager.change("rss", "reconnect")
    assert result["disabled_tools"] == read["tools"]
    assert result["state"] == "failed" and not result["tools"] and not manager.access.reads()
    await manager.change("rss", "unwatch")
    assert manager.store.load("rss").source_id is None
    new = await manager.change("rss", "install", values=FEED)
    assert new["tools"] and new["tools"] != read["tools"] and not new["disabled_tools"]


async def test_migration_write_failure_preserves_denial_in_memory(manager, tmp_path, monkeypatch):
    state = await manager.change("rss", "install", values=FEED)
    await manager.change("rss", "disconnect")
    prefs = tmp_path / "web-settings.json"
    prefs.write_text(json.dumps({"disabled_tools": state["tools"]}), encoding="utf-8")
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("disk full")

        patch.setattr(manager.store, "save", fail)
        await manager.start(prefs)
    assert manager.pending_disabled == set(state["tools"])
    assert not manager.migrated
    result = await manager.change("rss", "reconnect")
    assert not result["tools"] and not manager.access.reads()
    assert manager.store.load("rss").disabled_tools == tuple(state["tools"])


async def test_failed_restore_does_not_leave_tools(manager, monkeypatch):
    monkeypatch.setattr(feeds, "call", AsyncMock(return_value=PAGE))
    await manager.change("rss", "install", values=FEED)
    preview = await manager.change("rss", "preview")
    await manager.change("rss", "watch", preview_ref=preview["preview_ref"])
    await manager._close("rss")
    monkeypatch.setattr(manager.watches, "switch", AsyncMock(side_effect=ConnectorError("重新试读")))
    await manager.start()
    assert not manager.clients and not manager.access.names(ACTOR) and not manager.access.reads()
    assert manager.errors["rss"] == "重新试读"


async def test_unwatch_when_tool_disabled_cannot_reuse_preview(manager, monkeypatch):
    monkeypatch.setattr(feeds, "call", AsyncMock(return_value=PAGE))
    state = await manager.change("rss", "install", values=FEED)
    preview = await manager.change("rss", "preview")
    await manager.change("rss", "watch", preview_ref=preview["preview_ref"])
    manager.executor.registry.set_enabled(state["tools"][0], False)
    await manager.change("rss", "unwatch")
    manager.executor.registry.set_enabled(state["tools"][0], True)
    assert not manager.access.reads() and not manager.store.load("rss").source_id
    with pytest.raises(ConnectorError):
        await manager.change("rss", "watch", preview_ref=preview["preview_ref"])


async def test_package_handshake_failure_never_activates_candidate(manager, monkeypatch):
    from dotclaw.connectors import packages
    from unittest.mock import Mock

    prepare = AsyncMock(return_value=("node", ["candidate.js"]))
    activate = Mock()
    monkeypatch.setattr(packages, "prepare", prepare)
    monkeypatch.setattr(packages, "activate", activate)
    monkeypatch.setattr(ManagedClient, "connect", AsyncMock(return_value=False))
    state = await manager.change("rail12306", "install", values={})
    assert state["state"] == "failed" and not state["tools"]
    assert prepare.await_args.kwargs["stage"]
    activate.assert_not_called()
