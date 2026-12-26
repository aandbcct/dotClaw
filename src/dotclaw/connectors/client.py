"""仅装配目录声明的工具。复用 MCP 客户端的传输、超时和取消处理。"""

import asyncio
import json
from pathlib import Path
from collections.abc import Callable
from types import ModuleType

from ..common.tool_replay import ToolSideEffect
from ..config.settings import McpGlobalConfig, McpServerConfig
from ..mcp.client import McpClient, McpClientState, McpToolInfo, McpToolResult, McpUnavailableError
from ..mcp.tool_adapter import McpToolAdapter
from ..tools.base import ToolExecutionContext, ToolResult
from . import oauth, packages
from .contracts import ConnectorError, Field, Spec
from .google_confirmation import GoogleConfirmations
from .store import Installation, Store

GITHUB = Spec(
    "github", "GitHub Issues", "开发", "只读取指定仓库的 Issues，可定期检查变更。", "remote",
    fields=(Field("owner", "仓库所有者"), Field("repo", "仓库名称"),
            Field("token", "个人访问令牌", secret=True, hint="请仅授予该仓库 Issues 读取权限。")),
    url="https://api.githubcopilot.com/mcp/",
    headers=(("Authorization", "Bearer {token}"), ("X-MCP-Tools", "list_issues"), ("X-MCP-Readonly", "true")),
    reads=("list_issues",), watch="list_issues",
    help_url="https://github.com/github/github-mcp-server/blob/main/docs/remote-server.md",
)


class ManagedClient(McpClient):
    def __init__(self, spec: Spec, item: Installation, config: McpServerConfig,
                 defaults: McpGlobalConfig, module: ModuleType | None):
        super().__init__(config, defaults)
        self.managed = True
        self.modern = spec.id == "github" or spec.id.startswith("google_")
        self.spec = spec
        self.module = module
        self.values = item.values
        self.active = True
        self.allowed = set(spec.reads) | (set(spec.writes) if item.write_enabled else set())
        self._refreshing = asyncio.Lock()
        self.save_tokens: Callable[[dict[str, str]], None] | None = None
        self.confirmations: GoogleConfirmations | None = None
        if item.values.get("refresh_token"):
            self.request_hook = self._authorize

    async def _authorize(self, request) -> None:
        async with self._refreshing:
            renewed = await oauth.refresh(self.spec, self.values)
            if renewed != self.values and self.active and self.save_tokens:
                self.save_tokens(renewed)
            self.values = renewed
            request.headers["Authorization"] = "Bearer " + self.values["access_token"]

    async def connect(self) -> bool:
        if self.module is None:
            return await super().connect()
        self._tools = self.module.tools(self.spec.id)
        self._state = McpClientState.CONNECTED
        return True

    async def _discover(self) -> None:
        from mcp.types import PaginatedRequestParams

        self._tools = []
        seen = set()
        params = None
        while True:
            page = await self._session.list_tools(params=params)
            self._tools.extend(McpToolInfo.from_mcp(t) for t in page.tools if t.name in self.allowed)
            if page.next_cursor is None:
                return
            if page.next_cursor in seen or len(seen) >= 99:
                raise ConnectorError("服务的工具列表分页异常")
            seen.add(page.next_cursor)
            params = PaginatedRequestParams(cursor=page.next_cursor)

    async def call_tool(self, tool_name: str, arguments: dict, timeout: float | None = None) -> McpToolResult:
        if not self.active or tool_name not in self.allowed:
            raise McpUnavailableError("连接授权已失效")
        if self.spec.id == "github" and any(arguments.get(k) != self.values[k] for k in ("owner", "repo")):
            return McpToolResult("", is_error=True, structured_content={"code": "permission_denied"})
        if self.module is not None:
            try:
                payload = await self.module.call(self.spec.id, self.values, tool_name, arguments)
                result = McpToolResult(json.dumps(payload, ensure_ascii=False), structured_content=payload)
            except ConnectorError as error:
                result = McpToolResult(str(error), is_error=True)
        elif self.confirmations is not None:
            if self.state != McpClientState.CONNECTED:
                raise McpUnavailableError("连接已断开")
            raw = await self.confirmations.call(self._session, self.spec.id, tool_name, arguments)
            result = McpToolResult.from_mcp(raw)
        else:
            result = await super().call_tool(tool_name, arguments, timeout)
        if not self.active:
            raise McpUnavailableError("连接授权已失效")
        return result


class ConnectorTool(McpToolAdapter):
    def __init__(self, client: ManagedClient, info: McpToolInfo, global_approval: bool):
        write = info.name in client.spec.writes
        super().__init__(client, info.name, info.description, info.input_schema, client.get_tool_timeout(),
                         needs_approval=write, output_schema=info.output_schema, global_approval=global_approval)
        definition = self.definition()
        definition.metadata.update(managed_connector=True, connector_write=write)
        definition.side_effect = ToolSideEffect.PRESENT if write else ToolSideEffect.NONE
        if client.spec.id == "github":
            definition.description += f" 仅限 {client.values['owner']}/{client.values['repo']}。"

    async def execute(self, arguments: dict, context: ToolExecutionContext | None = None) -> ToolResult:
        # 上游错误可能带认证信息或原始响应，不进入模型、审批记录和日志。
        result = await super().execute(arguments, context)
        if result.is_error:
            message = ("写入结果未确认，请先在服务方核对，避免重复执行" if self.definition().metadata["connector_write"]
                       else "读取失败，请检查连接、权限和参数")
            return ToolResult(is_error=True, error_code=result.error_code, output=message)
        return result


async def build_client(spec: Spec, item: Installation, alias: str, defaults: McpGlobalConfig,
                       module: ModuleType | None, store: Store, action: str) -> tuple[ManagedClient, McpServerConfig]:
    config = McpServerConfig(name=alias, restart_on_crash=False, startup_timeout=max(20, defaults.startup_timeout))
    client = ManagedClient(spec, item, config, defaults, module)
    if spec.kind == "remote":
        config.transport = "streamable_http"
        config.url = spec.url
        config.headers = {key: value.format_map(item.values) for key, value in spec.headers}
    elif spec.kind in ("npm", "uv"):
        config.command, prefix = await packages.prepare(
            store.root, spec, update=action == "update", install=action in ("install", "update"),
            stage=True, reuse_active=action in ("restore", "reconnect"),
        )
        config.args = [*prefix, *spec.args]
        client.stdio_env = {key: value.format_map(item.values) for key, value in spec.env}
        client.stdio_cwd = str(Path(prefix[0] if prefix else config.command).parent)
    return client, config
