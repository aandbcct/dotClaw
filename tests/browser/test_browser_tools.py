"""只使用替身走真实工具注册、权限、审批预检与执行链。"""

import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.bootstrap._host_components import _build_tools
from dotclaw.browser.session import BrowserError, BrowserUncertain
from dotclaw.common.resource_errors import ResourceCleanupError
from dotclaw.common.tool_replay import ToolExecutionEvidence
from dotclaw.config.settings import BrowserConfig, Config, PermissionRole, _raw_to_config
from dotclaw.runtime.adapters.tool_executor_adapter import ToolExecutorAdapter
from dotclaw.runtime.application.dto import ToolInvocation, ToolResultStatus
from dotclaw.runtime.application.engine import RuntimeEngine
from dotclaw.runtime.domain.cancellation import CancellationPhase
from dotclaw.runtime.domain.context import ContextSlotStatus, ToolDefinitionSlotContent, ToolDefinitionsSlotContent
from dotclaw.runtime.domain.events import RunEventType
from dotclaw.runtime.domain.facts import ToolCall
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.runtime.domain.state import RunOutcome
from dotclaw.tools import browser_tools
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.discovery import DISCOVERY_TOOL_NAMES
from dotclaw.tools.policy import PolicyDecision
from tests.runtime_v2.test_runtime_engine import ApprovalLLM, ApprovalTool, _engine, _request

PREFIX = "builtin.browser."
NAMES = tuple(PREFIX + op for op in (
    "open", "observe", "act", "extract", "close", "authorize", "submit", "confirm", "revoke",
))
TARGETS = [{"target_id": str(i), "summary": f"条目{i}"} for i in (1, 2)]
BASE = {"site": "fixture", "action": "favorite", "revision": "r1"}
BATCH = {**BASE, "targets": TARGETS, "limit": 1}
FIRST = {**BASE, **TARGETS[0]}


class _Session:
    def __init__(self, sites):
        self.site = ""
        self.version = 0
        self.calls = []
        self.closed = False
        self.failure = None
        self.targets = [dict(t, actions=["favorite", "delete"]) for t in TARGETS]

    async def open(self, url):
        self.site = url
        return await self.observe()

    async def observe(self):
        self.version += 1
        return {"site": self.site, "revision": f"r{self.version}", "targets": self.targets}

    async def act(self, revision, ref, action, value):
        return await self.observe()

    async def extract(self, revision):
        return {"revision": revision, "links": []}

    def is_high_impact(self, action):
        if action not in ("favorite", "delete"):
            raise BrowserError("动作未开放")
        return action == "delete"

    async def submit(self, revision, action, target_id, summary):
        self.calls.append(target_id)
        await asyncio.sleep(0)
        if self.failure:
            raise self.failure
        return {"receipt": target_id}

    async def close(self):
        self.closed = True


def _config():
    cfg = Config()
    cfg.tools.browser = BrowserConfig(enabled=True)
    cfg.tools.unattended_allow_profiles = ["browser.write"]
    cfg.rbac.bindings["a"] = "assistant"
    cfg.rbac.roles["assistant"] = PermissionRole(NAMES + DISCOVERY_TOOL_NAMES, {})
    return cfg


def _context(**changes):
    return replace(ToolExecutionContext(
        agentrun_id="run", tool_call_id="call", agent_id="a",
        scope=RunScope(RunScopeKind.ASSISTANT, "personal", "foreground"),
        available_tool_names=NAMES + DISCOVERY_TOOL_NAMES,
    ), **changes)


async def _call(executor, op, args, context=None, *, preflight=False):
    ctx = context or _context()
    method = executor.preflight_for_runtime if preflight else executor.execute_for_runtime
    return await method(PREFIX + op, args, ctx, approved=ctx.approved)


