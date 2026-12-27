"""用真实运行仓库、工具适配器和上下文验证结果、授权与恢复。"""

import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.bootstrap._host_components import _build_tools
from dotclaw.bootstrap.session_interaction import SessionInteractionService
from dotclaw.browser.session import BrowserSession
from dotclaw.awareness.sources import SourceService
from dotclaw.channel.web.activity import _observation_activity
from dotclaw.config.settings import Config, PermissionRole, RbacConfig, TaskTemplate
from dotclaw.context import ContextDependencies, build_context_provider
from dotclaw.main import _resolve_pending_approvals
from dotclaw.mcp.client import McpToolResult
from dotclaw.mcp.tool_adapter import McpToolAdapter
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.runtime.adapters import ApprovalRepositoryAdapter, ToolExecutorAdapter
from dotclaw.runtime.application.dto import run_request_from_dict
from dotclaw.runtime.application.run_watch_service import RunWatchService
from dotclaw.runtime.domain.facts import MessageRole, RunOrigin, RunOriginKind, ToolCall
from dotclaw.runtime.domain.scope import ExecutionBinding, RunScope, RunScopeKind
from dotclaw.runtime.domain.state import RunOutcome
from dotclaw.runtime.domain.tool_recovery import ToolCallState
from dotclaw.tools.awareness_tools import register_awareness_tools
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.browser_tools import register_browser_tools
from dotclaw.tools.discovery import DISCOVERY_TOOL_NAMES, ToolDiscovery, register_discovery_tools
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.file_access_guard import FileAccessGuard
from dotclaw.tools.policy import PolicyDecision, PolicyEngine, default_policy_scope
from dotclaw.tools.registry import ToolRegistry
from dotclaw.tools.result_tools import RESULT_TOOLS
from dotclaw.tools.task_grants import AUTHORIZE
from tests.awareness.test_source_tools import Reader
from tests.runtime_v2.test_tool_correction_targeted import ScriptedLLM, _BudgetPolicy, _engine, _tool_request
from tests.tools.test_tools_mcp_adapter import FakeMcpClient

pytestmark = pytest.mark.asyncio
READ, WRITE = "builtin.files.read_text", "builtin.files.write_text"
COPY, MOVE, DELETE = "builtin.files.copy", "builtin.files.move", "builtin.files.delete"
DISCOVER, LOAD = DISCOVERY_TOOL_NAMES
TOOLS = (*DISCOVERY_TOOL_NAMES, AUTHORIZE, *RESULT_TOOLS, READ, WRITE, COPY, MOVE, DELETE,
         "builtin.files.search", "builtin.files.info", "builtin.web.read", "builtin.web.download")
AGENT = _tool_request("demo").agent_id


def _stack(tmp_path, llm, *, names=TOOLS, preapproved=False, root="reports", explicit=(), rules=None,
           template_tools=(WRITE,)):
    registry = ToolRegistry()
    register_discovery_tools(registry)
    for handler in ToolDiscovery.discover_builtin():
        registry.register(handler)
    scope = default_policy_scope(str(tmp_path))
    scope.denied_paths.append("private/**")
    executor = ToolExecutor(
        registry, policy_engine=PolicyEngine(scope), file_access_guard=FileAccessGuard(),
        agent_tools_resolver=lambda _: names, agent_policy_resolver=lambda _: rules or {},
        task_templates={"reports": TaskTemplate(agents=(AGENT,), tools=template_tools, root=root, preapproved=preapproved)},
        approval_commands=set(explicit),
    )

    class FrozenPolicy(_BudgetPolicy):
        async def resolve(self, request):
            policy = await super().resolve(request)
            policy.policy_data["resource_policy"] = executor.policy_snapshot(request.agent_id)
            return policy

    engine = _engine(tmp_path / "store", llm, ToolExecutorAdapter(executor), tool_names=names)
    engine._tool_port = ToolExecutorAdapter(executor, run_repository=engine._run_repository)
    engine._policy_port = FrozenPolicy(12, 3, names)
    engine._context_port = build_context_provider(ContextDependencies(
        granted_tool_names=executor.granted_tool_names, hidden_tool_calls=engine._tool_port.hidden_tool_calls,
    ))
    return engine, executor


def _request(tmp_path, run_id, *, previous=(), session="same"):
    return replace(
        _tool_request(session), run_id=run_id, recent_tool_run_ids=previous,
        execution_binding=ExecutionBinding(str(tmp_path), None, TOOLS, (), True),
    )


async def _activity(engine, result):
    watcher = RunWatchService(engine._run_repository, engine._cancellation_service,
                              engine._run_change_notifier, "test", inspect_approval=engine.inspect_approval)
    return _observation_activity(await watcher.snapshot_run(result.run_id))


def _approval_service(engine, tmp_path):
    return SessionInteractionService(
        None, None, engine, run_repository=engine._run_repository,
        approval_repository=ApprovalRepositoryAdapter(tmp_path / "store"),
    )


