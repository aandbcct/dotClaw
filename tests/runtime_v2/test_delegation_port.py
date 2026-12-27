"""Runtime v2 DelegationPort 的父子运行和适配器契约测试。"""

from __future__ import annotations

from tests.runtime_v2.pa5_test_support import runtime_scope

import asyncio
import json
from dataclasses import replace
import pytest
from dotclaw.runtime.application.run_change_notifier import RunChangeNotifier

from pathlib import Path

from dotclaw.agent.identity import AgentIdentity
from dotclaw.orchestration.dispatcher import AgentDispatcher
from dotclaw.orchestration.message_broker import TaskMessageBroker
from dotclaw.orchestration.registry import AgentRegistry
from dotclaw.orchestration.runtime_delegation_adapter import RuntimeDelegationAdapter
from dotclaw.orchestration.task import TaskStatus
from dotclaw.runtime.adapters import ApprovalRepositoryAdapter, CheckpointRepositoryAdapter, RunRepositoryAdapter
from dotclaw.runtime.application.approval_service import ApprovalService
from dotclaw.runtime.application.cancellation_service import CancellationService
from dotclaw.runtime.application.engine import RuntimeEngine
from tests.runtime_v2.tool_recovery_testkit import file_tool_recovery, ToolPortTestBase
from dotclaw.runtime.application.ports import ContextPort, DelegationPort, LLMPort, LLMOutputPort, RunPolicyPort, ToolPort
from dotclaw.runtime.application.run_coordinator import RunCoordinator
from dotclaw.runtime.application.execution import RunExecutionView
from dotclaw.runtime.domain.events import RunEvent, RunEventType
from dotclaw.runtime.application.dto import (
    ContextBundle,
    ContextMetadata,
    ContextRefreshSignal,
    ConversationMessage,
    InputSnapshot,
    DelegationRequest,
    DelegationResult,
    DelegationSubmission,
    RunRequest,
    RunResult,
    ToolInvocation,
    ToolResult,
    ToolResultStatus,
    ToolDefinition,
)
from dotclaw.runtime.domain.context import ContextOwner
from dotclaw.runtime.domain.scope import ExecutionBinding, RunScope, RunProfile
from dotclaw.runtime.domain.control import AgentAction
from dotclaw.runtime.domain.facts import (
    AgentPolicySnapshot,
    AgentRun,
    JSONMap,
    MessageRole,
    RunCheckpoint,
    RunErrorCode,
    RunMessage,
    RunMessageKind,
    ToolCall,
    utc_now_iso,
)
from dotclaw.runtime.domain.state import (
    AgentRunState,
    Ended,
    Created,
    RunOutcome,
    RunStage,
    Running,
    Suspended,
    SuspendReason,
)
from tests.runtime_v2.context_budget_fakes import AlwaysWithinBudgetCounter, UnexpectedHistoryCompactor


class FixedPolicy(RunPolicyPort):
    """提供父运行和子运行共用的冻结策略。"""

    async def resolve(self, request: RunRequest) -> AgentPolicySnapshot:
        """返回最小可执行策略。"""
        return AgentPolicySnapshot(
            request.agent_id,
            "policy-v1",
            "model",
            5,
            policy_data={
                "context_window": 128,
                "tokenizer_encoding": "cl100k_base",
                "tools": [{"name": "builtin.files.read_text"}, {"name": "delegate"}],
            },
        )


class MinimalContext(ContextPort):
    """构造最小 system 上下文。"""

    def __init__(self, tool_names: tuple[str, ...] = ()) -> None:
        self.tool_names = tool_names

    async def build(self, request: RunRequest, execution: RunExecutionView) -> ContextBundle:
        """返回不含外部基础设施的确定性上下文。"""
        system_message: RunMessage = RunMessage(
            "system",
            1,
            RunMessageKind.LLM_REQUEST,
            MessageRole.SYSTEM,
            "system",
        )
        tools = tuple(ToolDefinition(name, name, {"type": "object"}) for name in self.tool_names)
        return ContextBundle((system_message,), tools, ContextMetadata(1))

    async def release_scope(self, owner: ContextOwner, owner_key: str) -> None:
        """测试替身不缓存 Slot 实例。"""

    async def release_all(self) -> None:
        """测试替身不缓存 Slot 实例。"""

    def request_refresh(self, slot_id: str, owner: ContextOwner, owner_key: str) -> None:
        """测试替身没有可刷新的 Slot。"""

    def publish_signal(self, signal: ContextRefreshSignal) -> None:
        """测试替身不消费刷新信号。"""


class DelegatingLLM(LLMPort):
    """先发起 delegate，再根据子运行结果输出最终回答。"""

    def __init__(self) -> None:
        self._calls: int = 0

    async def complete(self, context: ContextBundle, execution: RunExecutionView, output_port: LLMOutputPort | None = None) -> RunMessage:
        """模拟父运行的 delegation 控制循环。"""
        self._calls += 1
        if self._calls == 1:
            return RunMessage(
                "delegate",
                1,
                RunMessageKind.LLM_RESPONSE,
                MessageRole.ASSISTANT,
                "",
                tool_calls=(ToolCall("call-delegate", "delegate", {
                    "target_agent_id": "target-agent",
                    "title": "子任务",
                    "objective": "完成调研",
                }),),
            )
        return RunMessage("answer", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "已整合子运行结果")



class NoToolExecution(ToolPortTestBase):
    """确保 delegate 由 DelegationPort 而非 ToolPort 执行。"""

    async def execute(self, invocation: ToolInvocation, execution: RunExecutionView) -> ToolResult:
        """若被调用则明确失败。"""
        return ToolResult(invocation.call.call_id, ToolResultStatus.FAILED)



