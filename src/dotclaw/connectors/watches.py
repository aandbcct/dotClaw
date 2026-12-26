"""设置页只使用固定模板，通过现有来源服务试读、确认并查看基线状态。"""

import asyncio
import sqlite3
from uuid import uuid4

from ..awareness.mapping import SourceConfig
from ..awareness.reader import SourceReadError
from ..awareness.sources import (
    SourceCreate, SourcePatch, SourcePreview, SourceService, SourceStop, SourceUpdate,
)
from ..config.settings import ReadGrant
from ..mcp.tool_adapter import mcp_tool_name
from ..tools.base import ToolExecutionContext
from .access import ACTOR, ConnectorAccess
from .contracts import ConnectorError, Spec
from .store import Installation


def grant_for(spec: Spec, item: Installation, alias: str) -> ReadGrant:
    github = spec.id == "github"
    fields = ["number", "title", "state", "updated_at"] if github else ["id", "revision", "title", "text"]
    return ReadGrant(
        id=alias, agent_id=ACTOR, server=alias, original_tool=spec.watch, account_binding=alias,
        fixed_args={"owner": item.values["owner"], "repo": item.values["repo"], "perPage": 100,
                    "fields": fields} if github else {},
        page_arg="after" if github else None, allowed_item_fields=fields, min_interval_seconds=600,
    )


def template(grant: ReadGrant) -> SourceConfig:
    github = grant.page_arg == "after"
    return SourceConfig.model_validate({
        "grant_id": grant.id, "tool": mcp_tool_name(grant.server, grant.original_tool),
        "interval_seconds": grant.min_interval_seconds,
        "items": ["issues" if github else "items"], "id": ["number" if github else "id"],
        "revision": ["updated_at" if github else "revision"],
        "fields": {"title": ["title"], "text": ["state" if github else "text"]},
        "page": {"kind": "token", "arg": "after", "next": ["pageInfo", "endCursor"]} if github else {"kind": "none"},
        "sync": {"kind": "snapshot"},
    })


def _context() -> ToolExecutionContext:
    key = uuid4().hex
    return ToolExecutionContext(agent_id=ACTOR, agentrun_id="connector-" + key, tool_call_id=key,
                                idempotency_key="connector-" + key)


class Watches:
    def __init__(self, sources: SourceService, access: ConnectorAccess):
        self.sources = sources
        self.access = access

    def _status(self, alias: str, source: str) -> dict | None:
        with self.sources._db._connection_scope() as connection:
            row = connection.execute(
                """SELECT status,last_success,last_error,interval,version FROM awareness_sources
                   WHERE id=? AND owner='personal' AND grant_id=?""", (source, alias),
            ).fetchone()
            return dict(row) if row else None

    async def status(self, alias: str, source: str | None) -> dict | None:
        if not source:
            return None
        try:
            return await asyncio.to_thread(self._status, alias, source)
        except sqlite3.Error:
            raise ConnectorError("无法读取本机来源状态") from None

    async def confirm(self, grant: ReadGrant, ref: str | None) -> dict:
        config = template(grant)
        try:
            with self.access.preview(grant):
                if ref is None:
                    result = await self.sources.preview(SourcePreview(config=config), _context())
                    if result.get("error_code"):
                        raise ConnectorError("试读失败，请核对授权、服务和返回结构：" + result["error_code"])
                    return {key: result[key] for key in ("preview_ref", "count", "more")}
                receipt = await self.sources.write(SourceCreate(config=config, preview_ref=ref), _context())
                if receipt["reused"]:
                    # 上次已停用的同范围来源须重新建基线，不能沿用停读前的覆盖时间。
                    receipt = await self.sources.write(SourceUpdate(
                        id=receipt["id"], expected_version=receipt["version"],
                        patch=SourcePatch(action="rebaseline", config=config), preview_ref=ref,
                    ), _context())
                return receipt
        except (SourceReadError, ValueError, sqlite3.Error):
            raise ConnectorError("来源或授权已变化，请检查读取权限并重新试读") from None

    async def switch(self, grant: ReadGrant, source: str, *, resume: bool) -> None:
        row = await self.status(grant.server, source)
        if not row or (not resume and row["status"] == "stopped"):
            return
        if resume and (row["status"] != "blocked" or row["last_error"] != "grant_unavailable"):
            return
        try:
            with self.access.preview(grant):
                command = (SourceUpdate(id=source, expected_version=row["version"], patch=SourcePatch(action="resume"))
                           if resume else SourceStop(id=source, expected_version=row["version"]))
                await self.sources.write(command, _context())
        except (SourceReadError, ValueError, sqlite3.Error):
            raise ConnectorError("来源版本或绑定已变化，请刷新并重新试读") from None
