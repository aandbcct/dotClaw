"""后台任务扫描、执行提交与结果交付。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError
from ..runtime.domain.cancellation import CancellationOrigin
from ..runtime.domain.events import RunEventType
from ..runtime.domain.facts import AgentRun
from ..runtime.domain.state import Created, RunOutcome, Suspended, SuspendReason
from ..runtime.domain.tool_recovery import ToolCallState
from ..runtime.application.dto import RunRequest
from ..runtime.application.run_coordinator import SessionBusyError
from .models import (
    BackgroundExecution,
    ExecutionOutcome,
    ExecutionState,
    StopReason,
)
from .repository import BackgroundRepository
from .runtime_adapter import BackgroundRuntimeAdapter, RunInspection
from .service import BackgroundService
from .artifacts import BackgroundArtifactService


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

            unsettled = await self._repository.list_unsettled_executions()
            for execution in unsettled:
                if execution.state is not ExecutionState.DISPATCHED:
                    continue
                async with self._service.job_lock(execution.job_id):
                    await self._reconcile(execution, now)

            active_roots = 0
            for execution in await self._repository.list_unsettled_executions():
                if execution.state in {ExecutionState.PREPARING, ExecutionState.DISPATCHED} and await self._tree_active(execution.run_id):
                    active_roots += 1
            for execution in await self._repository.list_unsettled_executions():
                if execution.state is not ExecutionState.PREPARING:
                    continue
                async with self._service.job_lock(execution.job_id):
                    started = await self._reconcile(
                        execution, now, allow_start=self._enabled and active_roots < self._max_concurrent,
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
        inspections = await self._inspect_tree(execution.run_id)
        if not inspections:
            await self._repository.settle_execution(execution.id, ExecutionOutcome.INTERRUPTED, None, "run_missing", "已派发运行缺少 Runtime 记录", now, True)
            return False
        root = inspections[0]
        if any(item.pending_success or item.pending_cancel
               or (item.ledger is not None and item.ledger.pending_projection is not None)
               for item in inspections):
            for item in inspections:
                if (item.pending_success or item.pending_cancel
                        or (item.ledger is not None and item.ledger.pending_projection is not None)):
                    await self._runtime.recover_commits(item.run.run_id)
            inspections = await self._inspect_tree(execution.run_id)
            if not inspections:
                await self._repository.settle_execution(execution.id, ExecutionOutcome.NEEDS_ATTENTION, None, "commit_recovery", "运行提交意图补偿后仍缺少事实", now, True)
                return False
            root = inspections[0]
        if any(item.pending_success or item.pending_cancel
               or (item.ledger is not None and item.ledger.pending_projection is not None)
               for item in inspections):
            if any(item.has_driver or item.active_operation_count for item in inspections):
                return False
            await self._repository.settle_execution(execution.id, ExecutionOutcome.NEEDS_ATTENTION, None, "commit_pending", "运行提交事实无法完成补偿", now, True)
            return False
        current = await self._repository.load_execution_record(execution.id)
        if current is None:
            raise ValueError("后台执行记录在恢复期间消失")
        if root.run.state.is_ended():
            if any(item.has_driver or item.active_operation_count for item in inspections):
                return False
            _artifacts, artifacts_unavailable = await self._artifacts.reconcile(current, inspections)
            if artifacts_unavailable:
                await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION, None,
                    "artifact_unavailable", "产物文件缺失或内容已变化，未重写文件", now, True)
                return False
            if any(not item.run.state.is_ended() for item in inspections[1:]):
                await self._repository.settle_execution(current.id, ExecutionOutcome.INTERRUPTED, None, "child_run_unfinished", "委派子运行在宿主恢复后仍未终态", now, True)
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
        if current.cancel_requested_at is not None:
            if root.cancellation is None:
                origin = {
                    StopReason.EXPIRED: CancellationOrigin.EXPIRATION,
                    StopReason.TIMEOUT: CancellationOrigin.RUNTIME_TIMEOUT,
                    StopReason.HOST_SHUTDOWN: CancellationOrigin.HOST_SHUTDOWN,
                    StopReason.USER: CancellationOrigin.USER,
                    None: CancellationOrigin.USER,
                }[current.stop_reason]
                await self._runtime.cancel(execution.run_id, "后台任务已请求停止", origin)
            return False
        deadline = min((item for item in (current.effective_deadline, current.timeout_at) if item is not None), default=None)
        if deadline is not None and now >= deadline and not root.run.state.is_ended():
            reason = StopReason.EXPIRED if current.effective_deadline is not None and current.effective_deadline == deadline else StopReason.TIMEOUT
            await self._repository.request_execution_cancel(current.id, reason, now)
            origin = CancellationOrigin.EXPIRATION if reason is StopReason.EXPIRED else CancellationOrigin.RUNTIME_TIMEOUT
            await self._runtime.cancel(current.run_id, reason.value, origin)
            return False
        if self._waiting_approval(root.run):
            await self._repository.record_execution_attention(current.id, "后台执行等待审批", "该运行正在等待工具审批。", now)
            return False
        if any(item.has_driver or item.active_operation_count for item in inspections):
            return False
        _artifacts, artifacts_unavailable = await self._artifacts.reconcile(current, inspections)
        if artifacts_unavailable:
            await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION, None,
                "artifact_unavailable", "产物文件缺失或内容已变化，未重写文件", now, True)
            return False
        if isinstance(root.run.state.mode, Suspended) or any(not item.run.state.is_ended() for item in inspections[1:]):
            await self._repository.settle_execution(current.id, ExecutionOutcome.INTERRUPTED, None, "delegation_unfinished", "委派树在宿主恢复后未完成", now, True)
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
            if not self._tree_blocked(inspections) and (root.ledger is None or not root.ledger.calls):
                await self._runtime.abandon_without_side_effects(current.run_id)
            await self._repository.settle_execution(current.id, ExecutionOutcome.INTERRUPTED, None,
                "dispatched_without_start", "已派发运行缺少启动证据，恢复时不会重新启动", now, self._tree_blocked(inspections))
            return False
        blocked = self._tree_blocked(inspections)
        if not blocked and len(inspections) == 1 and (root.ledger is None or not root.ledger.calls):
            await self._runtime.abandon_without_side_effects(current.run_id)
        await self._repository.settle_execution(current.id, ExecutionOutcome.NEEDS_ATTENTION if blocked else ExecutionOutcome.INTERRUPTED,
                           None, "driver_missing", "运行已无活动驱动，本期不会自动续跑，请检查运行日志", now, blocked)
        return False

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
                    request = self._runtime.build_request(
                        execution, latest_failure, previous.result if previous else None, tuple(artifact_locations),
                    )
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
        final = next((message for message in inspection.messages if message.message_id == inspection.run.final_message_id), None)
        if final is None:
            await self._repository.settle_execution(execution.id, ExecutionOutcome.FAILED, None, "final_message_missing", "运行缺少最终结果消息", now, blocked)
            return
        try:
            envelope = self._runtime.parse_result(final.content)
        except (ValueError, TypeError, ValidationError):
            await self._repository.settle_execution(execution.id, ExecutionOutcome.FAILED, None, "invalid_result", "最终结果不符合后台结果格式", now, blocked)
            return
        if len(set(envelope.artifact_ids)) != len(envelope.artifact_ids):
            await self._repository.settle_execution(execution.id, ExecutionOutcome.FAILED, None, "invalid_result", "最终结果包含重复产物引用", now, blocked)
            return
        for artifact_id in envelope.artifact_ids:
            if not await self._repository.artifact_exists_for_execution(execution.id, artifact_id):
                await self._repository.settle_execution(execution.id, ExecutionOutcome.FAILED, None, "invalid_artifact", "最终结果引用了未登记产物", now, blocked)
                return
        outcome = (ExecutionOutcome.NEEDS_ATTENTION if blocked else
                   {"completed": ExecutionOutcome.COMPLETED, "partial": ExecutionOutcome.PARTIAL,
                    "blocked": ExecutionOutcome.NEEDS_ATTENTION}[envelope.completion.value])
        await self._repository.settle_execution(execution.id, outcome, envelope, None, None, now, blocked)

    async def _inspect_tree(self, root_run_id: str) -> tuple[RunInspection, ...]:
        root = await self._runtime.inspect(root_run_id)
        if root is None:
            return ()
        found: list[RunInspection] = [root]
        pending = [root_run_id]
        while pending:
            parent_id = pending.pop()
            for child in await self._runtime.children(parent_id):
                inspection = await self._runtime.inspect(child.run_id)
                if inspection is not None:
                    found.append(inspection)
                    pending.append(child.run_id)
        return tuple(found)

    async def _tree_active(self, run_id: str) -> bool:
        inspections = await self._inspect_tree(run_id)
        return any(item.has_driver or item.active_operation_count for item in inspections)

    @staticmethod
    def _tree_blocked(inspections: tuple[RunInspection, ...]) -> bool:
        return any(
            item.pending_operation_count
            or (item.cancellation is not None and (item.cancellation.pending_operation_ids or item.cancellation.pending_child_run_ids))
            or (item.ledger is not None and any(call.state is ToolCallState.UNCERTAIN for call in item.ledger.calls))
            or (item.ledger is not None and any(call.state in {ToolCallState.STARTED, ToolCallState.WAITING_CHILD} for call in item.ledger.calls))
            or (item.cancellation is not None and item.cancellation.phase.value == "blocked")
            for item in inspections
        )

    @staticmethod
    def _waiting_approval(run: AgentRun) -> bool:
        return isinstance(run.state.mode, Suspended) and run.state.mode.reason is SuspendReason.APPROVAL

    async def stop(self) -> None:
        self._stopping = True
        now = datetime.now(UTC)
        for execution in await self._repository.list_unsettled_executions():
            if execution.state not in {ExecutionState.PREPARING, ExecutionState.DISPATCHED}:
                continue
            async with self._service.job_lock(execution.job_id):
                await self._repository.request_execution_cancel(execution.id, StopReason.HOST_SHUTDOWN, now)
