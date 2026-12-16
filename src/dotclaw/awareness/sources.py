"""授权范围内的一页试读、来源登记与版本变更。"""

import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..assistant.models import AssistantOperation, AssistantOperationResult, SourceReceipt
from ..assistant.sqlite_repository import SqliteAssistantRepository, SqliteAssistantTransaction
from ..background.work_links import check_visible
from ..personal_tasks.attention_repository import stamp
from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from ..tools.base import ToolExecutionContext
from .mapping import SourceConfig, parse_page, validate_binding
from .reader import AwarenessReader, GrantBinding, SourceReadError


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class SourceList(_Input):
    status: Literal["active", "baselining", "stopped", "blocked"] | None = None
    cursor: str | None = None


class SourceProbe(_Input):
    grant_id: str = Field(min_length=1)
    tool: str = Field(min_length=1)


class SourcePreview(_Input):
    config: SourceConfig | SourceProbe


class SourceCreate(_Input):
    config: SourceConfig
    preview_ref: str = Field(min_length=1)


class SourceStop(_Input):
    id: str = Field(min_length=1)
    expected_version: int = Field(ge=1)


class SourcePatch(_Input):
    interval_seconds: int | None = Field(default=None, ge=1)
    config: SourceConfig | None = None
    action: Literal["resume", "resync", "rebaseline"] | None = None

    @model_validator(mode="after")
    def require_change(self):
        if not any((self.interval_seconds, self.config, self.action)):
            raise ValueError("缺少变更")
        if self.config and self.interval_seconds:
            raise ValueError("完整配置中已包含检查间隔")
        return self


class SourceUpdate(SourceStop):
    patch: SourcePatch
    preview_ref: str | None = None


def _hash(data: dict) -> str:
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _normalize(config: SourceConfig, binding: GrantBinding) -> SourceConfig:
    if "fixed_args" not in config.model_fields_set:
        config = config.model_copy(update={"fixed_args": binding.grant.fixed_args})
    config = config.model_copy(update={
        "interval_seconds": max(config.interval_seconds, binding.grant.min_interval_seconds)})
    validate_binding(config, binding)
    return config