class FinalLLM(LLMPort):
    """用于验证子运行摘要关系的最小完成模型。"""

    async def complete(self, context: ContextBundle, execution: RunExecutionView, output_port: LLMOutputPort | None = None) -> RunMessage:
        """立即返回普通终态回答。"""
        return RunMessage("child-answer", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "子运行完成")



class ParentChildLLM(LLMPort):
    """按冻结身份返回父委派与子运行终态，验证真实协调器调用链。"""

    def __init__(self) -> None:
        self._parent_calls: int = 0

    async def complete(self, context: ContextBundle, execution: RunExecutionView, output_port: LLMOutputPort | None = None) -> RunMessage:
        """父运行先委派，子运行和父运行后续调用均返回最终文本。"""
        if execution.policy.agent_id == "parent-agent" and self._parent_calls == 0:
            self._parent_calls += 1
            return RunMessage(
                "delegate",
                1,
                RunMessageKind.LLM_RESPONSE,
                MessageRole.ASSISTANT,
                "",
                tool_calls=(ToolCall("call-delegate", "delegate", {
                    "target_agent_id": "target-agent",
                    "title": "子任务",
                    "objective": "完成调研",
                }),),
            )
        content: str = "子运行完成" if execution.policy.agent_id == "target-agent" else "父运行已整合结果"
        return RunMessage("answer", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, content)



class BlockingChildLLM(LLMPort):
    """让子运行停在模型调用中，用于验证父取消向下传播。"""

    def __init__(self) -> None:
        self.child_started: asyncio.Event = asyncio.Event()
        self.child_release: asyncio.Event = asyncio.Event()
        self.parent_run_id: str = ""
        self.cancelled_run_ids: list[str] = []

    async def complete(self, context: ContextBundle, execution: RunExecutionView, output_port: LLMOutputPort | None = None) -> RunMessage:
        """父运行发起委派，子运行等待取消信号后才返回。"""
        if execution.policy.agent_id == "parent-agent" and not self.parent_run_id:
            self.parent_run_id = execution.run_id
            return RunMessage(
                "delegate",
                1,
                RunMessageKind.LLM_RESPONSE,
                MessageRole.ASSISTANT,
                "",
                tool_calls=(ToolCall("call-delegate", "delegate", {
                    "target_agent_id": "target-agent",
                    "title": "可取消子任务",
                    "objective": "等待取消",
                }),),
            )
        if execution.policy.agent_id == "target-agent":
            self.child_started.set()
            await self.child_release.wait()
        return RunMessage("answer", 1, RunMessageKind.FINAL_RESPONSE, MessageRole.ASSISTANT, "完成")



class CompletedDelegation(DelegationPort):
    """记录父请求并返回已完成子运行的 fake Port。"""

    def __init__(self, repository: RunRepositoryAdapter | None = None, child_run_id: str = "child-run", result_none_once: bool = False) -> None:
        self.request: DelegationRequest | None = None
        self.child_run_id: str = child_run_id
        self.repository = repository
        self.result_none_once = result_none_once
        self.result_calls = 0

    async def prepare(self, request: DelegationRequest) -> DelegationSubmission:
        """保存结构化请求并返回固定子运行标识。"""
        self.request = request
        if self.repository is not None and await self.repository.find_run(self.child_run_id) is None:
            task_id = f"task-{self.child_run_id}"
            child_scope = RunScope(request.scope.kind, request.scope.owner_id, f"delegation:{self.child_run_id}")
            message = RunMessage(request.input_message.message_id, 1, RunMessageKind.USER_INPUT, MessageRole.USER, request.input_message.content)
            await self.repository.create_run(AgentRun(self.child_run_id, child_scope, request.target_agent_id, AgentRunState(mode=Created()), utc_now_iso(), AgentPolicySnapshot(request.target_agent_id, 'policy-v1', 'model', 5), request.input_message.message_id, parent_run_id=request.parent_run_id, root_run_id=request.root_run_id, delegation_task_id=task_id))
            await self.repository.save_messages(child_scope, self.child_run_id, (message,))
        return DelegationSubmission(self.child_run_id, f"task-{self.child_run_id}")

    async def result(self, child_run_id: str) -> DelegationResult | None:
        """返回成功子运行的标准化结果（阶段3：使用 RunOutcome 而非旧状态枚举）。"""
        self.result_calls += 1
        if self.result_none_once and self.result_calls == 1:
            return None
        return DelegationResult(child_run_id, RunOutcome.COMPLETED, "子运行输出")

    async def start(self, child_run_id: str) -> None:
        """测试冻结子运行已经具有结果。"""

    async def resume(self, child_run_id: str) -> None:
        """测试冻结子运行不需要调度恢复。"""

    async def wait_terminal(self, child_run_id: str) -> DelegationResult:
        """返回测试冻结终态。"""
        return await self.result(child_run_id)

    async def cancel(self, child_run_id: str, reason: str, parent_request_id: str | None) -> None:
        """测试不需要取消子运行。"""


class PendingDelegation(CompletedDelegation):
    """保持子运行未终态，供旧格式恢复入口静态样本使用。"""

    async def result(self, child_run_id: str) -> DelegationResult | None:
        self.result_calls += 1
        return None