async def test_large_result_lookup_history_and_approved_reference_after_restart(tmp_path):
    text = "合成资料" * 10000 + "末尾标识"
    (tmp_path / "input.txt").write_text(text, encoding="utf-8")
    llm = ScriptedLLM([(ToolCall("source", READ, {"path": "input.txt"}),), None])
    engine, _ = _stack(tmp_path, llm)
    first = await engine.execute(_request(tmp_path, "first"))
    assert first.state.outcome() is RunOutcome.COMPLETED, first.error
    result = next(m for m in llm.contexts[1].messages if m.role is MessageRole.TOOL)
    assert len(result.content) < 6100 and json.loads(result.content)["ref"] == "first:source"
    activity = await _activity(engine, first)
    assert activity.tools[0].result_ref == "first:source" and activity.tools[0].result_truncated
    # 改动原文件后回查仍得到来源调用时的字节。
    (tmp_path / "input.txt").write_text("后续改动", encoding="utf-8")
    llm = ScriptedLLM([
        (ToolCall("read", RESULT_TOOLS[0], {"ref": "first:source", "offset": 40000}),),
        (ToolCall("find", RESULT_TOOLS[1], {"ref": "first:source", "query": "末尾标识"}),),
        (ToolCall("save", WRITE, {"path": "out.txt", "content_ref": "first:source"}),),
    ])
    engine, _ = _stack(tmp_path, llm)
    request = _request(tmp_path, "second", previous=("first",))
    assert run_request_from_dict(request.to_dict()) == request
    waiting = await engine.execute(request)
    assert waiting.state.is_waiting_approval(), waiting.error
    history = "".join(m.content for m in llm.contexts[0].messages)
    assert "first:source" in history and "合成资料" not in history
    assert "末尾标识" in llm.contexts[1].messages[-1].content
    assert json.loads(llm.contexts[2].messages[-1].content)["matches"][0]["offset"] == 40000
    assert not (tmp_path / "out.txt").exists()
    view = await _activity(engine, waiting)
    assert "first:source" in view.tools[-1].approval_preview and "SHA256" in view.tools[-1].approval_preview
    assert view.tools[-1].approval_preview.endswith(text)
    events = await engine._run_repository.load_events(waiting.scope, waiting.run_id)
    assert "合成资料" not in str(events)
    restarted, _ = _stack(tmp_path, ScriptedLLM([None], prefix="restart"))
    _, preview = await _approval_service(restarted, tmp_path).approval_details(waiting.approval_id)
    assert preview == view.tools[-1].approval_preview
    done = await restarted.resolve_approval(waiting.approval_id, True)
    assert done.state.outcome() is RunOutcome.COMPLETED, done.error
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == text
    assert not (await _activity(restarted, done)).tools[-1].approval_preview


async def test_incomplete_reference_preview_cannot_be_approved_but_can_be_rejected(tmp_path, monkeypatch):
    from dotclaw.tools import executor
    (tmp_path / "input.txt").write_text("正文" * 3000 + "末尾", encoding="utf-8")
    engine, _ = _stack(tmp_path, ScriptedLLM([
        (ToolCall("source", READ, {"path": "input.txt"}),),
        (ToolCall("save", WRITE, {"path": "out.txt", "content_ref": "one:source"}),), None,
    ]))
    waiting = await engine.execute(_request(tmp_path, "one"))
    assert waiting.state.is_waiting_approval()
    original = executor._approval_preview
    monkeypatch.setattr(executor, "_approval_preview", lambda *args: original(*args)[:4000])
    assert not (await _activity(engine, waiting)).tools[-1].approval_preview
    service = _approval_service(engine, tmp_path)
    _, preview = await service.approval_details(waiting.approval_id)
    assert not preview
    with pytest.raises(ValueError, match="缺少操作详情"):
        await engine.resolve_approval(waiting.approval_id, True)
    await engine.resolve_approval(waiting.approval_id, False)
    assert not (tmp_path / "out.txt").exists()


async def test_cli_shows_last_line_of_long_write_before_asking(tmp_path):
    text = "正文" * 3000 + "需要核对的末尾"
    engine, _ = _stack(tmp_path, ScriptedLLM([
        (ToolCall("save", WRITE, {"path": "out.txt", "content": text}),), None,
    ]))
    waiting = await engine.execute(_request(tmp_path, "one"))
    channel = SimpleNamespace(ask_user=AsyncMock(return_value="n"))
    await _resolve_pending_approvals(channel, _approval_service(engine, tmp_path), waiting)
    assert text in channel.ask_user.await_args.args[0]
    assert not (tmp_path / "out.txt").exists()


async def test_masked_write_cannot_be_approved_via_api_or_cli(tmp_path):
    engine, _ = _stack(tmp_path, ScriptedLLM([
        (ToolCall("save", WRITE, {"path": "out.txt", "content": "token=private-demo"}),), None,
    ]))
    waiting = await engine.execute(_request(tmp_path, "one"))
    assert waiting.state.is_waiting_approval()
    assert (await _activity(engine, waiting)).tools[-1].arguments == {}
    channel = SimpleNamespace(ask_user=AsyncMock(return_value="y"))
    assert await _resolve_pending_approvals(channel, _approval_service(engine, tmp_path), waiting) == waiting
    assert "private-demo" not in channel.ask_user.await_args.args[0]
    with pytest.raises(ValueError, match="缺少操作详情"):
        await engine.resolve_approval(waiting.approval_id, True)
    await engine.resolve_approval(waiting.approval_id, False)
    assert not (tmp_path / "out.txt").exists()


async def test_structured_mcp_result_keeps_tail_across_turns_and_respects_server_revocation(tmp_path):
    raw = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="合成标题")],
        structuredContent={"data": "句" * 100000, "last": "末尾证据-34124"},
    )
    client = FakeMcpClient("example", call_result=McpToolResult.from_mcp(raw))
    client.call_tool = AsyncMock(wraps=client.call_tool)
    handler = McpToolAdapter(client, "details", "合成结构化数据", {"type": "object"}, needs_approval=False)
    names = (*TOOLS, handler.name)

    def build(llm, run_id, *, allowed=True):
        engine, executor = _stack(tmp_path, llm, names=names)
        executor.registry.register(handler)
        executor.policy_engine.scope.allowed_mcp_servers = ["example"] if allowed else []
        executor.policy_engine.scope.global_rules["mcp.call"] = PolicyDecision.ALLOW
        request = _request(tmp_path, run_id, previous=("origin",) if run_id != "origin" else ())
        return engine, replace(request, execution_binding=replace(request.execution_binding, allowed_tool_names=names))

    llm = ScriptedLLM([(ToolCall("raw", handler.name, {}),), None])
    engine, request = build(llm, "origin")
    run = await engine.execute(request)
    ledger = await engine._run_repository.load_tool_ledger(run.scope, run.run_id)
    text = ledger.calls[0].result.output
    assert json.loads(text)["structuredContent"] == raw.structuredContent
    projected = next(m.content for m in llm.contexts[-1].messages if m.role is MessageRole.TOOL)
    assert len(projected) <= 6000 and "末尾证据" not in projected and json.loads(projected)["ref"] == "origin:raw"

    llm = ScriptedLLM([
        (ToolCall("find", RESULT_TOOLS[1], {"ref": "origin:raw", "query": "末尾证据"}),),
        (ToolCall("write", WRITE, {"content_ref": "origin:raw", "path": "result.json"}),), None,
    ])
    engine, request = build(llm, "next")
    waiting = await engine.execute(request)
    assert waiting.state.is_waiting_approval(), waiting.error
    assert "origin:raw" in str(llm.contexts[0].messages) and "末尾证据-34124" not in str(llm.contexts[0].messages)
    assert "末尾证据-34124" in str(llm.contexts[1].messages)
    done = await engine.resolve_approval(waiting.approval_id, True)
    assert done.state.outcome() is RunOutcome.COMPLETED, done.error
    assert (tmp_path / "result.json").read_bytes() == text.encode()

    llm = ScriptedLLM([(ToolCall("recheck", RESULT_TOOLS[0], {"ref": "origin:raw"}),), None])
    engine, request = build(llm, "revoked", allowed=False)
    denied = await engine.execute(request)
    ledger = await engine._run_repository.load_tool_ledger(denied.scope, denied.run_id)
    assert ledger.calls[0].state is ToolCallState.FAILED and "合成标题" not in str(llm.contexts)
    client.call_tool.assert_awaited_once()


