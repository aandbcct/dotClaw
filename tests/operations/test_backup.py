"""J05、J10–J13、J17。来源、数据库、外置目录和所有切换均限于临时样本。"""

import json
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dotclaw.bootstrap.storage_lock import StorageInUseError, acquire_storage
from dotclaw.channel.mobile.devices import Devices
from dotclaw.operations import backup, restore
from dotclaw.operations.admission import admit
from dotclaw.operations.inventory import Installation, MaintenanceError, digest, group
from dotclaw.operations.usage import UsageLedger
from dotclaw.personal_tasks.repository import PersonalTaskStorageError
from dotclaw.runtime.migrate_storage import migrate


def _create(install: Installation, target: Path) -> dict:
    with acquire_storage(install.database) as owner:
        return backup.create(install, target, owner)


def _stage(install: Installation, tmp_path: Path) -> Path:
    source, staged = tmp_path / "saved", tmp_path / "staged"
    _create(install, source)
    backup.stage(install, source, staged)
    return staged


@pytest.mark.parametrize("interrupted_prepare", [False, True])
def test_unowned_sandbox_lease_is_not_replayed_or_backed_up(current, installation, tmp_path, interrupted_prepare):
    sandbox = installation.runtime / "sandbox" / ("dotclaw-sbx-" + "a" * 32)
    sandbox.mkdir(parents=True)
    lease = sandbox / "lease"
    lease.touch()
    if interrupted_prepare:
        (sandbox / "owner.tmp").write_bytes(b'["run"')
        (sandbox.parent / ("admission-" + "a" * 64)).touch()
        (sandbox.parent / "client").mkdir()
        (sandbox.parent / "client" / "tmp-output").write_bytes(b"temporary")
    staged = _stage(installation, tmp_path)
    assert not (staged / "data" / "runtime" / "sandbox").exists()
    with acquire_storage(installation.database) as owner:
        assert restore.review(installation, owner, staged=staged)["status"] == "ready"
    assert lease.exists()


def test_sandbox_cleanup_precedes_backup_and_switch(current, installation, tmp_path):
    staged = _stage(installation, tmp_path)
    sandbox = installation.runtime / "sandbox" / ("dotclaw-sbx-" + "a" * 32)
    (sandbox / "input").mkdir(parents=True)
    (sandbox / "lease").touch()
    (sandbox / "owner").write_text(json.dumps(["run", "b" * 32]), encoding="utf-8")
    secret = sandbox / "input" / "test.txt"
    secret.write_bytes(b"synthetic-private-input")
    with pytest.raises(MaintenanceError, match="sandbox_cleanup_required"):
        _create(installation, tmp_path / "blocked")
    assert not (tmp_path / "blocked").exists()
    with acquire_storage(installation.database) as owner:
        with pytest.raises(MaintenanceError, match="sandbox_cleanup_required"):
            restore.review(installation, owner, staged=staged)
    assert secret.read_bytes() == b"synthetic-private-input"
    shutil.copytree(sandbox, staged / "data" / "runtime" / "sandbox" / sandbox.name)
    with pytest.raises(MaintenanceError, match="sandbox_cleanup_required"):
        backup.verify(staged)


def _write(v12, number: int) -> None:
    with closing(v12._connect()) as db:
        db.execute("""INSERT INTO notifications(id,kind,created_at,title,body)
            VALUES(?,'recovery_summary','2030-01-01T00:00:00Z','提醒','内容')""", (number,))


def test_v12_admission_requires_matching_verified_source(v12, installation, tmp_path):
    install = installation
    start = digest(install.database)
    (install.root / "complete").touch()
    with acquire_storage(install.database) as owner:
        with pytest.raises(PersonalTaskStorageError, match="backup_required"):
            admit(install.database, owner, install)
        assert digest(install.database) == start
        manifest = backup.create(install, tmp_path / "old", owner)
        assert manifest["validation"]["schema"] == 12
        assert manifest["omissions"] == ["usage_not_enabled"]
        admit(install.database, owner, install)
        _write(v12, 30)
        with pytest.raises(PersonalTaskStorageError, match="backup_stale"):
            admit(install.database, owner, install)
        backup.create(install, tmp_path / "latest", owner)
        admit(install.database, owner)
        (tmp_path / "latest/data/business").write_bytes(b"bad")
        with pytest.raises(PersonalTaskStorageError, match="manifest_mismatch"):
            admit(install.database, owner, install)


async def test_direct_upgrade_and_second_host_refusal(v12, installation, tmp_path):
    with pytest.raises(PersonalTaskStorageError, match="backup_required"):
        await v12.initialize()
    _create(installation, tmp_path / "v12")
    with acquire_storage(installation.database):
        with pytest.raises(StorageInUseError):
            await v12.initialize()
    await v12.initialize()
    await v12.initialize()
    with closing(v12._connect()) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 13
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_reopening_damaged_calendar_is_blocked_before_writes(current, installation):
    with closing(current._connect()) as db:
        db.execute("DELETE FROM calendar_preferences")
    original = digest(installation.database)
    with acquire_storage(installation.database) as owner, pytest.raises(PersonalTaskStorageError, match="时间窗口"):
        admit(installation.database, owner, installation)
    assert digest(installation.database) == original