class OutcomeDelegation(DelegationPort):
    """按配置返回指定结局子运行的 fake Port，用于验证非成功结局的回灌。"""

    def __init__(self, repository: RunRepositoryAdapter | None = None, child_run_id: str = "child-run", outcome: RunOutcome = RunOutcome.COMPLETED) -> None:
        self.child_run_id: str = child_run_id
        self.outcome: RunOutcome = outcome
        self.repository = repository

    async def prepare(self, request: DelegationRequest) -> DelegationSubmission:
        """保存结构化请求并返回固定子运行标识。"""
        if self.repository is not None and await self.repository.find_run(self.child_run_id) is None:
            task_id = f"task-{self.child_run_id}"
            child_scope = RunScope(request.scope.kind, request.scope.owner_id, f"delegation:{self.child_run_id}")
            message = RunMessage(request.input_message.message_id, 1, RunMessageKind.USER_INPUT, MessageRole.USER, request.input_message.content)
            await self.repository.create_run(AgentRun(self.child_run_id, child_scope, request.target_agent_id, AgentRunState(mode=Created()), utc_now_iso(), AgentPolicySnapshot(request.target_agent_id, 'policy-v1', 'model', 5), request.input_message.message_id, parent_run_id=request.parent_run_id, root_run_id=request.root_run_id, delegation_task_id=task_id))
            await self.repository.save_messages(child_scope, self.child_run_id, (message,))
        return DelegationSubmission(self.child_run_id, f"task-{self.child_run_id}")

    async def result(self, child_run_id: str) -> DelegationResult | None:
        """返回指定结局的子运行标准化结果。"""
        return DelegationResult(child_run_id, self.outcome, f"子运行结局：{self.outcome.value}")

    async def start(self, child_run_id: str) -> None:
        """测试冻结子运行已经具有结果。"""

    async def resume(self, child_run_id: str) -> None:
        """测试冻结子运行不需要调度恢复。"""

    async def wait_terminal(self, child_run_id: str) -> DelegationResult:
        """返回测试冻结终态。"""
        return await self.result(child_run_id)

    async def cancel(self, child_run_id: str, reason: str, parent_request_id: str | None) -> None:
        """测试不需要取消子运行。"""


def _request() -> RunRequest:
    """构造父运行请求。"""
    return RunRequest(
        runtime_scope("parent-session"),
        "parent-lease",
        "parent-agent",
        ConversationMessage("input", MessageRole.USER, "请委托", ""),
        InputSnapshot((), 0),
        RunProfile(("identity", "tools", "conversation", "run_messages", "available_agents"), "父运行提示", 8, True),
        "parent-session",
        None,
    )


def _dispatcher() -> AgentDispatcher:
    """为每个适配器测试创建独立的既有 Task 调度业务实现。"""
    return AgentDispatcher(TaskMessageBroker())


async def test_engine_submits_delegation_and_suspends_parent(tmp_path: Path) -> None:
    """阶段3：父运行提交 delegation 后持久化为 WAITING_DELEGATION 并立即返回，不内联等待子结果。"""
    repository: RunRepositoryAdapter = RunRepositoryAdapter(tmp_path)
    delegation = CompletedDelegation(repository)
    engine = RuntimeEngine(
        repository,
        CheckpointRepositoryAdapter(tmp_path),
        MinimalContext(("delegate",)),
        DelegatingLLM(),
        NoToolExecution(),
        FixedPolicy(),
        ApprovalService(ApprovalRepositoryAdapter(tmp_path)),
        CancellationService(),
        delegation_port=delegation,
        token_counter=AlwaysWithinBudgetCounter(),
        tool_recovery=file_tool_recovery(tmp_path),
        history_compactor=UnexpectedHistoryCompactor(),
    )

    result: RunResult = await engine.execute(_request())
    events_path: Path = tmp_path / "runs" / result.run_id / "events.jsonl"
    events: list[JSONMap] = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]

    # 提交后父运行挂起在 delegation，execute() 立即返回而非等待子运行结果。
    assert result.state.is_waiting_delegation()
    assert result.child_run_id == "child-run"
    assert delegation.request is not None
    assert delegation.request.parent_run_id == result.run_id
    assert delegation.request.root_run_id == result.run_id
    assert [event["event_type"] for event in events].count("delegation_submitted") == 1
    # 尚未调用 resume_delegation，不应出现 delegation_completed。
    assert [event["event_type"] for event in events].count("delegation_completed") == 0
    submitted_event: JSONMap = next(
        event for event in events if event["event_type"] == "delegation_submitted"
    )
    assert submitted_event["data"]["child_run_id"] == "child-run"
    assert submitted_event["data"]["call_id"] == "call-delegate"
    # 父运行持久化状态必须为 WAITING_DELEGATION，供后续 resume_delegation 恢复。
    parent_run = await repository.load_run(runtime_scope("parent-session"), result.run_id)
    assert parent_run is not None
    assert parent_run.state.is_waiting_delegation()


