"""离线贯通真实工具、浏览器页面、审批账本和运行终态清理。"""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.agent.identity import AgentIdentity
from dotclaw.bootstrap._host_components import _build_tools
from dotclaw.bootstrap.session_interaction import SessionInteractionService
from dotclaw.config.settings import BrowserConfig, Config, ModelConfig, PermissionRole, RouterConfig
from dotclaw.context import ContextDependencies, build_context_provider
from dotclaw.runtime.adapters import (
    AgentPolicyResolver, ApprovalRepositoryAdapter, CheckpointRepositoryAdapter,
    RunRepositoryAdapter, ToolExecutorAdapter,
)
from dotclaw.runtime.application.approval_service import ApprovalService
from dotclaw.runtime.application.cancellation_service import CancellationService
from dotclaw.runtime.application.dto import InputSnapshot
from dotclaw.runtime.application.engine import RuntimeEngine
from dotclaw.runtime.application.request_factory import create_run_request_from_snapshot
from dotclaw.runtime.application.run_change_notifier import RunChangeNotifier
from dotclaw.runtime.application.run_coordinator import RunCoordinator
from dotclaw.runtime.application.run_watch_service import RunWatchService
from dotclaw.runtime.application.tool_recovery import ToolRecoveryService
from dotclaw.runtime.domain.facts import ApprovalStatus, MessageRole, RunMessage, RunMessageKind, ToolCall
from dotclaw.runtime.domain.scope import RunProfile, RunScope, RunScopeKind
from dotclaw.runtime.domain.state import RunOutcome
from dotclaw.runtime.domain.tool_recovery import ToolCallState
from dotclaw.tools.discovery import DISCOVERY_TOOL_NAMES
from tests.runtime_v2.context_budget_fakes import AlwaysWithinBudgetCounter, UnexpectedHistoryCompactor


pytestmark = pytest.mark.skipif(
    os.environ.get("DOTCLAW_RUN_BROWSER_TESTS") != "1",
    reason="仅显式开启后启动离线浏览器",
)

_PREFIX = "builtin.browser."
_TOOLS = tuple(_PREFIX + name for name in ("open", "act", "extract", "authorize", "submit", "observe"))


def _act(page, control, value=""):
    element = next(item for item in page["elements"] if item["id"] == control)
    return ToolCall(control, _PREFIX + "act", {
        "revision": page["revision"], "ref": element["ref"], "action": element["action"], "value": value,
    })


def _steps():
    """每次只根据模型实际收到的上一步工具回执生成下一项调用。"""
    discover, load = DISCOVERY_TOOL_NAMES
    found = yield ToolCall("discover", discover, {"query": "browser"})
    names = [item["name"] for item in found["tools"]]
    assert set(names) == set(_TOOLS)
    loaded = yield ToolCall("load", load, {"names": names})
    assert set(loaded["loaded"]) == set(_TOOLS)
    page = yield ToolCall("open", _PREFIX + "open", {"url": "fixture"})
    page = yield _act(page, "keyword", "检索")
    page = yield _act(page, "filter")
    first = yield ToolCall("first", _PREFIX + "extract", {"revision": page["revision"]})
    assert first["current_count"] == len(first["results"]) == 3
    page = yield _act(page, "next")
    second = yield ToolCall("second", _PREFIX + "extract", {"revision": page["revision"]})
    assert second["current_count"] == 3 and not second["truncated"]
    assert second["results"][:3] == first["results"]

    # 第二页首项与第一页末项链接相同，只收藏新增的两项。
    new_titles = [row["title"] for row in second["results"][3:]]
    targets = [
        {"target_id": row["target_id"], "summary": row["summary"]}
        for row in page["targets"] if row["summary"] in new_titles and "favorite" in row["actions"]
    ]
    assert len(targets) == 2
    operation = {"site": page["site"], "action": "favorite"}
    grant = yield ToolCall("authorize", _PREFIX + "authorize", {
        **operation, "revision": page["revision"], "targets": targets, "limit": len(targets),
    })
    assert grant["authorized"] and grant["targets"] == targets
    for target in targets:
        key = target["target_id"]
        receipt = yield ToolCall(f"save-{key}", _PREFIX + "submit", {
            **operation, **target, "revision": page["revision"],
        })
        assert receipt["receipt"] == f"favorite:{key}"
        page = yield ToolCall(f"check-{key}", _PREFIX + "observe", {})
        current = next(row for row in page["targets"] if row["target_id"] == key)
        assert "favorite" not in current["actions"]