@pytest.mark.parametrize("damage", [
    "DROP TABLE reminder_scan_state", "DROP TABLE background_control_requests",
    "ALTER TABLE reminder_scan_state DROP COLUMN timezone",
    "ALTER TABLE background_control_requests DROP COLUMN reason",
    "DROP INDEX idx_background_control_active", "DROP INDEX idx_reminders_due",
    "ALTER TABLE personal_tasks DROP COLUMN planning_json",
    "ALTER TABLE background_jobs DROP COLUMN objective",
    "ALTER TABLE assistant_operations DROP COLUMN arguments_hash",
    "ALTER TABLE notification_deliveries DROP COLUMN attempt_count",
])
@pytest.mark.parametrize("wal", [False, True])
def test_required_legacy_schema_precedes_preparation_and_backup(current, installation, tmp_path, damage, wal):
    database = installation.database
    with closing(current._connect()) as db, acquire_storage(database) as owner:
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute(damage)
        before = {p: digest(p) for p in group(database) if p.is_file()}
        if wal:
            assert Path(str(database) + "-wal") in before
        with pytest.raises(PersonalTaskStorageError):
            admit(database, owner, installation, lambda: pytest.fail("旧结构缺失时不得准备桌面资料"))
        with pytest.raises(MaintenanceError):
            backup.create(installation, tmp_path / "refused", owner)
        assert not (tmp_path / "refused").exists() and not installation.sessions.exists()
        assert {p: digest(p) for p in group(database) if p.is_file()} == before


@pytest.mark.parametrize("index, table", [
    ("idx_reminders_due", "notifications"), ("idx_background_one_active", "background_jobs"),
    ("idx_background_control_active", "personal_tasks"),
])
def test_same_name_index_on_wrong_table_blocks_admission_and_backup(current, installation, tmp_path, index, table):
    with closing(current._connect()) as db, acquire_storage(installation.database) as owner:
        db.execute(f"DROP INDEX {index}")
        db.execute(f"CREATE INDEX {index} ON {table}(id)")
        before = digest(installation.database)
        with pytest.raises(PersonalTaskStorageError):
            admit(installation.database, owner, installation, lambda: pytest.fail("错误索引不得通过准入"))
        with pytest.raises(MaintenanceError):
            backup.create(installation, tmp_path / "invalid-index", owner)
        assert digest(installation.database) == before and not (tmp_path / "invalid-index").exists()


@pytest.mark.parametrize("index", ["idx_awareness_sources_due", "idx_assistant_turn_active"])
@pytest.mark.parametrize("wal", [False, True])
def test_reopening_requires_prior_indexes_before_preparation(current, installation, index, wal):
    database = installation.database
    with closing(current._connect()) as db, acquire_storage(database) as owner:
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute(f"DROP INDEX {index}")
        before = {p: digest(p) for p in group(database) if p.is_file()}
        if wal:
            assert Path(str(database) + "-wal") in before
        with pytest.raises(PersonalTaskStorageError):
            admit(database, owner, installation, lambda: pytest.fail("缺索引时不得写入桌面资料"))
        assert {p: digest(p) for p in group(database) if p.is_file()} == before
        assert not installation.sessions.exists()


def test_zero_data_and_missing_database_are_different(installation):
    with acquire_storage(installation.database) as owner:
        admit(installation.database, owner, installation)
        installation.runtime.mkdir()
        (installation.runtime / "previous").touch()
        with pytest.raises(PersonalTaskStorageError, match="database_missing"):
            admit(installation.database, owner, installation)
        assert not installation.database.exists()


@pytest.mark.parametrize("part", ["sessions", "runtime", "jobs"])
async def test_direct_writer_does_not_replace_lost_database(installation, part):
    from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository

    root = getattr(installation, part)
    root.mkdir(parents=True)
    (root / "history").write_bytes(b"old")
    with pytest.raises(PersonalTaskStorageError, match="database_missing"):
        await SqlitePersonalTaskRepository(installation.database).initialize()
    assert not installation.database.exists()


@pytest.mark.parametrize("external", [False, True])
async def test_direct_custom_database_needs_proof_of_new_installation(installation, tmp_path, external):
    from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository

    folder = tmp_path / "external/store" if external else installation.root / "store"
    database = folder / "business.sqlite3"
    with installation.config_path.open("a", encoding="utf-8") as output:
        output.write(f"personal_tasks:\n  database_path: '{database.as_posix()}'\n")
    installation.runtime.mkdir(parents=True)
    (installation.runtime / "previous").write_bytes(b"old")
    reason = "installation_required" if external else "database_missing"
    with pytest.raises(PersonalTaskStorageError, match=reason):
        await SqlitePersonalTaskRepository(database).initialize()
    assert not database.exists()
    assert (installation.runtime / "previous").read_bytes() == b"old"
    with acquire_storage(database) as owner, pytest.raises(PersonalTaskStorageError, match="database_missing"):
        admit(database, owner, Installation.read(installation.config_path))


async def test_new_standalone_needs_explicit_empty_dedicated_directory(tmp_path):
    from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository

    database = tmp_path / "standalone/data.sqlite3"
    repo = SqlitePersonalTaskRepository(database)
    with pytest.raises(PersonalTaskStorageError, match="installation_required"):
        await repo.initialize()
    history = database.parent / "history"
    history.touch()
    with pytest.raises(PersonalTaskStorageError, match="installation_required"):
        await repo.initialize(new_standalone=True)
    history.unlink()
    await repo.initialize(new_standalone=True)
    await repo.initialize()
    assert database.exists()