async def test_parent_resume_recovers_terminal_delegation_before_parent_commit(tmp_path: Path) -> None:
    """子运行已终态但父结果尚未提交时，直接恢复父运行并复用结果。"""
    notifier = RunChangeNotifier()
    target: AgentIdentity = AgentIdentity(agent_id="target-agent", agent_name="目标 Agent")
    registry: AgentRegistry = AgentRegistry()
    registry.register(target)
    repository: RunRepositoryAdapter = RunRepositoryAdapter(tmp_path)
    dispatcher = _dispatcher()
    adapter = RuntimeDelegationAdapter(registry, dispatcher, "model", run_repository=repository)
    engine = RuntimeEngine(
        repository,
        CheckpointRepositoryAdapter(tmp_path),
        MinimalContext(("delegate",)),
        ParentChildLLM(),
        NoToolExecution(),
        FixedPolicy(),
        ApprovalService(ApprovalRepositoryAdapter(tmp_path)),
        CancellationService(),
        delegation_port=adapter,
        token_counter=AlwaysWithinBudgetCounter(),
        tool_recovery=file_tool_recovery(tmp_path),
        history_compactor=UnexpectedHistoryCompactor(),
        run_change_notifier=notifier,
    )
    coordinator = RunCoordinator(engine, run_change_notifier=notifier)
    adapter.bind_coordinator(coordinator)

    # 阶段1：提交即挂起，返回 WAITING_DELEGATION 与子运行标识。
    submit_result: RunResult = await coordinator.submit(_request())
    assert submit_result.state.is_waiting_delegation()
    child_run_id: str = submit_result.child_run_id or ""
    assert child_run_id

    # 子运行已提交终态；模拟父进程在回填父结果前崩溃后直接恢复父运行。
    await adapter.wait_terminal(child_run_id)
    resumed: RunResult = await coordinator.resume_run(submit_result.run_id)
    assert resumed.state.outcome() is RunOutcome.COMPLETED
    events_path: Path = tmp_path / "runs" / submit_result.run_id / "events.jsonl"
    events: list[JSONMap] = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert [event["event_type"] for event in events].count("delegation_submitted") == 1
    assert [event["event_type"] for event in events].count("delegation_completed") == 1
    completed_event: JSONMap = next(
        event for event in events if event["event_type"] == "delegation_completed"
    )
    assert completed_event["data"]["outcome"] == RunOutcome.COMPLETED.value
    result_messages = [message for message in await repository.load_messages(runtime_scope("parent-session"), submit_result.run_id) if message.kind.value == "delegation_result"]
    child_run_paths = list(tmp_path.glob("runs/*/run.json"))
    child_runs = [json.loads(path.read_text(encoding="utf-8")) for path in child_run_paths if json.loads(path.read_text(encoding="utf-8")).get("parent_run_id") == submit_result.run_id]

    repeated: RunResult = await coordinator.resume_delegation(child_run_id)

    assert repeated.state.outcome() is RunOutcome.COMPLETED
    repeated_events: list[JSONMap] = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    repeated_result_messages = [message for message in await repository.load_messages(runtime_scope("parent-session"), submit_result.run_id) if message.kind.value == "delegation_result"]
    assert [event["event_type"] for event in repeated_events].count("delegation_completed") == 1
    assert len(repeated_result_messages) == len(result_messages) == 1
    assert len(child_runs) == 1


async def test_parent_resume_rechecks_child_after_resume_dispatch(tmp_path: Path) -> None:
    """首次结果读取与恢复调度之间子运行结束时，再读结果并在父循环内回填。"""
    repository: RunRepositoryAdapter = RunRepositoryAdapter(tmp_path)
    delegation = CompletedDelegation(repository, result_none_once=True)
    engine = RuntimeEngine(
        repository,
        CheckpointRepositoryAdapter(tmp_path),
        MinimalContext(("delegate",)),
        DelegatingLLM(),
        NoToolExecution(),
        FixedPolicy(),
        ApprovalService(ApprovalRepositoryAdapter(tmp_path)),
        CancellationService(),
        delegation_port=delegation,
        token_counter=AlwaysWithinBudgetCounter(),
        tool_recovery=file_tool_recovery(tmp_path),
        history_compactor=UnexpectedHistoryCompactor(),
    )
    suspended = await engine.execute(_request())

    resumed = await engine.resume_run(suspended.run_id)

    assert resumed.state.outcome() is RunOutcome.COMPLETED
    assert delegation.result_calls == 2
    messages = await repository.load_messages(runtime_scope("parent-session"), suspended.run_id)
    assert sum(message.kind is RunMessageKind.DELEGATION_RESULT for message in messages) == 1


async def test_engine_resume_delegation_rejects_mismatched_child_id(tmp_path: Path) -> None:
    """阶段3：传入非归属子运行标识时状态机拒绝且父运行保持不变。"""
    repository: RunRepositoryAdapter = RunRepositoryAdapter(tmp_path)
    delegation = CompletedDelegation(repository, child_run_id="child-A")
    engine = RuntimeEngine(
        repository,
        CheckpointRepositoryAdapter(tmp_path),
        MinimalContext(("delegate",)),
        DelegatingLLM(),
        NoToolExecution(),
        FixedPolicy(),
        ApprovalService(ApprovalRepositoryAdapter(tmp_path)),
        CancellationService(),
        delegation_port=delegation,
        token_counter=AlwaysWithinBudgetCounter(),
        tool_recovery=file_tool_recovery(tmp_path),
        history_compactor=UnexpectedHistoryCompactor(),
    )

    submit_result: RunResult = await engine.execute(_request())
    assert submit_result.state.is_waiting_delegation()
    assert submit_result.child_run_id == "child-A"

    # 构造一个归属同一父运行但标识不同的子运行（模拟错误回灌来源）。
    child_run = AgentRun(
        run_id="child-B",
        scope=runtime_scope("parent-session"),
        agent_id="target-agent",
        state=AgentRunState(mode=Running(RunStage.CALLING_LLM)),
        started_at=utc_now_iso(),
        policy=AgentPolicySnapshot("target-agent", "policy-v1", "model", 5),
        input_message_id="input",
        parent_run_id=submit_result.run_id,
    )
    await repository.create_run(child_run)

    # 传入错误子运行标识：find_run 成功但 control_id 不匹配，状态机拒绝。
    mismatch: RunResult = await engine.resume_delegation("child-B")
    assert mismatch.error is not None and mismatch.error.code is RunErrorCode.INVALID_STATE
    assert mismatch.state.is_waiting_delegation()
    assert mismatch.state.mode.control_id == "child-A"
    parent_run = await repository.load_run(runtime_scope("parent-session"), submit_result.run_id)
    assert parent_run is not None
    assert parent_run.state.is_waiting_delegation()


