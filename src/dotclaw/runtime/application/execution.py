"""一次 AgentRun 的内存执行事务对象。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from ..domain.cancellation import CancellationRequest
from ..domain.control import AgentAction
from ..domain.context import ContextVersion, StagedHistoryCompression
from ..domain.events import RunEvent
from ..domain.facts import AgentPolicySnapshot, HistoryCompressionSnapshot, JSONMap, RunMessage, RunOrigin, ToolCall
from ..domain.scope import ExecutionBinding, RunScope
from ..domain.tool_recovery import ToolCallLedger
from dotclaw.runtime.domain.state import AgentRunState
from .context_budget import ContextBudgetDecision
from .dto import DelegationRequest, RunRequest


@dataclass(frozen=True)
class PendingDelegation:
    """``DelegationRequested`` 经状态机产出 ``HANDOFF_TARGET`` 后，暂存待提交的子运行上下文。

    仅在内存执行事务内流转，不进入 checkpoint 序列化（HANDOFF_TARGET 动作执行完毕即随
    子运行提交而持久化为 ``Suspended(DELEGATION)``，无需通过 checkpoint 恢复）。
    """

    request: DelegationRequest
    tool_call: ToolCall
    batch_id: str


class PendingControlKind(StrEnum):
    """运行等待的外部控制类型。"""

    APPROVAL = "approval"
    DELEGATION = "delegation"


@dataclass(frozen=True)
class RunBudget:
    """运行期间累计的资源预算。"""

    max_iterations: int
    tokens_in: int = 0
    tokens_out: int = 0
    timeout_ms: int = 0

    def to_dict(self) -> JSONMap:
        """转换为 Checkpoint 可保存的预算数据。"""
        return {
            "max_iterations": self.max_iterations,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "timeout_ms": self.timeout_ms,
        }


@dataclass
class CancellationToken:
    """仅归属当前 RunExecution 的取消标记。"""

    cancelled: bool = False
    reason: str = ""

    request_id: str | None = None

    def request(self, request: CancellationRequest) -> None:
        """首次持久化请求生效，重复信号不改原因和标识。"""
        if self.cancelled:
            return
        self.cancelled = True
        self.reason = request.reason
        self.request_id = request.request_id


@dataclass(frozen=True)
class PendingControl:
    """等待外部控制结果所需的最小引用。"""

    kind: PendingControlKind
    control_id: str

    def to_dict(self) -> JSONMap:
        """转换为 Checkpoint 可保存的数据。"""
        return {"kind": self.kind.value, "control_id": self.control_id}


@dataclass
class RunExecution:
    """运行期可变状态容器，结束后由 RuntimeEngine 销毁。"""

    run_id: str
    request: RunRequest
    policy: AgentPolicySnapshot
    state: AgentRunState
    budget: RunBudget
    history_compression_version: int = field(init=False)
    """本次运行最终提交的摘要版本；多轮压缩只替换同一候选版本。"""
    action: AgentAction = AgentAction.INVOKE_LLM
    """状态机经 ``transition()`` 计算出的下一项原子动作；``_drive`` 据此分支选执行器。"""
    message_cursor: int = 0
    cancellation: CancellationToken = field(default_factory=CancellationToken)
    pending_control: PendingControl | None = None
    run_messages: tuple[RunMessage, ...] = ()
    """当前 Run 已持久化的执行消息，仅供 Port 构造后续上下文。"""
    has_streamed_response: bool = False
    """本次运行是否已向入口发送过面向用户的 response 文本增量。"""
    active_context_version: ContextVersion | None = None
    """最近一次已落盘的上下文版本；后续轮次和审批恢复必须重放该事实。"""
    pending_delegation: PendingDelegation | None = None
    """``HANDOFF_TARGET`` 动作待提交的子运行上下文；由 ``_drive`` 的 action dispatcher 消费。"""
    staged_history_compressions: tuple[StagedHistoryCompression, ...] = ()
    """本 Run 尚未提交到 Session 的历史压缩候选引用。"""
    replay_active_context: bool = False
    """仅审批或中断重试时重放已冻结 Context Version，普通下一轮仍重新加载 Slot。"""
    context_budget_decision: ContextBudgetDecision | None = None
    """最近一次业务 LLM 调用前的真实输入预算结论，仅保存不含正文的审计字段。"""
    tool_batch_id: str | None = None
    """当前账本工具批次的原始助手消息标识。"""
    run_events: tuple[RunEvent, ...] = ()
    """Context Provider 用于精确排除旧审批假结果的只读运行事件。"""

    loaded_tool_names: tuple[str, ...] = ()
    """仅由当前运行账本的成功加载回执重建，不另写检查点。"""

    def __post_init__(self) -> None:
        """按进入运行时的已提交摘要固定本次候选版本。"""
        previous: HistoryCompressionSnapshot | None = self.request.input_snapshot.compressed_history
        self.history_compression_version = 1 if previous is None else previous.compression_version + 1

    def view(self) -> RunExecutionView:
        """生成提供给 Port 的只读执行视图。"""
        return RunExecutionView(
            run_id=self.run_id,
            policy=self.policy,
            state=self.state,
            action=self.action,
            budget=self.budget,
            message_cursor=self.message_cursor,
            pending_control=self.pending_control,
            run_messages=self.run_messages,
            run_events=self.run_events,
            loaded_tool_names=self.loaded_tool_names,
            active_context_version=self.active_context_version,
            staged_history_compressions=self.staged_history_compressions,
            replay_active_context=self.replay_active_context,
            scope=self.request.scope,
            projection_session_id=self.request.projection_session_id,
            execution_binding=self.request.execution_binding,
            root_run_id=self.request.root_run_id,
            origin=self.request.origin,
            input_message_id=self.request.user_message.message_id,
            input_created_at=self.request.user_message.created_at,
        )

    def update_state(self, state: AgentRunState, action: AgentAction) -> None:
        """在 Runtime 处理完状态机转移后更新内存控制状态。"""
        self.state = state
        self.action = action
        if action is not AgentAction.SUSPEND:
            self.pending_control = None

    def replace_run_messages(self, messages: tuple[RunMessage, ...]) -> None:
        """同步已持久化的运行消息，使后续 Port 可重放本 Run 的 ReAct 证据。"""
        self.run_messages = messages
        self.message_cursor = len(messages)

    def mark_response_streamed(self) -> None:
        """记录入口已收到面向用户的 response 文本，避免终态重复呈现最终回答。"""
        self.has_streamed_response = True

    def activate_context_version(self, context_version: ContextVersion) -> None:
        """绑定已落盘的最新上下文版本，禁止回退或覆盖同版本事实。"""
        current: ContextVersion | None = self.active_context_version
        if current is not None and context_version.version < current.version:
            raise ValueError("Context Version 禁止回退")
        if current is not None and context_version.version == current.version and context_version != current:
            raise ValueError("同一 Context Version 禁止覆盖为不同内容")
        self.active_context_version = context_version

    def record_context_budget_decision(self, decision: ContextBudgetDecision) -> None:
        """记录当前安全点的预算结论，供紧邻的 checkpoint 持久化。"""
        self.context_budget_decision = decision

    def to_dict(self) -> JSONMap:
        """序列化为不含外部实例引用的检查点数据。"""
        return {
            "run_id": self.run_id,
            "request": self.request.to_dict(),
            "policy": self.policy.to_dict(),
            "state": self.state.to_dict(),
            "action": self.action.value,
            "budget": self.budget.to_dict(),
            "message_cursor": self.message_cursor,
            "cancelled": self.cancellation.cancelled,
            "cancellation_reason": self.cancellation.reason,
            "pending_control": None if self.pending_control is None else self.pending_control.to_dict(),
        }


@dataclass(frozen=True)
class RunExecutionView:
    """暴露给 Port 的执行期只读信息。"""

    run_id: str
    scope: RunScope
    policy: AgentPolicySnapshot
    """本次运行冻结的 Agent 身份与上下文策略。"""
    state: AgentRunState
    budget: RunBudget
    message_cursor: int
    pending_control: PendingControl | None
    action: AgentAction = AgentAction.INVOKE_LLM
    """状态机经 ``transition()`` 计算出的下一项原子动作；供 Port 读取当前阶段。"""
    run_messages: tuple[RunMessage, ...] = ()
    """本 Run 已持久化的消息证据；不包含 Session 可变对象。"""
    run_events: tuple[RunEvent, ...] = ()
    """用于兼容读取旧审批消息的事件证据，不写回持久化记录。"""
    active_context_version: ContextVersion | None = None
    """最近一次调用前保存的完整上下文版本；存在时 ContextPort 必须直接重放已冻结 Slot。"""
    staged_history_compressions: tuple[StagedHistoryCompression, ...] = ()
    """尚未提交到 Session 的候选控制信息。"""
    replay_active_context: bool = False
    """是否要求 ContextPort 直接重放活动版本。"""
    projection_session_id: str | None = None
    """真实聊天投影目标；非会话运行保持为空。"""
    execution_binding: ExecutionBinding | None = None
    """受信适配器冻结的工具权限与文件根目录约束。"""
    root_run_id: str | None = None
    """委派树根运行标识。"""
    input_message_id: str = ""
    """本次 Run 的用户输入消息标识。"""
    input_created_at: str = ""
    """本次 Run 的用户输入消息时间。"""
    loaded_tool_names: tuple[str, ...] = ()
    context_tool_ledger: ToolCallLedger | None = field(default=None, repr=False)
    """只在组装上下文时复用已加载的账本，避免再次读取大正文。"""
    origin: RunOrigin = field(default_factory=RunOrigin)
    """保留受信来源，历史批次和后台执行不从会话标识推断。"""