def test_upgrade_rechecks_older_release_and_rejects_unknown_or_newer(v12, installation, tmp_path, monkeypatch):
    from dotclaw.operations import admission

    monkeypatch.setattr(backup, "PROGRAM", "0.4.0")
    saved = _create(installation, tmp_path / "saved")
    with acquire_storage(installation.database) as owner:
        for newer in ("0.3.9", "unknown"):
            monkeypatch.setattr(admission, "PROGRAM", newer)
            with pytest.raises(PersonalTaskStorageError, match="backup_mismatch"):
                admit(installation.database, owner, installation)
        monkeypatch.setattr(admission, "PROGRAM", "0.5.0")
        admit(installation.database, owner, installation)
        evidence = backup.read_record(installation.state / "upgrade-verified.json")
        assert (evidence["from"], evidence["to"], evidence["snapshot_id"]) == ("0.4.0", "0.5.0", saved["snapshot_id"])
        _write(v12, 55)
        with pytest.raises(PersonalTaskStorageError, match="backup_stale"):
            admit(installation.database, owner, installation)


def test_unknown_price_fields_and_malformed_router_never_reach_backup(current, installation, tmp_path):
    price = installation.reference["prices"]
    price.write_text('{"prices":[{"model":"sample","api_key":"private"}]}', encoding="utf-8")
    dest = tmp_path / "bundle"
    with pytest.raises(MaintenanceError, match="unknown_price_settings"):
        _create(installation, dest)
    assert not dest.exists()
    price.write_text('{"prices":[]}', encoding="utf-8")
    router = installation.root / "model_router_config.yaml"
    router.write_text("providers: [private]", encoding="utf-8")
    with pytest.raises(MaintenanceError, match="router_invalid"):
        _create(installation, dest)
    assert not dest.exists()
    router.write_text("providers: {}", encoding="utf-8")
    assert "prices" in _create(installation, dest)["members"]


def test_backup_rejects_nested_secrets_and_excludes_actual_log_file(current, installation, tmp_path):
    path = installation.config_path
    path.write_text(path.read_text(encoding="utf-8") + f"debug:\n  log_file: '{installation.runtime.as_posix()}/trace.txt'\n",
                    encoding="utf-8")
    install = Installation.read(path)
    router = install.root / "model_router_config.yaml"
    target = tmp_path / "bundle"
    secret = "must-never-ship"
    for section, key in (("providers", "driver"), ("models", "provider"), ("models", "model_id")):
        router.write_text(f"{section}:\n  demo:\n    {key}:\n      api_key: {secret}\n", encoding="utf-8")
        with pytest.raises(MaintenanceError, match="router_invalid"):
            _create(install, target)
        assert not target.exists()
    router.write_text(f"providers: {{demo: {{driver: openai_chat_completions, api_key: {secret}}}}}", encoding="utf-8")
    install.runtime.mkdir()
    install.log_file.write_text(secret, encoding="utf-8")
    (install.runtime / "public.txt").write_text("test", encoding="utf-8")
    result = _create(install, target)
    assert "runtime/public.txt" in result["members"] and "runtime/trace.txt" not in result["source"]["files"]
    assert all(secret.encode() not in p.read_bytes() for p in target.rglob("*") if p.is_file())


def test_wal_external_roots_and_lost_usage(current, installation, tmp_path):
    install = installation
    install.skills[0].mkdir()
    (install.skills[0] / "SKILL.md").write_text("唯一原文", encoding="utf-8")
    (install.skills[0] / ".env").write_text("do-not-pack", encoding="utf-8")
    (install.root / "profile.bin").write_bytes(b"not-included")
    (install.root / "model_router_config.yaml").write_text(
        "providers:\n  one:\n    driver: synthetic\n    api_key: secret-never-pack\n", encoding="utf-8")
    (install.jobs.parent).mkdir()
    (install.jobs.parent / "shared.txt").touch()
    install.sessions.mkdir()
    (install.sessions / "legacy.json").write_text("{}")
    ledger = UsageLedger(install.database, install.root / "operations-prices.json")
    ledger.close()
    with closing(current._connect()) as db:
        db.execute("PRAGMA journal_mode=WAL")
        _write(current, 55)
        original = digest(install.database)
        result = _create(install, tmp_path / "sample")
        assert result["validation"]["counts"]["notifications"] == 1
        assert digest(install.database) == original
    assert {"business", "usage", "sessions/legacy.json", "skills_0/SKILL.md"} <= result["members"].keys()
    assert not any(key.endswith(("-wal", "-shm", ".bin", ".env", "shared.txt")) for key in result["members"])
    assert "secret-never-pack" not in (tmp_path / "sample/data/settings.json").read_text(encoding="utf-8")
    assert backup.verify(tmp_path / "sample") == result
    install.usage.unlink()
    with pytest.raises(MaintenanceError, match="usage_missing"):
        _create(install, tmp_path / "broken")
    assert not install.usage.exists() and not (tmp_path / "broken").exists()
    assert backup.last_verified(install)["usage"]