@pytest.mark.parametrize("child_identity_valid", [True, False])
async def test_engine_resume_legacy_suspended_delegation_imports_and_closes_uncertain_child(
    tmp_path: Path, child_identity_valid: bool,
) -> None:
    """旧挂起委派从真实入口迁移；无法核验子身份时收口为不确定失败。"""
    repository = RunRepositoryAdapter(tmp_path)
    checkpoints = CheckpointRepositoryAdapter(tmp_path)
    delegation = PendingDelegation(repository, child_run_id="child-legacy")
    engine = RuntimeEngine(
        repository,
        checkpoints,
        MinimalContext(),
        DelegatingLLM(),
        NoToolExecution(),
        FixedPolicy(),
        ApprovalService(ApprovalRepositoryAdapter(tmp_path)),
        CancellationService(),
        delegation_port=delegation,
        token_counter=AlwaysWithinBudgetCounter(),
        tool_recovery=file_tool_recovery(tmp_path),
        history_compactor=UnexpectedHistoryCompactor(),
    )
    parent = AgentRun('parent-legacy', runtime_scope('parent-session'), 'parent-agent', AgentRunState(Suspended(SuspendReason.DELEGATION, 'child-legacy', RunStage.EXECUTING_TOOLS)), utc_now_iso(), AgentPolicySnapshot('parent-agent', 'policy-v1', 'model', 5), 'input', root_run_id='parent-legacy')
    call = ToolCall("delegate-legacy", "delegate", {
        "target_agent_id": "target-agent", "title": "检查", "objective": "检查目标",
    })
    input_message = RunMessage("input", 1, RunMessageKind.USER_INPUT, MessageRole.USER, "父任务")
    source = RunMessage("assistant-legacy", 2, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "", tool_calls=(call,))
    await repository.create_run(parent)
    await repository.save_messages(parent.scope, parent.run_id, (input_message, source))
    child = AgentRun('child-legacy', runtime_scope('child-session'), 'target-agent', AgentRunState(mode=Created()), utc_now_iso(), AgentPolicySnapshot('target-agent', 'policy-v1', 'model', 5), 'child-input', parent_run_id=parent.run_id, root_run_id=parent.run_id, delegation_task_id='task-child-legacy')
    child_content = "任务：检查\n\n目标：检查目标" if child_identity_valid else "不匹配的子任务"
    child_input = RunMessage("child-input", 1, RunMessageKind.USER_INPUT, MessageRole.USER, child_content)
    await repository.create_run(child)
    await repository.save_messages(child.scope, child.run_id, (child_input,))
    events = (
        RunEvent(parent.run_id, parent.scope, 1, RunEventType.DELEGATION_REQUESTED, utc_now_iso(), data={
            "tool_call_id": call.call_id, "target_agent_id": "target-agent",
        }),
        RunEvent(parent.run_id, parent.scope, 2, RunEventType.DELEGATION_SUBMITTED, utc_now_iso(), data={
            "child_run_id": child.run_id,
        }),
    )
    for event in events:
        await repository.append_event(parent.scope, event)
    await checkpoints.save(RunCheckpoint(
        "legacy-parent-checkpoint", parent.run_id, parent.scope, 1, 2, 2,
        {"source_tool_call_id": call.call_id, "child_run_id": child.run_id}, {}, AgentAction.SUSPEND,
    ))

    first = await engine.resume_delegation(child.run_id)
    ledger = await repository.load_tool_ledger(parent.scope, parent.run_id)
    assert ledger is not None and len(ledger.calls) == 1
    if child_identity_valid:
        second = await engine.resume_delegation(child.run_id)
        assert first.state.is_waiting_delegation()
        assert second.state.is_waiting_delegation()
        assert ledger.calls[0].state.value == "waiting_child"
        assert delegation.result_calls == 2
    else:
        assert first.state.outcome() is RunOutcome.FAILED
        assert first.error is not None and first.error.code is RunErrorCode.TOOL_OUTCOME_UNCERTAIN
        assert ledger.calls[0].state.value == "uncertain"
        assert ledger.calls[0].result is not None
        assert ledger.calls[0].result.message_kind is RunMessageKind.DELEGATION_RESULT
        assert ledger.calls[0].result.child_outcome is None
        assert delegation.result_calls == 0
        assert await checkpoints.load(parent.scope, parent.run_id) is None
        events = await repository.load_events(parent.scope, parent.run_id)
        assert any(event.event_type is RunEventType.TOOL_RECOVERY_BLOCKED for event in events)
        assert any(event.event_type is RunEventType.RUN_FAILED for event in events)
        assert not any(event.event_type is RunEventType.DELEGATION_COMPLETED for event in events)
        result_message_count = sum(
            message.kind is RunMessageKind.DELEGATION_RESULT
            for message in await repository.load_messages(parent.scope, parent.run_id)
        )
        assert result_message_count == 1
        repeated = await engine.resume_delegation(child.run_id)
        assert repeated.state == first.state
        assert repeated.error is not None and repeated.error.code is RunErrorCode.TOOL_OUTCOME_UNCERTAIN
        assert delegation.result_calls == 0
        assert sum(
            message.kind is RunMessageKind.DELEGATION_RESULT
            for message in await repository.load_messages(parent.scope, parent.run_id)
        ) == result_message_count


