"""授权读取的边界、错误分类及普通 MCP 调用兼容性。"""

import json
from unittest.mock import AsyncMock, patch
import sys

import pytest
from mcp.types import CallToolResult, Tool
from pydantic import ValidationError

from dotclaw.awareness.reader import AwarenessReader, SourceReadError
from dotclaw.awareness.reports import ReportService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.bootstrap._host_components import _build_tools
from dotclaw.config.settings import _raw_to_config
from dotclaw.mcp import McpClient, McpToolAdapter, McpToolInfo, McpToolResult, MCPToolProvider
from dotclaw.tools.base import ToolExecutionContext


TOOL = "mcp.mail.list_changes"
GRANT = {
    "id": "mail-read", "agent_id": "pa", "server": "mail", "original_tool": "list-changes",
    "account_binding": "dedicated-mail", "fixed_args": {"folder": "inbox"},
    "page_arg": "page", "sync_arg": "since", "allowed_item_fields": ["id", "subject"],
    "min_interval_seconds": 600,
}
INPUT = {"type": "object", "required": ["folder"], "properties": {
    "folder": {"type": "string"}, "page": {"type": "integer"}, "since": {"type": "string"},
}}
OUTPUT = {"type": "object", "properties": {"items": {"type": "array"}}, "required": ["items"]}


def _config(*, role="allow", global_rule="ask", allowed=None, approvals=(), disabled=(), tools=(TOOL,)):
    return _raw_to_config({
        "tools": {
            "builtin_enabled": False, "approval_commands": list(approvals), "disabled_tools": list(disabled),
            "policy": {"rules": {"mcp.call": global_rule},
                       "allowed_mcp_servers": ["mail"] if allowed is None else allowed},
            "mcp_servers": [{"name": "mail", "command": sys.executable}],
        },
        "rbac": {"bindings": {"pa": "reader"}, "roles": {
            "reader": {"rules": {"mcp.call": role}, "tools": list(tools)}}},
        "awareness": {"read_grants": [GRANT]},
    })


def _reader(*, forced=False, original="list-changes", **options):
    config = _config(**options)
    executor = _build_tools(config, None)
    client = McpClient(config.tools.mcp_servers[0], config.tools.mcp_global)
    client._tools = [McpToolInfo(original, "读取变化", INPUT, OUTPUT)]
    call_tool = AsyncMock(spec=client.call_tool, return_value=McpToolResult("兼容文本", structured_content={"items": []}))
    client.call_tool = call_tool
    executor.registry.register(McpToolAdapter(
        client, original, "读取变化", INPUT, output_schema=OUTPUT, needs_approval=forced, global_approval=True,
    ))
    return config, executor, client, call_tool, AwarenessReader(config, executor)


async def _read(reader, binding, **positions):
    return await reader.read("pa", "mail-read", definition_hash=binding.definition_hash,
                             grant_fingerprint=binding.grant_fingerprint, **positions)


@pytest.mark.asyncio
async def test_source_visibility_and_polling_resolve_only_the_requested_tool(tmp_path):
    config, executor, _, call_tool, reader = _reader(tools=(TOOL, "builtin.assistant.tasks.list"))
    binding = reader.describe("pa", "mail-read")
    other = binding.grant.model_copy(update={"id": "archive", "account_binding": "archive"})
    config.awareness.read_grants.insert(0, other)
    path = tmp_path / "scope.sqlite"
    db = SqlitePersonalTaskRepository(path)
    await db.initialize(new_standalone=True)
    with db._connection_scope(write=True) as c:
        c.execute("""INSERT INTO awareness_sources(id,owner,grant_id,scope_key,config_json,
            definition_hash,grant_fingerprint,status,interval)
            VALUES('mail','personal','mail-read',?,'{}',?,?,'active',600)""",
            (binding.scope_key, binding.definition_hash, binding.grant_fingerprint))
    reports = ReportService(path, reader, "pa")
    # 同一角色另有来源与工具。检查通知和采集都不能在锁内为无关工具重建定义。
    with patch.object(executor.registry, "get", wraps=executor.registry.get) as lookup, \
            patch.object(reader, "describe", wraps=reader.describe) as describe:
        with db._connection_scope(snapshot=True) as c:
            assert reports.visible(c, "mail")
            describe.assert_called_once_with("pa", "mail-read")
        assert await _read(reader, binding) == {"items": []}
        call_tool.assert_awaited_once()
        assert {call.args[0] for call in lookup.call_args_list} == {TOOL}
        config.tools.disabled_tools.append(TOOL)
        with db._connection_scope(snapshot=True) as c:
            assert not reports.visible(c, "mail")


