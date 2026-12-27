"""J01、J08、J13、J17。临时安装走真实组合根、启动恢复、巡检和原提醒驱动。"""

import asyncio
import json
import shutil
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import yaml

from dotclaw import config as app_config
from dotclaw.bootstrap import application_host
from dotclaw.bootstrap.application_host import ApplicationHost
from dotclaw.bootstrap.storage_lock import StorageInUseError, acquire_storage
from dotclaw.channel.web.app import create_app
from dotclaw.config.settings import _raw_to_config
from dotclaw.llm.model_router import ModelRouter
from dotclaw.operations import backup, restore
from dotclaw.operations.admission import admit, while_locked
from dotclaw.operations.inventory import Installation, digest
from dotclaw.operations.signals import Phase
from dotclaw.operations.usage_context import suspend_usage
from dotclaw.personal_tasks.repository import PersonalTaskStorageError

SOURCE = Path(__file__).parents[2]


@pytest.fixture
def isolated(installation, monkeypatch):
    root = installation.root
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("LOCALAPPDATA", str(root / "local"))
    template = yaml.safe_load((SOURCE / "config.example.yaml").read_text(encoding="utf-8"))
    raw = yaml.safe_load(installation.config_path.read_text(encoding="utf-8"))
    raw.update(rbac=template["rbac"], scheduler={"enabled": True}, personal_tasks={"followup_enabled": False},
               tools={"mcp_enabled": False, "policy": {"workspace_root": str(installation.jobs.parent)}})
    raw["background"]["enabled"] = True
    raw["skills"]["enabled"] = False
    installation.config_path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    config = _raw_to_config(raw)
    assert Installation.from_config(config, root) == installation
    agents = root / ".dotclaw/agentConfig"
    agents.mkdir(parents=True, exist_ok=True)
    for name in ("personal-assistant.yaml", "default.yaml", "background-default.yaml"):
        shutil.copyfile(SOURCE / ".dotclaw/agentConfig" / name, agents / name)
    (root / "model_router_config.yaml").write_text(
        "providers: {demo: {driver: openai_chat_completions}}\n"
        "models: {fixture: {provider: demo, tokenizer_encoding: cl100k_base, context_window: 64000}}\n"
        "purposes: {chat: {priority: [{model: fixture}]}, embedding: {priority: []}}\n", encoding="utf-8")
    selection = []

    def select(self, purpose, model=None):
        selection.append(purpose)
        return []

    monkeypatch.setattr(ModelRouter, "select", select)
    monkeypatch.setattr(app_config, "_find_project_root", lambda: root)
    monkeypatch.setattr(app_config, "get_config", lambda: config)
    return config, selection