async def _submit_then_resume_with_outcome(tmp_path: Path, outcome: RunOutcome) -> tuple[RunResult, JSONMap, tuple[JSONMap, ...]]:
    """提交 delegation 后，以指定子运行结局回灌并恢复父运行，返回结果与事件/消息。"""
    repository: RunRepositoryAdapter = RunRepositoryAdapter(tmp_path)
    delegation = OutcomeDelegation(repository, child_run_id="child-run", outcome=outcome)
    engine = RuntimeEngine(
        repository,
        CheckpointRepositoryAdapter(tmp_path),
        MinimalContext(("delegate",)),
        DelegatingLLM(),
        NoToolExecution(),
        FixedPolicy(),
        ApprovalService(ApprovalRepositoryAdapter(tmp_path)),
        CancellationService(),
        delegation_port=delegation,
        token_counter=AlwaysWithinBudgetCounter(),
        tool_recovery=file_tool_recovery(tmp_path),
        history_compactor=UnexpectedHistoryCompactor(),
    )
    submit_result: RunResult = await engine.execute(_request())
    assert submit_result.state.is_waiting_delegation()
    resumed: RunResult = await engine.resume_delegation(submit_result.child_run_id or "")
    # 非成功结局作为子运行结果回灌，再由父模型继续收口。
    assert resumed.state.outcome() is RunOutcome.COMPLETED
    events_path: Path = tmp_path / "runs" / submit_result.run_id / "events.jsonl"
    events: list[JSONMap] = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    messages: tuple[JSONMap, ...] = tuple(
        message.to_dict() for message in await repository.load_messages(runtime_scope("parent-session"), submit_result.run_id)
    )
    return resumed, events, messages


async def test_engine_resume_delegation_with_failed_child_writes_result_message(tmp_path: Path) -> None:
    """阶段3验收：子运行失败时也生成 delegation result 消息并回到父 Run 的 LLM。"""
    _, events, messages = await _submit_then_resume_with_outcome(tmp_path, RunOutcome.FAILED)
    completed_event: JSONMap = next(event for event in events if event["event_type"] == "delegation_completed")
    assert completed_event["data"]["outcome"] == RunOutcome.FAILED.value
    result_messages: tuple[JSONMap, ...] = tuple(
        message for message in messages if message["kind"] == "delegation_result"
    )
    assert len(result_messages) == 1
    assert result_messages[0]["tool_call_id"] == "call-delegate"


async def test_engine_resume_delegation_with_abandoned_child_writes_result_message(tmp_path: Path) -> None:
    """阶段3验收：子运行被放弃时也生成 delegation result 消息并回到父 Run 的 LLM。"""
    _, events, messages = await _submit_then_resume_with_outcome(tmp_path, RunOutcome.ABANDONED)
    completed_event: JSONMap = next(event for event in events if event["event_type"] == "delegation_completed")
    assert completed_event["data"]["outcome"] == RunOutcome.ABANDONED.value
    result_messages: tuple[JSONMap, ...] = tuple(
        message for message in messages if message["kind"] == "delegation_result"
    )
    assert len(result_messages) == 1
    assert result_messages[0]["tool_call_id"] == "call-delegate"


async def test_engine_resume_delegation_with_cancelled_child_writes_result_message(tmp_path: Path) -> None:
    """阶段3验收：子运行被取消时也生成 delegation result 消息并回到父 Run 的 LLM。"""
    _, events, messages = await _submit_then_resume_with_outcome(tmp_path, RunOutcome.CANCELLED)
    completed_event: JSONMap = next(event for event in events if event["event_type"] == "delegation_completed")
    assert completed_event["data"]["outcome"] == RunOutcome.CANCELLED.value
    result_messages: tuple[JSONMap, ...] = tuple(
        message for message in messages if message["kind"] == "delegation_result"
    )
    assert len(result_messages) == 1
    assert result_messages[0]["tool_call_id"] == "call-delegate"


@pytest.mark.parametrize("bound", [True, False])
async def test_runtime_delegation_adapter_creates_target_run_with_parent_and_root(tmp_path: Path, bound: bool) -> None:
    """真实准备保留父及根归属，启动前没有子能力调用。"""
    notifier = RunChangeNotifier()
    parent_identity = AgentIdentity(agent_id="parent-agent", agent_name="父 Agent")
    target = AgentIdentity(agent_id="target-agent", agent_name="目标 Agent", default_tools=["builtin.files.read_text", "delegate"])
    registry = AgentRegistry()
    registry.register(parent_identity)
    registry.register(target)
    repository = RunRepositoryAdapter(tmp_path)
    dispatcher = _dispatcher()

    def grants(agent_id):
        if agent_id == "parent-agent":
            return ("builtin.files.read_text", "delegate")
        return ("builtin.files.read_text", "delegate", "builtin.process.execute")

    adapter = RuntimeDelegationAdapter(registry, dispatcher, "model", run_repository=repository, granted_tool_names=grants)
    engine = RuntimeEngine(repository, CheckpointRepositoryAdapter(tmp_path), MinimalContext(), ParentChildLLM(),
        NoToolExecution(), FixedPolicy(), ApprovalService(ApprovalRepositoryAdapter(tmp_path)), CancellationService(),
        delegation_port=adapter, token_counter=AlwaysWithinBudgetCounter(),
        tool_recovery=file_tool_recovery(tmp_path),
        history_compactor=UnexpectedHistoryCompactor(), run_change_notifier=notifier)
    coordinator = RunCoordinator(engine, run_change_notifier=notifier)
    adapter.bind_coordinator(coordinator)
    parent_request = replace(
        _request(), lease_id="lease", root_run_id="root-run", run_id="parent-run",
        profile=replace(_request().profile, context_slots=_request().profile.context_slots + ("assistant_context",)),
        execution_binding=ExecutionBinding(None, None, ("builtin.files.read_text", "delegate"), (), False,
                                           (("workspace.write", "deny"),)) if bound else None,
    )
    await engine.prepare_run(parent_request)
    request = DelegationRequest(parent_run_id="parent-run", root_run_id="root-run", target_agent_id=target.agent_id,
        input_message=ConversationMessage("delegation", MessageRole.USER, "执行子任务", ""),
        scope=parent_request.scope, source_agent_id="parent-agent", source_tool_call_id="source-call")
    async with engine._cancellation_service.gate(parent_request.run_id):
        submission = await adapter.prepare(request)
    child = await repository.find_run(submission.child_run_id)
    assert child is not None
    assert child.execution_binding is not None
    assert child.execution_binding.allowed_tool_names == ("builtin.files.read_text", "delegate")
    assert child.execution_binding.policy_ceiling == ((("workspace.write", "deny"),) if bound else ())
    assert child.execution_binding.file_guard_required is (not bound)
    assert child.origin.reference_id == "source-call"
    assert child.origin.kind.value == "delegation"
    assert "assistant_context" not in child.profile.context_slots
    assert isinstance(child.state.mode, Created)
    assert (child.parent_run_id, child.root_run_id, child.agent_id) == ("parent-run", "root-run", target.agent_id)
    assert await adapter.result(child.run_id) is None
    await adapter.start(child.run_id)
    result = await adapter.wait_terminal(child.run_id)
    assert result.outcome is RunOutcome.COMPLETED
    assert result.output == "子运行完成"


