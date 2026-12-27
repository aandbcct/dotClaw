"""按 Session 路由 Identity 的最小交互入口（阶段 1 + 门面移除修复）。

SessionInteractionService 是必要的最小 Session 入口，不是泛化的 ChatService。
它读取 ``session.agent_id``，在 ``AgentRegistry`` 中验证 Identity 后，以冻结的
``RunRequest`` 直接提交共享 ``RunCoordinator``；不构造任何运行时 Agent 门面。
未知或空 Identity 必须返回明确错误，不能回退到默认 Identity
（开发计划阶段 1 + 总体设计 §4.2 + agent_remove_fix）。
"""

from __future__ import annotations

from ..runtime.domain.cancellation import CancellationReceipt, CancellationDisposition, CancellationOrigin

from collections.abc import AsyncIterator, Callable
from dataclasses import replace

from ..config.settings import SharedMemoryConfig
from ..shared_memory.input import direct_input

from ..agent.identity import AgentIdentity
from ..orchestration.registry import AgentRegistry
from ..runtime.adapters.approval_repository import ApprovalRepositoryAdapter
from ..runtime.adapters.run_repository import RunRepositoryAdapter
from ..runtime.application.dto import RunRequest, RunResult
from ..runtime.application.ports import ContextPort, LLMOutputPort, RUN_SCOPE_MISMATCH_REASON, RunPersistenceError
from ..runtime.application.request_factory import create_run_request
from ..runtime.application.sandbox import SANDBOX_TOOLS, approval_preview, requests_sandbox, sandbox_binding
from ..runtime.application.run_coordinator import RunCoordinator
from ..runtime.application.run_watch_service import RunWatchService, RunWatchCursor, RunObservation
from ..runtime.application.tool_permissions import checked_approval_preview, writes_reference
from ..runtime.domain.context import ContextOwner
from ..runtime.domain.events import RunEventType
from ..runtime.domain.facts import AgentRun, ApprovalStatus, RunErrorCode, ToolCall
from ..runtime.domain.scope import RunProfile, RunScope, RunScopeKind
from ..runtime.domain.tool_recovery import ToolCallState
from ..context.plan_resolver import build_context_plan_from_registry
from ..session.session import Session, SessionManager
from ..assistant.service import ASSISTANT_AGENT_ID, ASSISTANT_SESSION_ID


class UnknownIdentityError(ValueError):
    """Session 绑定的 Identity 未注册或为空。"""


class SessionDeletionRejected(RuntimeError):
    """存在非终态 Run 时拒绝删除 Session（开发计划阶段 5）。"""


class ReservedAssistantSessionError(RuntimeError):
    """固定助理会话或身份只能由助理入口管理。"""