@pytest.mark.asyncio
async def test_exact_binding_preserves_ordinary_approval_and_text(caplog):
    config, executor, _, call_tool, reader = _reader()
    binding, = reader.list_grants("pa")
    assert binding.output_schema == OUTPUT
    assert reader.actor_for("mail-read") == "pa"
    call_tool.assert_not_awaited()
    context = ToolExecutionContext(agent_id="pa", available_tool_names=(TOOL,))
    pending = await executor.execute_for_runtime(TOOL, {"folder": "inbox"}, context, approved=False)
    assert pending.approval_required
    call_tool.assert_not_awaited()
    assert await _read(reader, binding, page_position=1, sync_position="private-token") == {"items": []}
    call_tool.assert_awaited_once_with(
        "list-changes", {"folder": "inbox", "page": 1, "since": "private-token"}, timeout=60.0,
    )
    assert "private-token" not in caplog.text
    result = await executor.execute_for_runtime(TOOL, {"folder": "inbox"}, context, approved=True)
    ordinary = json.loads(result.output)
    assert ordinary["text"] == "兼容文本" and ordinary["structuredContent"] == {"items": []}
    assert not hasattr(result, "payload")
    assert executor.requires_approval(TOOL, context)
    with pytest.raises(SourceReadError, match="invalid_arguments"):
        await _read(reader, binding, page_position="不是数字")
    assert call_tool.await_count == 2
    config.awareness.read_grants.clear()
    with pytest.raises(SourceReadError, match="grant_unavailable"):
        await _read(reader, binding)
    assert call_tool.await_count == 2


@pytest.mark.parametrize("options", [
    {"role": "ask"}, {"role": "deny"}, {"global_rule": "deny"}, {"allowed": []},
    {"approvals": [TOOL]}, {"disabled": [TOOL]}, {"tools": []}, {"forced": True},
    {"original": "list_changes"},
])
@pytest.mark.asyncio
async def test_unattended_read_rejects_stronger_constraints_before_call(options):
    _, executor, _, call_tool, reader = _reader(**options)
    assert reader.list_grants("pa") == ()
    with pytest.raises(SourceReadError):
        await reader.read("pa", "mail-read", definition_hash="", grant_fingerprint="")
    if options.get("allowed") == []:
        assert executor.policy_snapshot("pa")["allowed_mcp_servers"] == []
    call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_identity_connection_and_tool_drift_require_new_preview():
    config, _, client, call_tool, reader = _reader()
    binding = reader.describe("pa", "mail-read")
    assert reader.list_grants("other") == ()
    with pytest.raises(SourceReadError):
        reader.describe("other", "mail-read")
    config.tools.mcp_servers[0].headers["Authorization"] = "changed"
    with pytest.raises(SourceReadError, match="binding_changed"):
        await _read(reader, binding)
    assert reader.describe("pa", "mail-read").scope_key == binding.scope_key
    client._tools = []
    with pytest.raises(SourceReadError, match="binding_unavailable"):
        reader.describe("pa", "mail-read")
    call_tool.assert_not_awaited()


@pytest.mark.parametrize("response,code,blocked,retry", [
    (McpToolResult('{"items":[]}'), "invalid_structure", True, None),
    (McpToolResult("secret", structured_content={"items": "secret"}), "invalid_structure", True, None),
    (McpToolResult("secret", is_error=True), "server_error", False, None),
    (McpToolResult("secret", True, structured_content={"code": "permission_denied"}),
     "permission_denied", True, None),
    (McpToolResult("secret", True, structured_content={"code": "invalid_cursor"}), "invalid_cursor", True, None),
    (McpToolResult("secret", True, structured_content={"code": "rate_limited", "retry_after": 120}),
     "rate_limited", False, 120),
    (TimeoutError("secret"), "timeout", False, None),
])
@pytest.mark.asyncio
async def test_errors_never_become_empty_page(response, code, blocked, retry, caplog):
    _, _, _, call_tool, reader = _reader()
    if isinstance(response, Exception):
        call_tool.side_effect = response
    else:
        call_tool.return_value = response
    with pytest.raises(SourceReadError) as exc:
        await _read(reader, reader.describe("pa", "mail-read"))
    assert (exc.value.code, exc.value.blocked, exc.value.retry_after) == (code, blocked, retry)
    assert "secret" not in str(exc.value) + caplog.text
    call_tool.assert_awaited_once()