async def test_runtime_delegation_adapter_executes_real_child_run_through_coordinator(tmp_path: Path) -> None:
    """真实适配器必须经协调器执行子 Run，而非仅使用伪协调器记录请求。"""
    notifier = RunChangeNotifier()
    target: AgentIdentity = AgentIdentity(agent_id="target-agent", agent_name="目标 Agent")
    registry: AgentRegistry = AgentRegistry()
    registry.register(target)
    repository: RunRepositoryAdapter = RunRepositoryAdapter(tmp_path)
    dispatcher = _dispatcher()
    adapter = RuntimeDelegationAdapter(registry, dispatcher, "model", run_repository=repository)
    engine = RuntimeEngine(
        repository,
        CheckpointRepositoryAdapter(tmp_path),
        MinimalContext(("delegate",)),
        ParentChildLLM(),
        NoToolExecution(),
        FixedPolicy(),
        ApprovalService(ApprovalRepositoryAdapter(tmp_path)),
        CancellationService(),
        delegation_port=adapter,
        token_counter=AlwaysWithinBudgetCounter(),
        tool_recovery=file_tool_recovery(tmp_path),
        history_compactor=UnexpectedHistoryCompactor(),
        run_change_notifier=notifier,
    )
    coordinator = RunCoordinator(engine, run_change_notifier=notifier)
    adapter.bind_coordinator(coordinator)

    from tests.runtime_v2.test_runtime_engine import AcceptedOutput

    output = AcceptedOutput()
    result: RunResult = await coordinator.submit(_request(), output)
    parent_run = await repository.load_run(runtime_scope("parent-session"), result.run_id)
    # 阶段3：提交即挂起返回，不再内联等待子运行。
    assert result.state.is_waiting_delegation()
    assert result.child_run_id
    child_run_id: str = result.child_run_id or ""
    assert parent_run is not None
    child_run_files: list[Path] = list(tmp_path.glob("runs/*/run.json"))
    child_runs = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in child_run_files
        if json.loads(path.read_text(encoding="utf-8"))["run_id"] != result.run_id
    ]
    assert len(child_runs) == 1
    assert child_runs[0]["parent_run_id"] == result.run_id
    assert child_runs[0]["root_run_id"] == result.run_id

    # 子运行完成后经 resume_delegation 恢复父运行至 COMPLETED；回灌子结果时经适配器
    # finish 将 Task 收口为 COMPLETED（阶段3 提交即挂起，故 Task 完成发生在 resume 之后）。
    await adapter.wait_terminal(child_run_id)
    resumed: RunResult = await coordinator.resume_delegation(child_run_id, output)
    assert resumed.state.outcome() is RunOutcome.COMPLETED
    assert [(event.scope, event.run_id) for event in output.accepted] == [(runtime_scope("parent-session"), result.run_id)]
    task = await dispatcher.broker.latest_task_for_source(runtime_scope("parent-session"))
    assert task is not None
    assert task.status is TaskStatus.COMPLETED