async def _approved(executor, op="authorize", args=BATCH, call_id="grant"):
    context = _context(tool_call_id=call_id)
    pending = await _call(executor, op, args, context, preflight=True)
    assert pending.approval_required and pending.approval_operation_keys
    return replace(context, approved=True, approval_operation_keys=pending.approval_operation_keys)


@pytest.fixture
async def executor(monkeypatch):
    monkeypatch.setattr(browser_tools, "BrowserSession", _Session)
    tools = _build_tools(_config(), None)
    assert not (await _call(tools, "open", {"url": "fixture"})).is_error
    yield tools
    await tools.browser_sessions.shutdown()


def test_switch_registration_and_static_policy():
    assert not set(NAMES).intersection(_build_tools(Config(), None).registry.all_names())
    with pytest.raises(ValueError):
        _raw_to_config({"tools": {"browser": {"enabled": "false"}}})
    with pytest.raises(ValueError):
        _raw_to_config({"tools": {"browser": {"enabled": True, "sites": {"fixture": {}}}}})
    cfg = _config()
    cfg.tools.disabled_tools = [PREFIX + "act"]
    cfg.rbac.roles["assistant"].rules["browser.write"] = "deny"
    names = _build_tools(cfg, None).granted_tool_names("a")
    assert PREFIX + "observe" in names and PREFIX + "act" not in names
    assert PREFIX + "confirm" not in names
    cfg.tools.browser = BrowserConfig(True, {"news": {"origin": "https://news.example", "paths": ["/"]}})
    cfg.tools.policy.rules["network.http"] = "deny"
    assert PREFIX + "open" not in _build_tools(cfg, None).granted_tool_names("a")


async def test_discovery_load_and_frozen_deny(executor):
    descriptions = {tool.name: tool.description for tool in executor.snapshot_definitions() if tool.name in NAMES}
    context = _context(available_tool_names=DISCOVERY_TOOL_NAMES, granted_tool_descriptions=descriptions)
    for query, expected in (
        ("browser", set(NAMES)), ("浏览器", set(NAMES)),
        ("收藏", {PREFIX + "authorize", PREFIX + "submit"}),
        ("删除", {PREFIX + "confirm"}), ("筛选", {PREFIX + "act"}),
        ("翻页", {PREFIX + "act", PREFIX + "extract"}),
    ):
        found = await executor.execute_for_runtime("builtin.tools.discover", {"query": query}, context, approved=False)
        page = json.loads(found.output)
        assert page["total"] == len(expected) and not page["has_more"], query
        assert {row["name"] for row in page["tools"]} == expected, query
    loaded = await executor.execute_for_runtime("builtin.tools.load", {"names": list(NAMES)}, context, approved=False)
    assert set(json.loads(loaded.output)["loaded"]) == set(NAMES)
    assert (await _call(executor, "observe", {}, context)).error_code == "POLICY_DENIED"
    frozen = executor.policy_snapshot("a")
    frozen["global_rules"]["browser.write"] = "deny"
    restricted = replace(context, frozen_policy=frozen)
    found = await executor.execute_for_runtime("builtin.tools.discover", {"query": "收藏"}, restricted, approved=False)
    assert json.loads(found.output)["tools"] == []
    result = await _call(executor, "authorize", BATCH, _context(frozen_policy=frozen), preflight=True)
    assert result.error_code == "POLICY_DENIED" and not result.approval_required


async def test_approval_binds_call_parameters_and_role(executor):
    ctx = await _approved(executor)
    page = executor.browser_sessions.pages["run"]
    assert not page.grant and not page.session.calls
    assert (await _call(executor, "authorize", BATCH)).approval_required
    assert (await _call(executor, "submit", FIRST)).is_error
    assert (await _call(executor, "authorize", dict(BATCH, limit=2), ctx)).is_error
    assert (await _call(executor, "authorize", BATCH, replace(ctx, tool_call_id="other"))).is_error
    assert (await executor.execute_approved(PREFIX + "authorize", BATCH, ctx)).is_error
    for forbidden in (
        replace(ctx, root_run_id="parent"),
        replace(ctx, scope=RunScope(RunScopeKind.ASSISTANT, "personal", "followup:1")),
        replace(ctx, scope=RunScope(RunScopeKind.BACKGROUND, "job", "execution")),
    ):
        assert (await _call(executor, "authorize", BATCH, forbidden)).error_code == "POLICY_DENIED"
    executor.policy_engine.scope.global_rules["browser.write"] = PolicyDecision.DENY
    assert (await _call(executor, "authorize", BATCH, ctx)).error_code == "POLICY_DENIED"
    assert not page.grant


