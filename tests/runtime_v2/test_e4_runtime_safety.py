"""E4 LLM_STARTED 安全点、动态压缩与可恢复中断集成测试。"""

from __future__ import annotations

from tests.runtime_v2.pa5_test_support import runtime_scope
from dotclaw.runtime.domain.scope import RunProfile
from dotclaw.runtime.application.run_change_notifier import RunChangeNotifier

from dotclaw.runtime.domain.state import AgentRunState, Created, Running, Suspended, Ended, RunStage, SuspendReason, RunOutcome
from dotclaw.common.tool_replay import ToolExecutionEvidence

from pathlib import Path
import pytest

from dotclaw.runtime.adapters import ApprovalRepositoryAdapter, CheckpointRepositoryAdapter, InMemoryRunRepository
from dotclaw.runtime.application.approval_service import ApprovalService
from dotclaw.runtime.application.cancellation_service import CancellationService
from dotclaw.runtime.application.context_budget import TokenCountErrorCode, TokenCountRequest, TokenCountResult
from dotclaw.runtime.application.dto import ContextBundle, ContextMetadata, ContextRefreshSignal, ConversationMessage, InputSnapshot, RunRequest, RunResult, ToolDefinition, ToolInvocation, ToolResult, ToolResultStatus
from dotclaw.runtime.application.engine import RuntimeEngine
from dotclaw.runtime.application.tool_recovery import ToolRecoveryService
from tests.runtime_v2.tool_recovery_testkit import ToolPortTestBase
from dotclaw.runtime.application.execution import RunExecutionView
from dotclaw.runtime.application.history_compaction import HistoryCompactionRequest, HistoryCompactionResult, HistoryCompactorUnavailable
from dotclaw.runtime.application.ports import ContextPort, HistoryCompactorPort, LLMPort, LLMOutputPort, LLMUnavailableError, RunPolicyPort, ToolPort
from dotclaw.runtime.application.run_coordinator import RunCoordinator
from dotclaw.runtime.domain.control import AgentAction
from dotclaw.runtime.domain.context import ContextOwner, ContextVersion
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, AgentRun, HistoryCompressionSnapshot, MessageRole, RunCheckpoint, RunError, RunErrorCode, RunMessage, RunMessageKind, ToolCall
from dotclaw.bootstrap.session_interaction import format_run_result


class BudgetContext(ContextPort):
    """提供稳定 system 内容的 E4 ContextPort Fake。"""

    async def build(self, request: RunRequest, execution: RunExecutionView) -> ContextBundle:
        """构造让 Engine 从 Request 读取历史的最小真实输入。"""
        message = RunMessage("system", 1, RunMessageKind.LLM_REQUEST, MessageRole.SYSTEM, "系统规则")
        tools = (ToolDefinition("危险工具", "测试审批工具", {"type": "object", "properties": {}}),)
        return ContextBundle((message,), tools, ContextMetadata(1))

    async def release_scope(self, owner: ContextOwner, owner_key: str) -> None:
        """测试 Port 不保存 Slot 实例。"""

    async def release_all(self) -> None:
        """测试 Port 不保存 Slot 实例。"""

    def request_refresh(self, slot_id: str, owner: ContextOwner, owner_key: str) -> None:
        """测试 ContextPort 不维护可刷新的 Slot 缓存。"""

    def publish_signal(self, signal: ContextRefreshSignal) -> None:
        """测试 ContextPort 不订阅外部刷新信号。"""


class BudgetPolicy(RunPolicyPort):
    """返回 E4 所需窗口和显式编码。"""

    def __init__(self, context_window: int = 50) -> None:
        """保存测试需要的冻结窗口值。"""
        self._context_window: int = context_window

    async def resolve(self, request: RunRequest) -> AgentPolicySnapshot:
        """冻结固定模型预算策略。"""
        return AgentPolicySnapshot(
            request.agent_id,
            "policy-v1",
            "model-v1",
            4,
            policy_data={
                "context_window": self._context_window,
                "tokenizer_encoding": "cl100k_base",
                "tools": [{
                    "name": "危险工具",
                    "description": "测试审批工具",
                    "parameters": {"type": "object", "properties": {}},
                }],
            },
        )


