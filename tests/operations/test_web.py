"""J01–J04、J14、J16。内存 ASGI 请求经过正式路由和临时磁盘上的真实仓储。"""

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from dotclaw.channel.web.app import create_app
from dotclaw.config.settings import Config
from dotclaw.connectors.manager import BindingHealth
from dotclaw.operations.alerts import Component, Evidence, Observation, reconcile, stamp
from dotclaw.operations.inventory import digest
from dotclaw.operations.service import Operations, open_usage
from dotclaw.operations.signals import Signals
from dotclaw.operations.usage_context import UsageScope
from dotclaw.personal_tasks.notification_service import NotificationService
from dotclaw.runtime.adapters import RunRepositoryAdapter
from dotclaw.runtime.application.cancellation_service import CancellationService
from dotclaw.runtime.application.run_change_notifier import RunChangeNotifier
from dotclaw.runtime.application.run_watch_service import RunWatchService
from dotclaw.runtime.domain.state import AgentRunState, RunStage, Suspended, SuspendReason
from dotclaw.trace import TraceService
from tests.trace.helpers import make_run
from tests.trace.test_service import _populate

NOW = datetime(2026, 12, 1, tzinfo=UTC)
LOCAL = {"X-DotClaw-Operations": "1"}
BASE = "http://127.0.0.1:8765/api/v1/"


@pytest.fixture
async def maintenance(installation, current):
    config = Config()
    config.debug.log_file = "audit.log"
    config.scheduler.enabled = False
    repository = RunRepositoryAdapter(installation.runtime)
    session = installation.sessions / "sess-1"
    session.mkdir(parents=True)
    (session / "session.json").write_text('{"session_id":"sess-1"}', encoding="utf-8")
    await _populate(repository)
    cancel = CancellationService()
    watch = RunWatchService(repository, cancel, RunChangeNotifier(), "generation")
    ledger = open_usage(installation)
    assert ledger and ledger.enabled_at
    operations = Operations(
        installation, config, SimpleNamespace(visible=lambda db, key: True), repository, watch,
        TraceService(repository), Signals(lambda: NOW), ledger, cancel.has_driver,
        lambda source_id, grant_id: BindingHealth.UNKNOWN, lambda: {},
    )
    app = create_app()
    app.state.host = SimpleNamespace(operations=operations, notification_service=NotificationService(current))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
        yield client, operations, app
    ledger.close()


def _attempt(ledger, run):
    scope = UsageScope.from_run(run)
    key = run.run_id
    item = ledger.start_attempt(call_id="call-" + key, attempt_id="attempt-" + key, ordinal=1,
                                purpose=scope.purpose("chat"), provider="alias-private", routed_model="model-private",
                                started_at=NOW, scope=scope)
    ledger.settle_attempt(item, ended_at=NOW, outcome="succeeded", usage_source="provider",
                          http_status=200, input_tokens=7, output_tokens=5)
    ledger.record_call(call_id="call-" + key, purpose=scope.purpose("chat"), route_scope="frozen:model-private",
                       started_at=NOW, finished_at=NOW, outcome="available", reason_code="ok", scope=scope)


async def test_local_boundary_and_no_cache(maintenance):
    client, operations, app = maintenance
    for headers in ({}, {"dotclaw.local_desktop": "true"}, {**LOCAL, "host": "malicious.invalid"},
                    {**LOCAL, "origin": "http://localhost:1"}, {**LOCAL, "sec-fetch-site": "cross-site"},
                    {**LOCAL, "forwarded": "for=127.0.0.1"}, {**LOCAL, "x-forwarded-for": "127.0.0.1"}):
        response = await client.get("operations/runs?limit=-1", headers=headers)
        assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
    for name, value in (("origin", BASE[:-8]), ("sec-fetch-site", "same-origin"),
                        ("x-dotclaw-operations", "1"), ("host", "localhost")):
        headers = [*LOCAL.items(), (name, value), (name, "invalid")]
        assert (await client.get("operations/health", headers=headers)).status_code == 403
    for path in ("health", "backup-status", "runs?limit=1", "usage?group_by=date"):
        response = await client.get("operations/" + path, headers={**LOCAL, "origin": BASE[:-8]})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
    health = operations.health()
    assert any(c["reason_code"] == "readable" and c["component"] == "business" for c in health["checks"]), health
    assert any(c["component"] == "reminders" and c["state"] == "disabled" for c in health["checks"])
    for path in ("runs?limit=101", "usage?start=2026-01-01", "health?path=secret", "runs?model=x&model=y",
                 "usage?group_by=secret", "incidents/0", "usage?start=secret"):
        response = await client.get("operations/" + path, headers=LOCAL)
        assert response.status_code == 422 and "secret" not in response.text, (path, response.text)
    assert (await client.post("operations/health", headers=LOCAL)).status_code == 405
    assert (await client.get("operations/runs/unknown", headers=LOCAL)).status_code == 404
    assert (await client.get("operations/incidents/99", headers=LOCAL)).status_code == 404
    for trusted, status in ((None, 403), ("True", 403), (True, 200)):
        async def desktop(scope, receive, send):
            scope["dotclaw.local_desktop"] = trusted
            await app(scope, receive, send)

        transport = httpx.ASGITransport(app=desktop, client=("192.0.2.4", 4444))
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as remote:
            assert (await remote.get("operations/health", headers=LOCAL)).status_code == status
    operations.diagnostics.usage = None
    assert (await client.get("operations/usage", headers=LOCAL)).status_code == 503
    for url in ("operations/runs/run-1", "operations/runs/run-1/diagnostic"):
        detail = (await client.get(url, headers=LOCAL)).json()
        assert detail["partial"] and "usage_unavailable" in detail["issues"] and not detail["attempts"]