@pytest.mark.parametrize("rollback", [False, True])
def test_restored_ledger_discloses_lost_cost_and_interrupts_model_streak(current, installation, tmp_path, rollback):
    from dotclaw.operations.health import Report, models
    from dotclaw.operations.usage_query import stamp
    from tests.operations.test_pricing import PRICE, _prices

    path = installation.reference["prices"]
    now = datetime.now(UTC)
    _prices(path, {**PRICE, "effective_from": stamp(now - timedelta(days=1))})
    ledger = UsageLedger(installation.database, path)
    for minutes in (9, 6):
        at = now - timedelta(minutes=minutes)
        ledger.record_call(call_id=str(minutes), purpose="embedding", route_scope="fallback:embedding",
                           started_at=at, finished_at=at, outcome="unavailable", reason_code="no_candidate")
    ledger.close()
    staged = _stage(installation, tmp_path)
    direction = {"staged": staged}
    if rollback:
        with acquire_storage(installation.database) as owner:
            review = restore.review(installation, owner, **direction)
            change = restore.switch(installation, owner, review["confirm"], **direction)
            admit(installation.database, owner, installation)
        direction = {"rollback": change}

    paid = now - timedelta(minutes=3)
    ledger = UsageLedger(installation.database, path)
    attempt = ledger.start_attempt(call_id="paid", attempt_id="unique", ordinal=1, provider="provider",
                                   purpose="embedding", routed_model="wire", started_at=paid)
    ledger.settle_attempt(attempt, outcome="success", ended_at=paid, response_model="actual",
                          usage_source="provider", input_tokens=1000, cached_input_tokens=400)
    ledger.record_call(call_id="paid", purpose="embedding", route_scope="fallback:embedding",
                       started_at=paid, finished_at=paid, outcome="available", reason_code="ok")
    # 向量请求只计输入与缓存，600×10 加 400×2 后按百万折算。
    assert ledger.query()["totals"]["amounts"] == {"CNY": "0.0068"}
    ledger.close()
    with acquire_storage(installation.database) as owner:
        review = restore.review(installation, owner, **direction)
        assert review["diff"]["usage_loss"] == {
            "logical_calls": 1, "attempts": 1, "usage_gaps": 0, "started_at": stamp(paid), "ended_at": stamp(paid),
        }
        restore.switch(installation, owner, review["confirm"], **direction)
        admit(installation.database, owner, installation)
    ledger = UsageLedger(installation.database, path)
    check = datetime.now(UTC) + timedelta(seconds=1)
    ledger.record_call(call_id="next", purpose="embedding", route_scope="fallback:embedding",
                       started_at=check, finished_at=check, outcome="unavailable", reason_code="no_candidate")
    result = ledger.query()
    assert result["partial"] and not result["totals"]["amounts"]
    gap, = result["gaps"]
    assert gap["started_at"] == stamp(paid) and gap["reason_code"] == "restore_gap"
    report = Report()
    models(report, ledger.logical_calls(), result["gaps"], check)
    assert not report.observations
    ledger.close()


@pytest.mark.parametrize("rollback", [False, True])
def test_unchecked_watermark_cannot_be_erased_without_missing_rows(current, installation, tmp_path, rollback):
    from dotclaw.operations.health import Report, models

    now = datetime.now(UTC)
    ledger = UsageLedger(installation.database, installation.reference["prices"])
    for minutes in (9, 6):
        at = now - timedelta(minutes=minutes)
        ledger.record_call(call_id=str(minutes), purpose="embedding", route_scope="fallback:embedding",
                           started_at=at, finished_at=at, outcome="unavailable", reason_code="no_candidate")
    ledger.close()
    direction = {"staged": _stage(installation, tmp_path)}
    with acquire_storage(installation.database) as owner:
        if rollback:
            review = restore.review(installation, owner, **direction)
            change = restore.switch(installation, owner, review["confirm"], **direction)
            admit(installation.database, owner, installation)
            direction = {"rollback": change}

        # 启动后一次请求从出站到终态都遇忙，进程退出，没有机会关闭或把内存缺口补进库。
        ledger = UsageLedger(installation.database, installation.reference["prices"])
        with closing(sqlite3.connect(ledger.path)) as db:
            start = db.execute("SELECT unchecked_since FROM usage_meta").fetchone()[0]
            db.execute("BEGIN IMMEDIATE")
            call_time = datetime.now(UTC)
            attempt = ledger.start_attempt(call_id="unseen", attempt_id="busy", ordinal=1, provider="demo",
                                           purpose="embedding", routed_model="wire", started_at=call_time)
            ledger.settle_attempt(attempt, outcome="success", ended_at=call_time, response_model="actual",
                                  usage_source="provider", input_tokens=10)
            ledger.record_call(call_id="unseen", purpose="embedding", route_scope="fallback:embedding",
                               started_at=call_time, finished_at=call_time, outcome="available", reason_code="ok")
        del ledger
        review = restore.review(installation, owner, **direction)
        assert review["diff"]["usage_loss"] == {
            "logical_calls": 0, "attempts": 0, "usage_gaps": 0, "started_at": start, "ended_at": None,
        }
        restore.switch(installation, owner, review["confirm"], **direction)
        admit(installation.database, owner, installation)
    restored = UsageLedger(installation.database, installation.reference["prices"])
    try:
        result = restored.query()
        assert result["partial"] and result["gaps"][0]["started_at"] == start
        assert result["gaps"][0]["reason_code"] == "restore_gap"
        check = datetime.now(UTC) + timedelta(seconds=1)
        restored.record_call(call_id="next", purpose="embedding", route_scope="fallback:embedding",
                             started_at=check, finished_at=check, outcome="unavailable", reason_code="no_candidate")
        report = Report()
        models(report, restored.logical_calls(), result["gaps"], check)
        assert not report.observations
    finally:
        restored.close()


