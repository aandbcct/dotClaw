"""在副本上校验数据库和跨文件引用。这里只调用已有仓储的纯读取路径。"""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from ..assistant.history.schema import validate_history_schema
from ..awareness.schema import validate_v11
from ..personal_tasks.calendar_schema import validate_v12
from ..personal_tasks.repository import PersonalTaskStorageError
from ..runtime.adapters._file_support import migration_ready
from ..runtime.adapters.approval_repository import ApprovalRepositoryAdapter
from ..runtime.adapters.checkpoint_repository import CheckpointRepositoryAdapter
from ..runtime.adapters.run_repository import RunRepositoryAdapter
from ..runtime.application.ports import RunPersistenceError
from ..runtime.domain.facts import ApprovalStatus
from ..runtime.domain.tool_recovery import ToolCallState, ToolEffectCertainty
from ..session.session import Session
from ..shared_memory.capture import auto_request_id
from .inventory import MaintenanceError, digest, group, member, trusted_path
from .schema import VERSION, validate_v13


def snapshot_db(source: Path, destination: Path) -> None:
    """连同日志复制到私有目录。仅在临时副本回滚热日志、读 WAL 并使用 SQLite 备份。"""
    if not source.is_file():
        raise MaintenanceError("database_missing")
    with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
        local = Path(folder) / "db"
        for original, target in zip(group(source), group(local)):
            if trusted_path(original).is_file():
                shutil.copyfile(original, target)
        with closing(sqlite3.connect(local, timeout=0)) as src, closing(sqlite3.connect(destination)) as dst:
            src.execute("PRAGMA trusted_schema=OFF")
            src.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")


def readonly_db(path: Path) -> sqlite3.Connection:
    """只用于已经脱离伴随文件的离线快照，绝不能对活库忽略 WAL。"""
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    db.execute("PRAGMA trusted_schema=OFF")
    db.row_factory = sqlite3.Row
    return db


