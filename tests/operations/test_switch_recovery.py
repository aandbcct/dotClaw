"""切换断电演练。用临时生成的静止数据库文件组复现 SQLite 日志现场。"""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from dotclaw.bootstrap.storage_lock import acquire_storage
from dotclaw.operations import backup, restore
from dotclaw.operations.admission import admit
from dotclaw.operations.inventory import Installation, MaintenanceError, group
from dotclaw.personal_tasks.repository import PersonalTaskStorageError
from tests.operations.test_backup import _create, _stage, _write


def _crash_image(database: Path, mode: str) -> dict[Path, bytes]:
    # 复制事务尚未关闭时的整组字节。先关掉唯一写入者，再把样本放回独立的测试安装。
    with closing(sqlite3.connect(database, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode=" + mode)
        db.execute("PRAGMA cache_size=1")
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO notifications(kind,title,body,created_at,read_at) "
                   "VALUES('recovery_summary','样本',zeroblob(40000),'2030-01-01','2030-01-01')")
        if mode == "WAL":
            db.commit()
        image = {p: p.read_bytes() for p in group(database) if p.is_file()}
    for path, raw in image.items():
        path.write_bytes(raw)
    assert Path(str(database) + ("-wal" if mode == "WAL" else "-journal")) in image
    return image


@pytest.mark.parametrize(("mode", "cut"), [
    ("WAL", "business-wal"), ("WAL", "business-shm"), ("DELETE", "business-journal"),
    ("WAL", "business"), ("DELETE", "business"), ("WAL", "runtime"),
])
def test_power_loss_during_group_replacement(current, installation, tmp_path, monkeypatch, mode, cut):
    install = installation
    install.runtime.mkdir()
    (install.runtime / "identity").write_bytes(b"old")
    staged = _stage(install, tmp_path)
    (install.runtime / "identity").write_bytes(b"new")
    image = _crash_image(install.database, mode)
    replace = restore._publish
    targets = restore._targets(install)

    def interrupt(path, identifier, entry):
        if path == install.database:
            assert all(not p.exists() for p in group(path)[1:])
        replace(path, identifier, entry)
        if path == targets[cut]:
            raise InterruptedError

    monkeypatch.setattr(restore, "_publish", interrupt)
    with acquire_storage(install.database) as owner:
        review = restore.review(install, owner, staged=staged)
        assert review["status"] == "ready"
        with pytest.raises(InterruptedError):
            restore.switch(install, owner, review["confirm"], staged=staged)
    with acquire_storage(install.database) as owner:
        restore.recover(install, owner)
    assert image == {p: p.read_bytes() for p in group(install.database) if p.exists()}
    assert (install.runtime / "identity").read_bytes() == b"new"
    assert not (install.state / "switch.json").exists()


def test_unverifiable_earlier_group_does_not_unwind_later_volumes(current, installation, tmp_path, monkeypatch):
    install = installation
    install.runtime.mkdir()
    (install.runtime / "version").write_bytes(b"before")
    staged = _stage(install, tmp_path)
    (install.runtime / "version").write_bytes(b"after")
    _write(current, 3)
    replace = restore._publish

    def interrupt(path, identifier, entry):
        replace(path, identifier, entry)
        if path == install.runtime:
            raise InterruptedError

    monkeypatch.setattr(restore, "_publish", interrupt)
    with acquire_storage(install.database) as owner:
        report = restore.review(install, owner, staged=staged)
        with pytest.raises(InterruptedError):
            restore.switch(install, owner, report["confirm"], staged=staged)
        marker = install.state / "switch.json"
        identifier = backup.read_record(marker)["change"]
        previous = restore._sibling(install.database, identifier, "old")
        previous.write_bytes(b"damaged")
        with pytest.raises(MaintenanceError, match="uncertain_switch"):
            restore.recover(install, owner)
        assert marker.exists() and previous.read_bytes() == b"damaged"
        assert (install.runtime / "version").read_bytes() == b"before"
        assert (restore._sibling(install.runtime, identifier, "old") / "version").read_bytes() == b"after"


@pytest.mark.parametrize("role", ["sessions", "runtime", "jobs"])
def test_two_databases_cannot_register_same_resource_concurrently(installation, tmp_path, role):
    other = tmp_path / "other"
    other.mkdir()
    config = other / "config.yaml"
    config.write_text("scheduler: {enabled: false}", encoding="utf-8")
    second = replace(Installation.read(config), **{role: getattr(installation, role)})

    def reserve(install):
        with acquire_storage(install.database) as owner:
            try:
                install.claim_resources(owner)
            except MaintenanceError as error:
                assert str(error) == "shared_resource"
                return False
            return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        winners = list(executor.map(reserve, [installation, second]))
    assert sum(winners) == 1
    assert [reserve(installation), reserve(second)] == winners
    assert not getattr(installation, role).exists()


@pytest.mark.parametrize("role", ["runtime", "sessions", "jobs", "control"])
async def test_foreign_database_is_blocked_before_mkdir_and_lock(installation, role):
    from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository

    with acquire_storage(installation.database) as owner:
        installation.claim_resources(owner)
    tree = installation.state if role == "control" else getattr(installation, role)
    assert not tree.exists()
    with pytest.raises(MaintenanceError, match="shared_resource"):
        await SqlitePersonalTaskRepository(tree / "nested" / "B.sqlite3").initialize(new_standalone=True)
    assert not tree.exists()


@pytest.mark.parametrize("role", ["business", "usage", "control"])
def test_foreign_tree_cannot_replace_database_group_or_control(installation, tmp_path, role):
    from dotclaw.operations.inventory import checked_database

    other = tmp_path / "second"
    other.mkdir()
    config = other / "config.yaml"
    config.write_text("scheduler: {enabled: false}", encoding="utf-8")
    second = Installation.read(config)
    with acquire_storage(checked_database(second.database)) as owner:
        second.claim_resources(owner)
    target = second.state if role == "control" else second.mutable[role]
    for path in (target, Path(str(target) + "-wal"), second.database.parent):
        with acquire_storage(installation.database) as owner, pytest.raises(MaintenanceError, match="shared_resource"):
            replace(installation, runtime=path).claim_resources(owner)


@pytest.mark.parametrize("role", ["log_file", "knowledge"])
@pytest.mark.parametrize("location", ["tree", "business", "wal"])
def test_derived_writes_must_respect_other_installation(installation, tmp_path, role, location):
    other = tmp_path / "second"
    other.mkdir()
    config = other / "config.yaml"
    config.write_text("scheduler: {enabled: false}", encoding="utf-8")
    targets = {"tree": installation.runtime / "nested/file", "business": installation.database,
               "wal": Path(str(installation.database) + "-wal")}
    second = replace(Installation.read(config), **{role: targets[location]})
    with acquire_storage(installation.database) as owner, acquire_storage(second.database) as foreign:
        installation.claim_resources(owner)
        with pytest.raises(PersonalTaskStorageError, match="shared_resource"):
            admit(second.database, foreign, second, lambda: pytest.fail("不可先准备或写日志"))
        assert not targets[location].exists() and not installation.runtime.exists()
        assert not second.database.exists()


@pytest.mark.parametrize("operation", ["stage", "create"])
def test_foreign_output_cannot_fill_interrupted_runtime_root(installation, current, tmp_path, operation):
    from dotclaw.operations import inventory

    other = tmp_path / "second"
    other.mkdir()
    config = other / "config.yaml"
    config.write_text("scheduler: {enabled: false}", encoding="utf-8")
    second = Installation.read(config)
    with acquire_storage(second.database) as owner:
        second.claim_resources(owner)
        backup.write_record(second.state / "switch.json", {"change": "interrupted"})
    assert inventory._owner_record(second.runtime).is_file() and not second.runtime.exists()
    saved = tmp_path / "saved"
    _create(installation, saved)
    before = set(second.runtime.parent.iterdir())
    with acquire_storage(installation.database) as owner, pytest.raises(MaintenanceError, match="shared_resource"):
        if operation == "stage":
            backup.stage(installation, saved, second.runtime, owner)
        else:
            backup.create(installation, second.runtime, owner)
    assert not second.runtime.exists() and set(second.runtime.parent.iterdir()) == before


def test_output_occupies_target_and_copy_during_publication(installation, current, tmp_path, monkeypatch):
    from dotclaw.operations import inventory

    target = tmp_path / "snapshot"
    copy_source = backup._copy_source
    protected = []

    def concurrent_copy(install, data):
        for path in (target, data.parent.parent):
            protected.append(inventory._owner_record(path))
            with pytest.raises(MaintenanceError, match="shared_resource"):
                inventory.checked_database(path / "foreign.db")
        copy_source(install, data)

    monkeypatch.setattr(backup, "_copy_source", concurrent_copy)
    _create(installation, target)
    assert len(protected) == 2 and not any(path.exists() for path in protected)
    assert backup.verify(target)["status"] == "complete"


def test_simultaneous_nested_registration_rechecks_after_reservation(installation, tmp_path, monkeypatch):
    from threading import Barrier
    from dotclaw.operations import inventory

    other = tmp_path / "second"
    other.mkdir()
    config = other / "config.yaml"
    config.write_text("scheduler: {enabled: false}", encoding="utf-8")
    parent = tmp_path / "shared"
    parent.mkdir()
    first = replace(installation, runtime=parent)
    second = replace(Installation.read(config), runtime=parent / "nested")
    barrier = Barrier(2)
    original = inventory._claim

    def collide(path, value):
        if path in (inventory._owner_record(parent), inventory._owner_record(parent / "nested")):
            barrier.wait(timeout=10)
        return original(path, value)

    def reserve(install):
        with acquire_storage(install.database) as owner:
            try:
                install.claim_resources(owner)
            except MaintenanceError as error:
                assert str(error) == "shared_resource"
                return False
            return True

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as executor:
        patch.setattr(inventory, "_claim", collide)
        winners = list(executor.map(reserve, [first, second]))
        assert sum(winners) <= 1
    assert sum([reserve(first), reserve(second)]) == 1


def test_publication_is_rechecked_across_roots_before_any_startup_write(current, installation, tmp_path):
    installation.runtime.mkdir()
    version = installation.runtime / "version"
    version.write_bytes(b"before")
    staged = _stage(installation, tmp_path)
    version.write_bytes(b"after")
    with acquire_storage(installation.database) as owner:
        review = restore.review(installation, owner, staged=staged)
        change = restore.switch(installation, owner, review["confirm"], staged=staged)
    complete = installation.state / "changes" / change / "complete.json"
    assert complete.exists() and version.read_bytes() == b"before"
    # 模拟完成标记尚在，但运行卷断电后仍呈现旧内容。首次启动不得越过该状态。
    version.write_bytes(b"after")
    with acquire_storage(installation.database) as owner:
        for mapping in (None, installation):
            with pytest.raises(PersonalTaskStorageError, match="uncertain_switch"):
                admit(installation.database, owner, mapping)
        with pytest.raises(MaintenanceError, match="uncertain_switch"):
            backup.create(installation, tmp_path / "unverified", owner)
        assert (installation.state / restore.PENDING_OPEN).is_file()
        version.write_bytes(b"before")
        admit(installation.database, owner, installation)
        assert not (installation.state / restore.PENDING_OPEN).exists()
        assert (complete.parent / "verified-open.json").is_file()
        _write(current, 33)
        admit(installation.database, owner, installation)


def test_copy_flush_failure_keeps_original_and_last_verified_backup(current, installation, tmp_path, monkeypatch):
    staged = _stage(installation, tmp_path)
    _write(current, 4)
    baseline = installation.database.read_bytes()
    last = backup.last_verified(installation)

    def fail(path):
        raise OSError("模拟目标卷刷盘失败")

    with acquire_storage(installation.database) as owner:
        report = restore.review(installation, owner, staged=staged)
        monkeypatch.setattr(restore, "sync_copy", fail)
        with pytest.raises(OSError, match="刷盘失败"):
            restore.switch(installation, owner, report["confirm"], staged=staged)
        monkeypatch.setattr(backup, "sync_copy", fail)
        with pytest.raises(OSError, match="刷盘失败"):
            backup.create(installation, tmp_path / "failed", owner)
    assert not (tmp_path / "failed").exists() and not (installation.state / "switch.json").exists()
    assert backup.last_verified(installation) == last and installation.database.read_bytes() == baseline


def test_damaged_source_metadata_is_not_a_valid_package(current, installation, tmp_path):
    saved = tmp_path / "saved"
    manifest = _create(installation, saved)
    manifest["source"].pop("files")
    backup.write_record(saved / backup.MANIFEST, manifest)
    with pytest.raises(MaintenanceError, match="manifest_invalid"):
        backup.verify(saved)


def test_directory_redirect_never_reads_or_replaces_external_files(current, installation, tmp_path):
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "keep").write_bytes(b"private")
    link = installation.sessions
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        with pytest.raises(MaintenanceError, match="redirected_path"):
            _create(installation, tmp_path / "saved")
        assert (outside / "keep").read_bytes() == b"private"
        assert not (tmp_path / "saved").exists()
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()