@pytest.mark.parametrize("reopen", [False, True])
def test_misplaced_ledger_is_neither_changed_nor_published(current, installation, tmp_path, reopen):
    from dotclaw.operations.service import open_usage

    ledger = open_usage(installation)
    assert ledger.enabled_at
    if reopen:
        ledger.close()
    original = installation.usage.rename(tmp_path / "own.sqlite3")
    foreign = UsageLedger(tmp_path / "other.sqlite3", ledger.prices_path)
    foreign.close()
    assert ledger.enabled_at != foreign.enabled_at
    foreign.path.rename(installation.usage)
    previous = digest(installation.usage)
    if reopen:
        ledger = open_usage(installation)
    now = datetime.now(UTC)
    ledger.record_call(call_id="outside", purpose="chat", route_scope="fallback:chat", started_at=now,
                       finished_at=now, outcome="available", reason_code="ok")
    with pytest.raises(sqlite3.Error):
        ledger.query()
    assert ledger.partial
    ledger.close()
    with pytest.raises(MaintenanceError, match="usage_mismatch"):
        _create(installation, tmp_path / "wrong-package")
    assert digest(installation.usage) == previous and not (tmp_path / "wrong-package").exists()
    original.replace(installation.usage)
    recovered = open_usage(installation)
    assert not recovered.logical_calls() and recovered.partial
    recovered.close()


def test_priced_attempt_and_incident_survive_full_restore(current, installation, tmp_path):
    from dotclaw.operations.alerts import Component, Evidence, Observation
    from tests.operations.test_alerts import _incident, _observe
    from tests.operations.test_pricing import NOW, PRICE, _prices

    path = installation.reference["prices"]
    _prices(path, PRICE)
    ledger = UsageLedger(installation.database, path)
    attempt = ledger.start_attempt(call_id="call", attempt_id="request", ordinal=1, provider="provider",
                                   purpose="unassigned", routed_model="wire", started_at=NOW)
    ledger.settle_attempt(attempt, outcome="success", ended_at=NOW, response_model="actual",
                          usage_source="provider", input_tokens=1000, cached_input_tokens=400, output_tokens=200)
    ledger.record_call(call_id="call", purpose="unassigned", route_scope="fallback:chat", started_at=NOW,
                       finished_at=NOW, outcome="available", reason_code="success")
    ledger.close()
    _observe(current, [Observation(Component.MODEL, "chat/A", Evidence.FAILURE, NOW, "route_unavailable")], NOW)
    incident = _incident(current, 1)
    staged = _stage(installation, tmp_path)
    counts = backup.verify(staged)["validation"]["counts"]
    assert counts["attempts"] == counts["logical_calls"] == counts["operation_incidents"] == 1
    with acquire_storage(installation.database) as owner:
        report = restore.review(installation, owner, staged=staged)
        restore.switch(installation, owner, report["confirm"], staged=staged)
    with closing(current._connect()) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("SELECT kind FROM notifications WHERE id=1").fetchone()[0] == "operations"
    assert _incident(current, 1) == incident and incident["state"] == "active"
    ledger = UsageLedger(installation.database, path)
    try:
        assert ledger.logical_calls()[0]["call_id"] == "call"
        row, = ledger.attempts()
        assert row["amount"] == "0.0128" and row["price_version"] == "v1"
        assert row["unit_rates"]["cached_per_million"] == "2"
    finally:
        ledger.close()


def test_foreign_key_breakage_cannot_replace_a_verified_backup(current, installation, tmp_path):
    saved = _create(installation, tmp_path / "original")
    with closing(current._connect()) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("""INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at)
                      VALUES(77,'browser','missing','attempted','2030-01-01T00:00:00Z')""")
    before = digest(installation.database)
    with pytest.raises(MaintenanceError, match="database_integrity"):
        _create(installation, tmp_path / "broken")
    assert not (tmp_path / "broken").exists() and before == digest(installation.database)
    assert backup.verify(tmp_path / "original") == saved


def test_hot_journal_inspection_never_opens_original_for_recovery(current, installation):
    journal = Path(str(installation.database) + "-journal")
    journal.write_bytes(b"pending")
    before = digest(installation.database), digest(journal)
    report = backup.inspect(installation)
    assert "business_offline_check_required" in report["blockers"]
    assert before == (digest(installation.database), digest(journal))


def test_tamper_and_nonempty_destination_are_blocked(current, installation, tmp_path, monkeypatch):
    source = tmp_path / "source"
    result = _create(installation, source)
    with pytest.raises(MaintenanceError, match="target_exists"):
        _create(installation, source)
    target = tmp_path / "nonempty"
    target.mkdir()
    (target / "mine").touch()
    with pytest.raises(MaintenanceError, match="target_not_empty"):
        backup.stage(installation, source, target)
    assert (target / "mine").exists()
    result["members"]["../outside"] = {}
    backup.write_record(source / backup.MANIFEST, result)
    with pytest.raises(MaintenanceError, match="invalid_member"):
        backup.verify(source)
    assert not (tmp_path / "outside").exists()
    empty = shutil.disk_usage(tmp_path)._replace(free=0)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: empty)
    with pytest.raises(MaintenanceError, match="space_insufficient"):
        _create(installation, tmp_path / "no-space")
    assert not (tmp_path / "no-space").exists()


@pytest.mark.parametrize("path", ["../a", "/d", "C:/file", r"foo\bar", "file:stream", "work/./lost", "a//b", "NUL"])
def test_unsafe_member_rejected(path):
    with pytest.raises(MaintenanceError, match="invalid_member"):
        backup.member(path)


