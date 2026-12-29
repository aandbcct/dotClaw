"""独立助理入口：先接受持久输入，再准备和驱动既有 Runtime。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import sqlite3
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..config.settings import SharedMemoryConfig
from ..shared_memory.input import direct_input
from ..personal_tasks.notification_service import NotificationService
from ..personal_tasks.repository import PersonalTaskStorageError
from ..runtime.application.dto import ConversationMessage, RunRequest, RunResult, ToolDefinition, run_request_from_dict
from ..runtime.application.ports import LLMOutputPort, RunRepository
from ..runtime.application.run_coordinator import RunCoordinator
from ..runtime.domain.facts import AgentRun, MessageRole
from ..runtime.domain.cancellation import CancellationReceipt
from ..runtime.domain.scope import ExecutionBinding, RunProfile, RunScope, RunScopeKind
from ..runtime.domain.state import Created
from .context import AssistantContextReader
from .history.context import AssistantHistoryContext
from .history.models import HistoryEpisode, HistoryTarget, HistoryTurn, episode_idle_deadline
from .history.repository import HistoryConflict, HistoryNotFound, SqliteAssistantHistoryRepository
from .history.work_refs import AssistantHistoryWorkRefs
from .service import AssistantService


class AssistantPrepareError(RuntimeError):
    """输入已接受但准备运行失败，应使用同一客户端请求重试。"""


@dataclass(frozen=True)
class AssistantAccepted:
    """准备成功后的真实原文与运行定位，不携带虚构会话。"""

    episode_id: str
    turn_id: str
    user_message_id: str
    run_id: str
    duplicate: bool
    phase: str


class AssistantEntryService:
    """用助理短锁和持久去重协调接受、恢复与结果投影。"""

    def __init__(
        self, *, history_repository: SqliteAssistantHistoryRepository,
        coordinator: RunCoordinator, run_repository: RunRepository,
        assistant_service: AssistantService, history_context: AssistantHistoryContext,
        context_reader: AssistantContextReader, work_refs: AssistantHistoryWorkRefs,
        notification_service: NotificationService, agent_id: str, profile: RunProfile,
        model_ids: tuple[str, ...], preferred_model: str,
        model_settings: Callable[[str], tuple[str, int]], timezone: ZoneInfo,
        tools: Callable[[], tuple[ToolDefinition, ...]], assistant_id: str = "personal",
        clock: Callable[[], datetime] | None = None,
        execution_binding: ExecutionBinding | None = None,
        shared_memory_config: SharedMemoryConfig | None = None,
        memory_redactions: Callable[[str], list[list[int]]] | None = None,
        on_projected: Callable[[AgentRun], None] | None = None,
    ) -> None:
        self._history = history_repository
        self._coordinator = coordinator
        self._runs = run_repository
        self._assistant = assistant_service
        self._context = history_context
        self._reader = context_reader
        self._work_refs = work_refs
        self._notifications = notification_service
        self._agent_id = agent_id
        self._profile = profile
        self._model_ids = model_ids
        self._preferred_model = preferred_model
        self._model_settings = model_settings
        self._timezone = timezone
        self._default_tools = tools
        self._assistant_id = assistant_id
        self._clock = clock or (lambda: datetime.now(UTC))
        self._binding = execution_binding
        self._memory_config = shared_memory_config
        self._memory_redactions = memory_redactions
        self._on_projected = on_projected
        self._lock = asyncio.Lock()
        self._accepting = True

    async def accept(
        self, content: str, client_request_id: str,
        reply_to_notification_id: int | None = None, continue_ref: HistoryTarget | None = None,
    ) -> AssistantAccepted:
        """相同请求先接回持久轮次，首次输入与通知在同连接事务提交。"""
        if not isinstance(content, str) or not content.strip() or not isinstance(client_request_id, str) or not client_request_id.strip():
            raise ValueError("输入与client_request_id不能为空")
        if reply_to_notification_id is not None and (type(reply_to_notification_id) is not int or reply_to_notification_id <= 0):
            raise ValueError("通知ID必须为正整数")
        request_hash = hashlib.sha256(json.dumps({
            "content": content, "reply_to_notification_id": reply_to_notification_id,
            "continue_ref": continue_ref.model_dump() if continue_ref else None,
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        async with self._lock:
            if not self._accepting:
                raise RuntimeError("宿主已停止接受助理输入")
            previous = await self._history.find_turn(self._assistant_id, client_request_id=client_request_id)
            if previous is not None:
                if previous.request_hash != request_hash:
                    raise HistoryConflict("同一client_request_id不能用于不同请求")
                turn = await self._prepare(previous) if previous.phase == "preparing" else previous
                await self.reconcile(turn.run_id)
                return self._accepted(await self._require_turn(turn.run_id), True)
            # ID在读取通知、业务资料或运行文件之前确定。
            turn_id, run_id, message_id, lease_id = str(uuid4()), str(uuid4()), f"input-{uuid4().hex}", f"lease-{uuid4().hex}"
            now = self._clock().astimezone(UTC)
            stamp = _stamp(now)
            await self.reconcile()
            active = await self._history.list_turns(self._assistant_id, phases=("preparing", "active"), limit=1)
            if active or await self._runs.list_active_runs(self._scope):
                raise HistoryConflict("已有未结束或正在收尾的前台运行")
            state = await self._history.get_state(self._assistant_id)
            current = await self._history.get_episode(self._assistant_id, state.current_episode_id) if state.current_episode_id else None
            if current is None or (current.last_finished_at and now >= episode_idle_deadline(current.last_finished_at)):
                title = f"{now.astimezone(self._timezone).date().isoformat()} {' '.join(content.splitlines())}"[:80]
                episode = HistoryEpisode(id=str(uuid4()), assistant_id=self._assistant_id, title=title, started_at=stamp)
            else:
                episode = current
            model = state.model_id or self._preferred_model
            if model not in self._model_ids:
                raise ValueError(f"助理模型不存在或未启用: {model}")
            encoding, window = self._model_settings(model)
            notification = await self._notifications.get(reply_to_notification_id) if reply_to_notification_id is not None else None
            business = await self._reader.read(self._assistant_id, run_id, message_id, now,
                                               reply_notification=notification, user_text=content,
                                               continue_ref=continue_ref)
            prepared = await self._context.build(
                self._assistant_id, episode.id, user_text=content, business_context=business,
                tokenizer_encoding=encoding, context_window=window,
                system_instructions=self._profile.system_instructions, tools=self._default_tools(), continue_ref=continue_ref,
            )
            request = RunRequest(
                self._scope, lease_id, self._agent_id,
                ConversationMessage(message_id, MessageRole.USER, content, stamp),
                prepared.snapshot, self._profile, None, self._binding,
                run_id=run_id, model_id=model,
                recent_tool_run_ids=prepared.recent_tool_run_ids,
                memory_input=await direct_input(
                    self._memory_config, self._runs, self._scope, f"{self._assistant_id}:{episode.id}",
                    prepared.snapshot, prepared.previous_run_id, at=int(now.timestamp()),
                    redactions=self._memory_redactions(content) if self._memory_redactions else None,
                ) if self._memory_config else None,
            )
            frozen = json.dumps(request.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            # 保存前使用Runtime自己的codec校验，恢复时按同一请求准备。
            run_request_from_dict(json.loads(frozen))
            turn = HistoryTurn(
                id=turn_id, assistant_id=self._assistant_id, episode_id=episode.id,
                client_request_id=client_request_id, request_hash=request_hash,
                user_message_id=message_id, run_id=run_id, user_text=content,
                accepted_at=stamp, tokenizer_encoding=encoding, frozen_request_json=frozen,
                context_manifest=prepared.manifest, continue_ref=continue_ref,
            )

            def bind_notification(connection: sqlite3.Connection) -> None:
                self._notifications.bind_input_link_in_connection(
                    connection, message_id, self._assistant_id, reply_to_notification_id, now=now,
                )

            turn, duplicate = await self._history.accept_turn(
                turn, episode, bind_notification=bind_notification if reply_to_notification_id is not None else None,
            )
            return self._accepted(await self._prepare(turn), duplicate)

    @property
    def _scope(self) -> RunScope:
        return RunScope(RunScopeKind.ASSISTANT, self._assistant_id, "foreground")

    @staticmethod
    def _accepted(turn: HistoryTurn, duplicate: bool) -> AssistantAccepted:
        return AssistantAccepted(turn.episode_id, turn.id, turn.user_message_id, turn.run_id, duplicate, turn.phase)

    async def _require_turn(self, run_id: str) -> HistoryTurn:
        turn = await self._history.find_turn(self._assistant_id, run_id=run_id)
        if turn is None:
            raise HistoryNotFound(run_id)
        return turn

    async def _prepare(self, turn: HistoryTurn) -> HistoryTurn:
        if turn.phase != "preparing":
            return turn
        try:
            run = await self._runs.find_run(turn.run_id)
            if run is not None and (run.scope != self._scope or run.input_message_id != turn.user_message_id or run.agent_id != self._agent_id):
                raise HistoryConflict("准备中的运行与原文身份不一致")
            if run is None or isinstance(run.state.mode, Created):
                request = run_request_from_dict(json.loads(turn.frozen_request_json))
                await self._coordinator.prepare_run(request)
            return await self._history.mark_prepared(self._assistant_id, turn.run_id)
        except (OSError, RuntimeError, ValueError, sqlite3.Error, PersonalTaskStorageError) as error:
            # 外部准备/落盘边界失败必须保留输入，不得换ID再执行。
            await self._history.mark_prepare_error(self._assistant_id, turn.run_id, "prepare_failed", str(error))
            raise AssistantPrepareError("输入已保存，运行准备失败，请用相同请求重试") from error

    async def retry_preparation(self, turn_id: str, run_id: str) -> AssistantAccepted:
        """本人显式补齐已落库的失败轮次。原请求、运行号和排他条件都不改变。"""
        async with self._lock:
            turn = await self._require_control_turn(run_id)
            if not self._accepting or turn.id != turn_id:
                raise HistoryConflict("当前轮次已变化")
            if turn.phase == "preparing":
                if turn.error_code != "prepare_failed":
                    raise HistoryConflict("当前轮次不需要手动重试")
                turn = await self._prepare(turn)
                run = await self._runs.find_run(run_id)
                if run is not None and isinstance(run.state.mode, Created):
                    self._coordinator.schedule_prepared(run_id)
            return self._accepted(turn, True)

    async def drive(self, run_id: str, output_port: LLMOutputPort | None = None) -> RunResult:
        """只启动Created；已开始的运行只观察，恢复交给既有运行控制。"""
        turn = await self._require_turn(run_id)
        if turn.phase == "preparing":
            raise AssistantPrepareError("必须先显式补齐运行准备")
        run = await self._runs.find_run(run_id)
        if run is None:
            raise HistoryNotFound(run_id)
        if isinstance(run.state.mode, Created):
            result = await self._coordinator.start_prepared(run_id, output_port)
        else:
            result = await self._coordinator.get_run_result(run_id)
            if result is None:
                raise HistoryNotFound(run_id)
        await self.reconcile(run_id)
        return result

    async def reconcile(self, run_id: str | None = None) -> None:
        """补已有运行事实，不为补历史重跑用户工作。"""
        turns = [await self._require_turn(run_id)] if run_id else await self._history.list_turns(self._assistant_id, phases=("preparing", "active"), limit=100)
        await self._assistant.reconcile_controls(self._assistant_id, run_id=run_id)
        for turn in turns:
            run = await self._runs.find_run(turn.run_id)
            if run is None:
                continue
            if run.scope != self._scope or run.agent_id != self._agent_id or run.input_message_id != turn.user_message_id:
                raise HistoryConflict("运行与助理原文归属不一致")
            if run.success_commit_intent is not None:
                await self._coordinator.recover_success_commit(turn.run_id)
                run = await self._runs.find_run(turn.run_id)
            if not run.state.is_ended():
                continue
            if run.ended_at is None:
                raise ValueError("终态运行缺少真实结束时间")
            result = await self._coordinator.get_run_result(turn.run_id)
            if result is None:
                raise HistoryNotFound(turn.run_id)
            if not result.state.is_ended():
                # 运行摘要已写终态但提交意图尚未完成时，沿用Runtime的事实屏障。
                continue
            refs = await self._work_refs.extract(turn, run)
            projected = await self._history.project_result(
                self._assistant_id, turn.run_id,
                assistant_text=result.final_message.content if result.final_message else None,
                outcome=run.state.outcome().value, finished_at=_stamp(datetime.fromisoformat(run.ended_at.replace("Z", "+00:00"))), work_refs=refs,
                error_code=run.error.code.value if run.error else None,
                error_message=run.error.message if run.error else None,
            )
            if self._on_projected:
                self._on_projected(run)
            if projected.fragment_state == "pending":
                await self._history.index_turn(self._assistant_id, projected.id)

    async def recover(self) -> None:
        """启动与tick补无已知错误的准备/首次驱动及待切片原文。"""
        async with self._lock:
            await self.reconcile()
            for turn in await self._history.list_turns(self._assistant_id, phases=("preparing", "active"), limit=100):
                if turn.phase == "preparing":
                    if turn.error_code is not None:
                        continue
                    turn = await self._prepare(turn)
                run = await self._runs.find_run(turn.run_id)
                if run is not None and isinstance(run.state.mode, Created):
                    self._coordinator.schedule_prepared(turn.run_id)
            with self._history.connection_scope() as connection:
                pending = connection.execute("SELECT id FROM assistant_turns WHERE assistant_id=? AND phase='ended' AND fragment_state='pending' ORDER BY seq LIMIT 100", (self._assistant_id,)).fetchall()
            for row in pending:
                await self._history.index_turn(self._assistant_id, row[0])

    async def tick(self) -> None:
        """独立唤醒接入补偿，不依附提醒扫描锁。"""
        if self._accepting:
            await self.recover()

    async def set_model(self, model_id: str) -> None:
        """空闲时设置后续运行模型，不修改交谈段。"""
        if model_id not in self._model_ids:
            raise ValueError("模型不存在或未启用")
        async with self._lock:
            if await self._runs.list_active_runs(self._scope):
                raise HistoryConflict("前台运行未收尾，不能修改模型")
            await self._history.set_model(self._assistant_id, model_id)

    async def cancel(self, run_id: str, reason: str) -> CancellationReceipt:
        """按真实轮次运行请求停止，受理不冒充终态。"""
        await self._require_control_turn(run_id)
        receipt = await self._coordinator.cancel(run_id, reason)
        await self.reconcile(run_id)
        return receipt

    async def abandon(self, run_id: str) -> RunResult:
        """复用既有可恢复运行放弃规则，再补齐原文终态。"""
        await self._require_control_turn(run_id)
        result = await self._coordinator.abandon_run(run_id, only_recoverable=True)
        await self.reconcile(run_id)
        return result

    async def _require_control_turn(self, run_id: str) -> HistoryTurn:
        turn = await self._require_turn(run_id)
        with self._history.connection_scope() as connection:
            latest = connection.execute("SELECT MAX(seq) FROM assistant_turns WHERE assistant_id=?", (self._assistant_id,)).fetchone()[0]
        if turn.seq != latest:
            raise HistoryConflict("只允许控制当前前台轮次")
        return turn

    def stop_accepting(self) -> None:
        """宿主关闭时先停止接受输入与择批。"""
        self._accepting = False

    @property
    def admission_lock(self) -> asyncio.Lock:
        """仅供宿主与整理登记共用的短锁，不跨实际模型执行。"""
        return self._lock

    @property
    def foreground_scope(self) -> RunScope:
        """受信Web适配器发送accepted时使用的真实前台归属。"""
        return self._scope


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