async def test_unseen_changed_or_unavailable_targets_never_request_approval(executor):
    session = executor.browser_sessions.pages["run"].session
    session.targets = [dict(TARGETS[0], actions=["favorite"]), dict(TARGETS[1], actions=["delete"])]
    await _call(executor, "observe", {})
    for target in (dict(TARGETS[0], target_id="invented"), dict(TARGETS[0], summary="伪造摘要")):
        for op, args in (
            ("authorize", dict(BATCH, targets=[target], revision="r2")),
            ("confirm", dict(target, action="delete", site="fixture", revision="r2")),
        ):
            result = await _call(executor, op, args, preflight=True)
            assert result.is_error and not result.approval_required
    assert (await _call(executor, "authorize", dict(BATCH, revision="r2"), preflight=True)).is_error
    assert (await _call(executor, "confirm", dict(FIRST, revision="r2", action="delete"))).is_error
    session.targets = [dict(TARGETS[0], summary="已变更", actions=["favorite"])]
    await _call(executor, "observe", {})
    stale = dict(BATCH, revision="r3", targets=[TARGETS[0]])
    assert (await _call(executor, "authorize", stale, preflight=True)).is_error
    assert not session.calls


async def test_no_actions_replaces_previous_evidence(executor):
    session = executor.browser_sessions.pages["run"].session
    session.targets = [dict(TARGETS[0], actions=[])]
    await _call(executor, "observe", {})
    session.targets = []
    await _call(executor, "observe", {})
    result = await _call(executor, "authorize", dict(BATCH, revision="r3"), preflight=True)
    assert result.is_error and not result.approval_required


async def test_cross_page_batch_requires_current_item_for_each_submission(executor):
    session = executor.browser_sessions.pages["run"].session
    third = {"target_id": "3", "summary": "第三项"}
    session.targets = [dict(third, actions=["favorite", "delete"])]
    await _call(executor, "act", {"revision": "r1", "action": "click", "ref": "next"})
    batch = dict(BATCH, revision="r2", targets=[TARGETS[0], third])
    approved = await _approved(executor, args=batch)
    assert not (await _call(executor, "authorize", batch, approved)).is_error
    assert (await _call(executor, "submit", dict(FIRST, revision="r2"))).is_error
    assert (await _call(executor, "confirm", dict(FIRST, action="delete", revision="r2"), preflight=True)).is_error
    assert not session.calls
    assert not (await _call(executor, "submit", {**BASE, **third, "revision": "r2"})).is_error
    assert session.calls == ["3"]
    session.targets = [{"target_id": "4", "summary": "第四项", "actions": ["favorite"]}]
    await _call(executor, "observe", {})
    await _call(executor, "close", {})
    await _call(executor, "open", {"url": "fixture"})
    previous = dict(BATCH, targets=[{"target_id": "4", "summary": "第四项"}])
    assert (await _call(executor, "authorize", previous, preflight=True)).is_error