def test_review_binds_both_sides_and_rollback_preserves_new_writes(current, installation, tmp_path):
    staged = _stage(installation, tmp_path)
    with acquire_storage(installation.database) as owner:
        report = restore.review(installation, owner, staged=staged)
        _write(current, 12)
        # 已读通知只用于验证回退保全，不会重新触发投递。
        with closing(current._connect()) as db:
            db.execute("UPDATE notifications SET read_at=created_at WHERE id=12")
        with pytest.raises(MaintenanceError, match="review_changed"):
            restore.switch(installation, owner, report["confirm"], staged=staged)
        report = restore.review(installation, owner, staged=staged)
        assert report["diff"]["new_records"]["notification"] == ["12"]
        change = restore.switch(installation, owner, report["confirm"], staged=staged)
        with closing(current._connect()) as db:
            assert not db.execute("SELECT count(*) FROM notifications").fetchone()[0]
        with pytest.raises(MaintenanceError, match="review_required"):
            restore.switch(installation, owner, report["confirm"], rollback=change)
        # 启用后第一位写入者已按协议核完所有卷，再模拟下一次审阅期间的合法新增写入。
        admit(installation.database, owner, installation)
        back = restore.review(installation, owner, rollback=change)
        _write(current, 34)
        with pytest.raises(MaintenanceError, match="review_changed"):
            restore.switch(installation, owner, back["confirm"], rollback=change)
        back = restore.review(installation, owner, rollback=change)
        restore.switch(installation, owner, back["confirm"], rollback=change)
        with closing(current._connect()) as db:
            assert db.execute("SELECT id FROM notifications").fetchone()[0] == 12


@pytest.mark.parametrize("change", ["bind", "revoke", "replace"])
def test_mobile_binding_changes_invalidate_confirmation(current, installation, tmp_path, change):
    directory = installation.root / "data"

    def bind(devices, credential):
        invitation = devices.invite("https://127.0.0.1:8766")
        applicant = devices.apply(json.loads(invitation["payload"])["invite"], "测试手机", credential)
        devices.confirm(invitation["id"], applicant["device_id"])

    if change != "bind":
        with closing(Devices(directory)) as devices:
            devices.configure("a" * 64, "127.0.0.1")
            bind(devices, "dc" * 32)
    staged = _stage(installation, tmp_path)
    assert not any("mobile" in name for name in backup.verify(staged)["members"])
    with acquire_storage(installation.database) as owner:
        report = restore.review(installation, owner, staged=staged)
    with closing(Devices(directory)) as devices:
        if change == "bind":
            devices.configure("a" * 64, "127.0.0.1")
        else:
            devices.load()
            devices.revoke(devices.active.id)
        if change != "revoke":
            bind(devices, "ab" * 32)
    with acquire_storage(installation.database) as owner:
        with pytest.raises(MaintenanceError, match="binding_changed"):
            restore.switch(installation, owner, report["confirm"], staged=staged)


def test_restage_and_config_changes_invalidate_confirmation(current, installation, tmp_path):
    staged = _stage(installation, tmp_path)
    with acquire_storage(installation.database) as owner:
        report = restore.review(installation, owner, staged=staged)
        other = tmp_path / "other"
        backup.stage(installation, tmp_path / "saved", other, owner)
        with pytest.raises(MaintenanceError, match="review_changed"):
            restore.switch(installation, owner, report["confirm"], staged=staged)
        report = restore.review(installation, owner, staged=staged)
        with pytest.raises(MaintenanceError, match="review_changed"):
            restore.switch(installation, owner, report["confirm"], staged=other)
        report = restore.review(installation, owner, staged=staged)
        installation.config_path.write_text("scheduler: {enabled: false}")
        with pytest.raises(MaintenanceError, match="binding_changed"):
            restore.switch(installation, owner, report["confirm"], staged=staged)


def test_cut_after_moving_runtime_blocks_all_writers(current, installation, tmp_path, monkeypatch):
    install = installation
    install.sessions.mkdir()
    install.runtime.mkdir()
    (install.runtime / "identity").write_text("old")
    staged = _stage(install, tmp_path)
    (install.runtime / "identity").write_text("recent")
    _write(current, 12)
    original = digest(install.database)
    publish = restore._publish

    def interrupt(target, identifier, entry):
        if target == install.runtime:
            target.rename(restore._sibling(target, identifier, "old"))
            raise InterruptedError("模拟断电")
        publish(target, identifier, entry)

    monkeypatch.setattr(restore, "_publish", interrupt)
    with acquire_storage(install.database) as owner:
        review = restore.review(install, owner, staged=staged)
        with pytest.raises(InterruptedError):
            restore.switch(install, owner, review["confirm"], staged=staged)
    assert not install.runtime.exists()
    with pytest.raises(MaintenanceError, match="switch_interrupted"):
        migrate(str(install.config_path), apply=True)
    # 不同库的宿主锁互不冲突。即使旧根已被移走，另一安装仍不能占用它。
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    path = alternate / "config.yaml"
    path.write_text(f"runtime:\n  directory: '{install.runtime.as_posix()}'\n", encoding="utf-8")
    second = Installation.read(path)
    second.sessions.mkdir(parents=True)
    assert migrate(str(path), apply=False)["run_count"] == 0
    with pytest.raises(MaintenanceError, match="shared_resource"):
        migrate(str(path), apply=True)
    assert not list(second.sessions.parent.glob("runtime.*"))
    # 连库文件的父级也不能由 W 的锁重新建出，避免把事故现场变成不可判定的空目录。
    path.write_text(f"personal_tasks:\n  database_path: '{(install.runtime / 'B.sqlite3').as_posix()}'\n",
                    encoding="utf-8")
    with pytest.raises(MaintenanceError, match="shared_resource"):
        migrate(str(path), apply=True)
    assert not install.runtime.exists()
    with acquire_storage(install.database) as owner:
        with pytest.raises(PersonalTaskStorageError, match="switch_interrupted"):
            admit(install.database, owner, install)
        restore.recover(install, owner)
        assert (install.runtime / "identity").read_text() == "recent"
        assert digest(install.database) == original
        admit(install.database, owner, install)


