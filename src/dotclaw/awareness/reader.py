"""只为经宿主配置和角色策略双重授权的来源提供结构化读取。"""

from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3

from .intention import original
from typing import Any

from ..config.settings import Config, ReadGrant
from ..mcp.tool_adapter import McpToolAdapter, mcp_tool_name
from ..tools.base import StructuredToolResult
from ..tools.executor import ToolExecutor


class SourceReadError(Exception):
    """只传固定分类，不把协议错误正文带到回执或业务库。"""

    def __init__(self, code: str, *, blocked: bool = True, retry_after: int | None = None):
        super().__init__(code)
        self.code = code
        self.blocked = blocked
        self.retry_after = retry_after


@dataclass(frozen=True)
class GrantBinding:
    grant: ReadGrant
    tool: str
    definition_hash: str
    grant_fingerprint: str
    scope_key: str
    output_schema: dict | None
    managed_github: bool = False

    @property
    def github_issues(self) -> bool:
        return (self.managed_github or self.grant.server == "github_issues") and self.grant.original_tool == "list_issues"


def _digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _scope_key(grant: ReadGrant) -> str:
    return _digest(["personal", grant.server, grant.account_binding, grant.original_tool, grant.fixed_args])


class AwarenessReader:
    def __init__(self, config: Config, tool_executor: ToolExecutor):
        self._config = config
        self._executor = tool_executor

    def exploration_visible(self, c: sqlite3.Connection, actor: str, key: str) -> bool:
        if actor != "personal-assistant":
            return False
        page = self._executor.connectors.exploration_page()
        if not page:
            return False
        row = c.execute("""SELECT * FROM explorations WHERE id=? AND status='collected'
            AND permission=? AND binding=? AND url=?""",
            (key.removeprefix("exploration:"), page.exploration.version, page.binding, page.values["url"])).fetchone()
        return bool(row and original(c, row))

    def _grant(self, grant_id: str) -> ReadGrant:
        for grant in (*self._config.awareness.read_grants, *self._executor.connectors.reads()):
            if grant.id == grant_id:
                return grant
        raise SourceReadError("grant_unavailable")

    def actor_for(self, grant_id: str) -> str:
        return self._grant(grant_id).agent_id

    def list_grants(self, actor: str, *, scope_key: str | None = None) -> tuple[GrantBinding, ...]:
        available = []
        for grant in (*self._config.awareness.read_grants, *self._executor.connectors.reads()):
            # 先按业务范围筛选，避免在通知和会话快照内构造无关工具的定义。
            if grant.agent_id == actor and (scope_key is None or _scope_key(grant) == scope_key):
                try:
                    available.append(self.describe(actor, grant.id))
                except SourceReadError:
                    # 列表只展示当前可读范围。已登记来源的失败由逐次采集单独记录。
                    continue
        return tuple(available)

    def describe(self, actor: str, grant_id: str) -> GrantBinding:
        return self._resolve(actor, grant_id)[0]

    def _resolve(self, actor: str, grant_id: str) -> tuple[GrantBinding, McpToolAdapter]:
        grant = self._grant(grant_id)
        config = self._config
        tools = config.tools
        name = mcp_tool_name(grant.server, grant.original_tool)
        managed = self._executor.connectors.servers.get(grant.server)
        if (actor != grant.agent_id or actor not in config.rbac.bindings or not tools.mcp_enabled
                or name in tools.disabled_tools or name in tools.approval_commands
                or (managed is None and grant.server not in tools.policy.allowed_mcp_servers)):
            raise SourceReadError("grant_unavailable")
        server = managed or next((item for item in tools.mcp_servers if item.name == grant.server), None)
        handler = self._executor.granted_mcp_handler(grant)
        if server is None or handler is None or not handler.matches_connection(server):
            raise SourceReadError("binding_unavailable")
        definition = handler.definition()
        # SDK 在返回前会先执行输出定义校验，不允许其通过远程引用扩大读取范围。
        pending: list[object] = [handler.output_schema]
        while pending:
            part = pending.pop()
            if isinstance(part, dict):
                for key, value in part.items():
                    if key in ("$ref", "$dynamicRef", "$recursiveRef") and isinstance(value, str) and not value.startswith("#"):
                        raise SourceReadError("invalid_structure")
                    pending.append(value)
            elif isinstance(part, list):
                pending.extend(part)
        # 连接材料只参与指纹计算。密钥轮换会令旧试读失效，不改变业务范围键。
        fingerprint = _digest([
            grant.model_dump(mode="json"), server.transport, server.command, server.args, server.url, server.headers,
            config.rbac.bindings[actor], self._executor.policy_snapshot(actor)["agent_rules"],
            sorted(tool for tool in config.rbac.role_for(actor).tools if tool.startswith("builtin.awareness.sources.")),
            tools.policy.rules.get("mcp.call", "ask"), tools.policy.rules.get("mcp.connect", "ask"),
        ])
        scope_key = _scope_key(grant)
        definition_hash = _digest([
            name, grant.original_tool, definition.description, definition.parameters, handler.output_schema,
        ])
        binding = GrantBinding(grant, name, definition_hash, fingerprint, scope_key, handler.output_schema,
                               managed is not None and grant.server.startswith("dc_github_"))
        if binding.github_issues:
            # 探查结构时也必须限制仓库和参数，禁止额外过滤条件缩小快照。
            args = grant.fixed_args
            fields = ["number", "title", "state", "updated_at"]
            owner, repo = args.get("owner"), args.get("repo")
            if (not isinstance(owner, str) or not re.fullmatch(r"[a-zA-Z0-9-]+", owner)
                    or not isinstance(repo, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", repo)
                    or repo in (".", "..") or args.keys() - {"owner", "repo", "perPage", "fields"}
                    or ("perPage" in args and (type(args["perPage"]) is not int or not 1 <= args["perPage"] <= 100))
                    or args.get("fields", fields) != fields or set(grant.allowed_item_fields) != set(fields)
                    or grant.page_arg != "after" or grant.sync_arg is not None):
                raise SourceReadError("grant_mismatch")
        return binding, handler

    async def read(
        self, actor: str, grant_id: str, *, definition_hash: str, grant_fingerprint: str,
        page_position: str | int | None = None, sync_position: str | int | None = None,
    ) -> dict[str, Any]:
        """仅向同一进程的模板解析器返回单页，禁止向工具输出原始响应。"""
        binding, handler = self._resolve(actor, grant_id)
        if (binding.definition_hash, binding.grant_fingerprint) != (definition_hash, grant_fingerprint):
            raise SourceReadError("binding_changed")
        result = await self._executor._read_granted_mcp(
            binding.grant, handler, page_position=page_position, sync_position=sync_position,
        )
        if result.is_error:
            code = {
                "TIMEOUT": "timeout", "MCP_UNAVAILABLE": "unavailable", "INVALID_OUTPUT": "invalid_structure",
                "INVALID_ARGUMENTS": "invalid_arguments", "POLICY_DENIED": "grant_unavailable",
                "invalid_cursor": "invalid_cursor", "rate_limited": "rate_limited",
                "permission_denied": "permission_denied",
            }.get(result.error_code or "", "server_error")
            raise SourceReadError(
                code, blocked=code not in ("timeout", "unavailable", "rate_limited", "server_error"),
                retry_after=result.retry_after if isinstance(result, StructuredToolResult) else None,
            )
        current = self.describe(actor, grant_id)
        if (current.definition_hash, current.grant_fingerprint) != (definition_hash, grant_fingerprint):
            raise SourceReadError("binding_changed")
        if not isinstance(result, StructuredToolResult) or not isinstance(result.payload, dict):
            raise SourceReadError("invalid_structure")
        if binding.output_schema is not None:
            from jsonschema import exceptions, validators
            from referencing import Registry
            from referencing.exceptions import Unresolvable

            # 明确禁用远程引用解析，不能由工具定义触发额外网络请求。
            schema = binding.output_schema
            validator = validators.validator_for(schema)
            try:
                validator.check_schema(schema)
                validator(schema, registry=Registry()).validate(result.payload)
            except (exceptions.SchemaError, exceptions.ValidationError, Unresolvable):
                raise SourceReadError("invalid_structure") from None
        return result.payload