@pytest.mark.parametrize("preapproved", [False, True])
async def test_large_browser_snapshot_is_readable_only_in_its_own_run(tmp_path, monkeypatch, preapproved):
    browser = "builtin.browser.open"
    names = (*TOOLS, browser)
    page = {"text": "示例正文" * 4000 + "页尾标记", "site": "fixture", "revision": "v1",
            "observation": 1, "pending_update": False, "targets": []}
    opened = AsyncMock(return_value=page)
    monkeypatch.setattr(BrowserSession, "open", opened)

    def build(llm, run_id):
        engine, executor = _stack(tmp_path, llm, names=names, preapproved=preapproved)
        sessions = register_browser_tools(executor.registry, {})
        executor.policy_engine.scope.global_rules["browser.read"] = PolicyDecision.ALLOW
        request = _request(tmp_path, run_id, previous=("origin",) if run_id != "origin" else ())
        binding = replace(request.execution_binding, allowed_tool_names=names)
        return engine, sessions, replace(request, execution_binding=binding)

    llm = ScriptedLLM([
        (ToolCall("page", browser, {"url": "fixture"}),),
        (ToolCall("find", RESULT_TOOLS[1], {"ref": "origin:page", "query": "页尾标记"}),),
        *([(ToolCall("grant", AUTHORIZE, {"template": "reports"}),)] if preapproved else []),
        (ToolCall("copy", WRITE, {"path": "reports/page.json", "content_ref": "origin:page"}),), None,
    ])
    engine, sessions, request = build(llm, "origin")
    first = await engine.execute(request)
    await sessions.release(first.run_id)
    assert first.state.outcome() is RunOutcome.COMPLETED, first.error
    snapshot = json.loads(llm.contexts[1].messages[-1].content)
    assert snapshot["truncated"] and snapshot["ref"] == "origin:page"
    assert snapshot["revision"] == "v1" and snapshot["site"] == "fixture"
    assert snapshot["observation"] == 1 and snapshot["pending_update"] is False
    assert "页尾标记" in json.loads(llm.contexts[2].messages[-1].content)["matches"][0]["text"]
    assert not (await _activity(engine, first)).tools[0].result_ref
    ledger = await engine._run_repository.load_tool_ledger(first.scope, first.run_id)
    if preapproved:
        assert ledger.calls[-2].state is ToolCallState.SUCCEEDED
    assert ledger.calls[-1].state is ToolCallState.FAILED and not ledger.calls[-1].approval_id
    assert ledger.calls[-1].result.execution_evidence.value == "not_started"
    assert not (tmp_path / "reports/page.json").exists()

    llm = ScriptedLLM([
        (ToolCall("again", RESULT_TOOLS[0], {"ref": "origin:page"}),),
        (ToolCall("save", WRITE, {"path": "page.json", "content_ref": "origin:page"}),), None,
    ])
    engine, _, request = build(llm, "later")
    later = await engine.execute(request)
    ledger = await engine._run_repository.load_tool_ledger(later.scope, later.run_id)
    assert "origin:page" not in str(llm.contexts[0].messages)
    assert [item.state for item in ledger.calls] == [ToolCallState.FAILED, ToolCallState.FAILED]
    assert "示例正文" not in str(llm.contexts) and not (tmp_path / "page.json").exists()
    opened.assert_awaited_once()


@pytest.mark.parametrize("operation", [WRITE, RESULT_TOOLS[0], RESULT_TOOLS[1]])
async def test_sensitive_source_path_is_not_restored_in_approval_preview(tmp_path, operation):
    path = "token=private-demo.txt"
    (tmp_path / path).write_text("普通合成正文", encoding="utf-8")
    args = {"path": "out.txt", "content_ref": "run:r"} if operation == WRITE else {"ref": "run:r"}
    if operation == RESULT_TOOLS[1]:
        args["query"] = "合成"
    engine, _ = _stack(tmp_path, ScriptedLLM([
        (ToolCall("r", READ, {"path": path}),), (ToolCall("ask", operation, args),), None,
    ]), explicit=(operation,))
    waiting = await engine.execute(_request(tmp_path, "run"))
    assert waiting.state.is_waiting_approval()
    view = await _activity(engine, waiting)
    assert "private-demo" not in str(view.tools[0].arguments)
    assert not view.tools[-1].approval_preview
    events = await engine._run_repository.load_events(waiting.scope, waiting.run_id)
    assert all("private-demo" not in str(event.data.get("approval_preview")) for event in events)
    service = _approval_service(engine, tmp_path)
    channel = SimpleNamespace(ask_user=AsyncMock(return_value="y"))
    assert await _resolve_pending_approvals(channel, service, waiting) == waiting
    assert "private-demo" not in channel.ask_user.await_args.args[0]
    with pytest.raises(ValueError, match="缺少操作详情"):
        await engine.resolve_approval(waiting.approval_id, True)
    await engine.resolve_approval(waiting.approval_id, False)
    assert not (tmp_path / "out.txt").exists()