def test_check_does_not_need_lock_but_apply_does(installation):
    installation.sessions.mkdir()
    lock = Path(str(installation.database) + ".host.lock")
    assert migrate(str(installation.config_path), False)["run_count"] == 0
    assert not lock.exists()
    with acquire_storage(installation.database):
        assert migrate(str(installation.config_path), False)["run_count"] == 0
        with pytest.raises(StorageInUseError):
            migrate(str(installation.config_path), True)
    assert not installation.runtime.exists()
    assert not list(installation.database.parent.glob("runtime.*"))


def test_legacy_run_directory_requires_matching_startup_manifest(installation, current, tmp_path):
    legacy = installation.sessions / "s/agent_runs/one"
    legacy.mkdir(parents=True)
    (legacy / "run.json").write_text("{}", encoding="utf-8")
    installation.runtime.mkdir()
    path = installation.runtime / "migration_manifest.json"
    complete = {"schema_version": 1, "status": "complete", "source_root": str(installation.sessions),
                "target_root": str(installation.runtime), "run_hashes": {}, "approval_hashes": {}}
    for missing in (None, "schema_version", "run_hashes", "approval_hashes", "target_root"):
        if missing:
            path.write_text(json.dumps({k: v for k, v in complete.items() if k != missing}), encoding="utf-8")
        with pytest.raises(MaintenanceError, match="migration_binding"):
            _create(installation, tmp_path / "invalid")
        assert not (tmp_path / "invalid").exists()
    path.write_text(json.dumps(dict(complete, source_root="another")), encoding="utf-8")
    with pytest.raises(MaintenanceError, match="migration_binding"):
        _create(installation, tmp_path / "invalid")
    path.write_text(json.dumps(complete), encoding="utf-8")
    with pytest.raises(MaintenanceError, match="migration_binding"):
        _create(installation, tmp_path / "empty_manifest")