async def test_parent_cancellation_propagates_to_real_delegated_child_run(tmp_path: Path) -> None:
    """父运行取消必须通知子 Run，且父子均以取消终态收口。"""
    notifier = RunChangeNotifier()
    target: AgentIdentity = AgentIdentity(agent_id="target-agent", agent_name="目标 Agent")
    registry: AgentRegistry = AgentRegistry()
    registry.register(target)
    repository: RunRepositoryAdapter = RunRepositoryAdapter(tmp_path)
    dispatcher = _dispatcher()
    adapter = RuntimeDelegationAdapter(registry, dispatcher, "model", run_repository=repository)
    llm = BlockingChildLLM()
    engine = RuntimeEngine(
        repository,
        CheckpointRepositoryAdapter(tmp_path),
        MinimalContext(("delegate",)),
        llm,
        NoToolExecution(),
        FixedPolicy(),
        ApprovalService(ApprovalRepositoryAdapter(tmp_path)),
        CancellationService(),
        delegation_port=adapter,
        token_counter=AlwaysWithinBudgetCounter(),
        tool_recovery=file_tool_recovery(tmp_path),
        history_compactor=UnexpectedHistoryCompactor(),
        run_change_notifier=notifier,
    )
    coordinator = RunCoordinator(engine, run_change_notifier=notifier)
    adapter.bind_coordinator(coordinator)

    parent_task: asyncio.Task[RunResult] = asyncio.create_task(coordinator.submit(_request()))
    await asyncio.wait_for(llm.child_started.wait(), timeout=1.0)
    await coordinator.cancel(llm.parent_run_id, "用户取消委派")
    result: RunResult = await asyncio.wait_for(parent_task, timeout=1.0)
    await asyncio.wait_for(asyncio.gather(*tuple(coordinator._cancellation_jobs.values())), timeout=2)

    # 阶段3：父运行提交即挂起返回，取消后将挂起的父运行收口为取消终态。
    assert result.state.is_waiting_delegation()
    parent_run = await repository.load_run(runtime_scope("parent-session"), llm.parent_run_id)
    assert parent_run is not None
    assert parent_run.state.outcome() is RunOutcome.CANCELLED
    assert not engine._cancellation_service.pending_operations(llm.parent_run_id)
    child_run_files: list[Path] = list(tmp_path.glob("runs/*/run.json"))
    child_statuses: list[str] = [
        AgentRunState.from_dict(json.loads(path.read_text(encoding="utf-8"))["state"]).outcome().value
        for path in child_run_files
        if json.loads(path.read_text(encoding="utf-8"))["run_id"] != result.run_id
    ]
    assert child_statuses == [RunOutcome.CANCELLED.value]
    task = await dispatcher.broker.latest_task_for_source(runtime_scope("parent-session"))
    assert task is not None
    assert task.status is TaskStatus.CANCELLED


async def test_child_run_persists_parent_and_root_relationship(tmp_path: Path) -> None:
    """Engine 必须将 adapter 传入的 parent/root 写入子 AgentRun 摘要。"""
    repository: RunRepositoryAdapter = RunRepositoryAdapter(tmp_path)
    engine = RuntimeEngine(
        repository,
        CheckpointRepositoryAdapter(tmp_path),
        MinimalContext(),
        FinalLLM(),
        NoToolExecution(),
        FixedPolicy(),
        ApprovalService(ApprovalRepositoryAdapter(tmp_path)),
        CancellationService(),
        token_counter=AlwaysWithinBudgetCounter(),
        tool_recovery=file_tool_recovery(tmp_path),
        history_compactor=UnexpectedHistoryCompactor(),
    )
    child_request = RunRequest(
        RunScope(runtime_scope("parent-session").kind, "parent-session", "delegation:test-child"),
        "child-lease",
        "target-agent",
        ConversationMessage("child-input", MessageRole.USER, "子任务", ""),
        InputSnapshot((), 0),
        RunProfile(("identity", "tools", "conversation", "run_messages", "available_agents"), "目标 Agent 提示", 8, True),
        None,
        None,
        parent_run_id="parent-run",
        root_run_id="root-run",
    )

    await engine.prepare_run(RunRequest(runtime_scope("parent-session"), "parent-lease", "parent-agent",
        ConversationMessage("parent-input", MessageRole.USER, "父任务", ""),
        InputSnapshot((), 0), RunProfile(("identity", "tools", "conversation", "run_messages", "available_agents"), "父运行提示", 8, True), "parent-session", None, root_run_id="root-run", run_id="parent-run"))

    result: RunResult = await engine.execute(child_request)
    run = await repository.load_run(child_request.scope, result.run_id)
    assert run is not None
    assert run.parent_run_id == "parent-run"
    assert run.root_run_id == "root-run"


async def test_engine_delegation_reaches_handoff_target_action(tmp_path: Path) -> None:
    """阶段3核心链路：工具批次按序提交 delegation 并挂起父运行。

    新工具协议由 assistant 批次和 TOOL_STARTED 记录调用事实，提交子运行后写入
    ``delegation_submitted``，最终持久化为 ``Suspended(DELEGATION)``。
    """
    repository: RunRepositoryAdapter = RunRepositoryAdapter(tmp_path)
    delegation = CompletedDelegation(repository)
    engine = RuntimeEngine(
        repository,
        CheckpointRepositoryAdapter(tmp_path),
        MinimalContext(("delegate",)),
        DelegatingLLM(),
        NoToolExecution(),
        FixedPolicy(),
        ApprovalService(ApprovalRepositoryAdapter(tmp_path)),
        CancellationService(),
        delegation_port=delegation,
        token_counter=AlwaysWithinBudgetCounter(),
        tool_recovery=file_tool_recovery(tmp_path),
        history_compactor=UnexpectedHistoryCompactor(),
    )

    result: RunResult = await engine.execute(_request())
    events_path: Path = tmp_path / "runs" / result.run_id / "events.jsonl"
    events: list[JSONMap] = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    event_types: list[str] = [event["event_type"] for event in events]

    # 工具调用开始后才记录子运行提交；模型请求本身保存在 assistant 消息中。
    assert event_types.count("tool_started") == 1
    assert event_types.count("delegation_submitted") == 1
    assert event_types.index("tool_started") < event_types.index("delegation_submitted")
    submitted_event: JSONMap = next(event for event in events if event["event_type"] == "delegation_submitted")
    assert submitted_event["data"]["call_id"] == "call-delegate"
    assert submitted_event["data"]["child_run_id"] == "child-run"

    # 提交后父运行持久化为 Suspended(DELEGATION)，HANDOFF_TARGET 动作已实际执行。
    assert result.state.is_waiting_delegation()
    assert result.child_run_id == "child-run"
    parent_run = await repository.load_run(runtime_scope("parent-session"), result.run_id)
    assert parent_run is not None
    assert parent_run.state.is_waiting_delegation()
    # delegation 端口必须收到由 HANDOFF_TARGET 动作提交的子运行请求。
    assert delegation.request is not None
    assert delegation.request.parent_run_id == result.run_id
