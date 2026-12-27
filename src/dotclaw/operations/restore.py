"""停写审阅和切换。每个卷分别保全原件，用安装级日志控制首次启动与断电撤回。"""

from __future__ import annotations

import re
import secrets
import shutil
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from .backup import DATABASES, TREES, create, read_record, verify, write_record
from .durability import ensure_directory, publish, sync_copy
from .inventory import (
    Installation, MaintenanceError, checked_files, digest, fingerprint, group, require_idle, trusted_path,
    verify_owner,
)
from .reconciliation import compare

_CONFIRM = "confirmation.json"
_SWITCH = "switch.json"
PENDING_OPEN = "pending-open.json"
PENDING_INDEX = "pending-index.json"


def _change(install: Installation, identifier: str) -> Path:
    if not re.fullmatch("[a-f0-9]{32}", identifier):
        raise MaintenanceError("invalid_change")
    return trusted_path(install.state / "changes" / identifier)


def _review(install: Installation, staged: Path | None, rollback: str | None, at: datetime) -> tuple[Path, dict]:
    if bool(staged) == bool(rollback):
        raise MaintenanceError("select_one_direction")
    if rollback:
        change = _change(install, rollback)
        completed = read_record(change / "complete.json")
        if completed["installation"] != install.identity or completed["change"] != rollback:
            raise MaintenanceError("wrong_change")
        target = change / "before"
        stage_id = rollback
    else:
        target = trusted_path(staged)
        install.check_layout(target)
        stage = read_record(target / "stage.json")
        stage_id = stage["stage_id"]
    manifest = verify(target)
    if not rollback and stage["manifest"] != fingerprint(manifest):
        raise MaintenanceError("invalid_stage")
    if rollback and completed["before"] != fingerprint(manifest):
        raise MaintenanceError("invalid_rollback")
    diff = compare(install, target, manifest, at)
    generation = trusted_path(install.state / "stage-generation.json")
    return target, {"installation": install.identity, "direction": "rollback" if rollback else "activate",
                    "stage_generation": digest(generation) if generation.exists() else None,
                    "stage_id": stage_id, "target": fingerprint([str(target)]),
                    "snapshot_id": manifest["snapshot_id"], "manifest": fingerprint(manifest), "diff": diff}


def review(install: Installation, owner: BinaryIO, *, staged: Path | None = None, rollback: str | None = None,
           now: datetime | None = None) -> dict:
    """任何重新审阅都废弃旧确认。不能用人工确认越过未决外部效果。"""
    verify_owner(install.database, owner)
    require_idle(install.database)
    install.claim_resources(owner)
    verify_publication(install, owner)
    confirm = trusted_path(install.state / _CONFIRM)
    confirm.unlink(missing_ok=True)
    at = now or datetime.now(UTC)
    _, report = _review(install, staged, rollback, at)
    if report["diff"]["risks"] or report["diff"]["actions"]:
        return {**report, "status": "blocked", "blockers": ["replay_risk"]}
    token = secrets.token_urlsafe(24)
    write_record(confirm, {"review": report, "confirm": token, "at": at.isoformat()})
    return {**report, "status": "ready", "confirm": token}


def _targets(install: Installation) -> dict[str, Path]:
    """按物理文件组先移走所有旧伴随文件，再替换主库。锁和切换标记始终留在原位。"""
    targets = {}
    for key in DATABASES:
        main = install.mutable[key]
        for p in group(main)[1:]:
            targets[key + p.name[len(main.name):]] = trusted_path(p)
        targets[key] = main
    for key in TREES:
        targets[key] = install.mutable[key]
    return targets


def _sibling(target: Path, change: str, role: str) -> Path:
    return trusted_path(target.with_name(f".{target.name}.{change}.{role}"))


def _stamp(path: Path) -> str | None:
    trusted_path(path)
    if not path.exists():
        return None
    if path.is_file():
        return digest(path)
    return fingerprint({p.relative_to(path).as_posix(): digest(p) for p in checked_files(path)})