@pytest.mark.parametrize("case", ["ordinary", "approval", "interrupted", "partial_run"])
async def test_web_deleted_migrated_session_can_be_backed_up(
    installation, current, isolated, legacy_source, tmp_path, case, monkeypatch,
):
    from dotclaw.operations.inventory import MaintenanceError
    from dotclaw.runtime.migrate_storage import migrate
    from dotclaw.session.session import SessionManager
    from tests.operations.test_backup import _create, _stage

    config, _ = isolated
    config.rbac.bindings["fixture-agent"] = config.rbac.bindings["default"]
    path = legacy_source / "agent_runs/run-ordinary/run.json"
    old = json.loads(path.read_bytes())
    old["state"]["mode"] = {"type": "ended", "outcome": "completed"}
    path.write_text(json.dumps(old), encoding="utf-8")
    source_approval = installation.sessions / "approvals/previous.json"
    if case == "approval":
        source_approval.parent.mkdir()
        source_approval.write_text(json.dumps({
            "approval_id": "previous", "session_id": legacy_source.name, "run_id": "run-ordinary",
            "created_at": "2026-11-12T00:00:00Z", "metadata": {}, "status": "consumed",
            "call_id": None, "decision": None, "resolved_at": None,
        }), encoding="utf-8")
    manifest = migrate(str(installation.config_path), True)
    route = f"/api/v1/sessions/{legacy_source.name}"
    app = create_app()
    if case in ("interrupted", "partial_run"):
        remove = shutil.rmtree
        leftovers = []

        def stop_inside(path, *args, **kwargs):
            if (Path(path) / "run.json").is_file():
                (Path(path) / "run.json").unlink()
                leftovers.append(Path(path))
                raise OSError("停止在会话删除前")
            remove(path, *args, **kwargs)

        with monkeypatch.context() as fault:
            if case == "partial_run":
                fault.setattr(shutil, "rmtree", stop_inside)
            else:
                fault.setattr(SessionManager, "delete", AsyncMock(side_effect=OSError("停止在会话删除前")))
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
            ) as client:
                with pytest.raises(OSError, match="停止在会话删除前"):
                    await client.delete(route)
        assert path.is_file() and not (installation.runtime / "runs/run-ordinary/run.json").exists()
        if case == "partial_run":
            assert len(leftovers) == 1 and (leftovers[0] / "legacy_binding.json").exists()
        with pytest.raises(MaintenanceError, match="migration_binding"):
            _create(installation, tmp_path / "incomplete")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
    ) as client:
        if case == "partial_run":
            assert (await client.delete("/api/v1/sessions/not-the-original-session")).status_code == 204
            receipt = installation.runtime / "migration_deletions/run-ordinary.json"
            saved = receipt.read_bytes()
            receipt.write_bytes(b"{}")
            with pytest.raises(ValueError, match="迁移删除凭证"):
                await client.delete(route)
            assert path.is_file() and leftovers[0].exists()
            receipt.write_bytes(saved)
        assert (await client.delete(route)).status_code == 204
        assert (await client.delete(route)).status_code == 204
    if case == "partial_run":
        assert not leftovers[0].exists()
    assert not legacy_source.exists() and not (installation.runtime / "runs/run-ordinary").exists()
    assert not (installation.runtime / "approvals/previous.json").exists()
    staged = _stage(installation, tmp_path)
    assert backup.verify(staged)["validation"]["runs"] == 0
    with acquire_storage(installation.database) as owner:
        assert restore.review(installation, owner, staged=staged)["status"] == "ready"
    assert migrate(str(installation.config_path), False)["run_count"] == 0
    assert migrate(str(installation.config_path), True) == manifest
    async with app.router.lifespan_context(app):
        assert await app.state.host.session_interaction.get_run_by_id("run-ordinary") is None
    if case == "approval":
        source_approval.write_bytes(source_approval.read_bytes() + b" ")
    else:
        receipt = installation.runtime / "migration_deletions/run-ordinary.json"
        value = json.loads(receipt.read_bytes())
        value["session_id"] = "not-the-original-session"
        receipt.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(MaintenanceError, match="migration_binding"):
        _create(installation, tmp_path / "invalid")


@pytest.mark.parametrize(("field", "value"), [
    ("rate_limit", 1), ("circuit_breaker", None),
    ("rate_limit", {"requests_per_minute": "8"}), ("circuit_breaker", {"failure_threshold": "2"}),
    ("circuit_breaker", {"cooldown_seconds": "5"}), ("circuit_breaker", {"half_open_max": False}),
])
async def test_invalid_provider_settings_block_review_and_startup(installation, current, isolated, tmp_path, field, value):
    from dotclaw.operations.inventory import MaintenanceError
    from tests.operations.test_backup import _stage

    _, selection = isolated
    path = installation.root / "model_router_config.yaml"
    routes = yaml.safe_load(path.read_text(encoding="utf-8"))
    routes["providers"]["demo"][field] = value
    path.write_text(yaml.safe_dump(routes), encoding="utf-8")
    staged = _stage(installation, tmp_path)
    with acquire_storage(installation.database) as owner, pytest.raises(MaintenanceError, match="router_invalid"):
        restore.review(installation, owner, staged=staged)
    with pytest.raises(ValueError, match=field):
        await ApplicationHost.build()
    assert not selection


