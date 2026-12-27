"""在同一停写窗口内固定数据集、验证隔离副本、原子发布并登记本机回执。"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from uuid import uuid4

import yaml

from ..config.settings import _ConfigLoader
from .durability import ensure_directory, publish, sync_copy
from .integrity import snapshot_db, validate_dataset
from .inventory import (
    EXTERNAL, OWNER_SUFFIX, PROGRAM, SIDECARS, Installation, MaintenanceError, checked_files, digest, fingerprint,
    checked_database, group, member, require_idle, reserve_resources, trusted_path, verify_owner,
)
from .pricing import PRICE_FIELDS

DATABASES = ("business", "usage", "assistant_media")
TREES = ("sessions", "runtime", "jobs")
MANIFEST = "manifest.json"
RECEIPT = "verified.json"
USAGE_MARKER = "usage-enabled"
FORMAT = 1


def write_record(path: Path, data: dict) -> None:
    """在同一卷写入并刷盘后替换，丢电时保留旧记录或完整新记录。"""
    trusted_path(path)
    ensure_directory(path.parent)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(data, out, ensure_ascii=False, sort_keys=True, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        except (OSError, ValueError, TypeError):
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        publish(tmp, path, replace=True)
    finally:
        tmp.unlink(missing_ok=True)


def read_record(path: Path) -> dict:
    """将损坏或重复字段的记录作为独立失败处理，不回退成空配置。"""
    def unique(pairs: list[tuple[str, str]]) -> dict:
        values = dict(pairs)
        if len(values) != len(pairs):
            raise MaintenanceError("duplicate_field")
        return values

    try:
        value = json.loads(trusted_path(path).read_text(encoding="utf-8"), object_pairs_hook=unique)
    except (ValueError, UnicodeError) as error:
        raise MaintenanceError("invalid_record") from error
    if not isinstance(value, dict):
        raise MaintenanceError("invalid_record")
    return value


def _excluded(relative: Path) -> bool:
    return (relative.name.casefold().startswith(".env") or relative.name.casefold().endswith(OWNER_SUFFIX)
            or relative.name.casefold() in {"profile.bin", "credentials.json"}
            or relative.suffix.lower() in {".log", ".tmp", ".lock", ".pyc", ".pem", ".key"}
            or bool({".git", ".venv", "node_modules", "__pycache__", ".cache", "browser_sessions"}
                    .intersection(relative.parts)))


def _backup_member(name: str) -> PurePosixPath:
    """沙箱的临时输入与清理记录由原宿主回收，不能随运行树复制或回滚。"""
    path = member(name)
    if name.casefold().startswith("runtime/sandbox/"):
        raise MaintenanceError("sandbox_cleanup_required")
    return path


def files(install: Installation) -> Iterator[tuple[str, Path]]:
    """按受管逻辑根取文件，不递归扫描整个用户工作区或项目。"""
    for key, path in {**install.mutable, **install.reference}.items():
        trusted_path(path)
        if key in DATABASES:
            if not path.is_file():
                if key == "business":
                    raise MaintenanceError("database_missing")
                if ((key == "usage" and usage_expected(install)) or any(p.exists() for p in group(path)[1:])):
                    raise MaintenanceError(key + "_missing")
                continue
            for item in group(path):
                if trusted_path(item).is_file():
                    yield key + item.name[len(path.name):], item
        elif path.exists():
            if key in ("web", "prices"):
                if not path.is_file():
                    raise MaintenanceError("not_file")
                yield key, path
                continue
            for item in checked_files(path):
                relative = item.relative_to(path)
                if relative.name == MANIFEST and (item.parent / "data/business").is_file():
                    raise MaintenanceError("nested_backup")
                if (key == "sessions" and relative.name in {"media.sqlite3" + ext for ext in SIDECARS}
                        and not item.with_name("media.sqlite3").is_file()):
                    raise MaintenanceError("media_missing")
                # 强停可能只留下锁或尚未发布的归属临时文件。宿主不回收这些文件，
                # 逐件跳过，仍检查同目录里的 owner、输入和未确认清理记录。
                if key == "runtime" and re.fullmatch(
                    r"sandbox/(?:dotclaw-sbx-[0-9a-f]{32}/(?:lease|owner\.tmp)|(?:admission|removal-lock)-[0-9a-f]{64}|client/.+)",
                    relative.as_posix(),
                ):
                    continue
                if item != install.log_file and not _excluded(relative):
                    yield str(_backup_member(key + "/" + relative.as_posix())), item


def usage_expected(install: Installation) -> bool:
    """一旦启用计量，不能以无记录代替丢失的权威账本。"""
    if (install.state / USAGE_MARKER).exists():
        return True
    receipt = install.state / RECEIPT
    return receipt.is_file() and read_record(receipt).get("usage") is True


def _record(path: Path) -> dict:
    return {"size": path.stat().st_size, "sha256": digest(path)}


def source_state(install: Installation) -> dict:
    """快照字节与原库不是同一表示。准入必须重新比较原始文件组与配置绑定。"""
    contents: dict[str, dict] = {}
    names: set[str] = set()
    identities: set[tuple[int, int]] = set()
    for name, path in files(install):
        info = path.stat()
        identity = info.st_dev, info.st_ino
        if name.casefold() in names or identity in identities or info.st_nlink > 1:
            raise MaintenanceError("duplicate_member")
        names.add(name.casefold())
        identities.add(identity)
        contents[name] = _record(path)
    binding = install.credentials_boundary()
    # 手机绑定独立于业务库和桌面索引。只比较本机文件组的摘要，不复制设备记录或打开私钥。
    mobile = {p.name: digest(p) for p in group(install.root / "data/mobile.sqlite3") if trusted_path(p).is_file()}
    key = trusted_path(install.root / "data/mobile.key")
    if key.exists():
        info = key.stat()
        mobile[key.name] = fingerprint([info.st_ino, info.st_size, info.st_mtime_ns])
    if mobile:
        binding = fingerprint([binding, mobile])
    return {"binding": binding, "files": contents}


def _bundle_members(data: Path) -> dict[str, dict]:
    members: dict[str, dict] = {}
    names: set[str] = set()
    for path in checked_files(data):
        rel = _backup_member(path.relative_to(data).as_posix())
        key = rel.parts[0]
        if (key not in (*DATABASES, *TREES, "settings.json", "cards", "web", "prices")
                and not (key.startswith("skills_") and key[7:].isdigit())):
            raise MaintenanceError("unexpected_member")
        if ((key in (*DATABASES, "settings.json", "web", "prices")) != (len(rel.parts) == 1)
                or (key == "sessions" and rel.name in {"media.sqlite3" + ext for ext in SIDECARS})):
            raise MaintenanceError("unexpected_member")
        if str(rel).casefold() in names or path.stat().st_nlink > 1:
            raise MaintenanceError("duplicate_member")
        names.add(str(rel).casefold())
        members[str(rel)] = _record(path)
    return members


def verify(folder: Path) -> dict:
    """仅按清单与本地副本重算，拒绝额外成员、重定向及半成品。"""
    folder = trusted_path(folder)
    manifest = read_record(folder / MANIFEST)
    if (manifest.get("format") != FORMAT or manifest.get("status") != "complete"
            or not isinstance(manifest.get("members"), dict)
            or any(not isinstance(manifest.get(field), str) or not manifest[field]
                   for field in ("program", "installation", "created_at", "snapshot_id"))
            or not re.fullmatch("[a-f0-9]{32}", manifest["snapshot_id"])
            or not re.fullmatch("[a-f0-9]{64}", manifest["installation"])
            or not isinstance(manifest.get("source"), dict)
            or not isinstance(manifest["source"].get("files"), dict)
            or not isinstance(manifest["source"].get("binding"), str)
            or "business" not in manifest["source"]["files"]
            or manifest.get("exclusions") != list(EXTERNAL)
            or manifest.get("omissions") != ([] if "usage" in manifest["members"] else ["usage_not_enabled"])
            or not isinstance(manifest.get("validation"), dict)):
        raise MaintenanceError("manifest_invalid")
    try:
        created = datetime.fromisoformat(manifest["created_at"])
    except ValueError as error:
        raise MaintenanceError("manifest_invalid") from error
    if created.tzinfo is None or not re.fullmatch("[a-f0-9]{64}", manifest["source"]["binding"]):
        raise MaintenanceError("manifest_invalid")
    files = manifest["source"]["files"]
    for name, record in files.items():
        member(name)
        if (not isinstance(record, dict) or type(record.get("size")) is not int or record["size"] < 0
                or not isinstance(record.get("sha256"), str) or not re.fullmatch("[a-f0-9]{64}", record["sha256"])):
            raise MaintenanceError("manifest_invalid")
    for name in manifest["members"]:
        member(name)
    # 数据库主文件会在私有副本吸收日志。其它成员必须逐一对应停写时的原始字节。
    copied = {name for name in files if name not in {db + ext for db in DATABASES for ext in SIDECARS}
              and not (name.startswith("sessions/") and member(name).name in {"media.sqlite3" + ext for ext in SIDECARS})}
    if (copied | {"settings.json"} != manifest["members"].keys() or any(
        manifest["members"][name] != files[name] for name in copied
        if name not in DATABASES and not (name.startswith("sessions/") and member(name).name == "media.sqlite3")
    )):
        raise MaintenanceError("manifest_mismatch")
    data = trusted_path(folder / "data")
    if (not data.is_dir() or not {"business", "settings.json"} <= manifest["members"].keys()
            or _bundle_members(data) != manifest["members"]
            or {entry.name for entry in folder.iterdir()} - {MANIFEST, "data", "stage.json"}):
        raise MaintenanceError("manifest_mismatch")
    if (folder / "stage.json").exists():
        trusted_path(folder / "stage.json")
    if validate_dataset(data) != manifest["validation"]:
        raise MaintenanceError("snapshot_changed")
    return manifest


def _space(target: Path, required: int) -> None:
    """正式发布目录必须位于显式选定的既有父目录下。"""
    if not target.parent.is_dir():
        raise MaintenanceError("parent_missing")
    if shutil.disk_usage(target.parent).free < required:
        raise MaintenanceError("space_insufficient")


def _copy_source(install: Installation, data: Path) -> None:
    data.mkdir(mode=0o700)
    for name, path in files(install):
        dest = data / name
        if name in DATABASES or (name.startswith("sessions/") and path.name == "media.sqlite3"):
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            snapshot_db(path, dest)
        elif not name.startswith(tuple(key + "-" for key in DATABASES)):
            if name.startswith("sessions/") and path.name in {"media.sqlite3" + ext for ext in SIDECARS}:
                continue
            if name == "web":
                preferences = read_record(path)
                if (preferences.keys() - {"disabled_tools", "disabled_skills"}
                        or any(not isinstance(names, list) or not all(isinstance(n, str) for n in names)
                               for names in preferences.values())):
                    raise MaintenanceError("unknown_web_settings")
            elif name == "prices":
                # 价格表是原样保全的非秘密配置，拒绝夹带未知字段或嵌套认证参数。
                document = read_record(path)
                if (document.keys() != {"prices"} or not isinstance(document["prices"], list)
                        or any(not isinstance(row, dict) or row.keys() - PRICE_FIELDS
                               or any(value is not None and not isinstance(value, str) for value in row.values())
                               for row in document["prices"])):
                    raise MaintenanceError("unknown_price_settings")
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
    write_record(data / "settings.json", install.safe_config())


def register(install: Installation, folder: Path, manifest: dict) -> None:
    """只登记当前安装的快照。回执不授予迁移或激活权。"""
    if manifest["installation"] != install.identity:
        raise MaintenanceError("different_installation")
    record = {"snapshot_id": manifest["snapshot_id"], "installation": install.identity,
              "checked_at": datetime.now(UTC).isoformat(), "program": manifest["program"],
              "schema": manifest["validation"]["schema"], "digest": digest(folder / MANIFEST),
              "usage": "usage" in manifest["members"], "location": str(folder),
              "config_path": str(install.config_path) if install.config_path else None}
    try:
        write_record(install.state / RECEIPT, record)
    except OSError as error:
        raise MaintenanceError("published_not_registered") from error


@contextmanager
def _output(install: Installation, target: Path, *, rollback: bool = False, stage: bool = False) -> Iterator[Path]:
    """临时目录和最终目标都在写入前预留。安装内的回退包已由控制目录的归属保护。"""
    ident = uuid4().hex
    work = trusted_path(target.with_name(".dotclaw-copy-" + ident))
    outputs = {"output-" + ident: target, "copy-" + ident: work}
    if install.binding == "desktop" and not stage and target.parent == install.root / "operations-backups":
        # 桌面更新在建父目录前已预留整个输出根，临时副本和正式目录复用同一归属。
        outputs = {"desktop-updates": target.parent}
    with ExitStack() as cleanup:
        if not rollback:
            reserve_resources(install.database, outputs, release=cleanup)
        work.mkdir(mode=0o700)
        cleanup.callback(shutil.rmtree, work)
        bundle = work / "data"
        bundle.mkdir(mode=0o700)
        yield bundle
        if not rollback:
            reserve_resources(install.database, outputs, check_only=True)
        if target.exists():
            if not stage:
                raise MaintenanceError("target_exists")
            target.rmdir()
        publish(bundle, target)


def create(install: Installation, target: Path, owner: BinaryIO, *, as_rollback: bool = False) -> dict:
    """锁必须来自 W 的 acquire_storage，调用者保持持有直到登记完成。"""
    verify_owner(install.database, owner)
    require_idle(install.database)
    target = trusted_path(target)
    if as_rollback:
        if target.parent.parent != install.state / "changes" or target.name != "before":
            raise MaintenanceError("invalid_rollback_location")
    else:
        install.check_layout(target)
    if target.exists():
        raise MaintenanceError("target_exists")
    install.claim_resources(owner)
    from .restore import verify_publication
    verify_publication(install, owner)
    before = source_state(install)
    _space(target, 2 * sum(record["size"] for record in before["files"].values()))
    with _output(install, target, rollback=as_rollback) as bundle:
        data = bundle / "data"
        _copy_source(install, data)
        manifest = {"format": FORMAT, "status": "complete", "program": PROGRAM,
                    "created_at": datetime.now(UTC).isoformat(), "installation": install.identity,
                    "snapshot_id": uuid4().hex, "source": before, "members": _bundle_members(data),
                    "validation": validate_dataset(data, original=(install.sessions, install.runtime),
                                                   database=install.database),
                    "exclusions": list(EXTERNAL),
                    "omissions": [] if (data / "usage").is_file() else ["usage_not_enabled"]}
        write_record(bundle / MANIFEST, manifest)
        verify(bundle)
        sync_copy(bundle)
        if before != source_state(install):
            raise MaintenanceError("source_changed")
    if not as_rollback:
        register(install, target, manifest)
    return manifest


def stage(install: Installation, folder: Path, target: Path, owner: BinaryIO | None = None) -> dict:
    """复制到独立空目录，在新副本重新核对。不会加载包内项目代码或更新正式库。"""
    if owner is None:
        from ..bootstrap.storage_lock import acquire_storage
        with acquire_storage(checked_database(install.database)) as handle:
            return stage(install, folder, target, handle)
    verify_owner(install.database, owner)
    require_idle(install.database)
    folder, target = trusted_path(folder), trusted_path(target)
    install.check_layout(folder, target)
    install.claim_resources(owner)
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise MaintenanceError("target_not_empty")
    manifest = verify(folder)
    _space(target, sum(record["size"] for record in manifest["members"].values()))
    with _output(install, target, stage=True) as bundle:
        shutil.copyfile(folder / MANIFEST, bundle / MANIFEST)
        shutil.copytree(folder / "data", bundle / "data", symlinks=True)
        if verify(bundle) != manifest:
            raise MaintenanceError("snapshot_changed")
        stage_id = uuid4().hex
        write_record(bundle / "stage.json", {"stage_id": stage_id, "manifest": fingerprint(manifest)})
        sync_copy(bundle)
        # 先使先前发出的确认作废。即使目标仍指向旧副本，也必须重新审阅。
        write_record(install.state / "stage-generation.json", {"generation": stage_id})
    return manifest


def last_verified(install: Installation) -> dict | None:
    """页面只展示上次完成登记的时间与范围，不接触可能离线的备份介质。"""
    path = install.state / RECEIPT
    if not path.is_file():
        return None
    value = read_record(path)
    if value.get("installation") != install.identity:
        return None
    return {key: value[key] for key in ("checked_at", "program", "schema", "usage")}


def inspect(install: Installation, *, doctor: bool = False) -> dict:
    """只读检查文件头和布局。活库有日志时不让 SQLite 在原件上自动恢复。"""
    install.check_layout()
    blockers = []
    if (install.state / "switch.json").exists():
        blockers.append("switch_interrupted")
    checks = []
    if doctor:
        checks.append({"component": "configuration", "state": "readable"})
        if install.binding == "desktop":
            checks.append({"component": "model", "state": "desktop_managed"})
            checks.append({"component": "memory", "state": "desktop_managed"})
        else:
            raw = yaml.load(install.config_path.read_text(encoding="utf-8"), Loader=_ConfigLoader)
            model = bool(raw.get("llm", {}).get("clients"))
            if trusted_path(install.root / "model_router_config.yaml").is_file():
                model = bool(install.static_routes()["chat"])
            checks.extend({"component": key, "state": "configured_unverified" if enabled else "disabled"}
                          for key, enabled in (("model", model), ("memory", raw.get("shared_memory"))))
    for key in DATABASES:
        path = install.mutable[key]
        if not path.is_file():
            if key == "business" or (key == "usage" and usage_expected(install)):
                blockers.append(key + "_missing")
            continue
        with path.open("rb") as stream:
            header = stream.read(100)
        if len(header) != 100 or not header.startswith(b"SQLite format 3\x00"):
            blockers.append(key + "_invalid")
            continue
        schema = int.from_bytes(header[60:64], "big")
        if any(p.exists() and p.stat().st_size for p in group(path)[1:]):
            blockers.append(key + "_offline_check_required")
        elif key == "business" and not 1 <= schema <= 13:
            blockers.append("unsupported_schema")
        checks.append({"component": key, "schema": schema})
    size = sum(p.stat().st_size for _, p in files(install)) if not blockers else None
    return {"status": "blocked" if blockers else "ok", "checked_at": datetime.now(UTC).isoformat(),
            "checks": checks, "blockers": blockers, "omissions": list(EXTERNAL),
            "estimated_bytes": size * 2 if size is not None else None, "exclusive": False,
            "next": "preserve_and_check_offline" if blockers else "stop_writers_before_backup"}