class SessionInteractionService:
    """按 Session 路由 Identity 的最小交互入口。

    允许依赖：SessionManager、AgentRegistry、Coordinator。
    禁止依赖具体 LLM、工具、MCP 或 Channel 实现。
    """

    def __init__(
        self,
        session_manager: SessionManager,
        agent_registry: AgentRegistry,
        coordinator: RunCoordinator,
        default_agent_id: str | None = None,
        run_repository: RunRepositoryAdapter | None = None,
        approval_repository: ApprovalRepositoryAdapter | None = None,
        context_port: ContextPort | None = None,
        preferred_model: str = "",
        chat_models: tuple[str, ...] = (),
        run_watch_service: RunWatchService | None = None,
        system_prompt: str = "",
        shared_memory_config: SharedMemoryConfig | None = None,
        memory_redactions: Callable[[str], list[list[int]]] | None = None,
    ) -> None:
        """绑定路由所需的会话管理与身份目录。

        ``run_repository`` / ``approval_repository`` / ``context_port`` 为应用级
        Session 删除协调流程所需；缺省为 None 时对应步骤被跳过（兼容既有仅做
        交互路由的构造场景）。
        """
        self._memory_config = shared_memory_config
        self._memory_redactions = memory_redactions
        self._session_manager: SessionManager = session_manager
        self._agent_registry: AgentRegistry = agent_registry
        self._coordinator: RunCoordinator = coordinator
        self._run_watch_service = run_watch_service
        self._default_agent_id: str | None = default_agent_id
        self._run_repository: RunRepositoryAdapter | None = run_repository
        self._approval_repository: ApprovalRepositoryAdapter | None = approval_repository
        self._context_port: ContextPort | None = context_port
        self._preferred_model: str = preferred_model
        self._chat_models: tuple[str, ...] = chat_models or (
            (preferred_model,) if preferred_model else ()
        )
        self._system_prompt = system_prompt

    # ── 创建 ──

    def _resolve_default_agent_id(self) -> str:
        """显式优先、默认兜底的 Identity 选择（总体设计 §5.1）。"""
        if self._default_agent_id and self._agent_registry.get(self._default_agent_id):
            return self._default_agent_id
        if self._agent_registry.get("default"):
            return "default"
        identities = [item for item in self._agent_registry.list_all() if item.agent_id != ASSISTANT_AGENT_ID]
        if len(identities) == 1:
            return identities[0].agent_id
        raise UnknownIdentityError("无法确定默认 Identity，请显式指定 agent_id")

    async def create_session(
        self,
        agent_id: str | None = None,
        title: str = "新对话",
        model: str | None = None,
    ) -> Session:
        """创建绑定显式 Identity 的 Session；未指定时使用默认 Identity 并落盘。"""
        resolved: str = agent_id or self._resolve_default_agent_id()
        if resolved == ASSISTANT_AGENT_ID:
            raise ReservedAssistantSessionError("固定助理会话只能通过助理入口创建")
        if self._agent_registry.get(resolved) is None:
            raise UnknownIdentityError(f"未知 Identity: {resolved}")
        selected_model: str = model or self._preferred_model
        if not selected_model:
            raise ValueError("创建 Session 前必须配置 chat 用途的首选模型")
        if selected_model not in self._chat_models:
            raise ValueError(f"模型不存在或未启用: {selected_model}")
        return await self._session_manager.create(
            agent_id=resolved,
            title=title,
            model=selected_model,
        )

    # ── 路由 ──

    async def update_session(
        self, session_id: str, *, title: str | None = None, archived: bool | None = None,
    ) -> Session:
        """更新标题或归档标记，租约内重读避免覆盖最新对话投影。"""
        if session_id == ASSISTANT_SESSION_ID:
            raise ReservedAssistantSessionError("固定助理会话不能重命名或归档")
        if title is not None and not title.strip():
            raise ValueError("标题不能为空")
        async with self._coordinator.edit_session(_scope_for_session(session_id)):
            session: Session | None = await self._session_manager.load(session_id)
            if session is None:
                raise LookupError("会话不存在")
            if title is not None:
                session.title = title.strip()
            if archived is not None:
                session.archived = archived
            await self._session_manager.save(session)
            return session

    def _require_identity(self, session: Session) -> AgentIdentity:
        """校验 ``session.agent_id`` 为已注册 Identity；未知或空必须明确报错。"""
        agent_id: str = session.agent_id
        if not agent_id or self._agent_registry.get(agent_id) is None:
            raise UnknownIdentityError(f"Session 绑定了未知或空 Identity: {agent_id}")
        return self._agent_registry.get(agent_id)  # type: ignore[return-value]

    def get_identity(self, session: Session) -> AgentIdentity:
        """只读校验入口：取得绑定 Identity 供 CLI Banner 与 ``/model`` 展示。

        不创建任何运行时 Agent 对象；提交路由仍以 ``session.agent_id`` 为权威。
        """
        return self._require_identity(session)

    @property
    def chat_models(self) -> tuple[str, ...]:
        """返回可供 Session 绑定的全部 chat active 模型。"""
        return self._chat_models

    @property
    def default_agent_id(self) -> str:
        """返回当前可用的默认 Agent 标识。"""
        return self._resolve_default_agent_id()

    async def switch_model(self, session: Session | str, model: str) -> Session:
        """校验并持久化 Session 的模型绑定，仅影响后续新 Run。"""
        if model not in self._chat_models:
            raise ValueError(f"模型不存在或未启用: {model}")
        session_id = session if isinstance(session, str) else session.id
        if session_id == ASSISTANT_SESSION_ID:
            raise ReservedAssistantSessionError("旧助理会话入口已停用，不能修改模型")
        async with self._coordinator.edit_session(_scope_for_session(session_id)):
            loaded = await self._session_manager.load(session_id)
            if loaded is None:
                raise LookupError(f"Session 不存在: {session_id}")
            self._require_identity(loaded)
            if loaded.model != model:
                loaded.model = model
                await self._session_manager.save(loaded)
            return loaded

    # ── 提交与控制 ──

    async def submit(
        self,
        session: Session | str,
        user_message: str,
        output_port: LLMOutputPort | None = None,
    ) -> RunResult:
        """提交一次普通消息，按 Session 路由到对应 Identity 并冻结 RunRequest。

        ``output_port`` 为本提交的运行级输出端口，透传至 Runtime 执行参数。
        冻结请求在 Coordinator 取得 Session 租约后重新加载最新 Session 并创建
        （见 ``submit_prepared``），避免入口持有的旧对象遗漏上一轮成功投影。
        """
        session_id: str = session if isinstance(session, str) else session.id
        if session_id == ASSISTANT_SESSION_ID:
            raise ReservedAssistantSessionError("旧助理会话入口已停用，请使用独立助理入口")
        # 文件读取也属于会话租约，避免 Windows 上读取句柄与完整目录删除相撞。
        async def _make_request() -> RunRequest:
            latest_session: Session | None = await self._session_manager.load(session_id)
            if latest_session is None:
                raise UnknownIdentityError(f"Session 不存在: {session_id}")
            identity: AgentIdentity = self._require_identity(latest_session)
            if not latest_session.model:
                if not self._preferred_model:
                    raise ValueError("Session 缺少模型绑定，且未配置 chat 用途的首选模型")
                latest_session.model = self._preferred_model
                await self._session_manager.save(latest_session)
            scope = _scope_for_session(latest_session.id)
            plan = build_context_plan_from_registry(self._agent_registry)
            slots = tuple(dict.fromkeys(
                slot_id
                for owner, owner_key in (
                    (ContextOwner.AGENT, identity.agent_id),
                    (ContextOwner.GLOBAL, "global"),
                    (ContextOwner.SCOPE, scope.key),
                    (ContextOwner.RUN, "pending-run"),
                )
                for slot_id in plan.enabled_slot_ids(owner, owner_key)
                if slot_id != "assistant_context"
            ))
            profile = RunProfile(
                slots,
                identity.resolve_system_prompt() or self._system_prompt,
                identity.max_loop_steps,
                True,
            )
            binding = sandbox_binding() if requests_sandbox(user_message) else None
            request = create_run_request(latest_session, identity.agent_id, user_message, profile,
                                         execution_binding=binding, scope=scope)
            # 只取当前未压缩对话已投影的主运行，不扫描全局记录。
            history_ids = {message.message_id for message in request.input_snapshot.messages}
            request = replace(request, recent_tool_run_ids=tuple(
                conversation.agent_run_ids[0] for conversation in latest_session.conversations[-3:]
                if conversation.conversation_id in history_ids and len(conversation.agent_run_ids) == 1
            ))
            if self._memory_config:
                projected = latest_session.conversations[-1].agent_run_ids if latest_session.conversations else []
                request = replace(request, memory_input=await direct_input(
                    self._memory_config, self._run_repository, scope, session_id, request.input_snapshot,
                    projected[0] if len(projected) == 1 else None,
                    redactions=self._memory_redactions(request.user_message.content) if self._memory_redactions else None,
                ))
            return request

        scope = _scope_for_session(session_id)
        return await self._coordinator.submit_prepared(scope, _make_request, output_port)

    async def resolve_approval(self, approval_id: str, approved: bool, output_port: LLMOutputPort | None = None) -> RunResult:
        """提交审批决定并返回恢复后的结构化结果；透传运行级输出端口。"""
        return await self._coordinator.resolve_approval(approval_id, approved, output_port)

    async def pending_approval_call(self, run: AgentRun, approval_id: str) -> ToolCall | None:
        """从待批记录及当前工具账本核对唯一调用，不从展示文案或请求正文推断。"""
        if self._approval_repository is None or self._run_repository is None:
            raise RuntimeError("审批查询仓储未装配")
        approval = await self._approval_repository.load(approval_id)
        if (not approval or approval.status is not ApprovalStatus.PENDING or approval.run_id != run.run_id
                or approval.scope != run.scope or not run.state.is_waiting_approval()
                or run.state.mode.control_id != approval_id):
            return None
        ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
        if not ledger or ledger.pending_projection or await self._run_repository.load_cancellation(run.scope, run.run_id):
            return None
        matches = [record for record in ledger.calls if record.approval_id == approval_id]
        if (len(matches) != 1 or matches[0].state is not ToolCallState.WAITING_APPROVAL
                or matches[0].approval_decision is not None or matches[0].call.call_id != approval.call_id):
            return None
        return matches[0].call

    async def get_approval_run(self, approval_id: str) -> AgentRun:
        """预查审批及其运行归属，区分未知审批和持久化损坏。"""
        if self._approval_repository is None or self._run_repository is None:
            raise RuntimeError("审批查询仓储未装配")
        approval = await self._approval_repository.load(approval_id)
        if approval is None:
            raise LookupError("审批记录不存在")
        run = await self._run_repository.find_run(approval.run_id)
        if run is None or run.scope != approval.scope:
            raise RunPersistenceError("审批关联运行不存在或 scope 不匹配")
        return run

    async def approval_details(self, approval_id: str) -> tuple[ToolCall, str] | None:
        """仅返回当前待批事件指向的调用与预览，不按同名工具猜测。"""
        run = await self.get_approval_run(approval_id)
        if not run.state.is_waiting_approval() or run.state.mode.control_id != approval_id:
            return None
        events = await self._run_repository.load_events(run.scope, run.run_id)
        event = next((event for event in reversed(events) if event.event_type is RunEventType.WAITING_APPROVAL
                      and event.data.get("approval_id") == approval_id), None)
        if event is None:
            return None
        messages = await self._run_repository.load_messages(run.scope, run.run_id)
        for message in messages:
            for call in message.tool_calls:
                if call.call_id == event.data.get("call_id") and call.name == event.data.get("tool_name"):
                    if call.name in SANDBOX_TOOLS:
                        if not run.execution_binding or not run.execution_binding.sandbox_id:
                            return None
                        ledger = await self._run_repository.load_tool_ledger(run.scope, run.run_id)
                        if ledger:
                            for record in ledger.calls:
                                if record.approval_id == approval_id and record.call == call:
                                    return call, approval_preview(record)
                        return None
                    if writes_reference(call):
                        _, preview, _ = await self._coordinator.inspect_approval(approval_id)
                        return call, preview or ""
                    return call, checked_approval_preview(event.data)
        return None

    async def resume_delegation(self, child_run_id: str, output_port: LLMOutputPort | None = None) -> RunResult:
        """提交 delegation 子运行结果回灌并恢复父运行，返回结构化结果；透传运行级输出端口。"""
        return await self._coordinator.resume_delegation(child_run_id, output_port)

    async def cancel(self, run_id: str, reason: str, *, origin: CancellationOrigin = CancellationOrigin.USER, parent_request_id: str | None = None) -> CancellationReceipt:
        """透传已持久化的取消回执和因果来源。"""
        return await self._coordinator.cancel(run_id, reason, origin=origin, parent_request_id=parent_request_id)

    async def confirm_cancellation_cleanup(self, run_id: str, reason: str) -> RunResult:
        """仅供受信维护调用，不注册为普通 Agent 工具。"""
        return await self._coordinator.confirm_cancellation_cleanup(run_id, reason)

    async def cancel_session(self, session_id: str, reason: str, *, expected_run_id: str) -> CancellationReceipt:
        """只请求明确目标，旧页面绝不能取消同Session新运行。"""
        if self._run_repository is None:
            raise RuntimeError("按Session取消需要运行仓储")
        run = await self._run_repository.load_run_snapshot(_scope_for_session(session_id), expected_run_id)
        if run is None:
            return CancellationReceipt(expected_run_id, CancellationDisposition.NOT_FOUND, None, 0, None, None)
        return await self.cancel(expected_run_id, reason)

    async def snapshot_run(self, session_id: str, run_id: str) -> RunObservation:
        """读取目标运行的一致纯快照。"""
        if self._run_watch_service is None:
            raise RuntimeError("运行观察服务未装配")
        return await self._run_watch_service.snapshot(session_id, run_id)

    def watch_run(self, session_id: str, run_id: str, cursor: RunWatchCursor | None = None) -> AsyncIterator[RunObservation]:
        """订阅只拥有观察生命周期，不拥有业务驱动。"""
        if self._run_watch_service is None:
            raise RuntimeError("运行观察服务未装配")
        return self._run_watch_service.watch(session_id, run_id, cursor)

    async def snapshot_run_by_id(self, run_id: str) -> RunObservation:
        """按持久化运行归属观察无会话投影的运行。"""
        if self._run_watch_service is None:
            raise RuntimeError("运行观察服务未装配")
        return await self._run_watch_service.snapshot_run(run_id)

    def watch_run_by_id(self, run_id: str, cursor: RunWatchCursor | None = None) -> AsyncIterator[RunObservation]:
        """按运行标识订阅 scope 通用事件。"""
        if self._run_watch_service is None:
            raise RuntimeError("运行观察服务未装配")
        return self._run_watch_service.watch_run(run_id, cursor)

    async def resume_run(self, run_id: str, output_port: LLMOutputPort | None = None) -> RunResult:
        """恢复未结束 Run，并返回结构化结果；透传运行级输出端口。"""
        return await self._coordinator.resume_run(run_id, output_port)

    async def abandon_run(self, run_id: str, *, only_recoverable: bool = False) -> RunResult:
        """显式放弃未结束 Run，并返回结构化结果。"""
        return await self._coordinator.abandon_run(run_id, only_recoverable=only_recoverable)

    async def get_run(self, session_id: str, run_id: str | None = None) -> AgentRun | None:
        """读取指定运行；未给标识时返回该 Session 的唯一活动运行。"""
        if self._run_repository is None:
            return None
        if run_id is None:
            active_runs = await self._run_repository.list_active_runs(_scope_for_session(session_id))
            if len(active_runs) > 1:
                raise RuntimeError(f"Session {session_id} 存在多个活动 Run")
            return active_runs[0] if active_runs else None
        try:
            run = await self._run_repository.load_run_snapshot(_scope_for_session(session_id), run_id)
        except PermissionError as error:
            if error.args == (RUN_SCOPE_MISMATCH_REASON,):
                return None
            raise
        return run if run is not None and run.projection_session_id == session_id else None

    async def get_run_by_id(self, run_id: str) -> AgentRun | None:
        """跨 Session 定位运行，供控制结果恢复所属会话。"""
        if self._run_repository is None:
            return None
        return await self._run_repository.find_run(run_id)

    # ── 删除协调 ──

    async def delete_session(self, session_id: str) -> None:
        """与提交共用租约，租约内确认活动状态后完成清理。"""
        if session_id == ASSISTANT_SESSION_ID:
            raise ReservedAssistantSessionError("固定助理会话不能删除")
        async with self._coordinator.edit_session(_scope_for_session(session_id)):
            await self._delete_session_locked(session_id)

    async def _delete_session_locked(self, session_id: str) -> None:
        """应用级 Session 删除协调流程（开发计划阶段 5 + 总体设计 §5.2）。

        删除是应用级流程，不是只删单个 JSON 文件：

        1. 拒绝活动 Run：若 Session 仍存在非终态 Run，明确拒绝删除，要求先取消、
           重试或放弃，避免产生部分删除与孤儿数据；
        2. 清理该 Session 的待审批记录（审批仓库根与 Host 同源，布局由适配器独占）；
        3. 删除完整 Session 存储目录（session.json + agent_runs + 消息/事件/checkpoint）；
        4. 释放 Session 与 Run 范围的 Context 缓存。

        Agent 范围缓存按 Identity 共享、跨 Session 复用，不在此随单 Session 删除
        清空，否则会误伤其他绑定同一 Identity 的 Session（设计 §5.2 的“释放 Agent
        缓存”指身份级生命周期，而非单 Session 删除的副作用）。
        """
        # 1) 收集该会话真实投影拥有的运行并确认所有清理边界。
        runs = tuple(
            run for run in await self._run_repository.list_runs()
            if run.projection_session_id == session_id
        ) if self._run_repository is not None else ()
        if self._run_repository is not None:
            removable_runs = []
            for run in runs:
                pending_success = await self._run_repository.has_pending_success_commit(run.scope, run.run_id)
                pending_cancellation = await self._run_repository.has_pending_cancellation_commit(run.scope, run.run_id)
                if not run.state.is_ended() or pending_success or pending_cancellation:
                    removable_runs.append(run)
            if removable_runs:
                run_ids: str = ", ".join(run.run_id for run in removable_runs)
                raise SessionDeletionRejected(
                    f"Session {session_id} 仍有未完成或待提交 Run（{run_ids}），"
                    f"请先完成运行收尾后再删除"
                )

        # 2) 清理审批，再删除有明确会话投影的终态运行。
        if self._approval_repository is not None:
            await self._approval_repository.delete_by_session(session_id)
        if self._run_repository is not None:
            for run in runs:
                await self._run_repository.delete_projected_run(session_id, run.run_id)
            await self._run_repository.finish_migrated_deletions(session_id)

        # 3) 删除 Session 目录；重复删除保持幂等。
        await self._session_manager.delete(session_id)

        # 4) 释放该会话及其投影运行的 Context 缓存。
        if self._context_port is not None:
            for run in runs:
                await self._context_port.release_scope(ContextOwner.RUN, run.run_id)
            await self._context_port.release_scope(ContextOwner.SCOPE, _scope_for_session(session_id).key)