async def test_original_notification_routes_hide_operations_before_paging(maintenance, current):
    client, operations, _ = maintenance
    with closing(current._connect()) as db:
        insert = "INSERT INTO notifications(kind,created_at,title,body) VALUES('recovery_summary',?,'提醒','汇总')"
        db.execute(insert, (stamp(NOW),))
        reconcile(db, [Observation(Component.MODEL, "internal", Evidence.FAILURE, NOW, "unavailable")], NOW, "gen")
        db.execute(insert, (stamp(NOW),))
    page = (await client.get("notifications?limit=1")).json()
    assert page["unread_count"] == 2 and page["watermark"] == 3
    assert [n["id"] for n in page["items"]] == [3]
    more = (await client.get(f"notifications?before_id={page['next_before_id']}")).json()
    assert [n["id"] for n in more["items"]] == [1]
    changes = (await client.get("notifications/changes?after_id=1&limit=1")).json()
    assert changes["unread_count"] == 2 and changes["next_after_id"] == 3
    assert [n["id"] for n in changes["items"]] == [3]
    assert (await client.get("notifications/2")).status_code == 404
    assert (await client.post("notifications/2/read")).status_code == 404
    for endpoint, body in (("claim", {"channel": "browser"}), ("report", {"claim_id": "x", "status": "accepted"})):
        for key in (2, 999):
            response = await client.post(f"notifications/{key}/deliveries/{endpoint}", json=body)
            assert response.status_code == 404
    with closing(current._connect()) as db:
        assert not db.execute("SELECT 1 FROM notification_deliveries").fetchone()
    assert (await client.get("notifications", headers=LOCAL)).json()["unread_count"] == 3
    local = await client.get("notifications/2", headers=LOCAL)
    assert local.json()["kind"] == "operations" and local.headers["cache-control"] == "no-store"
    response = await client.get("operations/incidents/2", headers=LOCAL)
    assert response.json()["state"] == "active" and "internal" not in response.text
    assert (await client.post("notifications/2/read", headers=LOCAL)).status_code == 200
    assert (await client.get("notifications", headers=LOCAL)).json()["unread_count"] == 2


def _facts(installation):
    return {p: digest(p) for base in (installation.sessions, installation.runtime, installation.database.parent)
            for p in base.rglob("*") if p.is_file()}


async def test_diagnostic_projection_and_loss_of_access(maintenance, installation):
    client, ops, _ = maintenance
    client.headers.update({**LOCAL, "authorization": "Bearer header-private"})
    _attempt(ops.usage, make_run())
    ops.diagnostics.log.write_text("2026-01-01 09:00:00,001 [WARNING] dotclaw.tool session_id=sess-1 "
                                   "run_id=run-1 private-error C:\\path-private\n", encoding="utf-8")
    before = _facts(installation)
    result = (await client.get("operations/runs/run-1")).json()
    assert result["state"] == "completed" and len(result["steps"]) == 2, result
    assert result["target"] == {"kind": "session", "id": "sess-1"}
    assert result["log_evidence"] == ["log_warning"] and len(result["attempts"]) == 1
    assert (await client.get("operations/usage?run_id=run-1")).json()["totals"]["input_tokens"] == 7
    preview = await client.get("operations/runs/run-1/diagnostic")
    assert preview.status_code == 200
    assert preview.content == (await client.get("operations/runs/run-1/diagnostic")).content
    assert preview.json()["attempts"] == [{"number": 1, "input_tokens": 7, "output_tokens": 5,
                                          "missing": False, "http_status": 200}]
    for marker in ("sess-1", "run-1", "private", "attempt-", "answer", "question", "msg-input", "model-1"):
        assert marker not in preview.text
    assert _facts(installation) == before
    (installation.sessions / "sess-1" / "session.json").unlink()
    assert (await client.get("operations/runs/run-1/diagnostic")).status_code == 404
    assert (await client.get("operations/runs/run-1")).status_code == 404
    assert (await client.get("operations/runs")).json()["items"] == []
    usage = (await client.get("operations/usage?run_id=run-1")).json()
    assert usage["totals"]["attempts"] == 0 and not usage["groups"] and not usage["attempts"]


