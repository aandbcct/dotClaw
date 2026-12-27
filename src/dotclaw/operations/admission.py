"""启动写入准入。必须在 W 的同库独占期内、业务预检和迁移之前调用。"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from ..personal_tasks.repository import PersonalTaskStorageError
from .backup import MANIFEST, RECEIPT, read_record, source_state, verify, write_record
from .integrity import readonly_db, snapshot_db, validate_business
from .inventory import (
    PROGRAM, USAGE_SUFFIX, Installation, MaintenanceError, control, digest, group, require_idle, reserve_resources,
    trusted_path, verify_owner,
)
from .schema import VERSION
from .restore import PENDING_OPEN, verify_publication


async def while_locked[T](action: Callable[..., T], *args) -> T:
    """取消启动时，等待已进入线程的写入结束才能释放独占句柄。"""
    pending = asyncio.create_task(asyncio.to_thread(action, *args))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        await pending
        raise


@dataclass(frozen=True)
class Admission:
    """在同一个宿主独占期内传递已完成的安装核验，裸锁不代表已核验。"""

    database: Path
    owner: BinaryIO

    def require(self, database: Path) -> None:
        if self.database != trusted_path(database):
            raise MaintenanceError("different_installation")
        verify_owner(self.database, self.owner)
        require_idle(self.database)


def _version(path: Path) -> int:
    with closing(readonly_db(path)) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == VERSION:
            # 同版也要先核对历史和关注结构，避免准备角色或补写会话后才发现损坏。
            validate_business(db)
        return version


def schema_version(database: Path) -> int:
    """伴随文件存在时先做隔离快照，首次预检不得在原件上回滚或生成日志。"""
    if any(trusted_path(p).exists() for p in group(database)[1:]):
        with tempfile.TemporaryDirectory() as temp:
            snapshot = Path(temp) / "business"
            snapshot_db(database, snapshot)
            return _version(snapshot)
    return _version(database)


def _direct_installation(database: Path, *, new_standalone: bool = False) -> Installation | None:
    """库目录本身为空无法证明是新装，运行和会话可能在另一卷。"""
    parent = database.parent
    for config in (parent / "config.yaml", parent.parent / "config.yaml"):
        if not trusted_path(config).is_file():
            continue
        install = Installation.read(config)
        if install.database != database:
            raise MaintenanceError("different_installation")
        return install
    if not new_standalone or any(item.name != database.name + ".host.lock" for item in parent.iterdir()):
        raise MaintenanceError("installation_required")
    return None


def _older_release(previous: str) -> bool:
    """升级只接受已知的三段式发行版本。降级和开发版需以当前程序重新离线备份。"""
    if not all(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) for version in (previous, PROGRAM)):
        return False
    return tuple(map(int, previous.split("."))) < tuple(map(int, PROGRAM.split(".")))


def admit(database: Path, owner: BinaryIO, installation: Installation | None = None,
          prepare_storage: Callable[[], None] | None = None, *, new_standalone: bool = False) -> Admission:
    """先核准现场，再由桌面核验空工作区并准备文件。保留桌面自身的错误类别。"""
    admission = _check(database, owner, installation, prepare_storage is not None, new_standalone)
    if prepare_storage is not None and installation is not None:
        prepare_storage()
        installation.claim_resources(owner)
    return admission


def _check(database: Path, owner: BinaryIO, installation: Installation | None, preparing: bool,
           new_standalone: bool) -> Admission:
    """全新安装、同版重开和旧库升级分别核对。回执只定位副本，不能跳过验证。"""
    database = trusted_path(database)
    verify_owner(database, owner)
    try:
        require_idle(database)
        if installation is not None and installation.database != database:
            raise MaintenanceError("different_installation")
        state = control(database)
        if installation is None and (state / PENDING_OPEN).exists():
            installation = _direct_installation(database)
        if installation is not None:
            verify_publication(installation, owner)
        standalone = {"business": database, "usage": Path(str(database) + USAGE_SUFFIX), "control": state}
        if not database.exists():
            if (any(p.exists() for p in group(database)[1:]) or (state / RECEIPT).exists()
                    or (state / "usage-enabled").exists()
                    or any(p.exists() for p in group(standalone["usage"]))):
                raise MaintenanceError("database_missing")
            if installation is None:
                installation = _direct_installation(database, new_standalone=new_standalone)
            if installation is not None:
                if installation.mutable["assistant_media"].exists():
                    raise MaintenanceError("database_missing")
                for directory in (installation.sessions, installation.runtime, installation.jobs):
                    if directory.is_dir() and any(directory.iterdir()):
                        raise MaintenanceError("database_missing")
                # 新装的桌面宿主要先检查外置目录是否已被占用。此时不能预先建立它。
                installation.claim_resources(owner, check_only=preparing)
            else:
                reserve_resources(database, standalone)
            return Admission(database, owner)
        version = schema_version(database)
        if version == VERSION:
            if installation is not None:
                installation.claim_resources(owner)
                verify_publication(installation, owner, consume=True)
            else:
                reserve_resources(database, standalone)
            return Admission(database, owner)
        if not 1 <= version < VERSION:
            raise PersonalTaskStorageError(f"不支持的数据库版本：{version}")
        if not (state / RECEIPT).is_file():
            raise MaintenanceError("backup_required")
        receipt = read_record(state / RECEIPT)
        if installation is None:
            if not receipt.get("config_path"):
                raise MaintenanceError("installation_required")
            installation = Installation.read(Path(receipt["config_path"]))
            if installation.database != database:
                raise MaintenanceError("different_installation")
        folder = trusted_path(Path(receipt["location"]))
        installation.check_layout(folder)
        if (receipt["schema"] != version or (receipt["program"] != PROGRAM and not _older_release(receipt["program"]))
                or receipt["installation"] != installation.identity
                or digest(folder / MANIFEST) != receipt["digest"]):
            raise MaintenanceError("backup_mismatch")
        manifest = verify(folder)
        if (manifest["installation"] != installation.identity or manifest["program"] != receipt["program"]
                or manifest["validation"]["schema"] != version
                or manifest["snapshot_id"] != receipt["snapshot_id"]
                or manifest["source"] != source_state(installation)):
            raise MaintenanceError("backup_stale")
        installation.claim_resources(owner)
        verify_publication(installation, owner, consume=True)
        if receipt["program"] != PROGRAM:
            # 新程序已在同一独占期内核完原件与完整副本，保留旧程序的原始清单和回执。
            write_record(state / "upgrade-verified.json", {
                "from": receipt["program"], "to": PROGRAM, "schema": version,
                "snapshot_id": manifest["snapshot_id"], "digest": receipt["digest"],
            })
        return Admission(database, owner)
    except MaintenanceError as error:
        raise PersonalTaskStorageError(f"启动被阻止（{error}）。请先停写并核对运行维护备份和切换状态。") from error
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as error:
        raise PersonalTaskStorageError("数据库或备份凭据不可读，启动被阻止。") from error