class NoTool(ToolPortTestBase):
    """本测试不执行工具。"""

    async def execute(self, invocation: ToolInvocation, execution: RunExecutionView) -> ToolResult:
        """防止测试意外进入工具路径。"""
        return ToolResult(invocation.call.call_id, ToolResultStatus.FAILED)



class ScriptedCounter:
    """按请求组成返回确定性 Token 数，记录 Engine 是否二次计数。"""

    def __init__(self, initial_tokens: int) -> None:
        self._initial_tokens: int = initial_tokens
        self.requests: list[TokenCountRequest] = []

    async def count(self, request: TokenCountRequest) -> TokenCountResult:
        """区分完整历史、单 Conversation 和压缩后重建输入。"""
        self.requests.append(request)
        if len(request.history_messages) >= 4 and not request.history_summary:
            return TokenCountResult(self._initial_tokens)
        if request.history_summary:
            return TokenCountResult(12)
        if request.history_messages:
            return TokenCountResult(8)
        return TokenCountResult(0)


class ScriptedCompactor(HistoryCompactorPort):
    """记录完整 Conversation 批次并返回摘要。"""

    def __init__(self) -> None:
        self.requests: list[HistoryCompactionRequest] = []

    async def compact_history(self, request: HistoryCompactionRequest) -> HistoryCompactionResult:
        """返回稳定滚动摘要。"""
        self.requests.append(request)
        return HistoryCompactionResult("已压缩的历史事实")


class UnavailableCompactor(HistoryCompactorPort):
    """模拟压缩模型重试耗尽。"""

    async def compact_history(self, request: HistoryCompactionRequest) -> HistoryCompactionResult:
        """返回可恢复的压缩服务不可用错误。"""
        raise HistoryCompactorUnavailable("压缩服务不可用")


class TokenizerUnavailableCounter(ScriptedCounter):
    """模拟缺失 Tokenizer 的确定性预算失败。"""

    async def count(self, request: TokenCountRequest) -> TokenCountResult:
        """返回不含 Prompt 正文的 Tokenizer 错误。"""
        self.requests.append(request)
        return TokenCountResult(0, TokenCountErrorCode.TOKENIZER_UNAVAILABLE, "Tokenizer 不可用")


class StillOverBudgetCounter(ScriptedCounter):
    """模拟历史摘要重建后真实输入依旧超过模型窗口。"""

    async def count(self, request: TokenCountRequest) -> TokenCountResult:
        """仅在最终带摘要的真实调用返回超限 Token 数。"""
        self.requests.append(request)
        if request.history_summary:
            return TokenCountResult(100)
        if len(request.history_messages) >= 4:
            return TokenCountResult(100)
        if request.history_messages:
            return TokenCountResult(8)
        return TokenCountResult(0)


class RepeatedCompressionCounter(ScriptedCounter):
    """模拟已有摘要仍超限，并验证再次压缩后仅保留新摘要。"""

    async def count(self, request: TokenCountRequest) -> TokenCountResult:
        """在旧摘要加三条原文时超限，替换后回到窗口内。"""
        self.requests.append(request)
        if request.history_summary and len(request.history_messages) >= 4:
            return TokenCountResult(100)
        if request.history_summary:
            return TokenCountResult(12)
        if request.history_messages:
            return TokenCountResult(8)
        return TokenCountResult(0)


class FinalLLM(LLMPort):
    """立即返回最终文本。"""

    async def complete(self, context: ContextBundle, execution: RunExecutionView, output_port: LLMOutputPort | None = None) -> RunMessage:
        """返回无工具调用的最终回答。"""
        return RunMessage("answer", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "完成")