async def test_waiting_is_not_stalled_and_cursors_are_bound(maintenance, installation, current):
    from dotclaw.runtime.adapters.approval_repository import ApprovalRepositoryAdapter
    from dotclaw.runtime.domain.facts import ApprovalRecord, ApprovalStatus

    client, ops, _ = maintenance
    client.headers.update(LOCAL)
    with closing(current._connect()) as db:
        db.execute("""INSERT INTO notifications(kind,created_at,title,body)
                      VALUES('recovery_summary',?,'提醒','未读')""", (stamp(NOW),))
    for reason in (SuspendReason.APPROVAL, SuspendReason.DELEGATION):
        state = AgentRunState(mode=Suspended(reason, "private", RunStage.EXECUTING_TOOLS))
        run = replace(make_run("waiting-" + reason.value, ended=False, ended_at=None), state=state)
        await ops.repository.create_run(run)
        if reason == SuspendReason.APPROVAL:
            await ApprovalRepositoryAdapter(installation.runtime).create(ApprovalRecord(
                "private", run.run_id, run.scope, ApprovalStatus.PENDING, stamp(NOW), call_id="tool",
            ))
        stream = ops.diagnostics.watch.watch_run(run.run_id)
        assert not (await anext(stream)).terminal
        await stream.aclose()
        before = _facts(installation)
        result = (await client.get("operations/runs/" + run.run_id)).json()
        assert result["state"] == "waiting_" + reason.value, result
        assert _facts(installation) == before
    page = (await client.get("operations/runs?limit=2")).json()
    assert len(page["items"]) == 2 and page["next_cursor"]
    url = "operations/runs?cursor=" + page["next_cursor"]
    assert len((await client.get(url)).json()["items"]) == 1
    assert (await client.get(url + "&purpose=workbench")).status_code == 422


