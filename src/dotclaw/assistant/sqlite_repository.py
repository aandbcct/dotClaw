"""助理记录仓储及共享 SQLite 事务上下文。"""

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from .models import (AssistantOperation, AssistantOperationResult, AssistantRequest, AssistantResultSet,
                     FollowupCheckData, FollowupDetailData, SourceReceipt)
from ..awareness.models import AttentionReceipt
from ..personal_tasks.notification_access import Visibility
from ..personal_tasks.repository import PersonalTaskStorageError


class AssistantStorageError(PersonalTaskStorageError):
    """助理持久化结构或数据库操作失败。"""


class AssistantRequestConflict(RuntimeError):
    """请求不存在、版本冲突或状态不允许修改。"""


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def migrate_assistant_schema(connection: sqlite3.Connection) -> None:
    """在调用方事务内创建助理三张表及索引。"""
    try:
        connection.execute("""CREATE TABLE IF NOT EXISTS assistant_requests (
            id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('create_task','update_task','change_status','reminder','batch')),
            summary TEXT NOT NULL CHECK(length(summary)<=200),
            status TEXT NOT NULL CHECK(status IN ('awaiting_input','awaiting_confirmation','resolved','abandoned')),
            payload_json TEXT NOT NULL, source_refs_json TEXT NOT NULL, proposal_json TEXT,
            proposal_hash TEXT, proposal_run_id TEXT, result_refs_json TEXT NOT NULL DEFAULT '[]',
            version INTEGER NOT NULL CHECK(version>=1), created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        connection.execute("""CREATE TABLE IF NOT EXISTS assistant_operations (
            operation_key TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL, origin TEXT NOT NULL DEFAULT 'tool' CHECK(origin IN ('tool','web')),
            run_id TEXT, call_id TEXT, tool_name TEXT NOT NULL, arguments_hash TEXT NOT NULL,
            request_id TEXT, result_json TEXT NOT NULL, created_at TEXT NOT NULL,
            CHECK((origin='tool' AND run_id IS NOT NULL AND call_id IS NOT NULL) OR
                  (origin='web' AND request_id IS NOT NULL AND run_id IS NULL AND call_id IS NULL)))""")
        connection.execute("""CREATE TABLE IF NOT EXISTS assistant_result_sets (
            id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL,
            call_id TEXT NOT NULL, items_json TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(session_id,run_id,call_id))""")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_assistant_requests_session_status_updated ON assistant_requests(session_id,status,updated_at DESC,id ASC)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_assistant_operations_session_run_created ON assistant_operations(session_id,run_id,created_at,operation_key)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_assistant_result_sets_session_created ON assistant_result_sets(session_id,created_at,id)")
    except sqlite3.Error as error:
        raise AssistantStorageError("助理数据库迁移失败") from error


def validate_assistant_schema(connection: sqlite3.Connection, *, schema_version: int = 3) -> None:
    """只读核对助理业务表。v8 后沿用原表，但归属列和索引均改名。"""
    owner = "assistant_id" if schema_version >= 8 else "session_id"
    scope = "owner" if schema_version >= 8 else "session"
    for query in (
        f"SELECT id,{owner},kind,summary,status,payload_json,source_refs_json,proposal_json,proposal_hash,proposal_run_id,result_refs_json,version,created_at,updated_at FROM assistant_requests LIMIT 0",
        f"SELECT operation_key,{owner},run_id,call_id,tool_name,arguments_hash,request_id,result_json,created_at FROM assistant_operations LIMIT 0",
        f"SELECT id,{owner},run_id,call_id,items_json,created_at FROM assistant_result_sets LIMIT 0",
    ):
        try:
            connection.execute(query)
        except sqlite3.Error as error:
            raise AssistantStorageError("v3助理数据库结构缺失或不兼容") from error
    indexes = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    if not {f"idx_assistant_requests_{scope}_status_updated", f"idx_assistant_operations_{scope}_run_created",
            f"idx_assistant_result_sets_{scope}_created"}.issubset(indexes):
        raise AssistantStorageError("v3助理数据库索引缺失")
    operation_columns = {row[1] for row in connection.execute("PRAGMA table_info(assistant_operations)")}
    if schema_version >= 5 or "origin" in operation_columns:
        try:
            connection.execute(f"SELECT operation_key,{owner},origin,run_id,call_id,tool_name,arguments_hash,request_id,result_json,created_at FROM assistant_operations LIMIT 0")
        except sqlite3.Error as error:
            raise AssistantStorageError("v5助理操作回执结构不兼容") from error
        operation_sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='assistant_operations'").fetchone()[0]
        normalized_sql = "".join(operation_sql.lower().split())
        if "origin='tool'andrun_idisnotnullandcall_idisnotnull" not in normalized_sql or "origin='web'andrequest_idisnotnullandrun_idisnullandcall_idisnull" not in normalized_sql:
            raise AssistantStorageError("v5助理操作回执来源约束缺失")


def migrate_followup_request_kind(connection: sqlite3.Connection) -> None:
    """在 v5 事务中仅扩展未结请求类型约束。"""
    sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='assistant_requests'").fetchone()[0]
    if "'followup'" in sql:
        return
    connection.execute("DROP INDEX IF EXISTS idx_assistant_requests_session_status_updated")
    connection.execute("ALTER TABLE assistant_requests RENAME TO assistant_requests_v4")
    connection.execute("""CREATE TABLE assistant_requests (
        id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('create_task','update_task','change_status','reminder','batch','followup')),
        summary TEXT NOT NULL CHECK(length(summary)<=200),
        status TEXT NOT NULL CHECK(status IN ('awaiting_input','awaiting_confirmation','resolved','abandoned')),
        payload_json TEXT NOT NULL, source_refs_json TEXT NOT NULL, proposal_json TEXT,
        proposal_hash TEXT, proposal_run_id TEXT, result_refs_json TEXT NOT NULL DEFAULT '[]',
        version INTEGER NOT NULL CHECK(version>=1), created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    connection.execute("INSERT INTO assistant_requests SELECT * FROM assistant_requests_v4")
    connection.execute("DROP TABLE assistant_requests_v4")
    connection.execute("CREATE INDEX idx_assistant_requests_session_status_updated ON assistant_requests(session_id,status,updated_at DESC,id ASC)")


class SqliteAssistantTransaction:
    """每次助理操作专用的串行写事务。"""

    def __init__(self, db_path: Path):
        self._db_path = db_path
        self.connection: sqlite3.Connection | None = None

    def _open(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self._db_path, timeout=5.0, isolation_level=None, check_same_thread=False)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE")
            return connection
        except BaseException:
            connection.close()
            raise

    async def __aenter__(self) -> sqlite3.Connection:
        self.connection = await asyncio.to_thread(self._open)
        return self.connection

    @staticmethod
    def _finish(connection: sqlite3.Connection, commit: bool) -> None:
        try:
            connection.execute("COMMIT" if commit else "ROLLBACK")
        except sqlite3.Error:
            if commit and connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    async def __aexit__(self, exc_type, exc, traceback) -> Literal[False]:
        if self.connection is not None:
            await asyncio.to_thread(self._finish, self.connection, exc_type is None)
            self.connection = None
        return False


def project_operation_result(connection: sqlite3.Connection, result: AssistantOperationResult,
                            visible: Visibility | None) -> AssistantOperationResult:
    """回执证明当时的操作结果，不授予当前读者读取原始依据的权限。"""
    data = result.data
    if isinstance(data, SourceReceipt):
        # 试读尚无可查来源，不能通过通用运行结果页重新取得试读引用。
        if not data.id or not visible or not visible(connection, data.id):
            return result.model_copy(update={"data": None})
    if isinstance(data, AttentionReceipt):
        from ..background.work_links import attention_visible, check_visible

        if (not visible or not attention_visible(connection, data.id, visible)
                or data.check_id and not check_visible(connection, data.check_id, visible)):
            return result.model_copy(update={"data": None})
    if isinstance(data, FollowupDetailData):
        from ..personal_tasks.followup_repository import visible_detail

        detail = visible_detail(connection, data.detail, visible)
        return result.model_copy(update={"data": data.model_copy(update={"detail": detail})})
    if isinstance(data, FollowupCheckData):
        # 仅返回重试受理及运行标识，恢复专用原文仍由检查仓储持有。
        check = replace(data.check, input=None, request=None, decision=None, error_message=None)
        return result.model_copy(update={"data": data.model_copy(update={"check": check})})
    return result


class SqliteAssistantRepository:
    def __init__(self, db_path: Path):
        self._db_path = db_path

    @property
    def db_path(self) -> Path:
        """返回本仓储使用的数据库路径，供同一数据库的只读组件显式装配。"""
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        connection = None
        try:
            connection = sqlite3.connect(self._db_path, timeout=5.0, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            return connection
        except sqlite3.Error as error:
            if connection is not None:
                connection.close()
            raise AssistantStorageError("打开助理数据库失败") from error

    @staticmethod
    def _request(row: sqlite3.Row) -> AssistantRequest:
        try:
            data = {
                "id": row["id"], "assistant_id": row["assistant_id"], "kind": row["kind"],
                "summary": row["summary"], "status": row["status"],
                "payload": json.loads(row["payload_json"]), "source_refs": json.loads(row["source_refs_json"]),
                "proposal": json.loads(row["proposal_json"]) if row["proposal_json"] is not None else None,
                "proposal_hash": row["proposal_hash"], "proposal_run_id": row["proposal_run_id"],
                "result_refs": json.loads(row["result_refs_json"]), "version": row["version"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
            }
            return AssistantRequest.model_validate_json(json.dumps(data, ensure_ascii=False))
        except (json.JSONDecodeError, ValidationError, ValueError, TypeError) as error:
            raise AssistantStorageError("助理请求 JSON 数据损坏或结构未知") from error

    @staticmethod
    def _operation(row: sqlite3.Row) -> AssistantOperation:
        try:
            result = json.loads(row["result_json"])
            data = {
                "operation_key": row["operation_key"], "assistant_id": row["assistant_id"],
                "origin": row["origin"] if "origin" in row.keys() else "tool",
                "run_id": row["run_id"], "call_id": row["call_id"], "tool_name": row["tool_name"],
                "arguments_hash": row["arguments_hash"], "request_id": row["request_id"],
                "result": result, "created_at": row["created_at"],
            }
            return AssistantOperation.model_validate_json(json.dumps(data, ensure_ascii=False))
        except (json.JSONDecodeError, ValidationError, ValueError, TypeError) as error:
            raise AssistantStorageError("助理回执 JSON 数据损坏或结构未知") from error

    @staticmethod
    def _result_set(row: sqlite3.Row) -> AssistantResultSet:
        try:
            data = {
                "id": row["id"], "assistant_id": row["assistant_id"], "run_id": row["run_id"],
                "call_id": row["call_id"], "items": json.loads(row["items_json"]),
                "created_at": row["created_at"],
            }
            return AssistantResultSet.model_validate_json(json.dumps(data, ensure_ascii=False))
        except (json.JSONDecodeError, ValidationError, ValueError, TypeError) as error:
            raise AssistantStorageError("助理结果快照 JSON 数据损坏或结构未知") from error

    async def get_request(self, assistant_id: str, id: str, *, connection: sqlite3.Connection | None = None) -> AssistantRequest | None:
        return await asyncio.to_thread(self._get_request_sync, assistant_id, id, connection)

    def _get_request_sync(self, assistant_id: str, id: str, connection: sqlite3.Connection | None) -> AssistantRequest | None:
        owned = connection is None
        connection = connection or self._connect()
        try:
            row = connection.execute("SELECT * FROM assistant_requests WHERE assistant_id=? AND id=?", (assistant_id, id)).fetchone()
            return self._request(row) if row else None
        except sqlite3.Error as error:
            raise AssistantStorageError("读取助理请求失败") from error
        finally:
            if owned: connection.close()

    async def list_requests(self, assistant_id: str, *, keyword: str, offset: int, limit: int, statuses: tuple[str, ...] | None, connection: sqlite3.Connection | None = None,
                            calendar_origin: str | None = None) -> tuple[list[AssistantRequest], int]:
        return await asyncio.to_thread(self._list_requests_sync, assistant_id, keyword, offset, limit, statuses, connection, calendar_origin)

    def _list_requests_sync(self, assistant_id: str, keyword: str, offset: int, limit: int, statuses: tuple[str, ...] | None, connection: sqlite3.Connection | None,
                            calendar_origin: str | None) -> tuple[list[AssistantRequest], int]:
        owned = connection is None
        connection = connection or self._connect()
        try:
            clauses, values = ["assistant_id=?"], [assistant_id]
            if calendar_origin is not None:
                clauses.append("(json_extract(payload_json,'$.calendar_review') IS NULL OR "
                               "json_extract(payload_json,'$.calendar_review.origin')=?)")
                values.append(calendar_origin)
            if keyword:
                clauses.append("summary LIKE ?"); values.append(f"%{keyword}%")
            if statuses is not None:
                clauses.append("status IN (" + ",".join("?" for _ in statuses) + ")"); values.extend(statuses)
            where = " AND ".join(clauses)
            total = connection.execute(f"SELECT count(*) FROM assistant_requests WHERE {where}", values).fetchone()[0]
            rows = connection.execute(f"SELECT * FROM assistant_requests WHERE {where} ORDER BY updated_at DESC,id ASC LIMIT ? OFFSET ?", (*values, limit, offset)).fetchall()
            return [self._request(row) for row in rows], total
        except sqlite3.Error as error:
            raise AssistantStorageError("列出助理请求失败") from error
        finally:
            if owned: connection.close()

    async def save_request(self, request: AssistantRequest, *, expected_version: int | None, connection: sqlite3.Connection) -> AssistantRequest:
        return await asyncio.to_thread(self._save_request_sync, request, expected_version, connection)

    def _save_request_sync(self, request: AssistantRequest, expected_version: int | None, connection: sqlite3.Connection) -> AssistantRequest:
        payload_json = request.payload.model_dump_json(exclude_unset=True)
        source_json = json.dumps([item.model_dump(mode="json") for item in request.source_refs], ensure_ascii=False, separators=(",", ":"))
        result_refs_json = json.dumps(request.result_refs, ensure_ascii=False, separators=(",", ":"))
        proposal_json = request.proposal.canonical_json() if request.proposal is not None else None
        if len(payload_json.encode("utf-8")) > 16 * 1024:
            raise AssistantStorageError("助理请求草案超过 16 KiB")
        try:
            if expected_version is None:
                if request.version != 1 or request.status not in ("awaiting_input", "awaiting_confirmation"):
                    raise AssistantRequestConflict(request.id)
                connection.execute("INSERT INTO assistant_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    request.id, request.assistant_id, request.kind, request.summary, request.status, payload_json, source_json,
                    proposal_json, request.proposal_hash, request.proposal_run_id, result_refs_json, request.version,
                    _stamp(request.created_at), _stamp(request.updated_at)))
            else:
                allowed_from = {
                    "awaiting_input": ("awaiting_input", "awaiting_confirmation"),
                    "awaiting_confirmation": ("awaiting_input",),
                    "resolved": ("awaiting_input", "awaiting_confirmation"),
                    "abandoned": ("awaiting_input", "awaiting_confirmation"),
                }[request.status]
                if request.version != expected_version + 1:
                    raise AssistantRequestConflict(request.id)
                status_marks = ",".join("?" for _ in allowed_from)
                cursor = connection.execute(f"""UPDATE assistant_requests SET kind=?,summary=?,status=?,payload_json=?,source_refs_json=?,proposal_json=?,proposal_hash=?,proposal_run_id=?,result_refs_json=?,version=?,updated_at=? WHERE assistant_id=? AND id=? AND version=? AND status IN ({status_marks})""", (
                    request.kind, request.summary, request.status, payload_json, source_json, proposal_json, request.proposal_hash,
                    request.proposal_run_id, result_refs_json, request.version, _stamp(request.updated_at), request.assistant_id,
                    request.id, expected_version, *allowed_from))
                if cursor.rowcount != 1:
                    raise AssistantRequestConflict(request.id)
            return request
        except sqlite3.IntegrityError as error:
            raise AssistantRequestConflict(request.id) from error
        except sqlite3.Error as error:
            raise AssistantStorageError("保存助理请求失败") from error

    async def get_operation(self, key: str, *, connection: sqlite3.Connection | None = None) -> AssistantOperation | None:
        return await asyncio.to_thread(self._get_operation_sync, key, connection)

    def _get_operation_sync(self, key: str, connection: sqlite3.Connection | None) -> AssistantOperation | None:
        owned = connection is None; connection = connection or self._connect()
        try:
            row = connection.execute("SELECT * FROM assistant_operations WHERE operation_key=?", (key,)).fetchone()
            return self._operation(row) if row else None
        except sqlite3.Error as error:
            raise AssistantStorageError("读取助理回执失败") from error
        finally:
            if owned: connection.close()

    async def insert_operation(self, operation: AssistantOperation, *, connection: sqlite3.Connection) -> None:
        await asyncio.to_thread(self._insert_operation_sync, operation, connection)

    def _insert_operation_sync(self, operation: AssistantOperation, connection: sqlite3.Connection) -> None:
        try:
            connection.execute("""INSERT INTO assistant_operations
                (operation_key,assistant_id,origin,run_id,call_id,tool_name,arguments_hash,request_id,result_json,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", (
                operation.operation_key, operation.assistant_id, operation.origin, operation.run_id, operation.call_id,
                operation.tool_name, operation.arguments_hash, operation.request_id,
                operation.result.model_dump_json(), _stamp(operation.created_at)))
        except sqlite3.IntegrityError as error:
            raise AssistantRequestConflict(operation.operation_key) from error
        except sqlite3.Error as error:
            raise AssistantStorageError("写入助理回执失败") from error

    async def save_result_set(self, result_set: AssistantResultSet, *, connection: sqlite3.Connection) -> None:
        await asyncio.to_thread(self._save_result_set_sync, result_set, connection)

    def _save_result_set_sync(self, result_set: AssistantResultSet, connection: sqlite3.Connection) -> None:
        try:
            connection.execute("INSERT INTO assistant_result_sets VALUES(?,?,?,?,?,?)", (
                result_set.id, result_set.assistant_id, result_set.run_id, result_set.call_id,
                json.dumps([item.model_dump(mode="json") for item in result_set.items], ensure_ascii=False, separators=(",", ":")),
                _stamp(result_set.created_at)))
        except sqlite3.IntegrityError as error:
            raise AssistantRequestConflict(result_set.id) from error
        except sqlite3.Error as error:
            raise AssistantStorageError("保存助理结果快照失败") from error

    async def get_result_set(self, assistant_id: str, id: str, *, connection: sqlite3.Connection | None = None) -> AssistantResultSet | None:
        return await asyncio.to_thread(self._get_result_set_sync, assistant_id, id, connection)

    def _get_result_set_sync(self, assistant_id: str, id: str, connection: sqlite3.Connection | None) -> AssistantResultSet | None:
        owned = connection is None; connection = connection or self._connect()
        try:
            row = connection.execute("SELECT * FROM assistant_result_sets WHERE assistant_id=? AND id=?", (assistant_id, id)).fetchone()
            return self._result_set(row) if row else None
        except sqlite3.Error as error:
            raise AssistantStorageError("读取助理结果快照失败") from error
        finally:
            if owned: connection.close()

    async def list_run_results(self, assistant_id: str, run_id: str, *, visible: Visibility | None = None) -> tuple[list[AssistantResultSet], list[AssistantOperation]]:
        return await asyncio.to_thread(self._list_run_results_sync, assistant_id, run_id, visible)

    def _list_run_results_sync(self, assistant_id: str, run_id: str, visible: Visibility | None) -> tuple[list[AssistantResultSet], list[AssistantOperation]]:
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            sets = connection.execute("SELECT * FROM assistant_result_sets WHERE assistant_id=? AND run_id=? ORDER BY created_at,id", (assistant_id, run_id)).fetchall()
            operations = connection.execute("SELECT * FROM assistant_operations WHERE assistant_id=? AND run_id=? ORDER BY created_at,operation_key", (assistant_id, run_id)).fetchall()
            projected = []
            for row in operations:
                operation = self._operation(row)
                result = project_operation_result(connection, operation.result, visible)
                projected.append(operation.model_copy(update={"result": result}))
            return [self._result_set(row) for row in sets], projected
        except sqlite3.Error as error:
            raise AssistantStorageError("读取助理运行结果失败") from error
        finally:
            connection.close()

    async def has_session_data(self, assistant_id: str) -> bool:
        return await asyncio.to_thread(self._has_session_data_sync, assistant_id)

    def _has_session_data_sync(self, assistant_id: str) -> bool:
        connection = self._connect()
        try:
            return any(connection.execute(f"SELECT 1 FROM {table} WHERE assistant_id=? LIMIT 1", (assistant_id,)).fetchone() for table in ("assistant_requests", "assistant_operations", "assistant_result_sets"))
        finally:
            connection.close()

    async def list_recent_result_sets(self, assistant_id: str, limit: int) -> list[AssistantResultSet]:
        return await asyncio.to_thread(self._list_recent_result_sets_sync, assistant_id, limit)

    def _list_recent_result_sets_sync(self, assistant_id: str, limit: int) -> list[AssistantResultSet]:
        connection = self._connect()
        try:
            rows = connection.execute("SELECT * FROM assistant_result_sets WHERE assistant_id=? ORDER BY created_at DESC,id ASC LIMIT ?", (assistant_id, limit)).fetchall()
            return [self._result_set(row) for row in rows]
        except sqlite3.Error as error:
            raise AssistantStorageError("列出助理结果快照失败") from error
        finally:
            connection.close()
