"""MCP 工具适配层（Tool v1 阶段四重构）— 仅 MCP tools → ToolHandler。

职责边界（总体设计 §6 / 开发计划阶段四）：
- 只把 MCP `tools/list` 的工具适配为 ToolHandler，注册名统一为 `mcp.<server>.<tool>`，
  并保留原始 MCP tool 名用于实际 `tools/call`（协议调用仍使用原始名）。
- resources / prompts 不再伪装为工具：其原生读取入口保留在 McpClient（read_resource /
  get_prompt），但不进入 Tool Registry，也不在此注册。
- 本适配层只做协议参数/结果转换与超时/不可用归一化；不负责注册表生命周期、
  Policy 决策或连接管理。

所有新增注释使用中文。
"""

from __future__ import annotations

import asyncio
from ..common.resource_errors import ResourceCleanupError
import json
import logging
import re
from typing import Any

from dotclaw.common.tool_replay import ToolExecutionEvidence
from dotclaw.tools.base import (
    ToolErrorCode,
    ToolDefinition,
    ToolExecutionContext,
    ToolResult,
    StructuredToolResult,
    ToolSource,
)
from dotclaw.tools.handler import ToolHandler
from dotclaw.tools.decorator import ToolPolicy
from .client import McpClient, McpUnavailableError

logger = logging.getLogger("dotclaw.mcp.adapter")


_INVALID_IDENT_RE = re.compile(r"[^A-Za-z0-9_]")


def _sanitize_identifier(value: str) -> str:
    """将任意字符串规范化为合法标识符片段。

    非 `[A-Za-z0-9_]` 的字符统一替换为 `_`，空输入回退为单个 `_`，
    保证注册名始终为合法、非空片段（满足设计"规范化为合法标识符"要求）。
    """
    cleaned = _INVALID_IDENT_RE.sub("_", value)
    return cleaned or "_"


def mcp_tool_name(server: str, original_tool: str) -> str:
    """构造 MCP 工具的命名空间注册名（总体设计 §4.2 / §4.4）。

    保留原始 MCP tool 名的可识别形式，前缀 `mcp.<server>.` 保证不同 server 的
    同名工具互不冲突。server 与原始 tool 名均规范化为合法标识符片段，避免
    含空格/点/斜杠等字符造成注册名非法或命名空间歧义。实际协议调用仍使用
    原始名（由 McpToolAdapter 单独保存），不受影响。
    """
    return f"mcp.{_sanitize_identifier(server)}.{_sanitize_identifier(original_tool)}"


