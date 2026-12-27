"""本机绑定是技术失联证据，不提供旧来源内容的访问能力。"""

from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.config.settings import ReadGrant
from dotclaw.connectors import feeds
from dotclaw.connectors.client import ManagedClient
from dotclaw.connectors.manager import BindingHealth, DIRECTORY
from dotclaw.mcp.client import McpClient, McpClientState
from dotclaw.mcp.tool_adapter import mcp_tool_name
from dotclaw.operations.alerts import incident_detail, reconcile
from dotclaw.operations.health import Report, sources
from tests.connectors.test_manager import FEED, PAGE, manager
from tests.operations.test_alerts import ZERO, _source


@pytest.mark.parametrize(("failure", "expected"), [
    (TimeoutError(), BindingHealth.INTERRUPTED),
    (ConnectionAbortedError(), BindingHealth.INTERRUPTED),
    (PermissionError(), BindingHealth.UNKNOWN),
    (ExceptionGroup("授权与网络", [TimeoutError(), PermissionError()]), BindingHealth.UNKNOWN),
])
async def test_startup_failure_revocation_and_reconnection(manager, monkeypatch, failure, expected):
    records = {}
    monkeypatch.setattr(manager.store, "save", records.__setitem__)
    monkeypatch.setattr(manager.store, "load", records.get)
    monkeypatch.setattr(feeds, "call", AsyncMock(return_value=PAGE))
    await manager.change("rss", "install", values=FEED)
    preview = await manager.change("rss", "preview")
    await manager.change("rss", "watch", preview_ref=preview["preview_ref"])
    source = records["rss"].source_id
    alias = manager.clients["rss"].server_name
    assert manager.binding_health(source, alias) == BindingHealth.CONNECTED
    await manager._close("rss")
    manager.records.clear()

    async def fail(client):
        client._connection_ready.set_exception(failure)

    with monkeypatch.context() as patch:
        patch.setattr(ManagedClient, "connect", McpClient.connect)
        patch.setattr(ManagedClient, "_serve_connection", fail)
        await manager.start()
    assert manager.binding_health(source, alias) == expected
    assert not manager.access.reads()
    tool = mcp_tool_name(alias, DIRECTORY["rss"].watch)
    manager.records["rss"] = records["rss"].model_copy(update={"disabled_tools": (tool,)})
    assert manager.binding_health(source, alias) == BindingHealth.DISABLED
    manager.records["rss"] = records["rss"]
    await manager.change("rss", "disconnect")
    assert manager.binding_health(source, alias) == BindingHealth.DISABLED
    await manager.change("rss", "reconnect")
    assert manager.binding_health(source, alias) == BindingHealth.CONNECTED
    await manager.change("rss", "unwatch")
    assert manager.binding_health(source, alias) == BindingHealth.DISABLED
    assert not manager.access.reads()


async def test_grant_read_failure_during_restart_cannot_stop_active_interruption(manager, monkeypatch):
    records = {}
    monkeypatch.setattr(manager.store, "save", records.__setitem__)
    monkeypatch.setattr(manager.store, "load", records.get)
    monkeypatch.setattr(feeds, "call", AsyncMock(return_value=PAGE))
    await manager.change("rss", "install", values=FEED)
    preview = await manager.change("rss", "preview")
    await manager.change("rss", "watch", preview_ref=preview["preview_ref"])
    source = records["rss"].source_id
    alias = manager.clients["rss"].server_name
    await manager._close("rss")
    manager._interrupted.add(alias)
    assert manager.binding_health(source, alias) == BindingHealth.INTERRUPTED
    with closing(manager.collector._db._connect()) as db:
        due = db.execute("SELECT next_due FROM awareness_sources WHERE id=?", (source,)).fetchone()[0]
        start = datetime.fromisoformat(due)
        db.execute("UPDATE awareness_sources SET interval=60 WHERE id=?", (source,))
        db.execute("""INSERT INTO attentions(id,owner,kind,goal_key,goal,end_condition,status,version,created_at,updated_at)
                      VALUES('watch','personal','watch','one','目标','结束','active',1,?,?)""", (due, due))
        db.execute("INSERT INTO attention_sources VALUES('watch',?)", (source,))

        def patrol(now):
            report = Report()
            sources(report, db, now, scheduler=True, driver_down=False, visible=lambda c, key: False,
                    binding=manager.binding_health, enabled_at=start, resumed_at=None)
            reconcile(db, report.observations, now, "fixture")
            return report

        for seconds in range(0, 301, 15):
            patrol(start + timedelta(seconds=seconds))
        assert incident_detail(db, 1)["state"] == "active"
        manager.records.clear()
        manager._interrupted.clear()

        def unreadable(key):
            if key == "rss":
                raise OSError("模拟授权存储暂时不可读")
            return None

        monkeypatch.setattr(manager.store, "load", unreadable)
        await manager.start()
        assert manager.binding_health(source, alias) == BindingHealth.UNKNOWN
        assert not manager.access.reads()
        await manager.collector.collect(source, start)
        assert db.execute("SELECT last_error FROM awareness_sources WHERE id=?", (source,)).fetchone()[0] == "grant_unavailable"
        report = patrol(start + timedelta(seconds=315))
        assert not report.checks
        assert incident_detail(db, 1)["state"] == "active" and not incident_detail(db, 2)