@pytest.mark.parametrize("assistant", [True, False])
async def test_frontend_approval_resumes_with_frozen_call(executor, assistant):
    adapter = ToolExecutorAdapter(executor)
    name = PREFIX + "confirm"
    tool = ToolDefinitionSlotContent(name, "单次审批", {})
    slot = SimpleNamespace(slot_id="tools", status=ContextSlotStatus.INCLUDED,
                           content=ToolDefinitionsSlotContent((tool,)))
    view = SimpleNamespace(
        scope=_context().scope if assistant else RunScope(RunScopeKind.SESSION, "s", "s"),
        projection_session_id=None if assistant else "s", root_run_id=None,
        execution_binding=None, input_message_id="input", input_created_at="",
        active_context_version=SimpleNamespace(slots=(slot,)),
        policy=SimpleNamespace(agent_id="a", policy_data={
            "tools": [tool.to_dict()], "resource_policy": executor.policy_snapshot("a"),
        }),
    )
    invocation = ToolInvocation("run", ToolCall("confirm", name, dict(FIRST, action="delete")))
    pending = await adapter.preflight(invocation, view)
    assert pending.status is ToolResultStatus.APPROVAL_REQUIRED
    resumed = replace(invocation, approved=True, approval_operation_keys=pending.approval_operation_keys)
    assert (await adapter.preflight(resumed, view)).status is ToolResultStatus.COMPLETED
    assert (await adapter.execute(resumed, view)).status is ToolResultStatus.COMPLETED
    assert executor.browser_sessions.pages["run"].session.calls == ["1"]


async def test_approval_cannot_resume_after_page_change(executor):
    args = dict(FIRST, action="delete")
    ctx = await _approved(executor, "confirm", args)
    await _call(executor, "observe", {})
    assert (await _call(executor, "confirm", args, ctx, preflight=True)).is_error
    assert (await _call(executor, "confirm", args, ctx)).is_error
    assert not executor.browser_sessions.pages["run"].session.calls


async def test_quota_reentry_and_version_change(executor):
    ctx = await _approved(executor)
    assert not (await _call(executor, "authorize", BATCH, ctx)).is_error
    assert (await _call(executor, "authorize", BATCH, ctx)).is_error
    assert (await _call(executor, "submit", dict(FIRST, summary="已改变"))).is_error
    assert (await _call(executor, "submit", dict(FIRST, site="other"))).is_error
    await _call(executor, "act", {"revision": "r1", "action": "click", "ref": "next"})
    assert (await _call(executor, "submit", FIRST)).is_error
    results = await asyncio.gather(*(
        _call(executor, "submit", dict(FIRST, revision="r2"), _context(tool_call_id=str(i))) for i in range(2)
    ))
    assert sum(not result.is_error for result in results) == 1
    await _call(executor, "observe", {})
    assert (await _call(executor, "submit", {**BASE, **TARGETS[1], "revision": "r3"})).is_error
    assert (await _call(executor, "authorize", dict(BATCH, revision="r3"), preflight=True)).is_error
    assert executor.browser_sessions.pages["run"].session.calls == ["1"]


async def test_high_impact_and_invalid_batch(executor):
    args = dict(FIRST, action="delete")
    for request in (dict(BATCH, action="delete"), dict(BATCH, action="unknown"),
                    dict(BATCH, targets=TARGETS * 2), dict(BATCH, limit=3), dict(BATCH, limit=True)):
        assert (await _call(executor, "authorize", request, preflight=True)).is_error
    assert (await _call(executor, "submit", args)).is_error
    assert (await _call(executor, "confirm", args)).approval_required
    ctx = await _approved(executor, "confirm", args)
    assert (await _call(executor, "confirm", dict(args, target_id="2"), ctx)).is_error
    assert not (await _call(executor, "confirm", args, ctx)).is_error
    await _call(executor, "observe", {})
    assert (await _call(executor, "confirm", dict(args, revision="r2"), preflight=True)).is_error


@pytest.mark.parametrize("failure", [BrowserUncertain("无回执"), TimeoutError()])
async def test_uncertain_consumes_quota(executor, failure):
    await _call(executor, "authorize", BATCH, await _approved(executor))
    session = executor.browser_sessions.pages["run"].session
    session.failure = failure
    result = await _call(executor, "submit", FIRST)
    assert result.execution_evidence is ToolExecutionEvidence.UNKNOWN
    await _call(executor, "observe", {})
    for target in TARGETS:
        assert (await _call(executor, "submit", {**BASE, **target, "revision": "r2"})).is_error
    assert session.calls == ["1"]


