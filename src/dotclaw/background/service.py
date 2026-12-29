"""后台任务业务规则与入口共用服务。"""

from __future__ import annotations

import hashlib
import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from ..runtime.domain.scope import WorkFrozen
from ..scheduler.calendar_rules import next_after, validate_schedule
from .models import BackgroundJob, BackgroundNotFound, BackgroundInvalidTransition, JobLifecycle, Continuity, NotificationMode, InputRefKind, InputRef, SourceRef, JobQuery, JobReceipt, JobDetail, JobPage, ExecutionSummary, ExecutionDetail, ExecutionPage, CancelExecutionReceipt, schedule_from_dict, schedule_to_dict
from .schemas import LinkExecutionInput, LinkExecutionReceipt, CreateJobInput, UpdateJobInput, InputRefInput
from .repository import BackgroundRepository
from .models import BackgroundConflict, ControlReceipt, ControlRequest, ExecutionState, SourceEntry
from .work_links import BackgroundAccessDenied
from .handoff import HandoffInput, WorkHandoff

if TYPE_CHECKING:
    from .runtime_adapter import BackgroundRuntimeAdapter


class BackgroundService:
    def __init__(self, repository: BackgroundRepository, *, workspace_root: Path | None = None, enabled: bool = True):
        self._repository = repository
        self.handoff = WorkHandoff(repository)
        self._workspace_root = workspace_root.resolve() if workspace_root is not None else None
        self._enabled = enabled
        self._job_locks: dict[str, asyncio.Lock] = {}
        self._runtime: BackgroundRuntimeAdapter | None = None
        self.drivers: dict[str, asyncio.Task[None]] = {}

    async def execution_scope(self, scope):
        if not scope.context_id.startswith("delegation:"):
            return scope
        # 子运行保留独立上下文。只从持久父子关系回到原执行，不能按当前活跃工作推断代次。
        child = await self._runtime.find_run(scope.context_id.removeprefix("delegation:"))
        if not child or child.scope != scope or not child.root_run_id:
            raise WorkFrozen("子运行缺少原执行关联")
        root = await self._runtime.find_run(child.root_run_id)
        if not root or root.scope.kind != scope.kind or root.scope.owner_id != scope.owner_id:
            raise WorkFrozen("子运行与后台工作不匹配")
        return root.scope

    @asynccontextmanager
    async def release_guard(self, scope):
        scope = await self.execution_scope(scope)
        async with self.job_lock(scope.owner_id):
            if not await asyncio.to_thread(self.handoff.permitted, scope):
                raise WorkFrozen("后台工作已冻结或执行代次已失效")
            yield

    async def control_work(self, command: HandoffInput, run_id: str | None = None):
        if not self._enabled and command.kind == "job" and command.action == "return":
            raise BackgroundInvalidTransition("后台任务功能已关闭")
        async with self.job_lock(command.target):
            grants = self._runtime.current_grants() if self._runtime and command.action == "return" and command.kind == "job" else None
            return await asyncio.to_thread(self.handoff.apply, command, run_id, grants)

    def bind_runtime(self, runtime: BackgroundRuntimeAdapter) -> None:
        self._runtime = runtime

    def job_lock(self, job_id: str) -> asyncio.Lock:
        return self._job_locks.setdefault(job_id, asyncio.Lock())

    def _normalize_refs(self, refs: list[InputRefInput]) -> tuple[InputRef, ...]:
        normalized = []
        for item in refs:
            value = item.value
            if item.kind == "file":
                if self._workspace_root is None:
                    raise ValueError("当前入口没有可验证的工作区")
                path = Path(value).expanduser()
                if not path.is_absolute():
                    path = self._workspace_root / path
                path = path.resolve()
                if not path.is_relative_to(self._workspace_root):
                    raise ValueError("文件资料必须位于已授权工作区")
                value = str(path)
            normalized.append(InputRef(InputRefKind(item.kind), value, item.label))
        return tuple(normalized)

    async def _validate_artifact_refs(self, refs: list[InputRefInput]) -> None:
        for item in refs:
            if item.kind == "artifact" and not await self._repository.artifact_exists(item.value):
                raise ValueError(f"找不到已登记产物：{item.value}")

    @staticmethod
    def _canonical_hash(action: str, target: str | None, expected_version: int | None, body: dict) -> str:
        encoded = json.dumps({"action": action, "target": target, "expected_version": expected_version, "body": body}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    async def create_job(self, command: CreateJobInput, source: SourceRef, operation_key: str, *,
                         actor: str | None = None) -> JobReceipt:
        if not self._enabled:
            raise BackgroundInvalidTransition("后台任务功能已关闭")
        body = command.model_dump(mode="json")
        # 仅剔除新增空字段，旧任务的其他空值仍参与原摘要。
        for key in ("attention_ids", "origin_check_id", "part"):
            if not body[key]:
                del body[key]
        if source.entry == SourceEntry.ASSISTANT:
            if not command.part or not command.part.strip():
                raise BackgroundAccessDenied("助理委托须注明本轮分项原话")
            operation_key = f"assistant-job:{source.run_id}:{command.part}"
        links = command if command.attention_ids or command.origin_check_id or command.part else None
        if links and source.entry == SourceEntry.WEB:
            raise BackgroundAccessDenied("网页创建不接受工作关联")
        digest = self._canonical_hash("create", None, None, body)
        replay = await self._repository.replay_operation(operation_key, "create", digest, links=links, actor=actor)
        if replay is not None:
            assert isinstance(replay, JobReceipt)
            return replay
        now = datetime.now(UTC)
        schedule_data = command.schedule.model_dump(mode="json", exclude_none=True)
        validate_schedule(schedule_data)
        if schedule_data["kind"] == "at":
            at = datetime.fromisoformat(schedule_data["at"].replace("Z", "+00:00"))
            if at.astimezone(UTC) <= now:
                raise ValueError("at 必须晚于创建时刻；现在执行请显式使用 immediate")
        next_fire = now if schedule_data["kind"] == "immediate" else next_after(schedule_data, now)
        if next_fire is None:
            raise ValueError("安排没有可用的未来时点")
        valid_until = command.valid_until.astimezone(UTC) if command.valid_until else None
        if valid_until is not None and (valid_until <= now or valid_until <= next_fire):
            raise ValueError("valid_until 必须晚于创建时刻和首个计划时点")
        job = BackgroundJob(
            uuid4().hex, 1, now, now, command.title, command.objective, command.instructions,
            command.expected_output, tuple(command.constraints),
            self._normalize_refs(command.input_refs),
            source, command.task_id, schedule_from_dict(schedule_data), valid_until, command.occurrence_ttl_seconds,
            Continuity(command.continuity), 1, NotificationMode(command.notification_mode),
            JobLifecycle.ACTIVE, next_fire,
        )
        await self._validate_artifact_refs(command.input_refs)
        async with self.job_lock(job.id):
            stored, replay = await self._repository.create_job(job, operation_key, digest, links=links, actor=actor)
        return stored

    async def link_execution(self, command: LinkExecutionInput, operation_key: str, *, actor: str) -> LinkExecutionReceipt:
        if not self._enabled:
            raise BackgroundInvalidTransition("后台任务功能已关闭")
        digest = self._canonical_hash("link_execution", command.execution_id, None, command.model_dump(mode="json"))
        return await self._repository.link_execution(command, operation_key, digest, actor=actor)

    async def get_job(self, job_id: str) -> JobDetail:
        job = await self._load_job(job_id)
        page = await self._repository.list_executions(job_id, None, 1)
        latest = None
        if page.items:
            item = page.items[0]
            latest = ExecutionSummary(item.id, item.state, item.outcome, item.created_at)
        return JobDetail(job, latest, await self._repository.get_task_title(job.task_id))

    async def _load_job(self, job_id: str) -> BackgroundJob:
        job = await self._repository.get_job(job_id)
        if job is None:
            raise BackgroundNotFound(job_id)
        return job

    async def list_jobs(self, query: JobQuery) -> JobPage:
        return await self._repository.list_jobs(query)

    async def list_executions(self, job_id: str, before_id: str | None, limit: int) -> ExecutionPage:
        await self._load_job(job_id)
        return await self._repository.list_executions(job_id, before_id, limit)

    async def get_execution(self, execution_id: str, *, include_preview: bool = False) -> ExecutionDetail:
        execution = await self._repository.load_execution_record(execution_id)
        if execution is None:
            raise BackgroundNotFound(execution_id)
        async with self.job_lock(execution.job_id):
            return await self._detail(execution_id, include_preview)

    async def _detail(self, execution_id: str, include_preview: bool) -> ExecutionDetail:
        detail = await self._repository.get_execution(execution_id)
        if detail is None:
            raise BackgroundNotFound(execution_id)
        if detail.state is not ExecutionState.DISPATCHED:
            return replace(detail, control_reason=detail.error_message or (
                "执行已结束" if detail.state is ExecutionState.SETTLED else "等待派发"))
        if not self._enabled or self._runtime is None:
            return replace(detail, control_reason="后台控制未启用")
        if execution_id in self.drivers or (detail.last_control and detail.last_control.status in {"pending", "claimed"}):
            return replace(detail, control_reason="正在处理控制请求")
        execution = await self._repository.load_execution_record(execution_id)
        tree = await self._runtime.inspect_tree(execution.run_id)
        state = await self._runtime.control_state(execution, tree, include_preview=include_preview)
        reason = state.reason if include_preview or not state.invalid_approval else "原审批已失效，请查看执行详情"
        return replace(detail, controls=(state.control,) if state.control else (), control_reason=reason)

    async def request_approval(self, execution_id: str, approval_id: str, request_id: str,
                               approved: bool, target_version: str) -> ControlReceipt:
        return await self._request_control(execution_id, request_id, "approval", target_version, approval_id, approved)

    async def request_resume(self, execution_id: str, request_id: str, target_version: str) -> ControlReceipt:
        return await self._request_control(execution_id, request_id, "resume", target_version, None, None)

    async def _request_control(self, execution_id: str, request_id: str, action: str, target_version: str,
                               approval_id: str | None, approved: bool | None) -> ControlReceipt:
        payload_hash = self._canonical_hash(action, execution_id, None, {
            "approval_id": approval_id, "approved": approved, "target_version": target_version,
        })
        execution = await self._repository.load_execution_record(execution_id)
        if execution is None:
            raise BackgroundNotFound(execution_id)
        async with self.job_lock(execution.job_id):
            replay = await self._repository.replay_control(request_id, approval_id, payload_hash)
            if replay is not None:
                return replay
            detail = await self._detail(execution_id, False)
            target = next((item for item in detail.controls if (
                item.action, item.approval_id, item.target_version
            ) == (action, approval_id, target_version)), None)
            if target is None:
                if approval_id is not None and self._runtime is not None:
                    tree = await self._runtime.inspect_tree(execution.run_id)
                    if not any(call.approval_id == approval_id for item in tree if item.ledger for call in item.ledger.calls):
                        raise BackgroundNotFound(approval_id)
                raise BackgroundConflict(detail.control_reason or "控制目标或版本已变化，请刷新")
            return await self._repository.submit_control(ControlRequest(
                ControlReceipt(request_id, execution_id, "pending"), target.run_id, action, approval_id,
                target_version, approved, payload_hash, datetime.now(UTC),
            ))

    async def update_job(self, job_id: str, command: UpdateJobInput, expected_version: int, operation_key: str, *, consent_run: str | None = None) -> JobReceipt:
        if not self._enabled:
            raise BackgroundInvalidTransition("后台任务功能已关闭")
        digest = self._canonical_hash("update", job_id, expected_version, command.model_dump(mode="json", exclude_unset=True))
        replay = await self._repository.replay_operation(operation_key, "update", digest)
        if replay is not None:
            assert isinstance(replay, JobReceipt)
            return replay
        current = await self._load_job(job_id)
        if current.lifecycle is not JobLifecycle.ACTIVE or current.blocked_execution_id:
            raise BackgroundInvalidTransition("当前任务状态不允许修改")
        # 仅读取模型已验证字段，避免递归 dump 将嵌套模型变成字典。
        changes = {name: getattr(command, name) for name in command.model_fields_set}
        content_fields = {"objective", "instructions", "expected_output", "constraints", "input_refs", "continuity"}
        time_fields = {"schedule", "valid_until", "occurrence_ttl_seconds"}
        values = dict(changes)
        if "schedule" in values and values["schedule"] is not None:
            schedule_data = command.schedule.model_dump(mode="json", exclude_none=True)
            validate_schedule(schedule_data)
            values["schedule"] = schedule_from_dict(schedule_data)
        if "input_refs" in values and values["input_refs"] is not None:
            await self._validate_artifact_refs(command.input_refs)
            values["input_refs"] = self._normalize_refs(command.input_refs)
        if "constraints" in values and values["constraints"] is not None:
            values["constraints"] = tuple(values["constraints"])
        if values.get("continuity") is not None:
            values["continuity"] = Continuity(values["continuity"])
        if values.get("notification_mode") is not None:
            values["notification_mode"] = NotificationMode(values["notification_mode"])
        values["updated_at"] = datetime.now(UTC)
        changed_content = any(values.get(field, getattr(current, field)) != getattr(current, field) for field in content_fields.intersection(changes))
        changed_definition = any(values.get(field, getattr(current, field)) != getattr(current, field) for field in changes)
        values["version"] = current.version + int(changed_definition)
        if not changed_definition:
            values["updated_at"] = current.updated_at
        if changed_content:
            values["context_epoch"] = current.context_epoch + 1
        changed_time = any(values.get(field, getattr(current, field)) != getattr(current, field) for field in time_fields.intersection(changes))
        if changed_time:
            schedule_value = values.get("schedule", current.schedule)
            schedule = schedule_to_dict(schedule_value)
            validate_schedule(schedule)
            now = values["updated_at"]
            next_fire = now if schedule["kind"] == "immediate" else next_after(schedule, now)
            if next_fire is None:
                raise ValueError("安排没有可用的未来时点")
            valid_until = values.get("valid_until", current.valid_until)
            if valid_until is not None and valid_until <= next_fire:
                raise ValueError("valid_until 必须晚于首个计划时点")
            values["next_fire_at"] = next_fire
        updated = replace(current, **values)
        async with self.job_lock(job_id):
            stored, replay = await self._repository.update_job(updated, expected_version, operation_key, digest, "update", consent_run)
        return stored

    async def stop_schedule(self, job_id: str, expected_version: int, operation_key: str) -> JobReceipt:
        digest = self._canonical_hash("stop_schedule", job_id, expected_version, {})
        replay = await self._repository.replay_operation(operation_key, "stop_schedule", digest)
        if replay is not None:
            assert isinstance(replay, JobReceipt)
            return replay
        current = await self._load_job(job_id)
        if current.lifecycle not in {JobLifecycle.ACTIVE, JobLifecycle.STOPPED}:
            raise BackgroundInvalidTransition("当前任务状态不允许停止安排")
        changed = current.lifecycle is JobLifecycle.ACTIVE
        updated = replace(current, version=current.version + int(changed), updated_at=datetime.now(UTC) if changed else current.updated_at, lifecycle=JobLifecycle.STOPPED, next_fire_at=None)
        async with self.job_lock(job_id):
            return (await self._repository.update_job(updated, expected_version, operation_key, digest, "stop_schedule"))[0]

    async def archive_job(self, job_id: str, expected_version: int, operation_key: str) -> JobReceipt:
        if not self._enabled:
            raise BackgroundInvalidTransition("后台任务功能已关闭")
        digest = self._canonical_hash("archive", job_id, expected_version, {})
        replay = await self._repository.replay_operation(operation_key, "archive", digest)
        if replay is not None:
            assert isinstance(replay, JobReceipt)
            return replay
        current = await self._load_job(job_id)
        if current.lifecycle not in {JobLifecycle.STOPPED, JobLifecycle.FINISHED, JobLifecycle.EXPIRED} or current.blocked_execution_id:
            raise BackgroundInvalidTransition("活动或阻塞任务不能归档")
        updated = replace(current, version=current.version + 1, updated_at=datetime.now(UTC), lifecycle=JobLifecycle.ARCHIVED)
        async with self.job_lock(job_id):
            return (await self._repository.update_job(updated, expected_version, operation_key, digest, "archive"))[0]

    async def cancel_execution(self, execution_id: str, operation_key: str) -> CancelExecutionReceipt:
        digest = self._canonical_hash("cancel_execution", execution_id, None, {})
        replay = await self._repository.replay_operation(operation_key, "cancel_execution", digest)
        if replay is not None:
            assert isinstance(replay, CancelExecutionReceipt)
            return replay
        execution = await self._repository.load_execution_record(execution_id)
        if execution is None:
            raise BackgroundNotFound(execution_id)
        async with self.job_lock(execution.job_id):
            return await self._repository.record_cancel(execution_id, operation_key, digest)