class FlakyLLM(LLMPort):
    """首次不可用、重试后成功，验证 checkpoint 恢复。"""

    def __init__(self) -> None:
        self.calls: int = 0

    async def complete(self, context: ContextBundle, execution: RunExecutionView, output_port: LLMOutputPort | None = None) -> RunMessage:
        """首次抛出可恢复代理错误，第二次给出最终回答。"""
        self.calls += 1
        if self.calls == 1:
            raise LLMUnavailableError("模型重试耗尽")
        return RunMessage("answer", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "恢复完成")



class WaitingApprovalLLM(LLMPort):
    """先请求工具审批、恢复后输出最终回答的业务模型 Fake。"""

    def __init__(self) -> None:
        self._calls: int = 0

    async def complete(self, context: ContextBundle, execution: RunExecutionView, output_port: LLMOutputPort | None = None) -> RunMessage:
        """首轮产生审批工具调用，后续轮次给出最终回答。"""
        self._calls += 1
        if self._calls == 1:
            return RunMessage(
                "approval-call",
                1,
                RunMessageKind.LLM_RESPONSE,
                MessageRole.ASSISTANT,
                "",
                tool_calls=(ToolCall("call-approval", "危险工具", {}),),
            )
        return RunMessage("approval-final", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "审批恢复完成")