async def test_revoke_close_release_and_shutdown(executor):
    await _call(executor, "authorize", BATCH, await _approved(executor))
    other = _context(agentrun_id="other")
    await _call(executor, "open", {"url": "fixture"}, other)
    assert (await _call(executor, "submit", FIRST, other)).is_error
    await _call(executor, "revoke", {})
    assert (await _call(executor, "submit", FIRST)).is_error
    await _call(executor, "authorize", BATCH, await _approved(executor, call_id="again"))
    pages = executor.browser_sessions.pages
    original = pages["run"].session
    await _call(executor, "close", {})
    assert original.closed
    await _call(executor, "open", {"url": "fixture"})
    assert (await _call(executor, "submit", FIRST)).is_error
    current, second = pages["run"].session, pages["other"].session
    await executor.browser_sessions.release("run")
    assert current.closed and not second.closed and "run" not in pages
    await executor.browser_sessions.shutdown()
    assert second.closed and not pages


async def test_cancel_during_submit_and_terminal_cleanup(executor):
    await _call(executor, "authorize", BATCH, await _approved(executor))
    sessions = executor.browser_sessions
    session = sessions.pages["run"].session
    entered = asyncio.Event()

    async def pending(*args):
        entered.set()
        await asyncio.Event().wait()

    session.submit = pending
    task = asyncio.create_task(_call(executor, "submit", FIRST))
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ("fixture", "favorite", "1") in sessions.pages["run"].used
    engine = SimpleNamespace(
        _release_run_tools=sessions.release, _release_sandbox=None, _context_port=AsyncMock(),
        _run_repository=SimpleNamespace(find_run=AsyncMock(return_value=None)),
    )
    for ended in (False, True):
        result = SimpleNamespace(run_id="run", state=SimpleNamespace(is_ended=lambda: ended))
        await RuntimeEngine._release_run_context_if_terminal(engine, result)
        assert session.closed == ended
    engine._context_port.release_scope.assert_awaited_once()


async def test_browser_close_failure_still_releases_context_and_delegation(executor):
    sessions = executor.browser_sessions
    session = sessions.pages["run"].session
    session.close = AsyncMock(side_effect=[BrowserError("关闭失败"), None])
    engine = SimpleNamespace(
        _release_run_tools=sessions.release, _release_sandbox=None, _context_port=AsyncMock(), _delegation_port=AsyncMock(),
        _run_repository=SimpleNamespace(find_run=AsyncMock(return_value=SimpleNamespace(parent_run_id="p", run_id="run"))),
    )
    result = SimpleNamespace(run_id="run", state=SimpleNamespace(is_ended=lambda: True))
    with pytest.raises(ResourceCleanupError) as failure:
        await RuntimeEngine._release_run_context_if_terminal(engine, result)
    assert isinstance(failure.value.__cause__, BrowserError)
    engine._context_port.release_scope.assert_awaited_once()
    engine._delegation_port.result.assert_awaited_once_with("run")
    assert not sessions.pages["run"].observed and not sessions.pages["run"].current
    with pytest.raises(ExceptionGroup) as group:
        await sessions.shutdown()
    assert group.value.exceptions == (failure.value,)
    session.close.assert_awaited_once()
    sessions.confirm_cleanup("run")
    assert not sessions.pages


@pytest.fixture
async def waiting_engine(tmp_path, executor):
    engine = _engine(tmp_path, context_tool_names=("dangerous",))
    engine._llm_port, engine._tool_port = ApprovalLLM(), ApprovalTool()
    engine._release_run_tools = executor.browser_sessions.release
    engine._confirm_run_tools = executor.browser_sessions.confirm_cleanup
    waiting = await engine.execute(replace(_request("browser"), run_id="run"))
    assert waiting.state.is_waiting_approval()
    assert not executor.browser_sessions.pages["run"].session.closed
    return engine