async def test_background_reference_preview_rechecks_source_permission_while_waiting(tmp_path):
    (tmp_path / "source.txt").write_text("机密合成正文" * 2000, encoding="utf-8")
    engine, executor = _stack(tmp_path, ScriptedLLM([
        (ToolCall("r", READ, {"path": "source.txt"}),),
        (ToolCall("save", WRITE, {"path": "out.txt", "content_ref": "run:r"}),), None,
    ]), explicit=(WRITE,))
    request = replace(
        _request(tmp_path, "run"), scope=RunScope(RunScopeKind.BACKGROUND, "job", "execution"),
        origin=RunOrigin(RunOriginKind.SCHEDULED, "execution"), projection_session_id=None,
    )
    waiting = await engine.execute(request)
    assert waiting.state.is_waiting_approval()
    _, preview, invalid = await engine.inspect_approval(waiting.approval_id)
    assert not invalid and preview.endswith("机密合成正文" * 2000)
    assert not (await _activity(engine, waiting)).tools[-1].approval_preview
    executor.policy_engine.scope.denied_paths.append("source.txt")
    _, preview, invalid = await engine.inspect_approval(waiting.approval_id)
    assert not preview and invalid
    with pytest.raises(ValueError):
        await engine.resolve_approval(waiting.approval_id, True)
    assert not (tmp_path / "out.txt").exists()


async def test_damaged_previous_payload_does_not_block_new_turn_or_repeat_source(tmp_path, caplog):
    (tmp_path / "source").write_text("合成" * 10000, encoding="utf-8")
    llm = ScriptedLLM([(ToolCall("r", READ, {"path": "source"}),), None])
    engine, _ = _stack(tmp_path, llm)
    assert (await engine.execute(_request(tmp_path, "first"))).state.outcome() is RunOutcome.COMPLETED
    assert "first:<调用ID>" in "".join(m.content for m in llm.contexts[0].messages)
    payload, = (tmp_path / "store/runs/first/results").iterdir()
    payload.write_bytes(b"damaged")
    llm = ScriptedLLM([(ToolCall("again", RESULT_TOOLS[0], {"ref": "first:r"}),), None])
    restarted, _ = _stack(tmp_path, llm)
    result = await restarted.execute(_request(tmp_path, "second", previous=("first",)))
    assert result.state.outcome() is RunOutcome.COMPLETED, result.error
    assert "跳过不可用的历史工具记录" in caplog.text
    assert "first:r" not in "".join(m.content for m in llm.contexts[0].messages)
    ledger = await restarted._run_repository.load_tool_ledger(result.scope, result.run_id)
    record, = ledger.calls
    assert record.state is ToolCallState.FAILED and "存储不可用" in record.result.output
    assert payload.read_bytes() == b"damaged"


@pytest.mark.parametrize("reason", ["session", "tool", "resource", "missing", "failure"])
async def test_reference_cannot_escape_or_turn_failure_into_a_write(tmp_path, reason):
    (tmp_path / "source").write_text("合成原文", encoding="utf-8")
    engine, _ = _stack(tmp_path, ScriptedLLM([
        (ToolCall("r", READ, {"path": "absent" if reason == "failure" else "source"}),), None,
    ]))
    first = await engine.execute(_request(tmp_path, "first"))
    assert first.state.outcome() is RunOutcome.COMPLETED
    ref = "first:r" if reason != "missing" else "../first:r"
    engine, executor = _stack(tmp_path, ScriptedLLM([
        (ToolCall("w", WRITE, {"path": "output", "content_ref": ref}),), None,
    ]), names=tuple(t for t in TOOLS if reason != "tool" or t != READ))
    if reason == "resource":
        executor.policy_engine.scope.denied_paths.append("source")
    result = await engine.execute(_request(tmp_path, "second", session="other" if reason == "session" else "same"))
    assert result.state.outcome() is RunOutcome.COMPLETED, result.error
    ledger = await engine._run_repository.load_tool_ledger(result.scope, result.run_id)
    assert ledger.calls[0].state is ToolCallState.FAILED
    assert not (tmp_path / "output").exists()


async def test_old_search_result_cannot_disclose_a_newly_denied_child(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "source").write_text("合成检索结果", encoding="utf-8")
    engine, _ = _stack(tmp_path, ScriptedLLM([
        (ToolCall("r", "builtin.files.search", {"path": "docs", "query": "合成"}),), None,
    ]))
    first = await engine.execute(_request(tmp_path, "first"))
    assert first.state.outcome() is RunOutcome.COMPLETED
    for name, restricted in [("same", False), ("changed", True)]:
        llm = ScriptedLLM([(ToolCall("inspect", RESULT_TOOLS[0], {"ref": "first:r"}),), None])
        engine, executor = _stack(tmp_path, llm)
        if restricted:
            executor.policy_engine.scope.denied_paths.append("docs/source")
        result = await engine.execute(_request(tmp_path, name))
        assert result.state.outcome() is RunOutcome.COMPLETED
        ledger = await engine._run_repository.load_tool_ledger(result.scope, result.run_id)
        assert ("合成检索结果" in ledger.calls[0].result.output) is not restricted
        assert (ledger.calls[0].state is ToolCallState.FAILED) is restricted


async def test_one_template_approval_can_resume_but_does_not_escape_task_or_path(tmp_path):
    request = _request(tmp_path, "one")
    engine, _ = _stack(tmp_path, ScriptedLLM([(ToolCall("grant", AUTHORIZE, {"template": "reports"}),)]))
    waiting = await engine.execute(request)
    assert waiting.state.is_waiting_approval(), waiting.error
    assert "reports" in (await _activity(engine, waiting)).tools[0].approval_preview
    llm = ScriptedLLM([
        (ToolCall("a", WRITE, {"path": "reports/a", "content": "一"}),),
        (ToolCall("b", WRITE, {"path": "reports/b", "content": "二"}),),
        (ToolCall("c", WRITE, {"path": "outside", "content": "三"}),),
    ], prefix="restart")
    engine, _ = _stack(tmp_path, llm)
    second = await engine.resolve_approval(waiting.approval_id, True)
    assert second.state.is_waiting_approval(), second.error
    assert (tmp_path / "reports/a").read_text(encoding="utf-8") == "一"
    assert (tmp_path / "reports/b").read_text(encoding="utf-8") == "二"
    assert not (tmp_path / "outside").exists()
    await engine.resolve_approval(second.approval_id, False)
    later, _ = _stack(tmp_path, ScriptedLLM([(ToolCall("again", WRITE, {"path": "reports/d", "content": "四"}),)]))
    result = await later.execute(_request(tmp_path, "two"))
    assert result.state.is_waiting_approval() and not (tmp_path / "reports/d").exists()