@pytest.mark.parametrize("embedding", ["missing", "empty", "configured"])
async def test_optional_embedding_and_chat_only_startup(installation, isolated, embedding):
    _, selection = isolated
    path = installation.root / "model_router_config.yaml"
    routes = yaml.safe_load(path.read_text(encoding="utf-8"))
    if embedding == "missing":
        del routes["purposes"]["embedding"]
    if embedding == "configured":
        routes["models"]["vector"] = {"provider": "demo", "capabilities": ["embedding"]}
        routes["purposes"]["embedding"]["priority"] = [{"model": "vector"}]
    path.write_text(yaml.safe_dump(routes), encoding="utf-8")
    expected = ("vector",) if embedding == "configured" else ()
    assert installation.static_routes()["embedding"] == expected
    directory = installation.root / "skills" / "knowledge"
    directory.mkdir(parents=True)
    (directory / "guide.md").write_text("alpha beta gamma", encoding="utf-8")
    host = await ApplicationHost.build()
    try:
        assert host.llm_proxy.models_for_purpose("embedding") == expected
        for query in ("alpha", "beta", "gamma"):
            assert "guide.md" in await host._knowledge_base.search(query)
        calls = host.operations.usage.logical_calls()
        if expected:
            # 静态路由可用但动态选路被限流，不能和主动关闭混为一谈。
            assert selection == ["embedding"] * 4
            assert len(calls) == 4 and all(row["outcome"] == "unavailable" for row in calls)
        else:
            assert not selection and not calls
        assert not host.operations.usage.attempts()
    finally:
        await host.shutdown()


async def test_upgrade_refused_before_preflight_for_web_and_cli(installation, v12, isolated, monkeypatch):
    from dotclaw import main

    def forbid(*args):
        pytest.fail("准入前不得执行可写预检")

    monkeypatch.setattr(application_host, "preflight_history_upgrade", forbid)
    app = create_app()
    before = digest(installation.database)
    for stale in (False, True):
        reason = "backup_stale" if stale else "backup_required"
        with pytest.raises(PersonalTaskStorageError, match=reason):
            async with app.router.lifespan_context(app):
                pytest.fail("旧库不应启动")
        with pytest.raises(PersonalTaskStorageError, match=reason):
            await main._run_cli()
        with acquire_storage(installation.database) as owner:
            assert digest(installation.database) == before
            if not stale:
                backup.create(installation, installation.root.parent / "old", owner)
                (installation.skills[0]).mkdir()
                (installation.skills[0] / "SKILL.md").write_text("changed", encoding="utf-8")
    assert not installation.usage.exists()
    assert not installation.sessions.exists()


async def test_cold_usage_damage_requires_offline_repair_and_reopen(installation, isolated):
    _, selections = isolated
    app = create_app()
    async with app.router.lifespan_context(app):
        enabled_at = app.state.host.operations.usage.enabled_at
        assert enabled_at
    original = installation.usage.read_bytes()
    with closing(sqlite3.connect(installation.usage, isolation_level=None)) as db:
        db.execute("ALTER TABLE logical_calls DROP COLUMN embedding_kind")
    damaged = digest(installation.usage)
    endpoint = "/api/v1/operations/usage"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
                                 headers={"X-DotClaw-Operations": "1"}) as client:
        async with app.router.lifespan_context(app):
            ops = app.state.host.operations
            await ops.stop()
            assert ops.usage.enabled_at is None
            now = datetime.now(UTC)
            for step in (0, 15):
                ops.poll(now + timedelta(seconds=step))
                assert (await client.get(endpoint)).status_code == 503
            incident, = [item for item in ops.health()["active_incidents"] if item["component"] == "storage"]
            assert ops.health()["partial"]
        assert digest(installation.usage) == damaged
        marker = installation.state / "usage-unverified.json"
        since = json.loads(marker.read_bytes())["started_at"]
        # 只在宿主退出、释放独占锁后放回同一安装原件。
        with acquire_storage(installation.database):
            installation.usage.write_bytes(original)
        async with app.router.lifespan_context(app):
            ops = app.state.host.operations
            await ops.stop()
            ops.poll(now + timedelta(seconds=30))
            assert ops.incident(incident["notification_id"])["state"] == "resolved"
            response = await client.get(endpoint)
            assert response.status_code == 200
            report = response.json()
            assert report["enabled_at"] == enabled_at and report["partial"]
            gap, = report["gaps"]
            assert gap["started_at"] == since and gap["reason_code"] == "storage_unavailable"
            assert gap["ended_at"] and not marker.exists() and not selections