class WaitingApprovalTool(ToolPortTestBase):
    """第一次请求审批，获批后返回工具结果。"""

    def __init__(self) -> None:
        self._calls: int = 0

    async def execute(self, invocation: ToolInvocation, execution: RunExecutionView) -> ToolResult:
        """模拟保存后可恢复的审批工具结果。"""
        self._calls += 1
        if not invocation.approved:
            return ToolResult(invocation.call.call_id, ToolResultStatus.APPROVAL_REQUIRED, approval_id="approval-e4")
        return ToolResult(invocation.call.call_id, ToolResultStatus.COMPLETED, output="已审批工具结果",
            execution_evidence=ToolExecutionEvidence.RETURNED)

    async def preflight(self, invocation: ToolInvocation, execution: RunExecutionView) -> ToolResult:
        if invocation.approved:
            return ToolResult(invocation.call.call_id, ToolResultStatus.COMPLETED,
                execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        return ToolResult(invocation.call.call_id, ToolResultStatus.APPROVAL_REQUIRED, approval_id="approval-e4",
            execution_evidence=ToolExecutionEvidence.NOT_STARTED)



def _request(history_count: int = 3) -> RunRequest:
    """构造由完整 user/assistant Conversation 组成的请求。"""
    messages: list[ConversationMessage] = []
    index: int
    for index in range(history_count):
        messages.append(ConversationMessage(f"conversation-{index}-user", MessageRole.USER, f"问题-{index}", ""))
        messages.append(ConversationMessage(f"conversation-{index}-assistant", MessageRole.ASSISTANT, f"回答-{index}", ""))
    user = ConversationMessage("input-1", MessageRole.USER, "当前问题", "")
    return RunRequest(runtime_scope("session-e4"), "lease-e4", "agent-e4", user, InputSnapshot(tuple(messages), history_count), RunProfile((), "系统规则", 8, True), "session-e4", None)


def _engine(
    tmp_path: Path,
    counter: ScriptedCounter,
    compactor: HistoryCompactorPort,
    llm: LLMPort,
    repository: InMemoryRunRepository | None = None,
    tool_port: ToolPort | None = None,
    policy_port: RunPolicyPort | None = None,
    *, run_change_notifier: RunChangeNotifier | None = None,
) -> tuple[RuntimeEngine, InMemoryRunRepository]:
    """使用 E4 所有真实 Port 边界构造 Engine。"""
    run_repository = repository or InMemoryRunRepository()
    checkpoint_repository = CheckpointRepositoryAdapter(tmp_path)
    approval_service = ApprovalService(ApprovalRepositoryAdapter(tmp_path))
    engine = RuntimeEngine(
        run_repository,
        checkpoint_repository,
        BudgetContext(),
        llm,
        tool_port or NoTool(),
        policy_port or BudgetPolicy(),
        approval_service,
        CancellationService(),
        token_counter=counter,
        history_compactor=compactor,
        run_change_notifier=run_change_notifier,
        tool_recovery=ToolRecoveryService(run_repository, checkpoint_repository, approval_service),
    )
    return engine, run_repository


async def test_over_budget_compresses_oldest_conversations_then_recounts_and_stages_candidate(tmp_path: Path) -> None:
    """超限只压缩最旧 75%，候选在复计数成功后引用新 Context Version。"""
    counter = ScriptedCounter(100)
    compactor = ScriptedCompactor()
    engine, repository = _engine(tmp_path, counter, compactor, FinalLLM())

    result = await engine.execute(_request())
    run = await repository.find_run(result.run_id)
    versions = await repository.load_context_versions(runtime_scope("session-e4"), result.run_id)

    assert result.state.outcome() is RunOutcome.COMPLETED
    assert len(compactor.requests) == 1
    assert [batch.conversation_id for batch in compactor.requests[0].batches] == ["conversation-0-user", "conversation-1-user"]
    assert len(counter.requests) >= 5
    assert run is not None
    assert len(run.staged_history_compressions) == 1
    assert run.staged_history_compressions[0].context_version == 1
    history_slot = next(slot for slot in versions[0].slots if slot.contribution_kind.value == "history_compressions")
    assert "已压缩的历史事实" in history_slot.content.text


async def test_within_budget_does_not_create_history_compression_candidate(tmp_path: Path) -> None:
    """实际输入未超限时只保存 Context Version，禁止创建空压缩候选。"""
    counter: ScriptedCounter = ScriptedCounter(10)
    compactor: ScriptedCompactor = ScriptedCompactor()
    engine, repository = _engine(tmp_path, counter, compactor, FinalLLM())

    result = await engine.execute(_request(1))
    run = await repository.find_run(result.run_id)

    assert result.state.outcome() is RunOutcome.COMPLETED
    assert not compactor.requests
    assert run is not None
    assert run.staged_history_compressions == ()


async def test_llm_unavailable_keeps_checkpoint_and_resume_reuses_context_version(tmp_path: Path) -> None:
    """业务模型不可用保留非终态；resume 不生成新的初始上下文版本。"""
    counter = ScriptedCounter(10)
    compactor = ScriptedCompactor()
    llm = FlakyLLM()
    engine, repository = _engine(tmp_path, counter, compactor, llm)

    interrupted = await engine.execute(_request(1))
    checkpoint = await CheckpointRepositoryAdapter(tmp_path).load(runtime_scope("session-e4"), interrupted.run_id)
    before_versions = await repository.load_context_versions(runtime_scope("session-e4"), interrupted.run_id)
    completed = await engine.resume_run(interrupted.run_id, None)

    assert isinstance(interrupted.state.mode, Running)
    assert checkpoint is not None
    assert checkpoint.action.value == "invoke_llm"
    assert checkpoint.budget["context_budget"] == {
        "status": "within_budget",
        "input_tokens": 8,
        "context_window": 50,
        "reason": "",
    }
    assert len(before_versions) == 1
    assert completed.state.outcome() is RunOutcome.COMPLETED
    assert llm.calls == 2
    after_versions: tuple[ContextVersion, ...] = await repository.load_context_versions(runtime_scope("session-e4"), interrupted.run_id)
    completed_run: AgentRun | None = await repository.find_run(interrupted.run_id)
    assert [version.version for version in after_versions] == [1]
    assert completed_run is not None
    assert completed_run.active_context_version == 1


async def test_new_request_returns_session_busy_when_active_run_exists(tmp_path: Path) -> None:
    """同 Session 新请求遇到未结束 Run 一律 SESSION_BUSY，不自动放弃。"""
    notifier = RunChangeNotifier()
    counter = ScriptedCounter(10)
    compactor = ScriptedCompactor()
    engine, repository = _engine(tmp_path, counter, compactor, FlakyLLM(), run_change_notifier=notifier)
    active = await engine.execute(_request(1))
    coordinator = RunCoordinator(engine, run_change_notifier=notifier)
    replacement = await coordinator.submit(_request(1))
    old_run = await repository.find_run(active.run_id)

    assert old_run is not None
    assert isinstance(old_run.state.mode, Running)
    assert isinstance(replacement.state.mode, Running)
    assert replacement.error is not None
    assert replacement.error.code is RunErrorCode.SESSION_BUSY


async def test_compactor_unavailable_keeps_non_ended_state_without_half_finished_context_version_or_candidate(tmp_path: Path) -> None:
    """压缩服务不可用保留非终态与可恢复 checkpoint，但不生成 Context Version 或候选。"""
    counter = ScriptedCounter(100)
    engine, repository = _engine(tmp_path, counter, UnavailableCompactor(), FinalLLM())

    result = await engine.execute(_request())
    versions = await repository.load_context_versions(runtime_scope("session-e4"), result.run_id)
    run = await repository.find_run(result.run_id)
    checkpoint = await CheckpointRepositoryAdapter(tmp_path).load(runtime_scope("session-e4"), result.run_id)

    assert isinstance(result.state.mode, Running)
    assert versions == ()
    assert run is not None
    assert run.staged_history_compressions == ()
    assert checkpoint is not None
    assert checkpoint.pending == {}


async def test_tokenizer_rejection_fails_without_checkpoint_or_context_version(tmp_path: Path) -> None:
    """Tokenizer 不可用属于确定性失败，禁止误标为可恢复中断。"""
    counter = TokenizerUnavailableCounter(0)
    compactor = ScriptedCompactor()
    engine, repository = _engine(tmp_path, counter, compactor, FinalLLM())

    result = await engine.execute(_request(1))
    versions = await repository.load_context_versions(runtime_scope("session-e4"), result.run_id)
    checkpoint = await CheckpointRepositoryAdapter(tmp_path).load(runtime_scope("session-e4"), result.run_id)

    assert result.state.outcome() is RunOutcome.FAILED
    assert result.error is not None
    assert result.error.code is RunErrorCode.TOKENIZER_UNAVAILABLE
    assert versions == ()
    assert checkpoint is None


async def test_context_still_over_budget_after_compression_fails_without_candidate(tmp_path: Path) -> None:
    """摘要重建后的真实调用仍超限必须失败，不能遗留候选或检查点。"""
    counter: StillOverBudgetCounter = StillOverBudgetCounter(100)
    compactor: ScriptedCompactor = ScriptedCompactor()
    engine, repository = _engine(tmp_path, counter, compactor, FinalLLM())

    result = await engine.execute(_request())
    run = await repository.find_run(result.run_id)
    versions = await repository.load_context_versions(runtime_scope("session-e4"), result.run_id)
    checkpoint = await CheckpointRepositoryAdapter(tmp_path).load(runtime_scope("session-e4"), result.run_id)

    assert result.state.outcome() is RunOutcome.FAILED
    assert run is not None
    assert run.staged_history_compressions == ()
    assert versions == ()
    assert checkpoint is None


async def test_repeated_compression_replaces_prior_summary_in_context_version(tmp_path: Path) -> None:
    """已有摘要再次压缩时，新 Context Version 不能重复保留旧 system 摘要。"""
    base_request: RunRequest = _request()
    prior_summary: ConversationMessage = ConversationMessage(
        "history-compression-1",
        MessageRole.SYSTEM,
        "以下是此前对话的压缩摘要：\n旧摘要",
        "",
    )
    prior_compression: HistoryCompressionSnapshot = HistoryCompressionSnapshot(
        1,
        "conversation-before-window",
        "旧摘要",
        "old-hash",
    )
    request: RunRequest = RunRequest(
        base_request.scope,
        base_request.lease_id,
        base_request.agent_id,
        base_request.user_message,
        InputSnapshot(
            (prior_summary, *base_request.input_snapshot.messages),
            base_request.input_snapshot.version,
            prior_compression,
        ),
        RunProfile((), "系统规则", 8, True),
        "session-e4",
        None,
    )
    counter: RepeatedCompressionCounter = RepeatedCompressionCounter(100)
    compactor: ScriptedCompactor = ScriptedCompactor()
    engine, repository = _engine(tmp_path, counter, compactor, FinalLLM())

    result: RunResult = await engine.execute(request)
    versions = await repository.load_context_versions(request.scope, result.run_id)
    history_slot = next(slot for slot in versions[0].slots if slot.contribution_kind.value == "history_compressions")

    assert result.state.outcome() is RunOutcome.COMPLETED
    assert "已压缩的历史事实" in history_slot.content.text
    assert "旧摘要" not in history_slot.content.text


async def test_invalid_context_window_fails_deterministically_without_checkpoint(tmp_path: Path) -> None:
    """策略参数错误属于确定性失败，不得标记为外部服务中断。"""
    counter: ScriptedCounter = ScriptedCounter(10)
    compactor: ScriptedCompactor = ScriptedCompactor()
    engine, repository = _engine(
        tmp_path,
        counter,
        compactor,
        FinalLLM(),
        policy_port=BudgetPolicy(0),
    )

    result = await engine.execute(_request(1))
    checkpoint = await CheckpointRepositoryAdapter(tmp_path).load(runtime_scope("session-e4"), result.run_id)
    versions = await repository.load_context_versions(runtime_scope("session-e4"), result.run_id)

    assert result.state.outcome() is RunOutcome.FAILED
    assert result.error is not None
    assert result.error.code is RunErrorCode.CONTEXT_BUDGET
    assert checkpoint is None
    assert versions == ()


async def test_recovery_preserves_orphan_running_run_and_new_request_returns_busy(tmp_path: Path) -> None:
    """普通提交保留重启遗留 RUNNING，新普通请求返回 SESSION_BUSY 而不自动放弃。"""
    notifier = RunChangeNotifier()
    counter = ScriptedCounter(10)
    compactor = ScriptedCompactor()
    engine, repository = _engine(tmp_path, counter, compactor, FinalLLM(), run_change_notifier=notifier)
    policy = await BudgetPolicy().resolve(_request(1))
    orphan = AgentRun("orphan-run", runtime_scope("session-e4"), "agent-e4", AgentRunState(mode=Running(RunStage.CALLING_LLM)), "", policy, "input-orphan")
    await repository.create_run(orphan)
    await CheckpointRepositoryAdapter(tmp_path).save(RunCheckpoint(
        checkpoint_id="checkpoint-orphan",
        run_id=orphan.run_id,
        scope=orphan.scope,
        checkpoint_sequence=1,
        event_sequence=0,
        message_sequence=0,
        action=AgentAction.INVOKE_LLM,
        pending={"phase": "waiting_llm", "iteration": 1},
        budget={},
    ))
    recovered = await repository.find_run(orphan.run_id)
    coordinator = RunCoordinator(engine, run_change_notifier=notifier)

    new_request = await coordinator.submit(_request(1))
    after = await repository.find_run(orphan.run_id)

    assert recovered is not None
    assert isinstance(recovered.state.mode, Running)  # 持久化遗留运行保持原状态
    assert after is not None
    assert isinstance(after.state.mode, Running)  # 新请求不自动放弃旧 Run
    assert isinstance(new_request.state.mode, Running)
    assert new_request.error is not None
    assert new_request.error.code is RunErrorCode.SESSION_BUSY


async def test_waiting_approval_occupies_session_and_restores_prior_run_context(tmp_path: Path) -> None:
    """审批等待期间拒绝普通请求，获批后继续同一 Run 的消息与上下文版本。"""
    notifier = RunChangeNotifier()
    counter: ScriptedCounter = ScriptedCounter(10)
    compactor: ScriptedCompactor = ScriptedCompactor()
    repository: InMemoryRunRepository = InMemoryRunRepository()
    engine, _ = _engine(
        tmp_path,
        counter,
        compactor,
        WaitingApprovalLLM(),
        repository,
        WaitingApprovalTool(),
        run_change_notifier=notifier,
    )
    coordinator: RunCoordinator = RunCoordinator(engine, run_change_notifier=notifier)

    waiting = await coordinator.submit(_request(1))
    busy = await coordinator.submit(_request(1))
    completed = await coordinator.resolve_approval(waiting.approval_id or "", True)
    messages = await repository.load_messages(runtime_scope("session-e4"), waiting.run_id)
    versions = await repository.load_context_versions(runtime_scope("session-e4"), waiting.run_id)

    assert waiting.state.is_waiting_approval()
    assert busy.error is not None
    assert busy.error.code is RunErrorCode.SESSION_BUSY
    assert completed.state.outcome() is RunOutcome.COMPLETED
    assert any(message.tool_call_id == "call-approval" for message in messages)
    assert len(versions) >= 1


async def test_abandon_run_deletes_checkpoint_and_ends_run(tmp_path: Path) -> None:
    """显式放弃未结束 Run：删除 checkpoint、收口为 ABANDONED 并释放 Session 占用。"""
    notifier = RunChangeNotifier()
    counter = ScriptedCounter(10)
    compactor = ScriptedCompactor()
    engine, repository = _engine(tmp_path, counter, compactor, FlakyLLM(), run_change_notifier=notifier)
    active = await engine.execute(_request(1))  # 未结束（LLM 不可用）
    coordinator = RunCoordinator(engine, run_change_notifier=notifier)
    result = await coordinator.abandon_run(active.run_id)
    abandoned = await repository.find_run(active.run_id)
    checkpoint = await CheckpointRepositoryAdapter(tmp_path).load(runtime_scope("session-e4"), active.run_id)

    assert result.state.outcome() is RunOutcome.ABANDONED
    assert abandoned is not None
    assert abandoned.state.outcome() is RunOutcome.ABANDONED
    assert checkpoint is None  # 检查点已删除，释放 Session 占用
    # 放弃后同 Session 可创建替代 Run，不再 SESSION_BUSY。
    replacement = await coordinator.submit(_request(1))
    assert replacement.state.outcome() is RunOutcome.COMPLETED


async def test_abandon_run_rejects_already_ended_run(tmp_path: Path) -> None:
    """引擎拒绝对已结束 Run 执行放弃操作。"""
    counter = ScriptedCounter(10)
    compactor = ScriptedCompactor()
    engine, repository = _engine(tmp_path, counter, compactor, FinalLLM())
    completed = await engine.execute(_request(1))
    with pytest.raises(LookupError, match="已结束"):
        await engine.abandon_run(completed.run_id)


def test_channel_display_maps_busy_active_and_abandoned_results() -> None:
    """入口展示将 E4 三类控制结果转换为用户可理解的文本。"""
    busy: RunResult = RunResult(
        "run-busy",
        runtime_scope("session-e4"),
        AgentRunState(mode=Ended(RunOutcome.FAILED)),
        error=RunError(RunErrorCode.SESSION_BUSY, "Session 占用"),
    )
    active: RunResult = RunResult("run-active", runtime_scope("session-e4"), AgentRunState(mode=Running(RunStage.CALLING_LLM)))
    abandoned: RunResult = RunResult("run-abandoned", runtime_scope("session-e4"), AgentRunState(mode=Ended(RunOutcome.ABANDONED)))

    assert "未完成运行" in format_run_result(busy)
    assert "执行未完成" in format_run_result(active)
    assert "已放弃" in format_run_result(abandoned)