@pytest.mark.parametrize("policy", ["allow", "deny", "ask", "forced"])
async def test_preapproved_template_cannot_override_stronger_controls(tmp_path, policy):
    llm = ScriptedLLM([
        (ToolCall("grant", AUTHORIZE, {"template": "reports"}),),
        (ToolCall("write", WRITE, {"path": "reports/ok", "content": "合成测试"}),), None,
    ])
    engine, _ = _stack(tmp_path, llm, preapproved=True, explicit=(WRITE,) if policy == "forced" else (),
                       rules={"workspace.write": policy} if policy != "forced" else {})
    result = await engine.execute(_request(tmp_path, "one"))
    assert result.state.is_waiting_approval() == (policy in ("ask", "forced")), result.error
    assert (tmp_path / "reports/ok").exists() == (policy == "allow")


async def test_default_template_requires_matching_parent_and_unchanged_workspace(tmp_path):
    _, executor = _stack(tmp_path, ScriptedLLM([]), preapproved=True)
    context = ToolExecutionContext(
        agent_id=AGENT, granted_tool_descriptions={name: "" for name in TOOLS},
        frozen_policy=executor.policy_snapshot(AGENT),
    )
    assert "reports" in executor.task_templates(context)
    parent = executor.policy_snapshot("parent")
    context.frozen_policy["parents"] = [parent]
    assert not executor.task_templates(context)
    executor._task_templates["reports"] = executor._task_templates["reports"].model_copy(
        update={"agents": (AGENT, "parent")},
    )
    assert not executor.task_templates(context)
    context = replace(context, frozen_policy=executor.policy_snapshot(AGENT))
    context.frozen_policy["parents"] = [executor.policy_snapshot("parent")]
    assert "reports" in executor.task_templates(context)
    context.frozen_policy["parents"][0]["workspace_root"] = str(tmp_path / "old-root")
    assert not executor.task_templates(context)
    context.frozen_policy["parents"] = [executor.policy_snapshot("parent")]
    context.frozen_policy["parents"][0]["task_templates"].clear()
    assert not executor.task_templates(context)
    context.frozen_policy["parents"] = []
    context.frozen_policy["workspace_root"] = str(tmp_path / "old-root")
    assert not executor.task_templates(context)


async def test_special_source_grant_revocation_blocks_replay_and_generic_references(tmp_path):
    reader = Reader()
    reader.binding = replace(reader.binding, grant=reader.binding.grant.model_copy(update={"agent_id": AGENT}))
    db = tmp_path / "business" / "synthetic.sqlite3"
    await SqlitePersonalTaskRepository(db).initialize(new_standalone=True)
    service = SourceService(db, reader)
    listing = "builtin.awareness.sources.list"
    names = (*TOOLS, listing)
    llm = ScriptedLLM([
        (ToolCall("sources", listing, {}),),
        (ToolCall("wait", WRITE, {"path": "pending", "content": "挂起"}),),
    ])
    engine, executor = _stack(tmp_path, llm, names=names)
    register_awareness_tools(executor.registry, service, set())
    request = replace(_request(tmp_path, "run"), execution_binding=ExecutionBinding(str(tmp_path), None, names, (), True))
    waiting = await engine.execute(request)
    assert waiting.state.is_waiting_approval(), waiting.error
    assert "mcp.mail.list" in str(llm.contexts[-1].messages)
    assert not (await _activity(engine, waiting)).tools[0].result_ref
    reader.binding = replace(reader.binding, grant=reader.binding.grant.model_copy(update={"agent_id": "other"}))
    resumed = ScriptedLLM([
        (ToolCall("copy", RESULT_TOOLS[0], {"ref": "run:sources"}),),
        (ToolCall("find", RESULT_TOOLS[1], {"ref": "run:sources", "query": "mail"}),),
        (ToolCall("save", WRITE, {"path": "out", "content_ref": "run:sources"}),), None,
    ], prefix="resume")
    engine, executor = _stack(tmp_path, resumed, names=names)
    register_awareness_tools(executor.registry, service, set())
    result = await engine.resolve_approval(waiting.approval_id, False)
    assert "mcp.mail.list" not in str(resumed.contexts)
    ledger = await engine._run_repository.load_tool_ledger(result.scope, result.run_id)
    assert [r.call.call_id for r in ledger.calls[2:]] == ["copy", "find", "save"]
    assert all(r.state is ToolCallState.FAILED for r in ledger.calls[2:])
    assert not (tmp_path / "out").exists() and reader.calls == 0


async def test_denied_result_cannot_be_retried_with_defaults_after_template_grant(tmp_path):
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports/a").write_text("合成原文", encoding="utf-8")
    first, _ = _stack(tmp_path, ScriptedLLM([(ToolCall("r", READ, {"path": "reports/a"}),), None]))
    await first.execute(_request(tmp_path, "first"))
    llm = ScriptedLLM([
        (ToolCall("denied", RESULT_TOOLS[0], {"ref": "first:r"}),),
        (ToolCall("grant", AUTHORIZE, {"template": "reports"}),),
        (ToolCall("same", RESULT_TOOLS[0], {"ref": "first:r", "offset": 0}),), None,
    ])
    engine, executor = _stack(tmp_path, llm, template_tools=(READ,), preapproved=True)
    executor.policy_engine.scope.global_rules["workspace.read"] = PolicyDecision.ASK
    waiting = await engine.execute(_request(tmp_path, "second"))
    assert waiting.state.is_waiting_approval()
    done = await engine.resolve_approval(waiting.approval_id, False)
    ledger = await engine._run_repository.load_tool_ledger(done.scope, done.run_id)
    refused, grant, retry = ledger.calls
    assert refused.approval_decision is False and grant.state is ToolCallState.SUCCEEDED
    assert retry.state is ToolCallState.FAILED and retry.result.tool_error_code == "APPROVAL_DENIED"
    assert "合成原文" not in str(llm.contexts)