async def test_first_start_stop_restore_and_first_real_tick(installation, isolated, tmp_path, monkeypatch):
    from dotclaw.channel import windows_notifications
    from dotclaw.runtime.adapters.tool_executor_adapter import ToolExecutorAdapter
    from dotclaw.shared_memory.hub import HubClient

    config, calls = isolated
    config.personal_tasks.native_notifications_enabled = True
    native, tools, memory = Mock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(windows_notifications, "WindowsNotificationDelivery", Mock(return_value=native))
    monkeypatch.setattr(ToolExecutorAdapter, "execute", tools)
    monkeypatch.setattr(HubClient, "submit", memory)
    app = create_app()
    async with app.router.lifespan_context(app):
        host = app.state.host
        ops = host.operations
        assert ops._task and not ops._task.done()
        with pytest.raises(StorageInUseError):
            with acquire_storage(installation.database):
                pytest.fail("已运行宿主必须独占")
        await host._reminder_scheduler._tick()
        assert ops.signals.pulses[Phase.REMINDERS].success
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765",
                                     headers={"X-DotClaw-Operations": "1"}) as client:
            before = await client.get("/api/v1/operations/health")
            assert before.status_code == 200 and not calls
            proxy = host._llm_proxy
            with pytest.raises(RuntimeError, match="没有可调用模型"):
                _ = [chunk async for chunk in proxy.chat([])]
            assert calls == ["chat"]
            report = (await client.get("/api/v1/operations/usage")).json()
            assert report["totals"]["calls"] == 1 and report["totals"]["attempts"] == 0
        future = (datetime.now(UTC) + timedelta(days=7)).isoformat().replace("+00:00", "Z")
        task = await host.personal_task_service.create(title="未来的提醒", reminders=({"kind": "at", "at": future},))
    assert ops._task is None and host.operations is None and proxy._usage is None
    with closing(sqlite3.connect(installation.usage)) as db:
        assert db.execute("SELECT unchecked_since FROM usage_meta").fetchone()[0] is None
    source, staged = tmp_path / "snapshot", tmp_path / "staged"
    with acquire_storage(installation.database) as owner:
        # 保留已经成功投递的站内记录及未来任务，验证恢复后首次真实扫描不重复发出。
        with closing(sqlite3.connect(installation.database)) as db:
            date = datetime.now(UTC).isoformat()
            key = db.execute("""INSERT INTO notifications(kind,created_at,title,body)
                                VALUES('recovery_summary',?,'提醒','已送达')""", (date,)).lastrowid
            db.execute("""INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at)
                          VALUES(?,'windows','once','accepted',?,?)""", (key, date, date))
            db.commit()
        backup.create(installation, source, owner)
        backup.stage(installation, source, staged, owner)
        review = restore.review(installation, owner, staged=staged)
        assert review["status"] == "ready", review
        restore.switch(installation, owner, review["confirm"], staged=staged)
    calls.clear()
    host = await ApplicationHost.build()
    try:
        await host._reminder_scheduler._tick()
        await host.assistant_entry_service.tick()
        await host.assistant_history_organizer.tick()
        assert host.operations.usage.query()["totals"]["calls"] == 1
        assert host.operations.health()["last_verified_backup"]["schema"] == 13
        assert not calls
        assert (await host.personal_task_service.get(task.task.id)).task == task.task
        assert not await host.notification_service.list_native_pending()
        item, = (await host.notification_service.list(operations=True)).items
        assert item.id == key and [entry.claim_id for entry in item.deliveries] == ["once"]
    finally:
        await host.shutdown()
    native.deliver.assert_not_called()
    tools.assert_not_called()
    memory.assert_not_called()
    with acquire_storage(installation.database):
        pass


async def test_old_admission_does_not_survive_lock_release(installation, v12, tmp_path):
    with acquire_storage(installation.database) as owner:
        backup.create(installation, tmp_path / "v12", owner)
        token = admit(installation.database, owner, installation)
    with pytest.raises(RuntimeError, match="not_storage_owner"):
        await v12.initialize(admission=token)
    with closing(v12._connect()) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 12


async def test_cancelling_waits_for_writing_thread():
    entered, leave, exited = threading.Event(), threading.Event(), threading.Event()

    def write():
        entered.set()
        leave.wait(timeout=5)
        exited.set()

    task = asyncio.create_task(while_locked(write))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    leave.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert exited.is_set()


async def test_eval_scope_excludes_personal_patrol_and_usage(installation, isolated):
    with suspend_usage():
        host = await ApplicationHost.build()
        try:
            assert host.operations is None and not installation.usage.exists()
        finally:
            await host.shutdown()
