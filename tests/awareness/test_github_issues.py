"""使用示例配置和合成的官方结构化响应，替换外部 MCP 调用。"""

from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from mcp.types import CallToolResult
import pytest
import yaml

from dotclaw.awareness.collector import Collector
from dotclaw.awareness.reader import AwarenessReader, SourceReadError
from dotclaw.awareness.sources import SourceCreate, SourcePreview, SourceService
from dotclaw.bootstrap._host_components import _build_tools
from dotclaw.config.settings import _raw_to_config
from dotclaw.mcp import McpClient, McpToolAdapter, McpToolInfo, McpToolResult
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository

from .test_source_tools import CTX


TOOL = "mcp.github_issues.list_issues"
INPUT = {"type": "object", "required": ["owner", "repo"], "properties": {
    "owner": {"type": "string"}, "repo": {"type": "string"}, "after": {"type": "string"},
    "perPage": {"type": "integer"}, "fields": {"type": "array", "items": {"type": "string"}},
}, "additionalProperties": False}
ONE = {"number": 1, "title": "修复导出", "state": "OPEN", "updated_at": "2030-01-01T00:00:00Z"}
TWO = dict(ONE, number=2, title="核对文档")
FIRST = {"totalCount": 2, "issues": [ONE], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}
LAST = {"totalCount": 2, "issues": [TWO], "pageInfo": {"hasNextPage": False, "endCursor": "c2"}}
EMPTY = {"totalCount": 0, "issues": [], "pageInfo": {"hasNextPage": False}}


def response(payload):
    # 文本故意写成有效空快照，缺少结构化结果时不得采信。
    reply = {"content": [{"type": "text", "text": json.dumps(EMPTY)}]}
    if payload is not None:
        reply["structuredContent"] = payload
    return McpToolResult.from_mcp(CallToolResult.model_validate(reply))


@pytest.fixture
async def source(tmp_path):
    raw, preview, create = yaml.safe_load_all(Path(__file__).with_name("github_issues.example.yaml").read_text("utf-8"))
    raw["tools"]["builtin_enabled"] = False
    config = _raw_to_config(raw)
    executor = _build_tools(config, None)
    client = McpClient(config.tools.mcp_servers[0], config.tools.mcp_global)
    client._tools = [McpToolInfo("list_issues", "读取议题", INPUT)]
    call = AsyncMock(spec=client.call_tool)
    client.call_tool = call
    executor.registry.register(McpToolAdapter(client, "list_issues", "读取议题", INPUT, global_approval=True))
    path = tmp_path / "issues.db"
    db = SqlitePersonalTaskRepository(path)
    await db.initialize(new_standalone=True)
    service = SourceService(path, AwarenessReader(config, executor))
    return config, executor, call, db, service, preview, create


@pytest.fixture
async def baseline(source):
    config, executor, call, db, service, preview, create = source
    call.side_effect = [response(FIRST), response(FIRST), response(LAST)]
    result = await service.preview(SourcePreview.model_validate(preview), CTX)
    assert result["more"] and result["count"] == 1 and result["sample"] == {"title": "***", "text": "***"}
    create["preview_ref"] = result["preview_ref"]
    receipt = await service.write(SourceCreate.model_validate(create),
                                  replace(CTX, tool_call_id="create", idempotency_key="create"))
    assert receipt["status"] == "baselining"
    with db._connection_scope() as c:
        start = datetime.fromisoformat(c.execute("SELECT next_due FROM awareness_sources").fetchone()[0])
    clock = Mock(return_value=start)
    collector = Collector(service.db_path, service.reader, clock=clock)
    assert await collector.collect(receipt["id"], start) == 2
    args = config.awareness.read_grants[0].fixed_args
    assert [item.args for item in call.await_args_list] == [
        ("list_issues", args), ("list_issues", args), ("list_issues", dict(args, after="c1"))]
    with db._connection_scope() as c:
        assert c.execute("SELECT count(*) FROM awareness_events WHERE status='baseline'").fetchone()[0] == 2
        clock.return_value = datetime.fromisoformat(c.execute("SELECT next_due FROM awareness_sources").fetchone()[0])
    return collector, receipt["id"], clock