@pytest.mark.parametrize("restriction", ["path", "role"])
async def test_replay_hides_revoked_file_and_its_reference_copies(tmp_path, restriction):
    (tmp_path / "private-input").write_text("应当遮挡的旧内容", encoding="utf-8")
    llm = ScriptedLLM([
        (ToolCall("r", READ, {"path": "private-input"}),),
        (ToolCall("excerpt", RESULT_TOOLS[0], {"ref": "run:r"}),),
        (ToolCall("find", RESULT_TOOLS[1], {"ref": "run:r", "query": "旧内容"}),),
        (ToolCall("wait", WRITE, {"path": "output", "content": "无关"}),),
    ])
    engine, _ = _stack(tmp_path, llm)
    waiting = await engine.execute(_request(tmp_path, "run"))
    assert waiting.state.is_waiting_approval()
    assert sum("应当遮挡" in m.content for m in llm.contexts[-1].messages) == 3
    resumed = ScriptedLLM([None], prefix="resume")
    names = tuple(t for t in TOOLS if restriction != "role" or t != READ)
    engine, executor = _stack(tmp_path, resumed, names=names)
    if restriction == "path":
        executor.policy_engine.scope.denied_paths.append("private-input")
    result = await engine.resolve_approval(waiting.approval_id, False)
    assert result.state.outcome() is RunOutcome.COMPLETED, result.error
    sent = resumed.contexts[0].messages
    assert "应当遮挡" not in str(sent) and "private-input" not in str(sent)
    assert {m.tool_call_id for m in sent if "unavailable" in m.content} == {"r", "excerpt", "find"}
    facts = await engine._run_repository.load_messages(result.scope, result.run_id)
    assert sum("应当遮挡" in m.content for m in facts) == 3


@pytest.mark.parametrize("operation", [MOVE, DELETE])
async def test_binary_file_version_allows_approved_move_or_delete(tmp_path, operation):
    path = tmp_path / "archive.bin"
    raw = b"\xff\x00binary"
    path.write_bytes(raw)
    args = {"path": path.name}
    if operation == MOVE:
        args["destination"] = "moved.bin"
    llm = ScriptedLLM([
        (ToolCall("version", "builtin.files.info", {"path": path.name, "checksum": True}),),
        (ToolCall("change", operation, args),), None,
    ])
    engine, _ = _stack(tmp_path, llm)
    waiting = await engine.execute(_request(tmp_path, "binary"))
    assert waiting.state.is_waiting_approval(), waiting.error
    assert path.read_bytes() == raw
    done = await engine.resolve_approval(waiting.approval_id, True)
    assert done.state.outcome() is RunOutcome.COMPLETED, done.error
    assert not path.exists()
    if operation == MOVE:
        assert (tmp_path / "moved.bin").read_bytes() == raw


async def test_link_cannot_redirect_a_delete_or_reauthorize_old_bytes(tmp_path):
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "document").write_text(name, encoding="utf-8")
    link = tmp_path / "alias"

    def point_to(name):
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(tmp_path / name), str(link))
        else:
            link.symlink_to(tmp_path / name, target_is_directory=True)

    point_to("first")
    try:
        llm = ScriptedLLM([
            (ToolCall("r", READ, {"path": "alias/document"}),),
            (ToolCall("remove", DELETE, {"path": "alias/document"}),), None,
        ])
        engine, _ = _stack(tmp_path, llm)
        first = await engine.execute(_request(tmp_path, "source"))
        ledger = await engine._run_repository.load_tool_ledger(first.scope, first.run_id)
        assert ledger.calls[0].state is ToolCallState.SUCCEEDED
        assert ledger.calls[1].state is ToolCallState.FAILED
        assert (tmp_path / "first/document").is_file()
        link.rmdir() if os.name == "nt" else link.unlink()
        point_to("second")
        again, executor = _stack(tmp_path, ScriptedLLM([
            (ToolCall("lookup", RESULT_TOOLS[0], {"ref": "source:r"}),), None,
        ]))
        executor.policy_engine.scope.denied_paths.append("first/**")
        replay = await again.execute(_request(tmp_path, "next"))
        record, = (await again._run_repository.load_tool_ledger(replay.scope, replay.run_id)).calls
        assert record.state is ToolCallState.FAILED
    finally:
        link.rmdir() if os.name == "nt" else link.unlink()


@pytest.mark.parametrize("kind", ["web", "download", "reference"])
async def test_background_approval_identifies_actual_web_or_result_source(tmp_path, kind, monkeypatch):
    url = "https://example.org/manual?page=3&token=private-query"
    calls = []
    if kind == "reference":
        (tmp_path / "origin.txt").write_text("不应在读取审批前展开的正文", encoding="utf-8")
        calls.append((ToolCall("read", READ, {"path": "origin.txt"}),))
        tool, args = RESULT_TOOLS[0], {"ref": "run:read"}
    elif kind == "web":
        tool, args = "builtin.web.read", {"url": url}
    else:
        tool, args = "builtin.web.download", {"url": url, "path": "copy.txt"}
    calls.append((ToolCall("ask", tool, args),))
    engine, _ = _stack(tmp_path, ScriptedLLM([*calls, None]), explicit=(tool,))
    request = replace(
        _request(tmp_path, "run"), scope=RunScope(RunScopeKind.BACKGROUND, "job", "execution"),
        origin=RunOrigin(RunOriginKind.SCHEDULED, "execution"), projection_session_id=None,
    )
    waiting = await engine.execute(request)
    assert waiting.state.is_waiting_approval(), waiting.error
    target, preview, reason = await engine.inspect_approval(waiting.approval_id)
    assert reason is None and preview
    if kind == "reference":
        assert "run:read" in preview and READ in preview and "origin.txt" in preview
        assert "不应在读取审批前展开的正文" not in preview
    else:
        assert "https://example.org/manual" in preview and "private-query" not in preview
        assert "GET" in preview
        if kind == "download":
            assert target == "copy.txt" and "copy.txt" in preview
    monkeypatch.setattr("dotclaw.tools.executor._approval_preview", lambda *_: "")
    with pytest.raises(ValueError, match="缺少操作详情"):
        await engine.resolve_approval(waiting.approval_id, True)
    await engine.resolve_approval(waiting.approval_id, False)
    assert not (tmp_path / "copy.txt").exists()


