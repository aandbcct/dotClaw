"""本机离线运行维护。没有 HTTP 写入口，也不会创建宿主或加载业务凭据。"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import yaml

from . import backup, restore
from .inventory import PROGRAM, Installation, MaintenanceError, checked_database, require_idle
from .reconciliation import staged_work
from .schema import VERSION


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="本机维护。创建与切换前请先停止所有写入者及自动重启。")
    parser.add_argument("--config", type=Path, required=True, help="当前安装配置文件")
    parser.add_argument("--desktop-root", type=Path, help="本地托管桌面的数据目录，--config 指向配套资源模板")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("doctor", help="纯读核对配置、路径与存储状态")
    backups = modes.add_parser("backup").add_subparsers(dest="action", required=True)
    backups.add_parser("inspect", help="估算空间和列出不随包保存的项目")
    backups.add_parser("create").add_argument("--to", type=Path, required=True)
    verify = backups.add_parser("verify")
    verify.add_argument("--from", dest="source", type=Path, required=True)
    verify.add_argument("--register", action="store_true", help="验证成功后持锁重新登记本机回执")
    actions = modes.add_parser("restore").add_subparsers(dest="action", required=True)
    stage = actions.add_parser("stage")
    stage.add_argument("--from", dest="source", type=Path, required=True)
    stage.add_argument("--to", type=Path, required=True)
    direction = actions.add_parser("review").add_mutually_exclusive_group(required=True)
    direction.add_argument("--staged", type=Path)
    direction.add_argument("--rollback")
    activate = actions.add_parser("activate")
    activate.add_argument("--staged", type=Path, required=True)
    activate.add_argument("--confirm", required=True)
    rollback = actions.add_parser("rollback")
    rollback.add_argument("--change", required=True)
    rollback.add_argument("--confirm", required=True)
    actions.add_parser("recover", help="仅撤回未提交的切换，不能用于主动回退")
    return parser


def _summary(manifest: dict) -> dict:
    return {"snapshot_id": manifest["snapshot_id"], "checks": manifest["validation"],
            "omissions": manifest["omissions"] + manifest["exclusions"], "program": manifest["program"]}


def execute(args: argparse.Namespace) -> dict:
    """只在写入命令取得独占权。暂存更新本机确认代次，不修改业务数据。"""
    install = Installation.read(args.config, desktop_root=args.desktop_root)
    if args.mode == "doctor" or args.action == "inspect":
        return backup.inspect(install, doctor=args.mode == "doctor")
    if args.action == "verify" and not args.register:
        return _summary(backup.verify(args.source))

    # 只读诊断不依赖宿主装配，写命令才加载宿主的唯一存储锁实现。
    from ..bootstrap.storage_lock import acquire_storage, StorageInUseError

    try:
        with acquire_storage(checked_database(install.database)) as owner:
            if args.action == "recover":
                return {"recovered": restore.recover(install, owner)}
            require_idle(install.database)
            if args.action == "stage":
                manifest = backup.stage(install, args.source, args.to, owner)
                mapping = {}
                for name, path in {**install.mutable, **install.reference}.items():
                    present = any(key == name or key.startswith(name + "/") for key in manifest["members"])
                    replace = name in (*backup.DATABASES, *backup.TREES)
                    mapping[name] = {"staged": "data/" + name if present else None, "target": str(path),
                                     "action": ("replace" if present else "remove") if replace else "keep_current"}
                return {**_summary(manifest), "mapping": mapping, "target_program": PROGRAM,
                        "target_schema": VERSION, "same_installation": manifest["installation"] == install.identity,
                        "version_match": manifest["program"] == PROGRAM and manifest["validation"]["schema"] == VERSION,
                        "unfinished": staged_work(args.to / "data", manifest["validation"]),
                        "impact": "isolated_only", "next": "review_before_switch"}
            if args.action == "verify":
                manifest = backup.verify(args.source)
                install.claim_resources(owner)
                backup.register(install, args.source.resolve(), manifest)
                return _summary(manifest)
            if args.action == "create":
                return _summary(backup.create(install, args.to, owner))
            if args.action == "review":
                return restore.review(install, owner, staged=args.staged, rollback=args.rollback)
            if args.action == "activate":
                return {"change": restore.switch(install, owner, args.confirm, staged=args.staged)}
            return {"change": restore.switch(install, owner, args.confirm, rollback=args.change)}
    except StorageInUseError as error:
        raise MaintenanceError("storage_in_use") from error


def main(argv: list[str] | None = None) -> int:
    """命令行错误保持有限分类，不把解析错误和异常原文带到可分享输出。"""
    args = _parser().parse_args(argv)
    # 通用解析器的兼容性警告可能引用未知的用户字段；命令行只输出固定类别。
    config_log = logging.getLogger("dotclaw.config")
    previous = config_log.disabled
    config_log.disabled = True
    try:
        result = execute(args)
    except MaintenanceError as error:
        result = {"status": "blocked", "blockers": [str(error)]}
    except (OSError, sqlite3.Error):
        result = {"status": "blocked", "blockers": ["storage_unavailable"]}
    except (ValueError, TypeError, KeyError, yaml.YAMLError):
        result = {"status": "blocked", "blockers": ["invalid_data"]}
    finally:
        config_log.disabled = previous
    report = {"status": "ok", "checked_at": datetime.now(UTC).isoformat(), "checks": [],
              "omissions": [], "blockers": [], **result}
    if report["status"] == "blocked" and "next" not in report:
        blocker = report["blockers"][0]
        report["next"] = {
            "config_invalid": "check_config", "config_missing": "check_config", "router_invalid": "check_config",
            "unresolved_location": "check_storage_paths", "storage_in_use": "stop_writers_before_backup",
            "switch_interrupted": "restore_recover", "replay_risk": "reconcile_external_results",
            "review_required": "restore_review", "review_changed": "restore_review",
            "published_not_registered": "backup_verify_register",
        }.get(blocker, "preserve_and_check_offline")
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["status"] in ("ok", "ready") else 1


if __name__ == "__main__":
    raise SystemExit(main())