def _tables(db: sqlite3.Connection, *, check_contents: bool = True) -> set[str]:
    if check_contents and ([row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]
                           or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
        raise MaintenanceError("database_integrity")
    return {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def runtime_facts(runtime: Path, sessions: Path) -> tuple[set[str], list[str], dict[str, set[tuple[str, str]]]]:
    """解码与运行恢复使用相同的严格文件格式，既不构造宿主，也不补偿提交。"""
    risks: set[str] = set()
    receipts: dict[str, set[tuple[str, str]]] = {"approval": set(), "tool": set(), "memory": set()}
    required_approvals: set[tuple[str, str]] = set()
    saved_approvals: set[tuple[str, str]] = set()
    repository = RunRepositoryAdapter(runtime)
    checkpoints = CheckpointRepositoryAdapter(runtime)
    approvals = ApprovalRepositoryAdapter(runtime)
    records = {run.run_id: run for run in repository._all_runs_sync()}
    for directory in (runtime / "runs").glob("*"):
        if directory.is_dir() and directory.name not in records:
            raise MaintenanceError("run_missing")
    for run in records.values():
        key = run.scope, run.run_id
        if any(parent and parent not in records for parent in (run.parent_run_id, run.root_run_id)):
            raise MaintenanceError("run_parent_missing")
        ancestor = run
        seen = set()
        while ancestor.parent_run_id:
            if ancestor.run_id in seen or ancestor.parent_run_id not in records:
                raise MaintenanceError("run_parent_invalid")
            seen.add(ancestor.run_id)
            ancestor = records[ancestor.parent_run_id]
        if run.root_run_id and run.root_run_id != ancestor.run_id:
            raise MaintenanceError("run_parent_invalid")
        messages = repository._load_messages_sync(*key)
        versions = repository._load_context_versions_sync(*key)
        if run.active_context_version is not None and run.active_context_version not in {v.version for v in versions}:
            raise MaintenanceError("context_reference")
        message_ids = {m.message_id for m in messages}
        events = repository._load_events_sync(*key)
        ledger = repository._load_tool_ledger_sync(*key)
        checkpoint = checkpoints._load_sync(*key)
        if checkpoint and checkpoint.run_id != run.run_id:
            raise MaintenanceError("checkpoint_reference")
        success = repository._load_success_commit_intent_sync(*key)
        cancel = repository._load_cancellation_intent_sync(*key)
        repository._load_cancellation_sync(*key)
        if (success and (success.run.scope, success.run.run_id) != key) or (success and cancel):
            raise MaintenanceError("commit_reference")
        if success or cancel or run.success_commit_intent:
            risks.add("pending_commit")
        if ledger and ledger.pending_projection:
            intent = ledger.pending_projection
            if (intent.run.scope, intent.run.run_id) != key:
                raise MaintenanceError("commit_reference")
            risks.add("pending_commit")
            message_ids.update(m.message_id for m in intent.messages)
            if intent.approval:
                saved_approvals.add((intent.approval.run_id, intent.approval.approval_id))
        if any(not message_ids.issuperset(event.message_ids) for event in events):
            raise MaintenanceError("message_reference")
        if not run.state.is_ended():
            risks.add("active_run")
        elif run.input_message_id not in message_ids or (
            run.final_message_id and run.final_message_id not in message_ids
        ):
            raise MaintenanceError("message_reference")
        if ledger:
            for call in ledger.calls:
                if (call.source_message_id not in message_ids or (call.result and call.result.message_id
                        and call.result.message_id not in message_ids)):
                    raise MaintenanceError("tool_reference")
                if call.approval_id:
                    required_approvals.add((run.run_id, call.approval_id))
                receipts["tool"].add((f"{run.run_id}:{call.call.call_id}", call.state.value))
                if (call.state in (ToolCallState.STARTED, ToolCallState.UNCERTAIN)
                        or (call.result and call.result.effect_certainty == ToolEffectCertainty.UNKNOWN)):
                    risks.add("tool_effect_unknown")
                elif call.state in (ToolCallState.PENDING, ToolCallState.WAITING_CHILD, ToolCallState.WAITING_APPROVAL):
                    risks.add("pending_tool")
        if run.memory and run.memory.get("session"):
            deliveries = run.memory.get("delivery")
            if deliveries is None or any(item.get("retryable") or item["status"] in (
                "unknown", "pending", "running"
            ) for item in deliveries):
                risks.add("memory_delivery")
            for item in deliveries or ():
                request_id = item["request_id"] if "request_id" in item else auto_request_id(run)
                receipts["memory"].add((request_id, item["status"]))
    for path in (runtime / "approvals").glob("*.json"):
        record = approvals._load_sync(path.stem)
        if (record is None or record.approval_id != path.stem or record.run_id not in records
                or records[record.run_id].scope != record.scope):
            raise MaintenanceError("approval_reference")
        if record.status != ApprovalStatus.CONSUMED:
            risks.add("pending_approval")
        saved_approvals.add((record.run_id, record.approval_id))
        receipts["approval"].add((record.approval_id, record.status.value))
    if required_approvals - saved_approvals:
        raise MaintenanceError("approval_reference")
    for path in runtime.glob("*/conversation.json"):
        repository._load_conversation_sync(path.parent.name)
    for path in sessions.glob("*/session.json"):
        session = Session.from_dict(json.loads(path.read_text(encoding="utf-8")))
        if session.id != path.parent.name:
            raise MaintenanceError("session_reference")
    return set(records), sorted(risks), receipts


def _artifacts(db: sqlite3.Connection, jobs: Path) -> None:
    for job_id, execution_id, relative, size, checksum in db.execute("""
        SELECT e.job_id,a.execution_id,a.relative_path,a.size_bytes,a.sha256
        FROM background_artifacts a JOIN background_executions e ON a.execution_id=e.id
    """):
        if len(member(job_id).parts) != 1 or len(member(execution_id).parts) != 1:
            raise MaintenanceError("artifact_reference")
        path = jobs / job_id / "executions" / execution_id / "artifacts" / member(relative)
        if not path.is_file() or path.stat().st_size != size or digest(path) != checksum:
            raise MaintenanceError("artifact_missing")


def validate_business(db: sqlite3.Connection, *, check_contents: bool = True) -> tuple[int, set[str]]:
    """离线校验和巡检复查用同一套只读表结构及约束。"""
    from ..assistant.sqlite_repository import validate_assistant_schema
    from ..personal_tasks.followup_repository import validate_followup_schema
    from ..personal_tasks.sqlite_repository import (
        BACKGROUND_COLUMNS, BACKGROUND_INDEXES, CONTROL_COLUMNS, CONTROL_INDEXES, PLANNING_COLUMNS,
        REMINDER_COLUMNS, REMINDER_INDEXES, TASK_COLUMNS,
    )

    tables = _tables(db, check_contents=check_contents)
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if not 1 <= version <= VERSION:
        raise MaintenanceError("unsupported_schema")
    required = {"personal_tasks"}
    if version >= 2:
        required.update(("notifications", "notification_deliveries", "reminder_occurrences"))
    if version >= 7:
        required.update(("background_executions", "background_artifacts"))
    if version >= 8:
        required.add("assistant_turns")
    if version >= 11:
        required.update(("awareness_sources", "attentions"))
    if version >= 13:
        required.add("operation_incidents")
    if not required <= tables:
        raise MaintenanceError("schema_incomplete")
    indexes = {r[0] for r in db.execute("SELECT sql FROM sqlite_schema WHERE type='index'")}
    try:
        for since, projections, required_indexes in (
            (1, (PLANNING_COLUMNS if version >= 4 else TASK_COLUMNS,), ()),
            (2, REMINDER_COLUMNS, REMINDER_INDEXES),
            (7, BACKGROUND_COLUMNS, BACKGROUND_INDEXES),
            (10, CONTROL_COLUMNS, CONTROL_INDEXES),
        ):
            if version < since:
                continue
            if not indexes.issuperset(required_indexes):
                raise MaintenanceError("schema_incomplete")
            for query in projections:
                db.execute(query)
        if version >= 3:
            validate_assistant_schema(db, schema_version=version)
        if version >= 5:
            validate_followup_schema(db, schema_version=version)
        if version >= 9:
            validate_history_schema(db)
        if version >= 11:
            validate_v11(db)
        if version >= 12:
            validate_v12(db)
        if version >= 13:
            validate_v13(db)
    except sqlite3.OperationalError as error:
        # 固定查询缺表、缺列属于结构损坏。临时占用和 I/O 错误留给调用方重试。
        if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR:
            raise
        raise MaintenanceError("schema_incomplete") from error
    return version, required


def validate_usage(db: sqlite3.Connection, database: Path | None = None) -> None:
    """从当前写入者的建库语句生成期望结构，不单独维护列清单。"""
    from .usage import validate_usage_rows, validate_usage_schema, verify_usage_binding

    _tables(db)
    try:
        validate_usage_schema(db)
    except sqlite3.IntegrityError as error:
        raise MaintenanceError("usage_schema") from error
    validate_usage_rows(db)
    if database is not None:
        verify_usage_binding(database, db.execute("SELECT enabled_at FROM usage_meta").fetchone()[0])


def validate_migration(sessions: Path, runtime: Path, database: Path, *,
                       original: tuple[Path, Path] | None = None) -> None:
    """备份与恢复审阅都要核对两端迁移证据，数据库只读隔离快照。"""
    from ..runtime.migrate_storage import verify_migrated_backup

    try:
        if not migration_ready(sessions, runtime, original=original):
            raise MaintenanceError("migration_binding")
        verify_migrated_backup(sessions, runtime, database)
    except (RunPersistenceError, FileNotFoundError, ValueError, KeyError, TypeError) as error:
        raise MaintenanceError("migration_binding") from error


def validate_dataset(folder: Path, *, original: tuple[Path, Path] | None = None, database: Path | None = None) -> dict:
    """校验逻辑根下的静止副本，返回可复核的版本、行数和未收尾类别。"""
    try:
        validate_migration(folder / "sessions", folder / "runtime", folder / "business", original=original)
        runs, risks, _ = runtime_facts(folder / "runtime", folder / "sessions")
        with closing(readonly_db(folder / "business")) as db:
            version, required = validate_business(db)
            if version >= 7:
                _artifacts(db, folder / "jobs")
                for row in db.execute("SELECT run_id FROM background_executions WHERE state='dispatched'"):
                    if row[0] not in runs:
                        raise MaintenanceError("execution_reference")
            if version >= 8:
                for row in db.execute("SELECT run_id,phase FROM assistant_turns"):
                    if row[1] == "active" and row[0] not in runs:
                        raise MaintenanceError("turn_reference")
            counts = {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in sorted(required)}
        if (folder / "usage").exists():
            with closing(readonly_db(folder / "usage")) as db:
                validate_usage(db, database)
                for name in ("logical_calls", "attempts"):
                    counts[name] = db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
        media = list((folder / "sessions").rglob("media.sqlite3"))
        if (folder / "assistant_media").is_file():
            media.append(folder / "assistant_media")
        for path in media:
            with closing(readonly_db(path)) as db:
                if ("items" not in _tables(db) or [r[1] for r in db.execute("PRAGMA table_info(items)")] !=
                        ["id", "name", "revision", "turns", "notice", "updated", "original", "parsed"]
                        or db.execute("""SELECT 1 FROM items WHERE NOT json_valid(turns)
                                          OR json_type(turns)!='array' LIMIT 1""").fetchone()):
                    raise MaintenanceError("media_schema")
                counts["media"] = counts.get("media", 0) + db.execute("SELECT count(*) FROM items").fetchone()[0]
        return {"schema": version, "counts": counts, "runs": len(runs), "risks": risks}
    except (RunPersistenceError, PersonalTaskStorageError, ValueError, TypeError, KeyError,
            UnicodeError, sqlite3.Error) as error:
        raise MaintenanceError("invalid_dataset") from error