@pytest.mark.parametrize("operation", ["confirm", "authorize", "long_batch"])
async def test_browser_approval_never_approves_a_hidden_or_partial_scope(tmp_path, monkeypatch, operation):
    batch = operation != "confirm"
    action = "favorite" if batch else "delete"
    tool = "builtin.browser.authorize" if batch else "builtin.browser.confirm"
    names = (*TOOLS, "builtin.browser.open", tool)
    targets = [{"target_id": f"row-{i}", "summary": f"第{i}项" + "文" * 410} for i in range(11)]
    if operation != "long_batch":
        targets[0]["summary"] = "文档 token=private-demo"
    args = {"site": "fixture", "revision": "r1", "action": action}
    args.update({"targets": targets, "limit": 9} if batch else targets[0])

    async def open_page(self, url):
        self.site = url
        return {"site": url, "revision": "r1", "targets": [dict(t, actions=[action]) for t in targets]}

    monkeypatch.setattr(BrowserSession, "open", open_page)
    llm = ScriptedLLM([
        (ToolCall("page", "builtin.browser.open", {"url": "fixture"}),),
        (ToolCall("ask", tool, args),), None,
    ])
    engine, executor = _stack(tmp_path, llm, names=names)
    sessions = register_browser_tools(executor.registry, {})
    executor.policy_engine.scope.global_rules.update({
        "browser.read": PolicyDecision.ALLOW, "browser.write": PolicyDecision.ALLOW,
    })
    request = _request(tmp_path, "batch")
    binding = replace(request.execution_binding, allowed_tool_names=names)
    waiting = await engine.execute(replace(request, execution_binding=binding))
    assert waiting.state.is_waiting_approval(), waiting.error
    view = (await _activity(engine, waiting)).tools[-1]
    service = _approval_service(engine, tmp_path)
    original, _ = await service.approval_details(waiting.approval_id)
    assert original.arguments == args
    channel = SimpleNamespace(ask_user=AsyncMock(return_value="y"))
    if operation == "long_batch":
        assert view.arguments == args
        done = await _resolve_pending_approvals(channel, service, waiting)
        prompt = channel.ask_user.await_args.args[0]
        assert all(item["summary"] in prompt and item["target_id"] in prompt for item in targets)
        assert '"limit": 9' in prompt and done.state.outcome() is RunOutcome.COMPLETED
    else:
        assert view.arguments == {}
        assert await _resolve_pending_approvals(channel, service, waiting) == waiting
        prompt = channel.ask_user.await_args.args[0]
        assert "private-demo" not in prompt and "拒绝" in prompt and "确认执行" not in prompt
        channel.ask_user.return_value = "n"
        done = await _resolve_pending_approvals(channel, service, waiting)
        ledger = await engine._run_repository.load_tool_ledger(done.scope, done.run_id)
        assert ledger.calls[-1].result.tool_error_code == "APPROVAL_DENIED"
    await sessions.release(waiting.run_id)


@pytest.mark.parametrize("tool", ["builtin.web.read", "builtin.web.download"])
async def test_web_approval_hides_query_values_on_all_display_copies(tmp_path, tool, monkeypatch):
    url = "https://example.org/manual?q=private-query&sig=private-signature"
    fetch = AsyncMock(return_value=(b"fixture", "text/plain", "utf-8"))
    monkeypatch.setattr("dotclaw.tools.public_web.fetch", fetch)
    args = {"url": url}
    if tool == "builtin.web.download":
        args["path"] = "copy.txt"
    engine, _ = _stack(tmp_path, ScriptedLLM([(ToolCall("ask", tool, args),), None]), explicit=(tool,))
    waiting = await engine.execute(_request(tmp_path, "website"))
    service = _approval_service(engine, tmp_path)
    original, _ = await service.approval_details(waiting.approval_id)
    assert original.arguments == args
    view = (await _activity(engine, waiting)).tools[-1]
    read = tool == "builtin.web.read"
    channel = SimpleNamespace(ask_user=AsyncMock(return_value="y" if read else "n"))
    done = await _resolve_pending_approvals(channel, service, waiting)
    for display in (str(view.arguments), view.approval_preview, channel.ask_user.await_args.args[0]):
        assert "https://example.org/manual" in display
        assert "private-query" not in display and "private-signature" not in display
    assert "值已隐藏" in view.approval_preview
    if read:
        fetch.assert_awaited_once_with(url, download=False)
        completed = (await _activity(engine, done)).tools[-1]
        assert completed.arguments["url"] == json.loads(completed.result)["url"] == "https://example.org/manual"
    else:
        fetch.assert_not_awaited()
    assert not (tmp_path / "copy.txt").exists()


@pytest.mark.parametrize("url", ["https://[bad?q=private-demo", "https://user:private-demo@example.org/"])
async def test_invalid_web_call_keeps_activity_readable_without_credentials(tmp_path, url):
    call = ToolCall("invalid", "builtin.web.read", {"url": url})
    engine, _ = _stack(tmp_path, ScriptedLLM([(call,), None]))
    result = await engine.execute(_request(tmp_path, "bad-url"))
    view = (await _activity(engine, result)).tools[-1]
    assert view.status == "failed" and "private-demo" not in view.model_dump_json()