def test_grants_reject_collisions_and_unknown_connection_fields():
    assert _raw_to_config({}).awareness.read_grants == []
    for values in ([GRANT, GRANT], [{**GRANT, "sync_arg": "page"}], [{**GRANT, "page_arg": "folder"}],
                   [{**GRANT, "fixed_args": {"filter": {"api_key": "secret"}}}],
                   [{**GRANT, "account_binding": ""}], [{**GRANT, "command": "untrusted"}]):
        with pytest.raises(ValidationError):
            _raw_to_config({"awareness": {"read_grants": values}})


@pytest.mark.asyncio
async def test_disabled_mcp_forged_grant_and_revocation_during_read():
    config, executor, _, call_tool, reader = _reader()
    binding = reader.describe("pa", "mail-read")
    forged = binding.grant.model_copy(update={"fixed_args": {"folder": "other"}})
    assert executor.granted_mcp_handler(forged) is None
    config.tools.mcp_enabled = False
    with pytest.raises(SourceReadError, match="grant_unavailable"):
        await _read(reader, binding)
    call_tool.assert_not_awaited()
    config.tools.mcp_enabled = True

    async def revoke(*args, **kwargs):
        config.awareness.read_grants.clear()
        return McpToolResult("", structured_content={"items": [{"id": 1}]})

    call_tool.side_effect = revoke
    with pytest.raises(SourceReadError, match="grant_unavailable"):
        await _read(reader, binding)
    call_tool.assert_awaited_once()


def test_sdk_names_and_wire_aliases():
    tool = McpToolInfo.from_mcp(Tool.model_validate({
        "name": "raw", "description": "test", "inputSchema": INPUT, "outputSchema": OUTPUT,
    }))
    assert tool.input_schema == INPUT and tool.output_schema == OUTPUT
    result = McpToolResult.from_mcp(CallToolResult.model_validate({
        "content": [], "structuredContent": {"items": []}, "isError": True,
    }))
    assert result.is_error and result.structured_content == {"items": []}


@pytest.mark.asyncio
async def test_stdio_four_page_structured_replay(tmp_path):
    script = tmp_path / "read_pages.py"
    script.write_text('''
import json, sys
for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    method = req["method"]
    if method == "initialize":
        result = {"protocolVersion": req["params"]["protocolVersion"],
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "pages", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "list-changes", "description": "pages",
                  "inputSchema": {"type": "object", "properties": {"folder": {"type": "string"}, "page": {"type": "integer"}}},
                  "outputSchema": {"type": "object", "properties": {"items": {"type": "array"}}, "required": ["items"]}}]}
    elif method == "tools/call":
        args = req["params"]["arguments"]
        assert req["params"]["name"] == "list-changes" and args["folder"] == "inbox"
        page = args["page"]
        result = {"content": [] if page % 2 else [{"type": "text", "text": "text"}],
                  "structuredContent": {"items": [{"id": page}], "has_more": page < 4}}
    elif method == "resources/list":
        result = {"resources": []}
    else:
        result = {"prompts": []}
    print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}), flush=True)
''', encoding="utf-8")
    config = _config()
    config.tools.mcp_servers[0].args = [str(script)]
    executor = _build_tools(config, None)
    provider = MCPToolProvider(config.tools.mcp_global, config.tools.mcp_servers, executor.registry,
                               policy_engine=executor.policy_engine)
    try:
        assert await provider.start() == [TOOL]
        reader = AwarenessReader(config, executor)
        binding = reader.describe("pa", "mail-read")
        assert binding.output_schema is not None and binding.output_schema["required"] == ["items"]
        for number in range(1, 5):
            assert await _read(reader, binding, page_position=number) == {
                "items": [{"id": number}], "has_more": number < 4,
            }
    finally:
        await provider.shutdown()