async def test_abandon_closes_after_gate_release(executor, waiting_engine):
    session = executor.browser_sessions.pages["run"].session

    async def close():
        assert not waiting_engine._cancellation_service.gate("run").locked()
        session.closed = True

    session.close = close
    result = await waiting_engine.abandon_run("run")
    assert result.state.is_abandoned() and session.closed


async def test_browser_release_precedes_cancellation_commit_outside_gate(executor, waiting_engine):
    engine = waiting_engine
    await engine.request_cancel("run", "停止")
    session = executor.browser_sessions.pages["run"].session
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow_close():
        assert not engine._cancellation_service.gate("run").locked()
        started.set()
        await finish.wait()
        session.closed = True

    session.close = slow_close
    closing = asyncio.create_task(engine.complete_cancellation("run"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        run = await engine._run_repository.find_run("run")
        assert not run.state.is_ended()
        assert (await engine._run_repository.load_cancellation(run.scope, "run")).phase is CancellationPhase.DRAINING
        assert not await engine._run_repository.has_pending_cancellation_commit(run.scope, "run")
        await asyncio.wait_for(engine.request_cancel("run", "再次停止"), 2)
    finally:
        finish.set()
        result = await closing
    assert session.closed and result.state.outcome() is RunOutcome.CANCELLED
    assert (await engine._run_repository.load_cancellation(run.scope, "run")).phase is CancellationPhase.SETTLED


async def test_caller_cancelled_during_failed_close_records_block_before_propagation(executor, waiting_engine):
    engine = waiting_engine
    await engine.request_cancel("run", "停止")
    session = executor.browser_sessions.pages["run"].session
    started, finish = asyncio.Event(), asyncio.Event()

    async def failed_close():
        assert not engine._cancellation_service.gate("run").locked()
        started.set()
        await finish.wait()
        raise BrowserError("关闭失败")

    session.close = failed_close
    closing = asyncio.create_task(engine.complete_cancellation("run"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        closing.cancel()
        await asyncio.sleep(0)
        assert not closing.done()
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError) as interrupted:
        await closing
    assert isinstance(interrupted.value.__cause__, ResourceCleanupError)
    run = await engine._run_repository.find_run("run")
    record = await engine._run_repository.load_cancellation(run.scope, "run")
    assert record.phase is CancellationPhase.BLOCKED
    assert record.diagnostic_code == "browser_cleanup_unverified"
    assert not run.state.is_ended()
    assert not await engine._run_repository.has_pending_cancellation_commit(run.scope, "run")
    await engine.confirm_cancellation_cleanup("run", "已人工核实浏览器已退出")


async def test_failed_close_blocks_cancellation_across_retry_and_recovery(executor, waiting_engine, tmp_path):
    engine = waiting_engine
    await engine.request_cancel("run", "停止")
    session = executor.browser_sessions.pages["run"].session
    session.close = AsyncMock(side_effect=[BrowserError("关闭失败"), None])
    for attempt in (engine, engine, _engine(tmp_path)):
        if attempt is not engine:
            await attempt.recover_cancellations()
        result = await attempt.complete_cancellation("run")
        assert result.control_status == "cancelling" and not result.state.is_ended()
        record = await attempt.refresh_cancellation_progress("run")
        assert record.phase is CancellationPhase.BLOCKED
        assert record.diagnostic_code == "browser_cleanup_unverified"
        events = await attempt._run_repository.load_events(result.scope, "run")
        assert all(event.event_type is not RunEventType.RUN_CANCELLED for event in events)
    session.close.assert_awaited_once()
    result = await engine.confirm_cancellation_cleanup("run", "已人工核实浏览器已退出")
    assert result.state.outcome() is RunOutcome.CANCELLED and not executor.browser_sessions.pages
    session.close.assert_awaited_once()