async def test_closed_issue_visible_and_revocation_stops_collection(source, baseline):
    config, executor, call, db, service, *_ = source
    collector, key, clock = baseline
    args = config.awareness.read_grants[0].fixed_args
    context = replace(CTX, available_tool_names=(TOOL,))
    assert (await executor.execute_for_runtime(TOOL, args, context, approved=False)).approval_required
    assert call.await_count == 3
    closed = dict(ONE, state="CLOSED", updated_at="2030-01-02T00:00:00Z")
    call.side_effect = [response(dict(LAST, issues=[closed, TWO]))]
    assert await collector.collect(key, clock()) == 1
    assert call.await_args.args == ("list_issues", args)
    with db._connection_scope() as c:
        changed = c.execute("SELECT * FROM awareness_events WHERE status='pending'").fetchone()
        assert changed["previous_event_id"] and json.loads(changed["revision"]) == closed["updated_at"]
        assert json.loads(changed["selected_fields"]) == {"title": ONE["title"], "text": "CLOSED"}
        clock.return_value = datetime.fromisoformat(c.execute("SELECT next_due FROM awareness_sources").fetchone()[0])
    config.awareness.read_grants.clear()
    assert await collector.collect(key, clock()) is None
    assert call.await_count == 4 and not service.visible_source_ids(CTX.agent_id)
    with db._connection_scope() as c:
        assert c.execute("SELECT last_error FROM awareness_sources").fetchone()[0] == "grant_unavailable"


@pytest.mark.parametrize("pages", [
    [None], [[]], [{}], [dict(EMPTY, issues=None)], [dict(EMPTY, totalCount=False)], [dict(EMPTY, totalCount=-1)],
    [dict(EMPTY, pageInfo={})], [dict(EMPTY, pageInfo={"hasNextPage": 0})],
    [dict(FIRST, pageInfo={"hasNextPage": True, "endCursor": " "})],
    [dict(FIRST, pageInfo={"hasNextPage": True})], [dict(FIRST, issues=[])],
    [dict(LAST, issues=[])], [LAST], [FIRST, None], [FIRST, dict(LAST, issues=[])],
    [FIRST, dict(LAST, totalCount=1)], [FIRST, dict(LAST, issues=[ONE])],
    [dict(FIRST, totalCount=3), dict(LAST, totalCount=3)],
    [dict(FIRST, totalCount=3), dict(FIRST, totalCount=3, issues=[TWO])],
    [dict(FIRST, issues=[dict(ONE, number=True)])], [dict(FIRST, issues=[dict(ONE, number=0)])],
    [dict(FIRST, issues=[dict(ONE, updated_at=1)])],
    *[[dict(FIRST, issues=[{k: v for k, v in ONE.items() if k != field}])] for field in ONE],
])
async def test_invalid_snapshot_preserves_previous_success(source, baseline, pages):
    _, _, call, db, *_ = source
    collector, key, clock = baseline
    call.side_effect = [response(page) for page in pages]
    with db._connection_scope() as c:
        success = c.execute("SELECT last_success FROM awareness_sources").fetchone()[0]
        events = c.execute("SELECT * FROM awareness_events ORDER BY rowid").fetchall()
    assert await collector.collect(key, clock()) is None
    with db._connection_scope() as c:
        assert c.execute("SELECT * FROM awareness_events ORDER BY rowid").fetchall() == events
        assert tuple(c.execute("SELECT status,last_success FROM awareness_sources").fetchone()) == ("blocked", success)
        assert c.execute("SELECT state FROM awareness_collections ORDER BY rowid DESC").fetchone()[0] == "failed"


async def test_empty_first_page_without_cursor(source):
    _, _, call, _, service, preview, _ = source
    call.return_value = response(EMPTY)
    result = await service.preview(SourcePreview.model_validate(preview), CTX)
    assert result["preview_ref"] and result["count"] == 0 and not result["more"]


@pytest.mark.parametrize("override", [
    {"page": {"kind": "none"}}, {"page": {"kind": "token", "arg": "after", "next": ["wrong"]}},
    {"fields": {"title": ["title"]}}, {"items": ["other"]}, {"exclude_if_present": ["state"]},
    {"fixed_args": {"owner": "other", "repo": "demo"}},
])
async def test_mapping_cannot_change_scope_or_pagination(source, override):
    _, _, call, _, service, preview, _ = source
    preview["config"].update(override)
    result = await service.preview(SourcePreview.model_validate(preview), CTX)
    assert result["error_code"] == "grant_mismatch" and not result["preview_ref"]
    call.assert_not_awaited()


@pytest.mark.parametrize("args", [
    {"owner": "example-org"}, {"owner": "x", "repo": "*"}, {"owner": "x", "repo": "y", "state": "OPEN"},
    {"owner": "x", "repo": "y", "fields": ["number"]}, {"owner": "x", "repo": "y", "perPage": True},
])
async def test_invalid_grant_rejected_before_read(source, args):
    config, _, call, _, service, preview, _ = source
    grant = config.awareness.read_grants[0]
    config.awareness.read_grants[0] = grant.model_copy(update={"fixed_args": args})
    with pytest.raises(SourceReadError, match="grant_mismatch"):
        await service.preview(SourcePreview.model_validate(preview), CTX)
    call.assert_not_awaited()