def _finish(install: Installation, marker: Path, change: Path, outcome: str) -> None:
    """第一位写入者还要在各数据卷逐项复核，完成文件可见不等于所有卷均已落稳。"""
    write_record(install.state / PENDING_OPEN, {
        "change": change.name, "outcome": outcome, "journal": digest(marker),
    })
    publish(marker, change / (outcome + ".json"))


def verify_publication(install: Installation, owner: BinaryIO, *, consume: bool = False) -> None:
    """读取和备份不能免除首次写入前的复核。无法确认时保全原件、中间件和两套日志。"""
    verify_owner(install.database, owner)
    pending = trusted_path(install.state / PENDING_OPEN)
    if not pending.exists():
        return
    record = read_record(pending)
    change = _change(install, record["change"])
    outcome = record["outcome"]
    if outcome not in ("complete", "recovered"):
        raise MaintenanceError("uncertain_switch")
    final = trusted_path(change / (outcome + ".json"))
    if not final.is_file() or digest(final) != record["journal"]:
        raise MaintenanceError("uncertain_switch")
    journal = read_record(final)
    targets = _targets(install)
    side = "new" if outcome == "complete" else "old"
    if (journal["installation"] != install.identity or journal["change"] != change.name
            or set(journal["entries"]) != set(targets)
            or any(_stamp(path) != journal["entries"][key][side] for key, path in targets.items())):
        raise MaintenanceError("uncertain_switch")
    if consume:
        # 直接初始化和独立迁移也能先于宿主打开已切换的库，不能替代实际模型路由复核。
        if outcome == "complete":
            diff = journal["review"]["diff"]
            if loss := diff.get("usage_loss"):
                from .usage import mark_usage_restored

                # 替换不能撤销已付费用。在确认首开前留证，失败或进程中断可重复执行。
                mark_usage_restored(install.database, loss["started_at"])
            proof = diff.get("index_proof")
            if proof:
                write_record(install.state / PENDING_INDEX, {"proof": proof})
            else:
                trusted_path(install.state / PENDING_INDEX).unlink(missing_ok=True)
        publish(pending, change / "verified-open.json")


def verify_index_route(install: Installation, owner: BinaryIO,
                       models_for_purpose: Callable[[str], tuple[str, ...]]) -> Path | None:
    """仅恢复后的第一次宿主启动核对实际路由，必须早于历史服务的恢复与首轮索引。"""
    path = trusted_path(install.state / PENDING_INDEX)
    if not path.is_file():
        return None
    verify_owner(install.database, owner)
    routes = models_for_purpose("embedding")
    current = [routes[0], install.embedding_dimensions] if routes else ["", 0]
    if read_record(path)["proof"] != fingerprint(current):
        raise MaintenanceError("index_route_changed")
    return path


def _prepare(install: Installation, data: Path, identifier: str, cleanup: ExitStack) -> dict[str, dict]:
    """新文件先在各自的目标卷就位。此时尚未移走任何现场文件。"""
    entries = {}
    for key, target in _targets(install).items():
        source = data / key
        old, new = _sibling(target, identifier, "old"), _sibling(target, identifier, "new")
        if old.exists() or new.exists():
            raise MaintenanceError("occupied_change")
        if source.exists():
            if (key in TREES) != source.is_dir():
                raise MaintenanceError("invalid_target_kind")
            ensure_directory(target.parent)
            required = sum(p.stat().st_size for p in checked_files(source)) if source.is_dir() else source.stat().st_size
            if shutil.disk_usage(target.parent).free < required:
                raise MaintenanceError("space_insufficient")
            if source.is_dir():
                new.mkdir(mode=0o700)
                cleanup.callback(shutil.rmtree, new)
                shutil.copytree(source, new, symlinks=True, dirs_exist_ok=True)
            else:
                with source.open("rb") as stream, new.open("xb") as output:
                    cleanup.callback(new.unlink)
                    shutil.copyfileobj(stream, output)
            if _stamp(new) != _stamp(source):
                raise MaintenanceError("copy_mismatch")
            sync_copy(new)
        entries[key] = {"old": _stamp(target), "new": _stamp(new)}
    return entries