class _BrowserModel:
    """模型替身只读取上下文并返回工具请求，不持有浏览器、审批或执行器。"""

    def __init__(self):
        self.steps = _steps()
        self.previous = None

    async def complete(self, context, execution, output_port=None):
        output = None
        if self.previous is not None:
            message = next(m for m in context.messages if m.tool_call_id == self.previous)
            output = json.loads(message.content)
            if self.previous == "authorize" and output.get("error_code") == "APPROVAL_DENIED":
                assert output["constraint"] == "approval_denied"
                return RunMessage("denied", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "已拒绝，未收藏")
            if isinstance(output, dict):
                assert "error_code" not in output, (self.previous, output)
        try:
            call = self.steps.send(output)
        except StopIteration:
            return RunMessage("done", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "已收藏两项")
        assert call.name in {tool.name for tool in context.tools}
        self.previous = call.call_id
        return RunMessage(f"request-{call.call_id}", 1, RunMessageKind.LLM_RESPONSE,
                          MessageRole.ASSISTANT, "", tool_calls=(call,))


@pytest.mark.parametrize("decision", ["approve", "reject", "cancel"])
async def test_runtime_browser_fixture_batch_approval(tmp_path, decision):
    from tests.channel.web.test_api_contract import _client, _host

    identity = AgentIdentity("personal-assistant", default_tools=list(DISCOVERY_TOOL_NAMES))
    config = Config()
    config.tools.browser = BrowserConfig(enabled=True)
    config.rbac.bindings[identity.agent_id] = "assistant"
    config.rbac.roles["assistant"] = PermissionRole(DISCOVERY_TOOL_NAMES + _TOOLS, {})
    executor = _build_tools(config, None)
    sessions = executor.browser_sessions
    assert sessions is not None

    approval_store = ApprovalRepositoryAdapter(tmp_path)
    runs = RunRepositoryAdapter(tmp_path, approval_repository=approval_store)
    checkpoints = CheckpointRepositoryAdapter(tmp_path)
    approvals = ApprovalService(approval_store)
    notifier = RunChangeNotifier()
    cancellation = CancellationService()
    router = RouterConfig(models={"script": ModelConfig(model_id="script", tokenizer_encoding="cl100k_base")})
    tool_port = ToolExecutorAdapter(executor, run_repository=runs)
    engine = RuntimeEngine(
        run_repository=runs, checkpoint_repository=checkpoints,
        context_port=build_context_provider(ContextDependencies(
            granted_tool_names=executor.granted_tool_names, hidden_tool_calls=tool_port.hidden_tool_calls,
        )),
        llm_port=_BrowserModel(), tool_port=tool_port,
        policy_port=AgentPolicyResolver(identity, config, executor, tmp_path, router_config=router),
        approval_service=approvals, cancellation_service=cancellation,
        tool_recovery=ToolRecoveryService(runs, checkpoints, approvals), run_change_notifier=notifier,
        release_run_tools=sessions.release, confirm_run_tools=sessions.confirm_cleanup,
        # 沿用非预算测试端口，避免实际分词器首次使用时联网获取词表。
        token_counter=AlwaysWithinBudgetCounter(), history_compactor=UnexpectedHistoryCompactor(),
    )
    coordinator = RunCoordinator(engine, run_change_notifier=notifier)
    host, _ = _host()
    host.assistant_entry_service = SimpleNamespace(reconcile=AsyncMock(return_value=None))
    host.session_interaction = SessionInteractionService(
        host.session_manager, host.agent_registry, coordinator,
        run_repository=runs, approval_repository=approval_store,
        run_watch_service=RunWatchService(runs, cancellation, notifier, "browser-e2e"),
    )
    request = create_run_request_from_snapshot(
        RunScope(RunScopeKind.ASSISTANT, "personal", "foreground"), None, identity.agent_id,
        "搜索检索，提取前两页，批准后收藏第二页新增的两项。", InputSnapshot((), 0),
        RunProfile(("identity", "tools", "conversation", "run_messages"), "", 20, False), model_id="script",
    )
    try:
        waiting = await coordinator.submit(request)
        assert waiting.state.is_waiting_approval() and waiting.approval_id, waiting.error
        run_id = waiting.run_id
        pending = await approvals.find_pending(waiting.approval_id)
        assert pending is not None and pending.run_id == run_id and pending.call_id == "authorize"
        ledger = await runs.load_tool_ledger(request.scope, run_id)
        assert [r.call.call_id for r in ledger.calls] == [
            "discover", "load", "open", "keyword", "filter", "first", "next", "second", "authorize",
        ]
        assert all(r.state is ToolCallState.SUCCEEDED for r in ledger.calls[:-1])
        batch = ledger.calls[-1]
        assert batch.state is ToolCallState.WAITING_APPROVAL and batch.approval_decision is None
        assert batch.approval_id == waiting.approval_id and batch.approval_operation_keys
        assert batch.call.arguments["targets"] == [
            {"target_id": "evaluation", "summary": "检索评估"},
            {"target_id": "optimization", "summary": "检索优化"},
        ]
        assert batch.call.arguments["limit"] == 2
        assert batch.call.arguments["action"] == "favorite" and batch.call.arguments["site"] == "fixture"
        results = json.loads(ledger.calls[-2].result.output)["results"]
        assert len(results) == len({row["url"] for row in results}) == 5
        assert [row["page"] for row in results] == [1, 1, 1, 2, 2]
        assert all(row["source"] == "fixture" for row in results)
        assert results[2]["title"] == "检索示例"
        page = sessions.pages[run_id]
        assert page.session is not None and page.grant is None and not page.used
        tab = page.session._page
        browser = tab.context.browser
        assert not tab.is_closed() and browser.is_connected()

        # 挂起时取消，必须在取消完成之前释放真实浏览器，不能依赖测试收尾。
        if decision == "cancel":
            await coordinator.cancel(run_id, "用户停止任务")
            result = await asyncio.wait_for(coordinator.wait_terminal(run_id), timeout=15)
            assert result.state.outcome() is RunOutcome.CANCELLED
            assert tab.is_closed() and not browser.is_connected()
            assert run_id not in sessions.pages and not page.used
            ledger = await runs.load_tool_ledger(request.scope, run_id)
            assert not any(r.call.name == _PREFIX + "submit" for r in ledger.calls)
            return

        # 通过真实活动路由核对用户看到的调用，再使用该视图的审批号提交决定。
        approved = decision == "approve"
        async with _client(host) as client:
            activity = (await client.get(f"/api/v1/runs/{run_id}/activity")).raise_for_status().json()
            assert activity["status"] == "waiting_approval" and activity["approval_id"] == waiting.approval_id
            tool, = (item for item in activity["tools"] if item["status"] == "approval_required")
            assert tool["call_id"] == activity["approval_call_id"] == batch.call.call_id
            assert tool["name"] == _PREFIX + "authorize" and tool["arguments"] == batch.call.arguments
            response = await client.post(f"/api/v1/approvals/{activity['approval_id']}", json={"approved": approved})
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
        event, data = response.text.strip().split("\n\n")[-1].splitlines()
        assert event == "event: run.completed", response.text
        completed = json.loads(data.removeprefix("data: "))
        assert completed["run_id"] == run_id and completed["status"] == "completed"
        assert completed["final_message"]["content"] == ("已收藏两项" if approved else "已拒绝，未收藏")
        result = await runs.find_run(run_id)
        assert result.run_id == run_id and result.state.outcome() is RunOutcome.COMPLETED, result.error
        assert result.resume_count == 1
        assert run_id not in sessions.pages and page.session is None and page.grant is None
        assert tab.is_closed() and not browser.is_connected()
        approval = await approvals.find(waiting.approval_id)
        assert approval.status is ApprovalStatus.CONSUMED and approval.decision is approved
        ledger = await runs.load_tool_ledger(request.scope, run_id)
        decided, = (r for r in ledger.calls if r.approval_id)
        assert decided.call == batch.call and decided.approval_decision is approved
        assert decided.approval_operation_keys == batch.approval_operation_keys
        submissions = [r for r in ledger.calls if r.call.name == _PREFIX + "submit"]
        if not approved:
            assert decided.state is ToolCallState.FAILED and decided.result.tool_error_code == "APPROVAL_DENIED"
            assert not submissions and not page.used and ledger.calls[-1] == decided
            return
        assert all(r.state is ToolCallState.SUCCEEDED for r in ledger.calls)
        assert [json.loads(r.result.output)["receipt"] for r in submissions] == [
            "favorite:evaluation", "favorite:optimization",
        ]
        assert submissions[0].call.arguments["revision"] != submissions[1].call.arguments["revision"]
    finally:
        try:
            await coordinator.shutdown()
        finally:
            await sessions.shutdown()