@pytest.mark.parametrize("revocation", ["removed", "mcp", "tool", "approval", "server", "actor"])
async def test_removed_static_grant_stops_interruption_without_claiming_recovery(manager, monkeypatch, revocation):
    from dotclaw.awareness.mapping import SourceConfig

    tools = manager.config.tools
    tools.policy.allowed_mcp_servers.append("static")
    grants = manager.config.awareness.read_grants
    grants.append(ReadGrant(id="grant-one", agent_id="personal-assistant", server="static",
                            original_tool="read", account_binding="local", allowed_item_fields=["title"],
                            min_interval_seconds=60))
    with closing(manager.collector._db._connect()) as db:
        _source(db)
        assert manager.binding_health("one", "grant-one") == BindingHealth.UNKNOWN
        for seconds in range(0, 301, 15):
            now = ZERO + timedelta(seconds=seconds)
            report = Report()
            sources(report, db, now, scheduler=True, driver_down=False, visible=lambda c, key: True,
                    binding=manager.binding_health, enabled_at=ZERO, resumed_at=None)
            reconcile(db, report.observations, now, "first")
        assert incident_detail(db, 1)["state"] == "active"
        if revocation == "removed":
            grants.clear()
        elif revocation == "mcp":
            tools.mcp_enabled = False
        elif revocation == "tool":
            tools.disabled_tools.append(mcp_tool_name("static", "read"))
        elif revocation == "approval":
            tools.approval_commands.append(mcp_tool_name("static", "read"))
        elif revocation == "actor":
            manager.config.rbac.bindings.pop("personal-assistant")
        else:
            tools.policy.allowed_mcp_servers.remove("static")
        now = ZERO + timedelta(seconds=315)
        monkeypatch.setattr(manager.collector, "_clock", lambda: now)
        config = SourceConfig.model_validate({
            "grant_id": "grant-one", "tool": "read", "interval_seconds": 60, "items": ["items"],
            "id": ["id"], "revision": ["revision"], "fields": {"title": ["title"]},
            "page": {"kind": "none"}, "sync": {"kind": "snapshot"},
        })
        db.execute("UPDATE awareness_sources SET config_json=?", (config.model_dump_json(),))
        await manager.collector.collect("one", ZERO)
        assert db.execute("SELECT last_error FROM awareness_sources").fetchone()[0] == "grant_unavailable"
        assert manager.binding_health("one", "grant-one") == BindingHealth.DISABLED
        report = Report()
        sources(report, db, now, scheduler=True, driver_down=False, visible=lambda c, key: False,
                binding=manager.binding_health, enabled_at=now, resumed_at=None)
        reconcile(db, report.observations, now, "restart")
        assert not report.checks
        assert incident_detail(db, 1)["state"] == "stopped" and not incident_detail(db, 2)


@pytest.mark.parametrize("error", [TimeoutError(), ConnectionAbortedError(), PermissionError()])
async def test_execution_crash_does_not_mistake_denial_for_interruption(error):
    client = McpClient(SimpleNamespace(name="offline", get_restart_on_crash=lambda _: False), None)
    await client._handle_execution_error(error)
    assert client.state == McpClientState.CRASHED
    assert client.transport_interrupted is (not isinstance(error, PermissionError))