class McpToolAdapter(ToolHandler):
    """MCP tool 调用执行器（tools/call）。

    注册名带 server 命名空间；保存原始 MCP tool 名用于协议调用；将 MCP 结果
    转换为统一 ToolResult，并对超时/不可用/协议错误归一化为标准错误码。
    """

    def __init__(
        self,
        client: McpClient,
        name: str,
        description: str,
        input_schema: dict,
        timeout: float = 60.0,
        needs_approval: bool = False,
        *,
        output_schema: dict | None = None,
        global_approval: bool = False,
    ):
        # name 此处为原始 MCP tool 名；注册名由工具提供者统一加命名空间。
        self._client = client
        self._mcp_tool_name = name
        self._server = client.server_name
        self._description = description
        self._input_schema = input_schema or {}
        self._timeout = timeout
        self.output_schema = output_schema
        self.global_approval = global_approval and not needs_approval
        self._definition = ToolDefinition(
            name=mcp_tool_name(self._server, name),
            description=description,
            parameters=self._input_schema,
            source=ToolSource.MCP,
            needs_approval=needs_approval or global_approval,
            timeout=timeout,
            metadata={
                "server": self._server,
                "mcp_type": "tool",
                "mcp_tool_name": name,
                "cancellation_effect": "remote_unknown",
            },
            # 声明 MCP 档案，执行链据此形成 mcp.call 资源请求（总体设计 §4.3）。
            policy_profile=ToolPolicy.MCP.value,
        )

    def definition(self) -> ToolDefinition:
        return self._definition

    @property
    def input_schema(self) -> dict:
        # 覆盖 ToolHandler 默认 None，供执行器走 JSON Schema 校验分支。
        return self._input_schema

    def matches_connection(self, server_config) -> bool:
        """重连后若工具已移除或定义漂移，旧注册不能继续读取。"""
        return self._client.matches_registration(
            server_config, self._mcp_tool_name, self._description, self._input_schema, self.output_schema,
        )

    async def read_structured(self, arguments: dict[str, Any], context: ToolExecutionContext) -> ToolResult:
        """专用调用不回传文本、外部错误详情或任意元数据。"""
        from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
        from httpx import HTTPStatusError, TransportError
        from mcp.shared.exceptions import MCPError

        try:
            result = await self._client.call_tool(self._mcp_tool_name, arguments, timeout=context.timeout)
        except (asyncio.CancelledError, ResourceCleanupError, asyncio.TimeoutError):
            raise
        except McpUnavailableError:
            return ToolResult(is_error=True, error_code="MCP_UNAVAILABLE")
        except RuntimeError as error:
            # SDK 先于适配层校验声明的输出，异常文本可能包含整段私有响应。
            if "structured content" in str(error) or str(error).startswith("Invalid schema for tool "):
                return ToolResult(is_error=True, error_code="INVALID_OUTPUT")
            return ToolResult(is_error=True, error_code="EXECUTION_ERROR")
        except MCPError as error:
            return _read_failure(error.data)
        except HTTPStatusError as error:
            response = error.response
            if response.status_code in (401, 403):
                return _read_failure({"code": "permission_denied"})
            if response.status_code == 429:
                delay = response.headers.get("retry-after", "")
                return _read_failure({"code": "rate_limited", "retry_after": int(delay) if delay.isdecimal() else None})
            return _read_failure(None)
        except (OSError, BrokenResourceError, ClosedResourceError, EndOfStream, TransportError):
            return ToolResult(is_error=True, error_code="MCP_UNAVAILABLE")
        if result.is_error:
            return _read_failure(result.structured_content)
        return StructuredToolResult(payload=result.structured_content)

    async def execute(
        self,
        arguments: dict[str, Any],
        context: ToolExecutionContext | None = None,
    ) -> ToolResult:
        # 超时设计：ToolExecutor 在外部用 asyncio.wait_for 控制超时；
        # 此处通过 client.call_tool(timeout=...) 设置客户端超时作为兜底保护。
        timeout = self._timeout
        if context is not None and context.timeout:
            timeout = context.timeout
        try:
            result = await self._client.call_tool(
                self._mcp_tool_name, arguments, timeout=timeout
            )
            output = result.content
            if (result.structured_content is not None
                    or any(kind != "text" for kind in result.content_types)):
                summary = {
                    "text": result.content,
                    "content_types": result.content_types,
                    "content_count": result.content_count,
                }
                if result.structured_content is not None:
                    # 账本回查需要完整结果，展示和送模时再限制长度。
                    summary["structuredContent"] = result.structured_content
                output = json.dumps(summary, ensure_ascii=False)
            if result.is_error:
                return ToolResult.from_error(
                    code=ToolErrorCode.EXECUTION_ERROR, message=output or result.error_message or "MCP 工具返回失败",
                    execution_evidence=ToolExecutionEvidence.RETURNED,
                )
            return ToolResult(output=output, execution_evidence=ToolExecutionEvidence.RETURNED)
        except asyncio.CancelledError:
            raise
        except ResourceCleanupError:
            raise
        except asyncio.TimeoutError:
            return ToolResult(
                output=f"MCP 工具执行超时（{timeout}s）",
                is_error=True,
                error_code="TIMEOUT",
                execution_evidence=ToolExecutionEvidence.UNKNOWN,
                error_type="timeout",
            )
        except McpUnavailableError as e:
            return ToolResult(
                output=f"MCP server 不可用: {e}",
                is_error=True,
                error_code="MCP_UNAVAILABLE",
                execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                error_type="mcp_unavailable",
            )
        except Exception as e:
            return ToolResult(
                output=f"MCP 工具执行错误: {e}",
                is_error=True,
                error_code="EXECUTION_ERROR",
                execution_evidence=ToolExecutionEvidence.UNKNOWN,
                error_type="execution",
            )


def _read_failure(data: object) -> StructuredToolResult:
    details = data if isinstance(data, dict) else {}
    code = details.get("code")
    if code not in ("invalid_cursor", "rate_limited", "permission_denied"):
        code = "server_error"
    seconds = details.get("retry_after")
    return StructuredToolResult(
        is_error=True, error_code=code,
        retry_after=seconds if type(seconds) is int and seconds >= 0 else None,
    )