@pytest.mark.parametrize("args", [{}, {"template": None}])
async def test_explicit_approval_to_list_templates_grants_nothing(tmp_path, args):
    llm = ScriptedLLM([
        (ToolCall("list", AUTHORIZE, args),),
        (ToolCall("save", WRITE, {"path": "reports/out.txt", "content": "未授权"}),), None,
    ])
    (tmp_path / "reports").mkdir()
    engine, _ = _stack(tmp_path, llm, explicit=(AUTHORIZE,))
    waiting = await engine.execute(_request(tmp_path, "templates"))
    assert waiting.state.is_waiting_approval()
    view = (await _activity(engine, waiting)).tools[-1]
    assert view.arguments == {"template": None} and "不会启用" in view.approval_preview
    writing = await engine.resolve_approval(waiting.approval_id, True)
    assert writing.state.is_waiting_approval() and writing.approval_id != waiting.approval_id
    ledger = await engine._run_repository.load_tool_ledger(writing.scope, writing.run_id)
    assert "reports" in json.loads(ledger.calls[0].result.output)["templates"]
    assert ledger.calls[-1].call.name == WRITE and not (tmp_path / "reports/out.txt").exists()
    await engine.resolve_approval(writing.approval_id, False)


async def test_changed_template_cannot_consume_old_approval(tmp_path):
    llm = ScriptedLLM([(ToolCall("grant", AUTHORIZE, {"template": "reports"}),)])
    engine, _ = _stack(tmp_path, llm)
    waiting = await engine.execute(_request(tmp_path, "one"))
    restarted, _ = _stack(tmp_path, ScriptedLLM([None], prefix="restart"), root="other")
    result = await restarted.resolve_approval(waiting.approval_id, True)
    ledger = await restarted._run_repository.load_tool_ledger(result.scope, result.run_id)
    assert ledger.calls[0].state is ToolCallState.FAILED


async def test_cli_binds_template_preview_and_blocks_approval_when_missing(tmp_path):
    engine, _ = _stack(tmp_path, ScriptedLLM([(ToolCall("grant", AUTHORIZE, {"template": "reports"}),)]))
    waiting = await engine.execute(_request(tmp_path, "one"))
    service = _approval_service(engine, tmp_path)
    call, preview = await service.approval_details(waiting.approval_id)
    assert call.call_id == "grant" and "本次运行 one" in preview
    channel = SimpleNamespace(ask_user=AsyncMock(return_value="y"))
    stale = SimpleNamespace(approval_details=AsyncMock(return_value=(call, "")), resolve_approval=AsyncMock())
    assert await _resolve_pending_approvals(channel, stale, waiting) == waiting
    stale.resolve_approval.assert_not_awaited()
    channel.ask_user.return_value = "n"
    await _resolve_pending_approvals(channel, service, waiting)
    prompt = channel.ask_user.await_args.args[0]
    assert AUTHORIZE in prompt and WRITE in prompt and "reports" in prompt and "逐次审批" in prompt


async def test_both_resources_and_load_are_independently_authorized(tmp_path):
    _, executor = _stack(tmp_path, ScriptedLLM([]), explicit=(LOAD,))
    ctx = ToolExecutionContext(
        agent_id=AGENT, agentrun_id="test", available_tool_names=TOOLS,
        granted_tool_descriptions={name: name for name in TOOLS}, frozen_policy=executor.policy_snapshot(AGENT),
        execution_binding=ExecutionBinding(str(tmp_path), None, TOOLS, (), True),
    )
    for operation in (COPY, MOVE):
        for path, dest in [("source", "private/blocked"), ("private/source", "other"), ("source", "../out")]:
            denied = await executor.preflight_for_runtime(operation, {"path": path, "destination": dest}, ctx)
            assert denied.is_error and not denied.approval_required
    download = await executor.preflight_for_runtime("builtin.web.download", {
        "url": "https://example.org/doc", "path": "private/destination",
    }, ctx)
    assert download.is_error
    args = {"query": "file", "load": True}
    assert (await executor.preflight_for_runtime(DISCOVER, args, ctx)).approval_required
    limited = replace(ctx, available_tool_names=(DISCOVER,))
    assert (await executor.preflight_for_runtime(DISCOVER, args, limited)).is_error
    executor.policy_engine.scope.global_rules["workspace.read"] = PolicyDecision.DENY
    assert COPY not in executor.granted_tool_names(AGENT)


async def test_foreground_workspace_excludes_private_storage_and_background_artifacts(tmp_path):
    names = (READ, WRITE, "builtin.files.list_directory", "builtin.files.find", "builtin.files.search", AUTHORIZE)
    config = Config(rbac=RbacConfig({AGENT: "demo"}, {"demo": PermissionRole(names, {})}))
    config.tools.policy.denied_paths = ["other/**"]
    private = tmp_path / "run[1]"
    db = tmp_path / "assistant.db"
    executor = _build_tools(config, None, workspace_root=tmp_path, private_directories=(private,), task_database=db)
    assert AUTHORIZE not in executor.granted_tool_names(AGENT)
    assert config.tools.policy.denied_paths == ["other/**"]
    executor._file_access_guard.artifacts = SimpleNamespace(workspace_root=tmp_path / "jobs-root")
    forbidden = ("run[1]/result", "assistant.db-wal", "assistant.db", "other/note",
                 "jobs-root/jobs/J/executions/R/artifacts/file")
    for index, name in enumerate((*forbidden, "run1/public")):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("合成内容" + str(index), encoding="utf-8")
    context = ToolExecutionContext(agent_id=AGENT, agentrun_id="run", available_tool_names=names,
                                   frozen_policy=executor.policy_snapshot(AGENT))
    for name in forbidden:
        assert (await executor.execute_for_runtime(READ, {"path": name}, context, approved=False)).is_error
        denied = await executor.preflight_for_runtime(WRITE, {"path": name, "content": "修改"}, context, approved=True)
        assert denied.is_error and not denied.approval_required
    read = await executor.execute_for_runtime(READ, {"path": "run1/public"}, context, approved=False)
    assert read.output == "合成内容5"
    for tool, args in [(names[2], {}), (names[3], {"pattern": "*"}), (names[4], {"query": "合成"})]:
        result = await executor.execute_for_runtime(tool, {"path": ".", **args}, context, approved=False)
        assert not result.is_error, result.output
        assert "run1" in result.output
        assert all(key not in result.output for key in ("run[1]", "assistant.db", "other", "artifacts"))