def _scope_for_session(session_id: str) -> RunScope:
    """普通工作台scope；旧助理分支仅供保留运行的读取/控制，新提交已明确禁止。"""
    if session_id == ASSISTANT_SESSION_ID:
        return RunScope(RunScopeKind.ASSISTANT, "personal", f"chat:{session_id}")
    return RunScope(RunScopeKind.SESSION, session_id, session_id)


def format_run_result(result: RunResult) -> str:
    """将 Runtime 领域结果收敛为 Channel 可直接展示的文本（不含流式收尾决策）。

    CLI/Channel 的渲染函数基于本文本决定 Markdown 输出；运行时已通过输出端口
    流式呈现的内容不应再由本函数重复输出。
    """
    if result.final_message is not None:
        return result.final_message.content
    if result.control_status == "cancelling":
        return f"运行正在停止，取消收尾处理中：{result.run_id}"
    if result.control_status == "recoverable":
        return f"工具结果待确认，运行可恢复：{result.run_id}。请先核对外部操作是否已生效。"
    if result.state.is_waiting_approval():
        return f"运行等待审批：{result.run_id}"
    if result.state.is_abandoned():
        return f"运行已放弃：{result.run_id}"
    if result.error is not None:
        if result.error.code is RunErrorCode.SESSION_BUSY:
            return "当前会话仍有未完成运行，请先完成审批、重试或取消后再发送消息。"
        return f"执行失败：{result.error.message}"
    return f"执行未完成：{result.state.describe()}"