def _publish(target: Path, identifier: str, entry: dict) -> None:
    """可在任一次重命名前后中断。恢复只依赖已刷盘的预期值和现场文件。"""
    old, new = _sibling(target, identifier, "old"), _sibling(target, identifier, "new")
    if _stamp(target) != entry["old"] or _stamp(new) != entry["new"] or old.exists():
        raise MaintenanceError("target_changed")
    if entry["old"] is not None:
        publish(target, old)
    if entry["new"] is not None:
        publish(new, target)
    if _stamp(target) != entry["new"]:
        raise MaintenanceError("publish_mismatch")


def switch(install: Installation, owner: BinaryIO, confirm: str, *, staged: Path | None = None,
           rollback: str | None = None, now: datetime | None = None) -> str:
    """激活与主动回退共用一次性确认、双端对账、整套保全和断电保护。"""
    verify_owner(install.database, owner)
    require_idle(install.database)
    install.claim_resources(owner)
    verify_publication(install, owner)
    path = trusted_path(install.state / _CONFIRM)
    if not path.is_file():
        raise MaintenanceError("review_required")
    receipt = read_record(path)
    path.unlink()
    if not secrets.compare_digest(receipt["confirm"].encode(), confirm.encode()):
        raise MaintenanceError("review_required")
    candidate, report = _review(install, staged, rollback, now or datetime.now(UTC))
    if receipt["review"] != report or report["diff"]["risks"] or report["diff"]["actions"]:
        raise MaintenanceError("review_changed")
    identifier = uuid4().hex
    change = _change(install, identifier)
    ensure_directory(change)
    before = create(install, change / "before", owner, as_rollback=True)
    marker = install.state / _SWITCH
    with ExitStack() as cleanup:
        entries = _prepare(install, candidate / "data", identifier, cleanup)
        # 复制大量产物期间可能跨过到期时刻，必须在首个替换前再核对一次。
        _, latest = _review(install, staged, rollback, now or datetime.now(UTC))
        if latest != report:
            raise MaintenanceError("review_changed")
        verify_publication(install, owner, consume=True)
        journal = {"change": identifier, "installation": install.identity, "before": fingerprint(before),
                   "review": report, "entries": entries, "published": []}
        try:
            write_record(marker, journal)
        finally:
            if marker.exists():
                # 日志发布后只能由事故恢复处理占位文件，禁止自动清理任何一端。
                cleanup.pop_all()
    for key, target in _targets(install).items():
        _publish(target, identifier, entries[key])
        journal["published"].append(key)
        write_record(marker, journal)
    for key, target in _targets(install).items():
        if _stamp(target) != entries[key]["new"]:
            raise MaintenanceError("publish_mismatch")
    _finish(install, marker, change, "complete")
    return identifier


def recover(install: Installation, owner: BinaryIO) -> str:
    """只撤回没有完成标记的事故切换。不可判定时保留双方并继续阻止启动。"""
    verify_owner(install.database, owner)
    install.claim_resources(owner)
    marker = trusted_path(install.state / _SWITCH)
    journal = read_record(marker)
    identifier = journal["change"]
    change = _change(install, identifier)
    targets = _targets(install)
    if (journal["installation"] != install.identity or set(journal["entries"]) != set(targets)
            or (change / "complete.json").exists()
            or fingerprint(verify(change / "before")) != journal["before"]):
        raise MaintenanceError("uncertain_switch")
    # 所有卷先核验完，再撤回任何成员。每种状态对应一次重命名前后，含撤回又中断的情形。
    pending = []
    for key, target in reversed(targets.items()):
        item = journal["entries"][key]
        old, new = _sibling(target, identifier, "old"), _sibling(target, identifier, "new")
        state = _stamp(target), _stamp(old), _stamp(new)
        if state == (item["old"], None, item["new"]):
            continue
        if state not in ((None, item["old"], item["new"]), (item["new"], item["old"], None)):
            raise MaintenanceError("uncertain_switch")
        pending.append((target, old, new, item))
    for target, old, new, item in pending:
        if target.exists():
            publish(target, new)
        if old.exists():
            publish(old, target)
    for key, target in targets.items():
        if _stamp(target) != journal["entries"][key]["old"]:
            raise MaintenanceError("rollback_mismatch")
    _finish(install, marker, change, "recovered")
    return identifier
