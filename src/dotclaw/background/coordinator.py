"""后台任务扫描、执行提交与结果交付。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError
from ..runtime.domain.cancellation import CancellationOrigin
from ..runtime.domain.events import RunEventType
from ..runtime.domain.facts import RunErrorCode
from ..runtime.domain.state import Created, RunOutcome
from ..runtime.domain.tool_recovery import ToolCallState
from ..runtime.application.dto import RunRequest
from ..runtime.application.run_coordinator import SessionBusyError
from .work_links import BackgroundAccessDenied
from .models import (
    BackgroundExecution,
    ControlRequest,
    ExecutionOutcome,
    ExecutionState,
    StopReason,
)
from .repository import BackgroundRepository
from .runtime_adapter import (
    BackgroundRuntimeAdapter, ControlState, RunInspection, deadline_for, pending_commit, tree_blocked, wait_start,
)
from .service import BackgroundService
from .artifacts import BackgroundArtifactService


logger = logging.getLogger(__name__)


class BackgroundCoordinator:
    """持有单实例 tick 锁并协调已冻结后台执行。"""

    def __init__(
        self,
        repository: BackgroundRepository,
        service: BackgroundService,
        runtime: BackgroundRuntimeAdapter,
        *,
        artifact_service: BackgroundArtifactService,
        max_concurrent: int,
        max_run_seconds: int,
        enabled: bool = True,
    ) -> None:
        self._repository = repository
        self._service = service
        self._runtime = runtime
        service.bind_runtime(runtime)
        self.parked_run_ids: frozenset[str] = frozenset()
        self._artifacts = artifact_service
        self._max_concurrent = max_concurrent
        self._max_run_seconds = max_run_seconds
        self._enabled = enabled
        self._tick_lock = asyncio.Lock()
        self._stopping = False

    async def startup(self) -> None:
        await self.tick(startup=True)

    async def tick(self, *, startup: bool = False) -> None:
        async with self._tick_lock:
            if self._stopping:
                return
            now = datetime.now(UTC)
            if self._enabled:
                due = await self._repository.list_due_job_ids(now)
                for job_id in due:
                    async with self._service.job_lock(job_id):
                        await self._repository.enqueue_due_job(job_id, now, startup)

            for blocked in await self._repository.blocked_executions():
                async with self._service.job_lock(blocked.job_id):
                    await self._review_block(blocked, now)

            unsettled = await self._repository.list_unsettled_executions()
            active_roots = 0
            for execution in unsettled:
                if execution.state in {ExecutionState.PREPARING, ExecutionState.DISPATCHED} and (
                    execution.id in self._service.drivers or await self._tree_active(execution.run_id)
                ):
                    active_roots += 1
            for state in (ExecutionState.DISPATCHED, ExecutionState.PREPARING):
                for execution in unsettled:
                    if execution.state is not state:
                        continue
                    async with self._service.job_lock(execution.job_id):
                        started = await self._reconcile(
                            execution, datetime.now(UTC), allow_start=self._enabled and active_roots < self._max_concurrent,
                        )
                    if started:
                        active_roots += 1

            if not self._enabled:
                return
            skipped_queued: set[str] = set()
            while active_roots < self._max_concurrent:
                queued = await self._next_queued(skipped_queued)
                if queued is None:
                    break
                async with self._service.job_lock(queued[0]):
                    execution = await self._repository.claim_execution(queued[0], now)
                    if execution is None or execution.state is not ExecutionState.PREPARING:
                        skipped_queued.add(queued[1])
                        continue
                    if await self._reconcile(execution, now, allow_start=True):
                        active_roots += 1
                    else:
                        skipped_queued.add(queued[1])

    async def _next_queued(self, excluded: set[str]) -> tuple[str, str] | None:
        unsettled = await self._repository.list_unsettled_executions()
        queued = tuple(item for item in unsettled if item.state is ExecutionState.QUEUED and item.id not in excluded)
        if not queued:
            return None
        selected = min(queued, key=lambda item: (item.scheduled_first_at, item.id))
        return selected.job_id, selected.id

    async def _reconcile(self, execution: BackgroundExecution, now: datetime, *, allow_start: bool = False) -> bool:
        if execution.state is ExecutionState.PREPARING:
            return await self._recover_preparing(execution, now, allow_start=allow_start)
        if execution.state is not ExecutionState.DISPATCHED:
            return False
        inspections = await self._runtime.inspect_tree(execution.run_id)
        if not inspections:
            blocked = execution.cancel_requested_at is not None
            await self._repository.settle_execution(execution.id,
                ExecutionOutcome.NEEDS_ATTENTION if blocked else ExecutionOutcome.INTERRUPTED,
                None, "run_missing", "已派发运行缺少 Runtime 记录", now, blocked)
            return False
        root = inspections[0]
        if any(pending_commit(item) for item in inspections):
            for item in inspections:
                if pending_commit(item):
                    await self._runtime.recover_commits(item.run.run_id)
            inspections = await self._runtime.inspect_tree(execution.run_id)
            if not inspections:
                await self._repository.settle_execution(execution.id, ExecutionOutcome.NEEDS_ATTENTION, None, "commit_recovery", "运行提交意图补偿后仍缺少事实", now, True)
                return False
            root = inspections[0]
        if any(pending_commit(item) for item in inspections):
            if any(item.has_driver or item.active_operation_count for item in inspections):
                return False
            await self._repository.settle_execution(execution.id, ExecutionOutcome.NEEDS_ATTENTION, None, "commit_pending", "运行提交事实无法完成补偿", now, True)
            return False
        current = await self._repository.load_execution_record(execution.id)
        if current is None:
            raise ValueError("后台执行记录在恢复期间消失")
        current = await self._sync_wait(current, inspections, now)
        active = current.id in self._service.drivers or any(item.has_driver or item.active_operation_count for item in inspections)
        request = await self._repository.active_control(current.id)
        if request is not None and request.receipt.status == "claimed":
            request = await self._recover_claim(request, inspections)
        if root.run.state.is_ended():
            if active:
                return False
            _artifacts, artifacts_unavailable = await self._artifacts.reconcile(current, inspections)
            if artifacts_unavailable:
                await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION, None,
                    "artifact_unavailable", "产物文件缺失或内容已变化，未重写文件", now, True)
                return False
            if any(not item.run.state.is_ended() for item in inspections[1:]):
                blocked = tree_blocked(inspections)
                await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION if blocked else ExecutionOutcome.INTERRUPTED,
                    None, "child_run_unfinished", "委派子运行在宿主恢复后仍未终态", now, blocked)
                return False
            if root.run.state.mode.outcome is RunOutcome.COMPLETED:
                await self._settle_completed(current, root, now, self._tree_blocked(inspections))
            elif root.run.state.mode.outcome is RunOutcome.CANCELLED:
                blocked = self._tree_blocked(inspections)
                outcome = (ExecutionOutcome.NEEDS_ATTENTION if blocked else
                           ExecutionOutcome.EXPIRED if current.stop_reason is StopReason.EXPIRED else
                           ExecutionOutcome.FAILED if current.stop_reason is StopReason.TIMEOUT else
                           ExecutionOutcome.INTERRUPTED if current.stop_reason is StopReason.HOST_SHUTDOWN else
                           ExecutionOutcome.CANCELLED)
                error_code = "execution_timeout" if current.stop_reason is StopReason.TIMEOUT else outcome.value
                message = "执行超过时限" if current.stop_reason is StopReason.TIMEOUT else "运行已取消"
                await self._repository.settle_execution(current.id, outcome, None, error_code, message, now, blocked)
            else:
                blocked = self._tree_blocked(inspections)
                error_code = "execution_timeout" if current.stop_reason is StopReason.TIMEOUT else root.run.error.code.value if root.run.error else "runtime_failed"
                error_message = "执行超过时限" if current.stop_reason is StopReason.TIMEOUT else root.run.error.message if root.run.error else "运行未能完成"
                await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION if blocked else ExecutionOutcome.FAILED, None,
                                   error_code, error_message, now, blocked)
            return False
        if current.cancel_requested_at is not None or root.cancellation is not None:
            if root.cancellation is not None and not active and tree_blocked(inspections):
                await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION, None,
                    "uncertain_effect", "取消后操作效果或清理状态仍未核清", now, True)
                return False
            if root.cancellation is None:
                origin = {
                    StopReason.EXPIRED: CancellationOrigin.EXPIRATION,
                    StopReason.TIMEOUT: CancellationOrigin.RUNTIME_TIMEOUT,
                    StopReason.HOST_SHUTDOWN: CancellationOrigin.HOST_SHUTDOWN,
                    StopReason.USER: CancellationOrigin.USER,
                    None: CancellationOrigin.USER,
                }[current.stop_reason]
                if current.stop_reason == StopReason.USER and await asyncio.to_thread(
                        self._service.handoff.awaiting_confirmation, current.job_id):
                    return False
                try:
                    await self._runtime.cancel(execution.run_id, "后台任务已请求停止", origin)
                except (OSError, RuntimeError, LookupError, ValueError) as error:
                    if not await asyncio.to_thread(self._service.handoff.failed_stop, current.job_id,
                                                   current.run_id, type(error).__name__):
                        raise
                    logger.exception("接管停止未确认，执行 %s", current.id)
            return False
        if await self._cancel_if_due(current, now):
            return False
        if active:
            return False
        if tree_blocked(inspections):
            await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION, None,
                "uncertain_effect", "操作效果或清理状态仍未核清，已停止重发", now, True)
            return False
        _artifacts, artifacts_unavailable = await self._artifacts.reconcile(current, inspections)
        if artifacts_unavailable:
            await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION, None,
                "artifact_unavailable", "产物文件缺失或内容已变化，未重写文件", now, True)
            return False
        if isinstance(root.run.state.mode, Created) and not any(event.event_type is RunEventType.RUN_STARTED for event in root.events):
            if current.state is ExecutionState.PREPARING:
                if not allow_start:
                    return False
                if current.request_json is None:
                    await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION, None,
                        "request_missing", "运行没有可核验的冻结请求", now, True)
                    return False
                request = self._load_request(current)
                try:
                    prepared_run_id = await self._runtime.prepare(request)
                except SessionBusyError:
                    await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION, None,
                        "runtime_scope_busy", "后台运行归属与既有 Runtime 运行冲突", now, True)
                    return False
                except ValueError as error:
                    if type(error) is not ValueError:
                        raise
                    await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION, None,
                        "prepared_request_mismatch", "准备请求与 Runtime 检查点不一致", now, True)
                    return False
                if prepared_run_id != current.run_id:
                    raise ValueError("Runtime prepare 返回的运行标识与冻结执行不一致")
                started_at = datetime.now(UTC)
                await self._repository.mark_execution_dispatched(
                    current.id, started_at, started_at + timedelta(seconds=self._max_run_seconds),
                )
                self._runtime.schedule_prepared(current.run_id)
                return True
            if root.run.profile and any(m.message_id == root.run.input_message_id for m in root.messages) and not root.ledger:
                await self._runtime.abandon_without_side_effects(current.run_id)
            await self._repository.settle_execution(current.id, ExecutionOutcome.INTERRUPTED, None,
                "dispatched_without_start", "已派发运行缺少启动证据，恢复时不会重新启动", now, self._tree_blocked(inspections))
            return False
        state = await self._runtime.control_state(current, inspections)
        # 审批预检和运行树读取可能跨过截止点，过期要走取消路径，不能误报恢复证据缺失。
        now = datetime.now(UTC)
        if await self._cancel_if_due(current, now):
            return False
        target = state.control
        if request is not None and (target is None or (
            request.action, request.run_id, request.approval_id, request.target_version
        ) != (target.action, target.run_id, target.approval_id, target.target_version)):
            await self._repository.update_control(request, "stale", state.reason or "控制目标已变化")
            request = None
        if state.invalid_approval is not None:
            await self._runtime.invalidate(state.invalid_approval, state.reason)
            return False
        if target is not None and target.action == "approval":
            await self._repository.record_execution_attention(
                current.id, "后台执行等待审批", target.summary, now, event_key=f"approval:{target.approval_id}",
            )
            if request is None:
                return False
        if target is None:
            await self._repository.settle_execution(current.id, ExecutionOutcome.INTERRUPTED, None,
                "recovery_evidence_missing", state.reason or "缺少安全恢复依据", now, False)
            return False
        if not allow_start or self._stopping:
            return False
        if request is not None and request.receipt.status == "pending":
            if not await self._repository.update_control(request, "claimed"):
                return False
            request = replace(request, receipt=replace(request.receipt, status="claimed"))
        if state.progress is not None:
            first = await self._repository.mark_auto_resume(current.id, state.progress)
            if not first and request is None:
                return False
        task = asyncio.create_task(self._drive(current, state, request))
        self._service.drivers[current.id] = task
        task.add_done_callback(lambda completed: self._driver_done(current.id, completed))
        return True

    async def _cancel_if_due(self, current: BackgroundExecution, now: datetime) -> bool:
        deadline = deadline_for(current, current.approval_wait_started_at)
        if deadline is None or now < deadline:
            return False
        reason = StopReason.EXPIRED if current.effective_deadline == deadline else StopReason.TIMEOUT
        await self._repository.request_execution_cancel(current.id, reason, now)
        origin = CancellationOrigin.EXPIRATION if reason is StopReason.EXPIRED else CancellationOrigin.RUNTIME_TIMEOUT
        await self._runtime.cancel(current.run_id, reason.value, origin)
        return True

    async def _tree_active(self, run_id: str) -> bool:
        return any(item.has_driver or item.active_operation_count for item in await self._runtime.inspect_tree(run_id))

    _tree_blocked = staticmethod(tree_blocked)

    async def _sync_wait(self, current: BackgroundExecution, tree: tuple[RunInspection, ...], now: datetime) -> BackgroundExecution:
        """等待区间按运行事实计时，关机时间只在未裁定期间计入。"""
        started = wait_start(tree)
        if current.approval_wait_started_at is not None and current.approval_wait_started_at != started:
            resolved = min((
                datetime.fromisoformat(event.occurred_at) for item in tree for event in item.events
                if event.event_type is RunEventType.APPROVAL_RESOLVED
                and datetime.fromisoformat(event.occurred_at) >= current.approval_wait_started_at
            ), default=now)
            current = await self._repository.set_wait(current.id, None, resolved)
        if started is not None and current.approval_wait_started_at is None:
            current = await self._repository.set_wait(current.id, started, now)
        return current

    async def _recover_claim(self, request: ControlRequest, tree: tuple[RunInspection, ...]) -> ControlRequest | None:
        """跨存储崩溃时先查内核已落账的决定，不重新提交相反决定。"""
        item = next((item for item in tree if item.run.run_id == request.run_id), None)
        if item is None:
            await self._repository.update_control(request, "stale", "原运行已不存在")
            return None
        if request.action == "approval":
            call = next((call for call in item.ledger.calls if call.approval_id == request.approval_id), None) if item.ledger else None
            if call is not None and call.approval_decision is not None:
                if call.approval_decision is request.approved:
                    await self._repository.update_control(request, "applied")
                else:
                    await self._repository.update_control(request, "stale", "原审批已有其他决定")
                return None
        elif any(
            event.event_type is RunEventType.RUN_RESUMED and datetime.fromisoformat(event.occurred_at) >= request.created_at
            for event in item.events
        ):
            await self._repository.update_control(request, "applied")
            return None
        return request

    async def _drive(self, execution: BackgroundExecution, state: ControlState, request: ControlRequest | None) -> None:
        """不持有安排锁等待模型。失败时优先根据已写入的决定补回执。"""
        async with self._service.job_lock(execution.job_id):
            current = await self._repository.load_execution_record(execution.id)
            if (self._stopping or current.state is not ExecutionState.DISPATCHED
                    or current.cancel_requested_at is not None or (state.control and state.control.expires_at
                    and datetime.now(UTC) >= state.control.expires_at)):
                if request is not None:
                    await self._repository.update_control(request, "stale", "控制已到期或执行正在停止")
                return
        error = None
        try:
            result = await self._runtime.drive(state, request.approved if request else None)
        except (ValueError, LookupError, OSError, RuntimeError) as exc:
            error = exc
            logger.exception("后台控制驱动失败，执行 %s", execution.id)
        if request is None:
            return
        async with self._service.job_lock(execution.job_id):
            tree = await self._runtime.inspect_tree(execution.run_id)
            if await self._recover_claim(request, tree) is None:
                return
            if any(pending_commit(item) for item in tree):
                return
            if isinstance(error, (ValueError, LookupError)):
                await self._repository.update_control(request, "stale", "原控制目标已变化，请刷新执行详情")
            elif error is not None:
                await self._repository.update_control(request, "failed", "运行驱动失败，请检查执行详情")
            elif request.action == "approval":
                await self._repository.update_control(request, "stale", "原审批没有生效")
            elif result.control_status == "cancelling" or (result.error and result.error.code is RunErrorCode.INVALID_STATE):
                await self._repository.update_control(request, "stale", "原运行已停止或状态已变化")
            elif result.error and result.error.code in {RunErrorCode.PERSISTENCE_FAILURE, RunErrorCode.SESSION_BUSY}:
                await self._repository.update_control(request, "failed", "本次恢复未成功，请检查执行详情")
            else:
                await self._repository.update_control(request, "applied")

    def _driver_done(self, execution_id: str, task: asyncio.Task[None]) -> None:
        self._service.drivers.pop(execution_id)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("后台控制回执处理失败，执行 %s", execution_id, exc_info=error)

    async def _review_block(self, execution: BackgroundExecution, now: datetime) -> None:
        """仅本地事实已核清的原阻塞可以解除，结算结果保持不变。"""
        if execution.id in self._service.drivers:
            return
        tree = await self._runtime.inspect_tree(execution.run_id)
        if not tree or any(item.has_driver or item.active_operation_count for item in tree):
            return
        for item in tree:
            if pending_commit(item):
                await self._runtime.recover_commits(item.run.run_id)
        if any(pending_commit(item) for item in tree):
            tree = await self._runtime.inspect_tree(execution.run_id)
        if not tree or tree_blocked(tree) or any(
            pending_commit(item) or item.has_driver or item.active_operation_count
            or (item.cancellation and item.cancellation.phase.value != "settled")
            for item in tree
        ):
            return
        calls = [call for item in tree if item.ledger for call in item.ledger.calls]
        finished = {item.run.run_id for item in tree if item.run.state.is_ended()}
        if not calls or any(not call.is_settled and not (
            call.state is ToolCallState.WAITING_CHILD and call.child_run_id in finished
        ) for call in calls):
            return
        if execution.error_code == "artifact_unavailable":
            _, unavailable = await self._artifacts.reconcile(execution, tree)
            if unavailable:
                return
        await self._repository.clear_block(execution.job_id, execution.id, now)

    async def stop(self) -> frozenset[str]:
        """停止领取后，只保留无驱动、无未决写入的安全停驻树。"""
        self._stopping = True
        parked = set()
        async with self._tick_lock:
            for execution in await self._repository.list_unsettled_executions():
                if execution.state not in {ExecutionState.PREPARING, ExecutionState.DISPATCHED}:
                    continue
                async with self._service.job_lock(execution.job_id):
                    current = await self._repository.load_execution_record(execution.id)
                    tree = await self._runtime.inspect_tree(current.run_id)
                    parkable = False
                    if (tree and current.id not in self._service.drivers and current.cancel_requested_at is None
                            and not any(item.has_driver or item.pending_operation_count or item.cancellation
                                        or pending_commit(item) for item in tree) and not tree_blocked(tree)
                            and not any(call.state is ToolCallState.STARTED for item in tree if item.ledger
                                        for call in item.ledger.calls)):
                        current = await self._sync_wait(current, tree, datetime.now(UTC))
                        state = await self._runtime.control_state(current, tree)
                        if all(item.run.state.is_ended() for item in tree):
                            continue
                        parkable = bool(state.control or state.completed_child or state.invalid_approval)
                    now = datetime.now(UTC)
                    deadline = deadline_for(current, wait_start(tree))
                    if deadline is not None and now >= deadline:
                        reason = StopReason.EXPIRED if current.effective_deadline == deadline else StopReason.TIMEOUT
                    elif parkable:
                        parked.update(item.run.run_id for item in tree if not item.run.state.is_ended())
                        continue
                    else:
                        reason = StopReason.HOST_SHUTDOWN
                    await self._repository.request_execution_cancel(execution.id, reason, now)
        self.parked_run_ids = frozenset(parked)
        return self.parked_run_ids

    async def wait_drivers(self) -> None:
        tasks = tuple(self._service.drivers.values())
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=5.0)
            if pending:
                logger.error("宿主关闭时仍有 %d 个后台控制驱动未退出", len(pending))

    async def _recover_preparing(self, execution: BackgroundExecution, now: datetime, *, allow_start: bool) -> bool:
        run = await self._runtime.find_run(execution.run_id)
        if run is None:
            if execution.cancel_requested_at is not None or (execution.effective_deadline is not None and now >= execution.effective_deadline):
                reason = execution.stop_reason or StopReason.EXPIRED
                outcome = {StopReason.USER: ExecutionOutcome.CANCELLED, StopReason.EXPIRED: ExecutionOutcome.EXPIRED,
                           StopReason.TIMEOUT: ExecutionOutcome.FAILED, StopReason.HOST_SHUTDOWN: ExecutionOutcome.INTERRUPTED}[reason]
                await self._repository.settle_execution(execution.id, outcome, None,
                    "execution_timeout" if reason is StopReason.TIMEOUT else outcome.value, "准备阶段已停止", now, False)
                return False
            if not allow_start:
                return False
            if execution.job_snapshot is None:
                await self._repository.settle_execution(execution.id, ExecutionOutcome.NEEDS_ATTENTION, None,
                    "snapshot_missing", "准备阶段缺少任务快照", now, True)
                return False
            if execution.request_json is None:
                latest_failure = await self._repository.latest_failure_execution(execution.job_id, execution.context_epoch)
                previous = await self._repository.load_execution_record(execution.previous_execution_id) if execution.previous_execution_id else None
                artifact_ids = [ref.value for ref in execution.job_snapshot.job.input_refs if ref.kind.value == "artifact"]
                if previous is not None and previous.result is not None:
                    artifact_ids.extend(previous.result.artifact_ids)
                artifact_locations: list[tuple[str, str, str]] = []
                artifact_unavailable = False
                for artifact_id in dict.fromkeys(artifact_ids):
                    artifact = await self._repository.get_artifact(artifact_id)
                    if artifact is None:
                        artifact_unavailable = True
                        break
                    source_execution = await self._repository.load_execution_record(artifact.execution_id)
                    if source_execution is None:
                        raise RuntimeError("后台产物索引引用了不存在的执行")
                    try:
                        root = self._artifacts.artifact_root_for(source_execution)
                        path = root / Path(*artifact.relative_path.split("/"))
                        if not path.is_relative_to(root) or path.resolve() != path:
                            artifact_unavailable = True
                            break
                        contents = await asyncio.to_thread(path.read_bytes)
                    except (OSError, ValueError):
                        artifact_unavailable = True
                        break
                    if len(contents) != artifact.size_bytes or hashlib.sha256(contents).hexdigest() != artifact.sha256:
                        artifact_unavailable = True
                        break
                    artifact_locations.append((artifact.id, artifact.execution_id, str(path)))
                if artifact_unavailable:
                    await self._repository.settle_execution(execution.id, ExecutionOutcome.FAILED, None,
                        "artifact_unavailable", "后台输入产物不存在或内容已变化", now, False)
                    return False
                try:
                    prepared = await asyncio.to_thread(self._service.handoff.prepare_input, execution)
                    request = self._runtime.build_request(
                        prepared, latest_failure, previous.result if previous else None, tuple(artifact_locations),
                    )
                except BackgroundAccessDenied:
                    await self._repository.settle_execution(execution.id, ExecutionOutcome.FAILED, None,
                        "source_revoked", "原依据已失效，未启动执行", now, False)
                    return False
                except (TypeError, ValueError) as error:
                    if type(error) not in {TypeError, ValueError}:
                        raise
                    await self._repository.settle_execution(execution.id, ExecutionOutcome.FAILED, None,
                        "invalid_request", "后台任务输入或身份配置无效", now, False)
                    return False
                request_json = json.dumps(request.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                request_hash = hashlib.sha256(request_json.encode("utf-8")).hexdigest()
                execution = await self._repository.save_execution_request(execution.id, request_json, request_hash)
            request = self._load_request(execution)
            try:
                run_id = await self._runtime.prepare(request)
            except SessionBusyError:
                await self._repository.settle_execution(execution.id, ExecutionOutcome.NEEDS_ATTENTION, None,
                    "runtime_scope_busy", "后台运行归属与既有 Runtime 运行冲突", now, True)
                return False
            except ValueError as error:
                if type(error) is not ValueError:
                    raise
                if await self._runtime.find_run(execution.run_id) is not None:
                    raise
                await self._repository.settle_execution(execution.id, ExecutionOutcome.FAILED, None,
                    "invalid_request", "后台任务输入或身份配置无效", now, False)
                return False
            if run_id != execution.run_id:
                raise ValueError("Runtime prepare 返回的运行标识与冻结执行不一致")
            started = datetime.now(UTC)
            await self._repository.mark_execution_dispatched(
                execution.id, started, started + timedelta(seconds=self._max_run_seconds),
            )
            self._runtime.schedule_prepared(execution.run_id)
            return True

        return await self._reconcile(replace(execution, state=ExecutionState.DISPATCHED), now, allow_start=allow_start)

    @staticmethod
    def _load_request(execution: BackgroundExecution) -> RunRequest:
        from ..runtime.application.dto import run_request_from_dict

        if execution.request_json is None:
            raise ValueError("后台执行没有冻结请求")
        request = run_request_from_dict(json.loads(execution.request_json))
        if hashlib.sha256(execution.request_json.encode("utf-8")).hexdigest() != execution.request_hash:
            raise ValueError("后台执行冻结请求 hash 不匹配")
        return request

    async def _settle_completed(self, execution: BackgroundExecution, inspection: RunInspection, now: datetime, blocked: bool) -> None:
        failure = ExecutionOutcome.NEEDS_ATTENTION if blocked else ExecutionOutcome.FAILED
        final = next((message for message in inspection.messages if message.message_id == inspection.run.final_message_id), None)
        if final is None:
            await self._repository.settle_execution(execution.id, failure, None, "final_message_missing", "运行缺少最终结果消息", now, blocked)
            return
        try:
            envelope = self._runtime.parse_result(final.content)
        except (ValueError, TypeError, ValidationError):
            await self._repository.settle_execution(execution.id, failure, None, "invalid_result", "最终结果不符合后台结果格式", now, blocked)
            return
        if len(set(envelope.artifact_ids)) != len(envelope.artifact_ids):
            await self._repository.settle_execution(execution.id, failure, None, "invalid_result", "最终结果包含重复产物引用", now, blocked)
            return
        for artifact_id in envelope.artifact_ids:
            if not await self._repository.artifact_exists_for_execution(execution.id, artifact_id):
                await self._repository.settle_execution(execution.id, failure, None, "invalid_artifact", "最终结果引用了未登记产物", now, blocked)
                return
        outcome = (ExecutionOutcome.NEEDS_ATTENTION if blocked else
                   {"completed": ExecutionOutcome.COMPLETED, "partial": ExecutionOutcome.PARTIAL,
                    "blocked": ExecutionOutcome.NEEDS_ATTENTION}[envelope.completion.value])
        await self._repository.settle_execution(execution.id, outcome, envelope, None, None, now, blocked)