@pytest.mark.parametrize("file", ["events.jsonl", "run.json"])
async def test_recheck_stable_corruption_db_busy_and_repair(maintenance, installation, current, file):
    client, ops, _ = maintenance
    client.headers.update(LOCAL)
    path = installation.runtime / "runs/run-1" / file
    good = path.read_bytes()
    path.write_bytes(good + b"{")
    response = await client.get("operations/runs/run-1" if file == "events.jsonl" else "operations/runs")
    assert response.json()["partial"] is True
    ops.poll(NOW)
    path.write_bytes(good + b'{"growing')
    ops.poll(NOW + timedelta(seconds=15))
    assert not ops.health()["active_incidents"]
    ops.rechecks.executing = lambda key: True
    ops.poll(NOW + timedelta(seconds=30))
    assert not ops.health()["active_incidents"]
    ops.rechecks.executing = lambda key: False
    ops.poll(NOW + timedelta(seconds=45))
    assert not ops.health()["active_incidents"]
    with closing(current._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        ops.poll(NOW + timedelta(seconds=60))
        assert any(c["reason_code"] == "unwritten" for c in ops.health()["checks"])
        assert db.execute("SELECT count(*) FROM notifications").fetchone()[0] == 0
        db.rollback()
    for delta in (75, 90):
        ops.poll(NOW + timedelta(seconds=delta))
        active = ops.health()["active_incidents"]
        assert len(active) == 1 and active[0]["component"] == "storage", active
    path.unlink()
    ops.poll(NOW + timedelta(seconds=105))
    assert ops.incident(1)["state"] == "active"
    path.write_bytes(b"")
    ops.poll(NOW + timedelta(seconds=120))
    assert ops.incident(1)["state"] == "active"
    path.write_bytes(good)
    ops.poll(NOW + timedelta(seconds=135))
    assert ops.incident(1)["state"] == "resolved"
    assert not ops.health()["active_incidents"]
    assert len((await client.get("notifications")).json()["items"]) == 1


@pytest.mark.parametrize("column", ["unit_rates", "amount", "ended_at", "input_tokens"])
async def test_usage_bad_data_is_not_an_argument_error_or_a_valid_snapshot(
        maintenance, installation, tmp_path, column):
    import sqlite3
    from dotclaw.operations.inventory import MaintenanceError
    from tests.operations.test_backup import _create

    client, ops, _ = maintenance
    client.headers.update(LOCAL)
    _attempt(ops.usage, make_run())
    assert (await client.get("operations/usage")).status_code == 200
    data = installation.usage.read_bytes()
    with closing(sqlite3.connect(installation.usage)) as db:
        db.execute(f"UPDATE attempts SET {column}=?", ("{private-damage",))
        db.commit()
    response = await client.get("operations/usage")
    assert response.status_code == 503 and "private-damage" not in response.text
    detail = (await client.get("operations/runs/run-1")).json()
    assert detail["partial"] and "usage_unavailable" in detail["issues"]
    with pytest.raises(MaintenanceError, match="invalid_dataset"):
        _create(installation, tmp_path / "invalid")
    assert not (tmp_path / "invalid").exists()
    ops.poll(NOW)
    assert not ops.health()["active_incidents"]
    for seconds in (15, 30):
        ops.poll(NOW + timedelta(seconds=seconds))
        item, = ops.health()["active_incidents"]
        assert item["component"] == "storage"
    installation.usage.write_bytes(data)
    ops.poll(NOW + timedelta(seconds=45))
    assert ops.incident(1)["state"] == "resolved"
    assert (await client.get("operations/usage")).status_code == 200


@pytest.mark.parametrize("ref", ["[1]", "{private-damage", '[["private-damage",0]]'])
async def test_bad_index_reference_cannot_end_patrol_or_publish_a_backup(maintenance, installation, tmp_path, ref):
    import sqlite3
    from dotclaw.operations.inventory import MaintenanceError
    from tests.operations.test_backup import _create

    client, ops, _ = maintenance
    client.headers.update(LOCAL)
    ops.usage.record_call(call_id="index", purpose="embedding", route_scope="fallback:embedding",
                          started_at=NOW, finished_at=NOW, outcome="available", reason_code="ok",
                          scope=UsageScope("assistant", "assistant_history", None, None,
                                           '[["hidden",1]]', "history_index"))
    # 正常但不可见的话题不能贡献金额或逻辑请求数。
    assert (await client.get("operations/usage")).json()["totals"]["calls"] == 0
    original = installation.usage.read_bytes()
    with closing(sqlite3.connect(installation.usage, isolation_level=None)) as db:
        db.execute("UPDATE logical_calls SET business_ref=?", (ref,))
    response = await client.get("operations/usage")
    assert response.status_code == 503 and "private-damage" not in response.text
    health = await client.get("operations/health")
    assert health.status_code == 200 and health.json()["partial"]
    assert "usage_unavailable" in health.text and "private-damage" not in health.text
    with pytest.raises(MaintenanceError, match="invalid_dataset"):
        _create(installation, tmp_path / "invalid")
    for seconds in (0, 15, 30):
        ops.poll(NOW + timedelta(seconds=seconds))
    item, = ops.health()["active_incidents"]
    assert item["component"] == "storage"
    installation.usage.write_bytes(original)
    ops.poll(NOW + timedelta(seconds=45))
    assert ops.incident(1)["state"] == "resolved"
    assert (await client.get("operations/usage")).status_code == 200


@pytest.mark.parametrize("damage", ["reminder_scan_state", "background_control_requests", "timezone", "index"])
async def test_required_table_must_be_restored_before_incident_closes(maintenance, installation, damage):
    import sqlite3

    _, ops, _ = maintenance
    ops.poll(NOW)
    with closing(sqlite3.connect(installation.database, isolation_level=None)) as db:
        if damage == "index":
            definitions = [db.execute("SELECT sql FROM sqlite_schema WHERE name='idx_background_control_active'").fetchone()[0]]
            db.execute("DROP INDEX idx_background_control_active")
        elif damage == "timezone":
            definitions = ["ALTER TABLE reminder_scan_state ADD COLUMN timezone TEXT NOT NULL"]
            db.execute("ALTER TABLE reminder_scan_state DROP COLUMN timezone")
        else:
            definitions = [row[0] for row in db.execute(
                "SELECT sql FROM sqlite_schema WHERE tbl_name=? AND sql IS NOT NULL ORDER BY type DESC", (damage,))]
            db.execute(f"DROP TABLE {damage}")
        ops.poll(NOW + timedelta(seconds=15))
        assert not ops.health()["active_incidents"]
        ops.poll(NOW + timedelta(seconds=30))
        incident, = ops.health()["active_incidents"]
        assert incident["component"] == "storage" and ops.incident(1)["state"] == "active"
        ops.poll(NOW + timedelta(seconds=45))
        assert len(ops.health()["active_incidents"]) == 1
        for ddl in definitions:
            db.execute(ddl)
        ops.poll(NOW + timedelta(seconds=60))
        assert ops.incident(1)["state"] == "resolved"


@pytest.mark.parametrize("wrong_definition", [
    "CREATE INDEX idx_background_control_active ON personal_tasks(id)",
    "CREATE INDEX idx_background_control_active ON background_control_requests(execution_id,target_version) WHERE status IN ('pending','claimed')",
    "CREATE UNIQUE INDEX idx_background_control_active ON background_control_requests(execution_id) WHERE status IN ('pending','claimed')",
    "CREATE UNIQUE INDEX idx_background_control_active ON background_control_requests(execution_id,target_version) WHERE status='pending'",
])
async def test_only_the_required_index_can_resolve_storage_incident(maintenance, installation, wrong_definition):
    import sqlite3

    _, ops, _ = maintenance
    with closing(sqlite3.connect(installation.database, isolation_level=None)) as db:
        ddl = db.execute("SELECT sql FROM sqlite_schema WHERE name='idx_background_control_active'").fetchone()[0]
        db.execute("DROP INDEX idx_background_control_active")
        ops.poll(NOW)
        ops.poll(NOW + timedelta(seconds=15))
        assert ops.incident(1)["state"] == "active"
        db.execute(wrong_definition)
        ops.poll(NOW + timedelta(seconds=30))
        assert ops.incident(1)["state"] == "active"
        db.execute("DROP INDEX idx_background_control_active")
        db.execute(ddl)
        ops.poll(NOW + timedelta(seconds=45))
        assert ops.incident(1)["state"] == "resolved"
        assert db.execute("SELECT count(*) FROM notifications WHERE kind='operations'").fetchone()[0] == 1


@pytest.mark.parametrize("repair", [True, False])
async def test_business_recheck_is_still_current_under_notification_lock(
    maintenance, installation, monkeypatch, repair,
):
    import sqlite3
    from dotclaw.operations import service

    _, ops, _ = maintenance
    with closing(sqlite3.connect(installation.database, isolation_level=None)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        ddl = writer.execute("SELECT sql FROM sqlite_schema WHERE name='idx_background_control_active'").fetchone()[0]
        writer.execute("DROP INDEX idx_background_control_active")
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        ops.poll(NOW)
        if not repair:
            ops.poll(NOW + timedelta(seconds=15))
            assert ops.incident(1)["state"] == "active"
            writer.execute(ddl)
            assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        # 另一连接在复查时持有写锁，直到通知事务执行 BEGIN 时才提交相反的结构变动。
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(ddl if repair else "DROP INDEX idx_background_control_active")

        def commit_on_begin(statement):
            if statement == "BEGIN IMMEDIATE":
                writer.commit()

        def release_writer(db, observations, *args, **kwargs):
            assert any(item.component == Component.STORAGE and item.key == "business" for item in observations)
            db.set_trace_callback(commit_on_begin)
            reconcile(db, observations, *args, **kwargs)

        with monkeypatch.context() as context:
            context.setattr(service, "reconcile", release_writer)
            ops.poll(NOW + timedelta(seconds=30))
        assert not writer.in_transaction
        if repair:
            assert not writer.execute("SELECT 1 FROM notifications WHERE kind='operations'").fetchone()
            assert not any(item["component"] == "storage" for item in ops.health()["checks"])
        else:
            assert ops.incident(1)["state"] == "active"
            writer.execute(ddl)
    ops.poll(NOW + timedelta(seconds=45))
    assert not ops.health()["active_incidents"]
    if not repair:
        assert ops.incident(1)["state"] == "resolved"


@pytest.mark.parametrize("empty_wal", [False, True])
async def test_schema_patrol_waits_for_stable_database_and_skips_unchanged_schema(
    maintenance, installation, monkeypatch, empty_wal,
):
    import sqlite3
    from unittest.mock import Mock
    from dotclaw.operations import corruption

    _, ops, _ = maintenance
    validate = Mock(wraps=corruption.validate_business)
    monkeypatch.setattr(corruption, "validate_business", validate)
    ops.poll(NOW)
    checked = validate.call_count
    for seconds in (10, 15):
        ops.health()
        ops.poll(NOW + timedelta(seconds=seconds))
    assert validate.call_count == checked
    with closing(sqlite3.connect(installation.database, isolation_level=None)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        ddl = db.execute("SELECT sql FROM sqlite_schema WHERE name='idx_background_control_active'").fetchone()[0]
        db.execute("DROP INDEX idx_background_control_active")
        if empty_wal:
            assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
            # 先得到一次静止证据，下一轮才发生占用。不得延用这次确认。
            ops.poll(NOW + timedelta(seconds=30))
        db.execute("BEGIN IMMEDIATE")
        assert (installation.database.with_name(installation.database.name + "-wal").stat().st_size == 0) is empty_wal
        for seconds in (45, 60):
            ops.poll(NOW + timedelta(seconds=seconds))
        assert not ops.health()["active_incidents"]
        assert not any(item["component"] == "storage" for item in ops.health()["checks"])
        assert any(item["component"] == "business" and item["state"] != "ok" for item in ops.health()["checks"])
        db.rollback()
    # 独立周期工作正常，避免它们的延迟候选在这两轮之间改写业务库。
    for pulse in ops.signals.pulses.values():
        pulse.success = NOW + timedelta(seconds=75)
    stable = digest(installation.database)
    ops.poll(NOW + timedelta(seconds=75))
    assert not ops.health()["active_incidents"]
    assert digest(installation.database) == stable
    ops.poll(NOW + timedelta(seconds=90))
    assert ops.incident(1)["state"] == "active"
    with closing(sqlite3.connect(installation.database, isolation_level=None)) as db:
        db.execute(ddl)
    ops.poll(NOW + timedelta(seconds=105))
    assert ops.incident(1)["state"] == "resolved"


async def test_missing_usage_column_keeps_scheduler_patrol_running(maintenance, installation):
    import sqlite3

    client, ops, _ = maintenance
    client.headers.update(LOCAL)
    ops.config.scheduler.enabled = True
    ops.usage.record_call(call_id="one", purpose="chat", route_scope="fallback:chat", started_at=NOW,
                          finished_at=NOW, outcome="available", reason_code="ok")
    original = installation.usage.read_bytes()
    with closing(sqlite3.connect(installation.usage, isolation_level=None)) as db:
        db.execute("ALTER TABLE logical_calls DROP COLUMN embedding_kind")
    assert (await client.get("operations/usage")).status_code == 503
    for seconds in range(0, 331, 15):
        ops.poll(NOW + timedelta(seconds=seconds))
    checks = ops.health()
    assert checks["partial"] and any(item["reason_code"] == "usage_unavailable" for item in checks["checks"])
    active = {item["component"]: item["notification_id"] for item in checks["active_incidents"]}
    assert "scheduler" in active and "storage" in active
    installation.usage.write_bytes(original)
    ops.poll(NOW + timedelta(seconds=345))
    assert ops.incident(active["storage"])["state"] == "resolved"
    assert ops.incident(active["scheduler"])["state"] == "active"
    assert (await client.get("operations/usage")).status_code == 200


async def test_storage_repair_requires_original_usage_schema_after_restart(maintenance, installation):
    import sqlite3
    from dotclaw.operations.corruption import Rechecks

    _, ops, _ = maintenance
    original = installation.usage.read_bytes()
    installation.usage.write_bytes(b"damaged")
    ops.rechecks.database("usage")
    for delta in (0, 15):
        ops.poll(NOW + timedelta(seconds=delta))
    assert ops.incident(1)["state"] == "active"
    ops.rechecks = Rechecks(installation, ops.repository, lambda key: False)
    installation.usage.unlink()
    with closing(sqlite3.connect(installation.usage)) as db:
        db.execute("CREATE TABLE logical_calls(call_id)")
    ops.poll(NOW + timedelta(seconds=30))
    assert ops.incident(1)["state"] == "active"
    installation.usage.write_bytes(original)
    ops.poll(NOW + timedelta(seconds=45))
    assert ops.incident(1)["state"] == "resolved" and not ops.health()["active_incidents"]


async def test_unfinished_commit_is_never_recovered_by_read(maintenance, installation):
    from tests.runtime_v2.test_e5_success_commit_recovery import (
        FaultInjector, SuccessCommitFaultPoint, SuccessCommitInterrupted, _prepare_pending_success,
    )

    client, ops, _ = maintenance
    client.headers.update(LOCAL)
    injector = FaultInjector(SuccessCommitFaultPoint.AFTER_RUN_FINALIZATION)
    repo, checkpoints, _, run, response, event, intent = await _prepare_pending_success(installation.runtime, injector)
    with pytest.raises(SuccessCommitInterrupted):
        await repo.commit_success(run, response, event, intent)
    session = installation.sessions / run.projection_session_id
    session.mkdir()
    (session / "session.json").write_bytes((installation.runtime / session.name / "session.json").read_bytes())
    before = _facts(installation)
    result = (await client.get("operations/runs/" + run.run_id)).json()
    assert result["state"] == "committing" and result["ended_at"] is None, result
    assert await checkpoints.load(run.scope, run.run_id) is not None
    assert await repo.has_pending_success_commit(run.scope, run.run_id)
    assert _facts(installation) == before


async def test_unknown_tool_outcome_changes_preview_without_exposing_payload(maintenance):
    from dotclaw.runtime.domain.facts import ToolCall
    from dotclaw.runtime.domain.tool_recovery import ToolCallKind, ToolCallLedger, ToolCallRecord, ToolCallState

    client, ops, _ = maintenance
    client.headers.update(LOCAL)
    before = await client.get("operations/runs/run-1/diagnostic")
    run = make_run()
    call = ToolCallRecord(run.run_id, ToolCall("private-id", "private-name", {"mark": "private-args"}),
                          "msg-llm", 0, ToolCallKind.ORDINARY, ToolCallState.UNCERTAIN,
                          uncertainty_reason="private-exception")
    await ops.repository.save_tool_ledger(ToolCallLedger(run.scope, run.run_id, 1, (call,)), expected_revision=0)
    after = await client.get("operations/runs/run-1/diagnostic")
    assert "tool_effect_unknown" in after.json()["issues"] and after.content != before.content
    assert "private" not in after.text
    assert (await ops.repository.load_tool_ledger(run.scope, run.run_id)).calls == (call,)


def _linked_work(db):
    from tests.operations.test_alerts import _source

    _source(db, key="secret-source")
    now = stamp(NOW)
    db.execute("""INSERT INTO background_jobs(id,version,created_at,updated_at,title,objective,instructions,
                 expected_output,constraints_json,input_refs_json,source_json,schedule_json,continuity,
                 context_epoch,notification_mode,lifecycle)
                 VALUES('job',1,?,?,'任务','目标','说明','','[]','[]','{}','{}','independent',1,'silent','finished')""",
               (now, now))
    db.execute("""INSERT INTO background_executions(id,job_id,job_version,context_epoch,created_at,updated_at,
                 trigger_kind,scheduled_first_at,scheduled_last_at,state,run_id,settled_at,outcome)
                 VALUES('execution','job',1,1,?,?,'immediate',?,?,'settled','protected',?,'completed')""",
               (now,) * 5)
    db.execute("INSERT INTO awareness_job_links VALUES('job','execution','secret-source',NULL)")


async def test_followup_run_requires_current_or_recorded_attempt_and_visible_source(maintenance, current):
    from dotclaw.runtime.domain.facts import RunOrigin, RunOriginKind
    from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
    from tests.operations.test_alerts import _source

    client, ops, _ = maintenance
    client.headers.update(LOCAL)
    with closing(current._connect()) as db:
        _source(db)
        db.execute("""INSERT INTO followup_checks(id,state,attempt,run_id,attempts_json,created_at,updated_at,
                      strategy,trigger_kind,trigger_key,attention_id) VALUES('check','applied',2,'followup-check-2',
                      '[{"run_id":"followup-check-1","attempt":1}]',?,?,'awareness','watch_due','due','one')""",
                   (stamp(NOW), stamp(NOW)))
    for attempt in range(1, 4):
        run = replace(make_run(f"followup-check-{attempt}"), projection_session_id=None,
                      origin=RunOrigin(RunOriginKind.ASSISTANT_FOLLOWUP, "check"),
                      scope=RunScope(RunScopeKind.ASSISTANT, "personal", "followup:check"))
        await ops.repository.create_run(run)
        _attempt(ops.usage, run)
        assert (await client.get("operations/runs/" + run.run_id)).status_code == (200 if attempt <= 2 else 404)
    assert (await client.get("operations/usage")).json()["totals"]["attempts"] == 2
    ops.reports.visible = lambda db, key: False
    assert (await client.get("operations/runs/followup-check-1/diagnostic")).status_code == 404
    assert (await client.get("operations/usage")).json()["totals"]["attempts"] == 0


async def test_health_counts_filter_source_before_counting_delivery_and_history(maintenance, current):
    client, ops, _ = maintenance
    client.headers.update(LOCAL)
    date = stamp(NOW)
    with closing(current._connect()) as db:
        _linked_work(db)
        for kind, execution in (("background", "execution"), ("recovery_summary", None)):
            key = db.execute("""INSERT INTO notifications(kind,created_at,title,body,background_execution_id)
                                VALUES(?,?,'通知','正文',?)""", (kind, date, execution)).lastrowid
            db.execute("""INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at)
                          VALUES(?,'browser',?,'failed',?)""", (key, str(key), date))
        db.execute("""INSERT INTO assistant_episodes(id,assistant_id,title,title_kind,started_at,revision)
                      VALUES('ep','personal','样本','fallback',?,1)""", (date,))
        db.execute("""INSERT INTO assistant_turns(id,assistant_id,episode_id,client_request_id,request_hash,
                      user_message_id,run_id,user_text,accepted_at,finished_at,phase,outcome,raw_revision,
                      tokenizer_encoding,fragment_state,context_manifest_json)
                      VALUES('turn','personal','ep','request','hash','input','turn-run','请求',?,?,
                             'ended','completed',1,'test','ready','{}')""", (date, date))
        db.execute("""INSERT INTO assistant_turn_work_refs
                      VALUES('turn','background_execution','execution','call','turn-run','read','receipt')""")
        db.execute("""INSERT INTO assistant_history_fragments
                      VALUES('fragment','turn',1,'user',0,2,2,0,'pending','[]',NULL)""")
    for allowed in (True, False):
        ops.reports.visible = lambda db, key: allowed
        checks = (await client.get("operations/health")).json()["checks"]
        assert next(c for c in checks if c["component"] == "delivery")["failed"] == 1 + allowed
        assert next(c for c in checks if c["component"] == "history_queue")["pending"] == int(allowed)


async def test_revoked_source_hides_background_execution_child_and_usage(maintenance, current):
    from dotclaw.runtime.domain.facts import RunOrigin, RunOriginKind
    from dotclaw.runtime.domain.scope import RunScope, RunScopeKind

    client, ops, _ = maintenance
    client.headers.update(LOCAL)
    with closing(current._connect()) as db:
        _linked_work(db)
    root = replace(make_run("protected"), projection_session_id=None,
                   origin=RunOrigin(RunOriginKind.SCHEDULED, "execution"),
                   scope=RunScope(RunScopeKind.BACKGROUND, "job", "execution"))
    child = replace(root, run_id="protected-child", root_run_id=root.run_id, parent_run_id=root.run_id,
                    scope=replace(root.scope, context_id="delegation:protected-child"),
                    origin=RunOrigin(RunOriginKind.DELEGATION, "delegate"))
    unrelated = replace(child, run_id="different-context")
    for run in (root, child, unrelated):
        await ops.repository.create_run(run)
        _attempt(ops.usage, run)
    url = "operations/runs/protected"
    assert (await client.get("operations/runs/different-context")).status_code == 404
    assert (await client.get(url)).json()["related_runs"] == ["protected-child"]
    assert (await client.get(url + "-child")).json()["target"] == {"kind": "execution", "id": "execution"}
    assert (await client.get(url + "-child/diagnostic")).status_code == 200
    assert (await client.get("operations/usage?root_run_id=protected")).json()["totals"]["attempts"] == 2
    # 有权用户会看到损坏，无权用户不能用错误状态区分隐藏行和不存在的运行。
    import sqlite3
    with closing(sqlite3.connect(ops.usage.path, isolation_level=None)) as db:
        db.execute("UPDATE attempts SET business_ref=NULL WHERE run_id='protected'")
    assert (await client.get("operations/usage?run_id=protected")).status_code == 503
    ops.reports.visible = lambda db, key: False
    hidden = await client.get("operations/usage?run_id=protected")
    absent = await client.get("operations/usage?run_id=absent")
    assert hidden.status_code == absent.status_code == 200
    assert hidden.json() == absent.json()
    with closing(sqlite3.connect(ops.usage.path)) as db:
        from dotclaw.operations.usage import validate_usage_rows
        with pytest.raises(sqlite3.IntegrityError):
            validate_usage_rows(db)
    for detail in ("", "/diagnostic", "-child", "-child/diagnostic"):
        assert (await client.get(url + detail)).status_code == 404
    for query in ("", "?root_run_id=protected", "?provider=alias-private", "?group_by=run_id"):
        usage = await client.get("operations/usage" + query)
        assert usage.json()["totals"]["calls"] == usage.json()["totals"]["attempts"] == 0
        assert not usage.json()["groups"] and "protected" not in usage.text
    assert "protected" not in (await client.get("operations/runs")).text