def _probe(payload: dict, allowed: list[str]) -> dict:
    # 不猜测条目边界，只披露可定位到授权字段的数组及字段类型，不回传实际值。
    found = []
    def visit(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                if key.isidentifier():
                    visit(child, [*path, key])
        elif isinstance(value, list) and value and isinstance(value[0], dict):
            fields = {k: type(value[0][k]).__name__ for k in allowed if k in value[0]}
            if fields:
                found.append({"items": path, "fields": fields})
    visit(payload, [])
    if not found:
        raise SourceReadError("mapping_required")
    return {"structures": found}


class SourceService:
    def __init__(self, db_path: Path, reader: AwarenessReader):
        self.db_path = db_path
        self.reader = reader
        self._db = SqlitePersonalTaskRepository(db_path)
        self._ops = SqliteAssistantRepository(db_path)
        self._preview_lock = asyncio.Lock()

    def visible_source_ids(self, actor: str) -> frozenset[str]:
        grants = self.reader.list_grants(actor)
        with self._db._connection_scope(snapshot=True) as c:
            return frozenset(r["id"] for r in c.execute(
                "SELECT * FROM awareness_sources WHERE owner='personal'")
                if any(_can_read(r, b) for b in grants))

    def visible_checks(self, source_ids: frozenset[str], check_id: str) -> frozenset[str]:
        with self._db._connection_scope(snapshot=True) as c:
            row = c.execute("""SELECT e.source_id FROM followup_checks f JOIN awareness_events e
                ON f.event_id=e.id WHERE f.id=? AND f.state='applied'""", (check_id,)).fetchone()
            if row and row[0] in source_ids and check_visible(c, check_id, lambda _, key: key in source_ids):
                return frozenset({check_id})
            return frozenset()

    def list(self, actor: str, query: SourceList) -> dict:
        grants = {b.grant.id: b for b in self.reader.list_grants(actor)}
        available = [{"grant_id": key, "tool": b.tool, "allowed_item_fields": b.grant.allowed_item_fields,
                      "min_interval_seconds": b.grant.min_interval_seconds, "page_arg": b.grant.page_arg,
                      "sync_arg": b.grant.sync_arg, "scope_key": b.scope_key,
                      "has_output_schema": b.output_schema is not None,
                      "output_paths": _schema_paths(b.output_schema) if b.output_schema else []}
                     for key, b in grants.items()]
        items = []
        with self._db._connection_scope(snapshot=True) as c:
            for row in c.execute("""SELECT * FROM awareness_sources WHERE owner='personal'
                    AND (? IS NULL OR status=?) AND (? IS NULL OR id>?) ORDER BY id""",
                    (query.status, query.status, query.cursor, query.cursor)):
                binding = next((b for b in grants.values() if b.scope_key == row["scope_key"]
                                and (b.grant.id == row["grant_id"] or _can_read(row, b))), None)
                if binding:
                    if len(items) == 20:
                        return {"grants": available, "items": items, "cursor": items[-1]["id"]}
                    item = {k: row[k] for k in ("id","scope_key","status","version","interval","next_due",
                                                 "last_success","coverage_from","gap","last_error")}
                    item["grant_id"] = binding.grant.id
                    items.append(item)
        return {"grants": available, "items": items, "cursor": None}

    async def _prior(self, command, ctx: ToolExecutionContext, operation: str, c=None):
        if not ctx.idempotency_key:
            raise ValueError("缺少操作键")
        prior = await self._ops.get_operation(ctx.idempotency_key, connection=c)
        digest = _hash({"actor": ctx.agent_id, "arguments": command.model_dump(mode="json", exclude_unset=True)})
        if prior:
            if (prior.assistant_id, prior.run_id, prior.call_id, prior.tool_name, prior.arguments_hash) != (
                    "personal", ctx.agentrun_id, ctx.tool_call_id, "builtin.awareness." + operation, digest):
                raise ValueError("操作键冲突")
            receipt = prior.result.data
            if not isinstance(receipt, SourceReceipt):
                raise ValueError("来源回执类型不匹配")
            binding = self.reader.describe(ctx.agent_id, receipt.grant_id)
            if operation == "sources.preview":
                # 结构探查不能拿来建来源，仍须按原操作核对权限并恢复脱敏的字段结构。
                ref = receipt.preview_ref or _hash({"preview": ctx.idempotency_key})
                result = await asyncio.to_thread(self._check_replay, binding, ref)
                return result or receipt.model_dump(), digest
            if receipt.id:
                assert c is not None
                row = c.execute("SELECT * FROM awareness_sources WHERE id=?", (receipt.id,)).fetchone()
                if not row or not _can_read(row, binding):
                    raise SourceReadError("binding_changed")
            return receipt.model_dump(), digest
        return None, digest

    def _check_replay(self, binding: GrantBinding, preview_ref: str) -> dict | None:
        with self._db._connection_scope() as c:
            saved = c.execute("""SELECT result_json FROM awareness_previews WHERE owner='personal' AND id=? AND scope_key=?
                    AND definition_hash=? AND grant_fingerprint=? AND actor=?""",
                    (preview_ref, binding.scope_key, binding.definition_hash, binding.grant_fingerprint,
                     binding.grant.agent_id)).fetchone()
            if not saved:
                raise SourceReadError("binding_changed")
            return json.loads(saved[0]) if saved[0] else None

    async def _record(self, c, ctx, operation, digest, receipt: SourceReceipt, now: datetime):
        await self._ops.insert_operation(AssistantOperation(
            operation_key=ctx.idempotency_key, assistant_id="personal", run_id=ctx.agentrun_id,
            call_id=ctx.tool_call_id, tool_name="builtin.awareness." + operation, arguments_hash=digest,
            request_id=None, created_at=now, result=AssistantOperationResult(operation=operation,
                outcome="failed" if receipt.error_code else "succeeded", data=receipt)), connection=c)

    async def preview(self, command: SourcePreview, ctx: ToolExecutionContext) -> dict:
        # 同一宿主串行试读，网络等待期间不占 SQLite 写锁。
        async with self._preview_lock:
            prior, digest = await self._prior(command, ctx, "sources.preview")
            if prior:
                return prior
            config = command.config
            actor = ctx.agent_id
            b = self.reader.describe(actor, config.grant_id)
            ref = _hash({"preview": ctx.idempotency_key})
            details = {}
            count = error = None
            try:
                if config.tool != b.tool:
                    raise SourceReadError("tool_mismatch")
                if isinstance(config, SourceConfig):
                    config = _normalize(config, b)
                elif b.output_schema is not None:
                    raise SourceReadError("mapping_required")
                position = 1 if isinstance(config, SourceConfig) and config.page.kind == "number" else None
                payload = await self.reader.read(actor, config.grant_id, definition_hash=b.definition_hash,
                    grant_fingerprint=b.grant_fingerprint, page_position=position)
                if isinstance(config, SourceProbe):
                    details = _probe(payload, b.grant.allowed_item_fields)
                else:
                    page = parse_page(config, b, payload, page_position=position)
                    count = len(page.items)
                    details = {"page": config.page.kind, "sync": config.sync.kind, "scope_key": b.scope_key,
                               "definition_hash": b.definition_hash, "config_hash": _hash(config.model_dump(mode="json")),
                               "more": page.next_page is not None, "interval_seconds": config.interval_seconds,
                               "sample": {k: "***" for k in page.items[0].fields} if count else {}}
                current = self.reader.describe(actor, config.grant_id)
                if (b.grant_fingerprint, b.definition_hash) != (current.grant_fingerprint, current.definition_hash):
                    raise SourceReadError("binding_changed")
            except SourceReadError as exc:
                error = exc.code
                details = {}
            now = datetime.now(UTC)
            receipt = SourceReceipt(actor=actor, grant_id=config.grant_id, count=count, error_code=error,
                preview_ref=ref if count is not None and not error else None,
                summary="试读失败" if error else "已验证一页，尚未建立监测" if count is not None else "仅探查结构，需完整试读")
            saved = receipt.model_dump() | {k: v for k, v in details.items() if k != "sample"}
            async with SqliteAssistantTransaction(self.db_path) as c:
                await asyncio.to_thread(c.execute, """INSERT INTO awareness_previews(id,owner,actor,scope_key,
                    config_hash,definition_hash,grant_fingerprint,created_at,result_json,error_code)
                    VALUES(?,'personal',?,?,?,?,?,?,?,?)""", (ref, actor, b.scope_key, _hash(config.model_dump(mode="json")),
                    b.definition_hash, b.grant_fingerprint, stamp(now), None if error else json.dumps(saved), error))
                await self._record(c, ctx, "sources.preview", digest, receipt, now)
            return {**receipt.model_dump(), **details}

    async def write(self, command: SourceCreate | SourceUpdate | SourceStop, ctx: ToolExecutionContext) -> dict:
        operation = {SourceCreate: "sources.create", SourceUpdate: "sources.update", SourceStop: "sources.stop"}[type(command)]
        async with SqliteAssistantTransaction(self.db_path) as c:
            prior, digest = await self._prior(command, ctx, operation, c)
            if prior:
                return prior
            now = datetime.now(UTC)
            receipt = await asyncio.to_thread(self._change, c, ctx.agent_id, command, now)
            await self._record(c, ctx, operation, digest, receipt, now)
            return receipt.model_dump()

    def _change(self, c: sqlite3.Connection, actor: str,
                command: SourceCreate | SourceUpdate | SourceStop, now: datetime) -> SourceReceipt:
        created = isinstance(command, SourceCreate)
        reused = False
        if created:
            b = self.reader.describe(actor, command.config.grant_id)
            config = _normalize(command.config, b)
            row = c.execute("SELECT * FROM awareness_sources WHERE owner='personal' AND scope_key=?",
                            (b.scope_key,)).fetchone()
            if row and row["grant_id"] != b.grant.id and not _can_read(row, b):
                raise SourceReadError("scope_already_registered")
            replacement = True
        else:
            row = c.execute("SELECT * FROM awareness_sources WHERE owner='personal' AND id=?", (command.id,)).fetchone()
            if not row or row["version"] != command.expected_version:
                raise ValueError("来源不存在或版本已变更")
            b = self.reader.describe(actor, row["grant_id"])
            if row["scope_key"] != b.scope_key:
                raise SourceReadError("scope_changed")
            config = SourceConfig.model_validate_json(row["config_json"])
            replacement = False
            if isinstance(command, SourceUpdate):
                patch = command.patch
                if patch.config:
                    config = patch.config
                elif patch.interval_seconds:
                    config = config.model_copy(update={"interval_seconds": patch.interval_seconds})
                config = _normalize(config, b)
                replacement = (b.definition_hash != row["definition_hash"]
                               or b.grant_fingerprint != row["grant_fingerprint"]
                               or _mapping(config) != _mapping(SourceConfig.model_validate_json(row["config_json"])))
        if replacement and isinstance(command, (SourceCreate, SourceUpdate)):
            if not c.execute("""SELECT 1 FROM awareness_previews WHERE owner='personal' AND id=? AND actor=? AND scope_key=?
                    AND config_hash=? AND definition_hash=? AND grant_fingerprint=? AND created_at>?
                    AND error_code IS NULL AND json_extract(result_json,'$.preview_ref')=id""",
                    (command.preview_ref, actor, b.scope_key, _hash(config.model_dump(mode="json")),
                     b.definition_hash, b.grant_fingerprint, stamp(now-timedelta(minutes=15)))).fetchone():
                raise ValueError("须按当前授权、定义与配置重新试读")
        if created:
            if row:
                existing = SourceConfig.model_validate_json(row["config_json"])
                before, after = _mapping(existing), _mapping(config)
                different = [key for key in before if before[key] != after[key]]
                if not _can_read(row, b):
                    different.append("授权或工具定义")
                if different:
                    raise ValueError(f"来源 {row['id']} 已登记，差异为 {'、'.join(different)}，请按版本更新")
                source_id = row["id"]
                reused = True
            else:
                source_id = str(uuid4())
                c.execute("""INSERT INTO awareness_sources(id,owner,grant_id,scope_key,config_json,
                    definition_hash,status,interval,next_due,grant_fingerprint,created_at,updated_at)
                    VALUES(?,'personal',?,?,?,?,'baselining',?,?,?,?,?)""",
                    (source_id, b.grant.id, b.scope_key, config.model_dump_json(), b.definition_hash,
                     config.interval_seconds, stamp(now), b.grant_fingerprint, stamp(now), stamp(now)))
        else:
            source_id = row["id"]
            changes: dict[str, str | int | None] = {"updated_at": stamp(now)}
            if isinstance(command, SourceUpdate):
                action = command.patch.action
                changes.update(config_json=config.model_dump_json(), interval=config.interval_seconds,
                               grant_fingerprint=b.grant_fingerprint, definition_hash=b.definition_hash)
                if replacement or action == "rebaseline":
                    changes.update(sync_position=None, status="baselining", gap=1, coverage_from=None,
                                   last_success=None, next_due=stamp(now), last_error=None)
                elif action == "resync":
                    if not row["last_success"]:
                        raise ValueError("尚未完成基线，请明确重建基线")
                    changes.update(sync_position=None, gap=1, status="active", next_due=stamp(now), last_error=None)
                elif action == "resume":
                    if row["gap"] and config.sync.kind == "cursor":
                        raise ValueError("覆盖存在缺口，请明确重新同步或重建基线")
                    changes.update(status="active" if row["last_success"] else "baselining",
                                   next_due=stamp(now), last_error=None)
                elif row["next_due"] and row["status"] == "active" and row["last_success"]:
                    due = stamp(datetime.fromisoformat(row["last_success"]) + timedelta(seconds=config.interval_seconds))
                    changes["next_due"] = max(row["next_due"], due) if row["last_error"] else due
            else:
                changes.update(status="stopped", next_due=None)
            columns = ",".join(f"{key}=?" for key in changes)
            if not c.execute(f"UPDATE awareness_sources SET {columns},version=version+1 WHERE id=? AND version=?",
                             (*changes.values(), source_id, command.expected_version)).rowcount:
                raise ValueError("来源版本冲突")
        result = c.execute("SELECT version,status FROM awareness_sources WHERE id=?", (source_id,)).fetchone()
        summary = {"active": "来源已启用", "stopped": "来源已停止", "blocked": "来源仍处于阻塞状态",
                   "baselining": "正在建立基线，完整成功前尚未开始监测"}[result["status"]]
        return SourceReceipt(actor=actor, grant_id=b.grant.id, id=source_id, version=result["version"],
                             status=result["status"], summary=summary, reused=reused)


def _mapping(config: SourceConfig) -> dict:
    return config.model_dump(mode="json", exclude={"interval_seconds", "grant_id"})


def _can_read(row: sqlite3.Row, binding: GrantBinding) -> bool:
    if row["scope_key"] != binding.scope_key or row["definition_hash"] != binding.definition_hash:
        return False
    if row["grant_id"] == binding.grant.id:
        return row["grant_fingerprint"] == binding.grant_fingerprint
    # 另一身份必须有同范围的独立授权，且能读取当前映射的所有字段。
    config = SourceConfig.model_validate_json(row["config_json"])
    return all(path[0] in binding.grant.allowed_item_fields for path in config.item_paths())


def _schema_paths(schema: dict) -> list[list[str]]:
    paths = []
    def visit(node, path):
        if not isinstance(node, dict):
            return
        for name, child in node.get("properties", {}).items():
            paths.append([*path, name])
            visit(child, [*path, name])
    visit(schema, [])
    return paths