@pytest.mark.parametrize("damage", ["source", "hash", "target", "binding", "both_missing", "no_manifest", "valid"])
def test_backup_rechecks_migrated_source_and_publication(current, installation, tmp_path, damage, legacy_source):
    source = legacy_source
    manifest = migrate(str(installation.config_path), apply=True)
    run_id, = manifest["run_hashes"]
    published = installation.runtime / "runs" / run_id
    if damage == "source":
        with (source / "agent_runs" / run_id / "run.json").open("ab") as file:
            file.write(b" ")
    elif damage == "hash":
        manifest["run_hashes"][run_id]["run.json"] = "0" * 64
        (installation.runtime / "migration_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    elif damage == "target":
        shutil.rmtree(published)
    elif damage in {"both_missing", "no_manifest"}:
        shutil.rmtree(published)
        shutil.rmtree(source)
        if damage == "no_manifest":
            (installation.runtime / "migration_manifest.json").unlink()
            receipts = installation.runtime / "migration_deletions"
            receipts.mkdir()
            (receipts / f"{run_id}.json").write_bytes(b"{}")
    elif damage == "binding":
        path = published / "legacy_binding.json"
        binding = json.loads(path.read_bytes())
        binding["session_id"] = "another"
        path.write_text(json.dumps(binding), encoding="utf-8")
    else:
        staged = _stage(installation, tmp_path)
        assert backup.verify(staged)["validation"]["runs"] == 1
        return
    with pytest.raises(MaintenanceError, match="migration_binding"):
        _create(installation, tmp_path / "invalid")
    assert not (tmp_path / "invalid").exists()


@pytest.mark.parametrize("side", ["source", "published"])
def test_live_migration_loss_blocks_review_and_backup(current, installation, tmp_path, legacy_source, side):
    path = legacy_source / "agent_runs/run-ordinary/run.json"
    run = json.loads(path.read_bytes())
    run["state"]["mode"] = {"type": "ended", "outcome": "completed"}
    path.write_text(json.dumps(run), encoding="utf-8")
    fixture = Path(__file__).parents[1] / "runtime_v2/fixtures/pa5_legacy/data/session-success/agent_runs/run-success"
    messages = json.loads((fixture / "messages.json").read_bytes())
    messages["run_id"] = run["run_id"]
    messages["messages"] = [dict(messages["messages"][0], id=run["input_message_id"])]
    path.with_name("messages.json").write_text(json.dumps(messages), encoding="utf-8")
    migrate(str(installation.config_path), True)
    staged = _stage(installation, tmp_path)
    with acquire_storage(installation.database) as owner:
        review = restore.review(installation, owner, staged=staged)
        assert review["status"] == "ready"
        shutil.rmtree(legacy_source if side == "source" else installation.runtime / "runs/run-ordinary")
        with pytest.raises(MaintenanceError, match="migration_binding"):
            restore.review(installation, owner, staged=staged)
        with pytest.raises(MaintenanceError, match="review_required"):
            restore.switch(installation, owner, review["confirm"], staged=staged)
        with pytest.raises(MaintenanceError, match="migration_binding"):
            backup.create(installation, tmp_path / "incomplete", owner)
    assert not (tmp_path / "incomplete").exists()


@pytest.mark.parametrize("damage", ["missing", "manifest", "other_run", "reopened", "metadata", "consumed"])
def test_migrated_approval_may_be_consumed_but_not_reassigned(installation, current, tmp_path, damage, legacy_source):
    from dotclaw.runtime.adapters.approval_repository import ApprovalRepositoryAdapter

    source = legacy_source
    original = source / "agent_runs" / "run-ordinary" / "run.json"
    second = source / "agent_runs" / "second" / "run.json"
    second.parent.mkdir()
    second.write_text(json.dumps(dict(json.loads(original.read_bytes()), run_id="second")), encoding="utf-8")
    approvals = installation.sessions / "approvals"
    approvals.mkdir()
    request = {"approval_id": "previous", "session_id": source.name, "run_id": "run-ordinary",
               "created_at": "2026-11-12T00:00:00Z", "metadata": {}, "status": "pending",
               "call_id": None, "decision": None, "resolved_at": None}
    if damage == "reopened":
        request["status"] = "consumed"
    (approvals / "previous.json").write_text(json.dumps(request), encoding="utf-8")
    manifest = migrate(str(installation.config_path), True)
    approval = installation.runtime / "approvals" / "previous.json"
    repo = ApprovalRepositoryAdapter(installation.runtime)
    if damage == "reopened":
        from dotclaw.runtime.adapters.approval_repository import _approval_payload

        payload = _approval_payload(repo._load_sync("previous"))
        payload["status"] = "pending"
        approval.write_text(json.dumps(payload), encoding="utf-8")
    else:
        assert repo._consume_sync("previous") is not None
    if damage == "consumed":
        staged = _stage(installation, tmp_path)
        assert "pending_approval" not in backup.verify(staged)["validation"]["risks"]
        return
    if damage == "missing":
        approval.unlink()
    elif damage == "manifest":
        manifest["approval_hashes"] = {}
        (installation.runtime / "migration_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    elif damage == "metadata":
        approval.write_text(json.dumps(dict(json.loads(approval.read_bytes()), metadata={"wrong": True})), encoding="utf-8")
    elif damage == "other_run":
        approval.write_text(json.dumps(dict(json.loads(approval.read_bytes()), run_id="second")), encoding="utf-8")
    with pytest.raises(MaintenanceError, match="migration_binding"):
        _create(installation, tmp_path / "invalid")
    assert not (tmp_path / "invalid").exists()


def test_check_legacy_followup_reads_committed_wal_without_touching_original(installation, tmp_path):
    from tests.trace.helpers import make_run

    fixture = Path(__file__).parents[1] / "runtime_v2/fixtures/pa5_legacy/data/personal-assistant"
    directory = installation.sessions / fixture.name
    run = directory / "agent_runs/run-followup"
    shutil.copytree(fixture / "agent_runs/run-followup", run)
    shutil.copyfile(fixture / "session.json", directory / "session.json")
    path = run / "run.json"
    value = json.loads(path.read_text(encoding="utf-8"))
    value.update(state=make_run().to_dict()["state"], ended_at=value["started_at"])
    path.write_text(json.dumps(value), encoding="utf-8")
    installation.database.parent.mkdir()
    with closing(sqlite3.connect(installation.database)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE followup_checks(id,run_id,request_json,attempts_json,attempt)")
        db.commit()

    def inventory():
        return {p: digest(p) for p in tmp_path.rglob("*") if p.is_file()}

    before = inventory()
    assert migrate(str(installation.config_path), apply=False)["run_count"] == 1
    assert inventory() == before
    with closing(sqlite3.connect(installation.database)) as db:
        db.execute("INSERT INTO followup_checks VALUES(?,NULL,NULL,'{}',1)", (value["origin"]["reference_id"],))
        db.commit()
        before = inventory()
        assert Path(str(installation.database) + "-wal") in before
        with pytest.raises(ValueError, match="必须是数组"):
            migrate(str(installation.config_path), apply=False)
        assert inventory() == before


def test_replay_check_handles_due_and_claimed_deliveries(current, installation, tmp_path):
    at = datetime(2030, 1, 1, tzinfo=UTC)
    _write(current, 1)
    with closing(current._connect()) as db:
        db.execute("""INSERT INTO personal_tasks(id,title,description,status,created_at,updated_at,version)
            VALUES('t','提醒任务','','pending','2030-01-01','2030-01-01',1)""")
        db.execute("""INSERT INTO task_reminders(id,task_id,rule_json,timezone,status,next_fire_at,version,created_at,updated_at)
            VALUES('r','t','{}','UTC','active',?,1,'2030-01-01','2030-01-01')""",
                   ((at + timedelta(minutes=1)).isoformat(),))
    staged = _stage(installation, tmp_path)
    with acquire_storage(installation.database) as owner:
        report = restore.review(installation, owner, staged=staged, now=at)
        with pytest.raises(MaintenanceError, match="review_changed"):
            restore.switch(installation, owner, report["confirm"], staged=staged, now=at + timedelta(minutes=2))
        with closing(current._connect()) as db:
            db.execute("""INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at)
                VALUES(1,'browser','already','accepted','2030-01-01T00:00:00Z')""")
        blocked = restore.review(installation, owner, staged=staged, now=at + timedelta(minutes=2))
        assert blocked["status"] == "blocked" and "confirm" not in blocked
        assert {item["kind"] for item in blocked["diff"]["actions"]} == {"reminder", "delivery"}
