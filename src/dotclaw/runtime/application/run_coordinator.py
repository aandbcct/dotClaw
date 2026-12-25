"""按运行归属串行提交请求的通用协调器。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Protocol

from ..domain.cancellation import CancellationReceipt, CancellationDisposition, CancellationOrigin, CancellationRecord
from ..domain.facts import AgentRun, RunError, RunErrorCode
from ..domain.scope import RunScope, RunScopeKind
from .dto import RunRequest, RunResult, ToolRecoveryDecision
from .ports import LLMOutputPort
from .run_change_notifier import RunChangeNotifier


class RuntimeExecutionPort(Protocol):
    """协调器依赖的最小执行接口。"""

    async def prepare_run(self, request: RunRequest) -> str: ...
    async def _prepare_run(self, request: RunRequest) -> str: ...
    async def is_prepared(self, run_id: str) -> bool: ...
    async def start_prepared(self, run_id: str, output_port: LLMOutputPort | None = None) -> RunResult: ...
    async def get_run_result(self, run_id: str) -> RunResult | None: ...
    async def recover_success_commit(self, run_id: str) -> RunResult | None: ...
    async def list_runs(self) -> tuple[AgentRun, ...]: ...
    async def recover_cancellations(self, *, ended: list[AgentRun] | None = None) -> tuple[str, ...]: ...
    async def confirm_cancellation_cleanup(self, run_id: str, reason: str) -> RunResult: ...


class RuntimeControlPort(RuntimeExecutionPort, Protocol):
    """由协调器串行化的审批恢复和取消控制接口。"""

    async def inspect_approval(self, approval_id: str) -> tuple[str | None, str | None, str | None]: ...

    async def inspect_tool_recovery(self, run_id: str) -> tuple[ToolRecoveryDecision, ...]: ...

    async def invalidate_approval(self, approval_id: str, reason: str) -> None: ...

    async def get_approval_scope(self, approval_id: str) -> RunScope | None:
        """定位待处理审批所属的运行归属。"""

    async def resolve_approval(self, approval_id: str, approved: bool, output_port: LLMOutputPort | None = None) -> RunResult:
        """恢复指定审批关联的运行；output_port 为本恢复的运行级输出端口。"""

    async def get_delegation_scope(self, child_run_id: str) -> RunScope | None:
        """通过委派子运行定位需要恢复的父运行归属。"""

    async def resume_delegation(self, child_run_id: str, output_port: LLMOutputPort | None = None) -> RunResult:
        """恢复指定 delegation 子运行关联的父运行；output_port 为本恢复的运行级输出端口。"""

    async def get_run_scope(self, run_id: str) -> RunScope | None:
        """定位运行所属的运行归属。"""

    async def request_cancel(self, run_id: str, reason: str, origin: CancellationOrigin = CancellationOrigin.USER, parent_request_id: str | None = None) -> CancellationReceipt:
        """持久化取消请求，不等待执行顺序锁。"""

    async def complete_cancellation(self, run_id: str) -> RunResult:
        """依据运行 gate 与资源状态补齐取消收尾。"""

    async def refresh_cancellation_progress(self, run_id: str) -> CancellationRecord | None:
        """刷新清理进度，不追加运行事件。"""

    async def active_run(self, scope: RunScope) -> AgentRun | None:
        """读取持久化的当前运行归属占用。"""

    async def resume_run(self, run_id: str, output_port: LLMOutputPort | None = None, frozen_request: RunRequest | None = None) -> RunResult:
        """恢复未结束 Run；output_port 为本恢复的运行级输出端口。"""

    async def abandon_run(self, run_id: str) -> RunResult:
        """显式放弃未结束 Run。"""


class SessionBusyError(ValueError):
    """会话执行租约已被占用，编辑操作不得排队覆盖运行结果。"""


class RunNotRecoverableError(ValueError):
    """目标不是当前可恢复运行，拒绝严格放弃。"""


class RunCoordinator:
    """同一运行归属 FIFO、不同归属可并行的轻量租约协调器。"""

    def __init__(self, engine: RuntimeControlPort, *, run_change_notifier: RunChangeNotifier) -> None:
        """绑定纯运行执行入口。"""
        self._engine: RuntimeControlPort = engine
        self._notifier: RunChangeNotifier = run_change_notifier
        self._driver_tasks: dict[str, asyncio.Task[RunResult]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._scope_locks: dict[str, asyncio.Lock] = {}
        self._locks_guard: asyncio.Lock = asyncio.Lock()
        self._cancellation_jobs: dict[str, asyncio.Task[None]] = {}
        self._accepting_submissions: bool = True

    @asynccontextmanager
    async def edit_session(self, scope: RunScope) -> AsyncIterator[None]:
        """在执行租约内编辑会话元数据，运行中立即拒绝而不排队等待。"""
        lock = await self._get_lock(scope.key)
        if lock.locked():
            raise SessionBusyError("会话正在运行，请结束后再修改")
        async with lock:
            yield

    @asynccontextmanager
    async def terminal_update(self, scope: RunScope) -> AsyncIterator[None]:
        """短暂串行化终态摘要更新，和会话删除、运行控制采用相同锁序。"""
        async with await self._get_lock(scope):
            async with await self._get_scope_lock(scope.key):
                yield

    async def is_session_executing(self, scope: RunScope) -> bool:
        """判断当前进程是否正持有 Session 执行租约。"""
        lock = await self._get_lock(scope.key)
        return lock.locked()

    async def submit(self, request: RunRequest, output_port: LLMOutputPort | None = None) -> RunResult:
        """按 scope FIFO 建立运行，状态锁只保护检查点创建，不覆盖实际执行。"""
        scope = request.scope
        async with await self._get_lock(scope.key):
            self._assert_accepting_business()
            async with await self._get_scope_lock(scope.key):
                occupied = await self._prepare_new_request(scope)
                if occupied is not None:
                    return occupied
                run_id = await self._engine.prepare_run(request)
            return await self._start_prepared_owned(run_id, output_port)

    async def submit_prepared(
        self,
        scope: RunScope,
        request_factory: Callable[[], Awaitable[RunRequest]],
        output_port: LLMOutputPort | None = None,
    ) -> RunResult:
        """在 scope FIFO 队列中冻结请求，并在短状态锁外驱动执行。"""
        async with await self._get_lock(scope.key):
            self._assert_accepting_business()
            async with await self._get_scope_lock(scope.key):
                occupied = await self._prepare_new_request(scope)
                if occupied is not None:
                    return occupied
                request = await request_factory()
                if request.scope != scope:
                    raise ValueError("冻结请求 scope 与提交归属不一致")
                run_id = await self._engine.prepare_run(request)
            return await self._start_prepared_owned(run_id, output_port)

    async def get_run_result(self, run_id: str) -> RunResult | None:
        """读取 Runtime 已持久化的运行结果。"""
        return await self._engine.get_run_result(run_id)

    async def recover_success_commit(self, run_id: str) -> RunResult | None:
        """恢复已存在的成功提交意图，不启动模型。"""
        return await self._engine.recover_success_commit(run_id)

    async def get_run_scope(self, run_id: str) -> RunScope | None:
        """读取已持久化运行 scope。"""
        return await self._engine.get_run_scope(run_id)

    async def get_run(self, run_id: str) -> AgentRun | None:
        """读取 Runtime 持久化运行摘要以核对所有权。"""
        return next((run for run in await self._engine.list_runs() if run.run_id == run_id), None)

    def is_run_driving(self, run_id: str) -> bool:
        """只读查询协调器是否仍跟踪该运行的驱动任务。"""
        task = self._driver_tasks.get(run_id)
        return task is not None and not task.done()

    async def _start_prepared_owned(self, run_id: str, output_port: LLMOutputPort | None) -> RunResult:
        """登记并驱动已经持久化的冻结运行。"""
        self._assert_accepting_business()
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("运行提交缺少当前驱动任务")
        self._driver_tasks[run_id] = task
        try:
            result = await self._engine.start_prepared(run_id, output_port)
            if result.control_status == "cancelling":
                self._schedule_cancellation_drain(result.run_id)
            return result
        finally:
            if self._driver_tasks.get(run_id) is task:
                self._driver_tasks.pop(run_id, None)

    async def prepare_run(self, request: RunRequest) -> str:
        self._assert_accepting_business()
        lock = await self._get_scope_lock(request.scope.key)
        async with lock:
            self._assert_accepting_business()
            occupied = await self._engine.active_run(request.scope)
            if occupied is not None and occupied.run_id != request.run_id:
                raise SessionBusyError("准备的 scope 已存在其他活动运行")
            self._assert_accepting_business()
            return await self._engine.prepare_run(request)

    async def is_prepared(self, run_id: str) -> bool:
        """读取完整准备事实，供委派失败窗口区分复用与补偿。"""
        return await self._engine.is_prepared(run_id)

    async def _prepare_child_run_locked(self, request: RunRequest) -> str:
        """委派已持父gate；只持子 scope 短锁并允许同一准备请求幂等重试。"""
        if not request.parent_run_id:
            raise ValueError("子运行准备缺少父运行归属")
        self._assert_accepting_business()
        lock = await self._get_scope_lock(request.scope.key)
        if lock.locked():
            raise SessionBusyError("不能持父gate等待已有子运行顺序锁")
        async with lock:
            self._assert_accepting_business()
            occupied = await self._engine.active_run(request.scope)
            if occupied is not None and occupied.run_id != request.run_id:
                raise SessionBusyError("委派只能在空闲的新子运行上下文准备")
            self._assert_accepting_business()
            return await self._engine._prepare_run(request)

    def _assert_accepting_business(self) -> None:
        """获取租约后再次检查关闭屏障；控制收尾和事实观察不经过此检查。"""
        if not self._accepting_submissions:
            raise RuntimeError("宿主已停止接受新运行和业务恢复")

    def schedule_prepared(self, run_id: str, output_port: LLMOutputPort | None = None) -> None:
        """同步登记唯一驱动；适配器不创建或持有任务。"""
        existing = self._driver_tasks.get(run_id)
        if existing is not None:
            return
        self._assert_accepting_business()
        task = asyncio.create_task(self._start_prepared_serial(run_id, output_port))
        self._driver_tasks[run_id] = task
        task.add_done_callback(lambda completed: self._driver_done(run_id, completed))

    def schedule_resume(self, run_id: str) -> None:
        """按运行 ID 去重登记恢复驱动，并复用既有任务清理回调。"""
        existing = self._driver_tasks.get(run_id)
        if existing is not None:
            return
        self._assert_accepting_business()
        task = asyncio.create_task(self._resume_serial(run_id))
        self._driver_tasks[run_id] = task
        task.add_done_callback(lambda completed: self._driver_done(run_id, completed))

    async def _resume_serial(self, run_id: str) -> RunResult:
        scope = await self._engine.get_run_scope(run_id)
        if scope is None:
            raise ValueError("恢复运行不存在")
        lock = await self._get_lock(scope)
        async with lock:
            self._assert_accepting_business()
            result = await self._engine.resume_run(run_id)
            if result.control_status == "cancelling":
                self._schedule_cancellation_drain(run_id)
            return result

    def _driver_done(self, run_id: str, task: asyncio.Task[RunResult]) -> None:
        if self._driver_tasks.get(run_id) is task:
            self._driver_tasks.pop(run_id, None)
        if not task.cancelled() and task.exception() is not None:
            logging.getLogger(__name__).error("运行驱动失败 run_id=%s", run_id, exc_info=task.exception())
        self._notifier.notify(run_id)

    async def _start_prepared_serial(self, run_id: str, output_port: LLMOutputPort | None = None) -> RunResult:
        scope = await self._engine.get_run_scope(run_id)
        if scope is None:
            raise ValueError("准备运行不存在")
        lock = await self._get_lock(scope)
        async with lock:
            self._assert_accepting_business()
            result = await self._engine.start_prepared(run_id, output_port)
            if result.control_status == "cancelling":
                self._schedule_cancellation_drain(run_id)
            return result

    async def start_prepared(self, run_id: str, output_port: LLMOutputPort | None = None) -> RunResult:
        self.schedule_prepared(run_id, output_port)
        task = self._driver_tasks[run_id]
        return await asyncio.shield(task)

    async def wait_terminal(self, run_id: str) -> RunResult:
        """先登记通知版本再读结果；观察者取消不影响子驱动。"""
        while True:
            version = self._notifier.version(run_id)
            result = await self._engine.get_run_result(run_id)
            if result is None:
                raise ValueError("等待的运行不存在")
            if result.state.is_ended():
                return result
            await self._notifier.wait(run_id, version, 15)

    async def recover_cancellations(self, *, ended: list[AgentRun] | None = None) -> None:
        """先注册所有可观察的恢复作业；资源未知的运行不会阻塞宿主启动。"""
        recovery = self._engine.recover_cancellations() if ended is None else self._engine.recover_cancellations(ended=ended)
        for run_id in await recovery:
            self._schedule_cancellation_drain(run_id)

    async def confirm_cancellation_cleanup(self, run_id: str, reason: str) -> RunResult:
        scope = await self._engine.get_run_scope(run_id)
        if scope is None:
            raise ValueError("运行不存在")
        lock = await self._get_lock(scope)
        if lock.locked():
            raise SessionBusyError("仍有运行驱动或收尾作业，不接受人工确认")
        async with lock:
            return await self._engine.confirm_cancellation_cleanup(run_id, reason)

    async def shutdown(self, grace_seconds: float = 5.0, *, parked_run_ids: frozenset[str] = frozenset()) -> None:
        """先拒绝新提交，再请求停止；超时只保留阻塞证据，不杀驱动或伪造终态。"""
        self._accepting_submissions = False
        for run in await self._engine.list_runs():
            if run.run_id in parked_run_ids and run.scope.kind is RunScopeKind.BACKGROUND:
                continue
            if not run.state.is_ended():
                await self.cancel(run.run_id, "宿主关闭", origin=CancellationOrigin.HOST_SHUTDOWN)
        tasks = tuple(set(self._driver_tasks.values()) | set(self._cancellation_jobs.values()))
        current = asyncio.current_task()
        tasks = tuple(task for task in tasks if task is not current and not task.done())
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=grace_seconds)
            if pending:
                for run in await self._engine.list_runs():
                    if run.run_id in parked_run_ids and run.scope.kind is RunScopeKind.BACKGROUND:
                        continue
                    if not run.state.is_ended():
                        await self._engine.refresh_cancellation_progress(run.run_id)

    async def inspect_approval(self, approval_id: str) -> tuple[str | None, str | None, str | None]:
        """只读核验待批操作，不补提交也不恢复运行。"""
        return await self._engine.inspect_approval(approval_id)

    async def inspect_tool_recovery(self, run_id: str) -> tuple[ToolRecoveryDecision, ...]:
        """只读核对当前批次的恢复依据。"""
        return await self._engine.inspect_tool_recovery(run_id)

    async def invalidate_approval(self, approval_id: str, reason: str) -> None:
        """与审批、续跑共用归属锁，最终状态由运行短锁内重验。"""
        scope = await self._engine.get_approval_scope(approval_id)
        if scope is None or scope.kind is not RunScopeKind.BACKGROUND:
            return
        async with await self._get_lock(scope):
            self._assert_accepting_business()
            await self._engine.invalidate_approval(approval_id, reason)

    async def resolve_approval(self, approval_id: str, approved: bool, output_port: LLMOutputPort | None = None) -> RunResult:
        """在审批所属运行归属 的租约内恢复原运行；output_port 为本恢复运行级端口。"""
        scope: RunScope | None = await self._engine.get_approval_scope(approval_id)
        if scope is None:
            self._assert_accepting_business()
            result = await self._engine.resolve_approval(approval_id, approved, output_port)
            if result.control_status == "cancelling":
                self._schedule_cancellation_drain(result.run_id)
            return result
        lock: asyncio.Lock = await self._get_lock(scope)
        async with lock:
            self._assert_accepting_business()
            result = await self._engine.resolve_approval(approval_id, approved, output_port)
            if result.control_status == "cancelling":
                self._schedule_cancellation_drain(result.run_id)
            return result

    async def resume_delegation(self, child_run_id: str, output_port: LLMOutputPort | None = None) -> RunResult:
        """在 delegation 父运行所属运行归属 的租约内恢复父运行；output_port 为本恢复运行级端口。"""
        scope: RunScope | None = await self._engine.get_delegation_scope(child_run_id)
        if scope is None:
            self._assert_accepting_business()
            result = await self._engine.resume_delegation(child_run_id, output_port)
            if result.control_status == "cancelling":
                self._schedule_cancellation_drain(result.run_id)
            return result
        lock: asyncio.Lock = await self._get_lock(scope)
        async with lock:
            self._assert_accepting_business()
            result = await self._engine.resume_delegation(child_run_id, output_port)
            if result.control_status == "cancelling":
                self._schedule_cancellation_drain(result.run_id)
            return result

    async def cancel(self, run_id: str, reason: str, *, origin: CancellationOrigin = CancellationOrigin.USER,
                     parent_request_id: str | None = None) -> CancellationReceipt:
        """受理立即返回，协调器只持有补收尾作业。"""
        receipt = await self._engine.request_cancel(run_id, reason, origin, parent_request_id)
        if receipt.disposition in (CancellationDisposition.ACCEPTED, CancellationDisposition.ALREADY_REQUESTED):
            self._schedule_cancellation_drain(run_id)
        return receipt

    def _schedule_cancellation_drain(self, run_id: str) -> None:
        """去重登记取消收尾；作业通过短状态锁检查驱动与资源释放。"""
        current = self._cancellation_jobs.get(run_id)
        if current is not None and not current.done():
            return
        job = asyncio.create_task(self._drain_cancelled_run(run_id))
        self._cancellation_jobs[run_id] = job
        job.add_done_callback(lambda completed: self._cancellation_job_done(run_id, completed))

    def _cancellation_job_done(self, run_id: str, job: asyncio.Task[None]) -> None:
        if self._cancellation_jobs.get(run_id) is job:
            self._cancellation_jobs.pop(run_id, None)
        if not job.cancelled() and job.exception() is not None:
            logging.getLogger(__name__).error("取消补收尾失败 run_id=%s", run_id, exc_info=job.exception())

    async def _drain_cancelled_run(self, run_id: str) -> None:
        """持短状态锁补齐取消收尾，FIFO 驱动由运行 gate 协调。"""
        scope = await self._engine.get_run_scope(run_id)
        if scope is None:
            return
        lock = await self._get_scope_lock(scope.key)
        while True:
            version = self._notifier.version(run_id)
            async with lock:
                result = await self._engine.complete_cancellation(run_id)
            if result.state.is_ended() or result.control_status != "cancelling":
                return
            await self._notifier.wait(run_id, version, 5)
            progress = await self._engine.refresh_cancellation_progress(run_id)
            if progress is not None and progress.phase.value == "blocked":
                return

    async def resume_run(self, run_id: str, output_port: LLMOutputPort | None = None) -> RunResult:
        """在所属运行归属 锁内恢复未结束 Run，避免与普通请求并发；output_port 为本恢复运行级端口。"""
        scope: RunScope | None = await self._engine.get_run_scope(run_id)
        if scope is None:
            self._assert_accepting_business()
            result = await self._engine.resume_run(run_id, output_port)
            if result.control_status == "cancelling":
                self._schedule_cancellation_drain(run_id)
            return result
        lock: asyncio.Lock = await self._get_lock(scope)
        async with lock:
            self._assert_accepting_business()
            result = await self._engine.resume_run(run_id, output_port)
            if result.control_status == "cancelling":
                self._schedule_cancellation_drain(run_id)
            return result

    async def abandon_run(self, run_id: str, *, only_recoverable: bool = False) -> RunResult:
        """在所属运行归属 锁内显式放弃未结束 Run。"""
        scope: RunScope | None = await self._engine.get_run_scope(run_id)
        if scope is None:
            if only_recoverable:
                raise RunNotRecoverableError("运行不存在或不可恢复")
            result = await self._engine.abandon_run(run_id)
            if result.control_status == "cancelling":
                self._schedule_cancellation_drain(run_id)
            return result
        lock: asyncio.Lock = await self._get_lock(scope)
        if only_recoverable and lock.locked():
            raise SessionBusyError("会话正在运行，不能放弃")
        async with lock:
            if only_recoverable:
                active = await self._engine.active_run(scope)
                if active is None or active.run_id != run_id or active.state.is_ended() or active.state.is_waiting_approval() or active.state.is_waiting_delegation():
                    raise RunNotRecoverableError("只能放弃当前可恢复运行")
            result = await self._engine.abandon_run(run_id)
            if result.control_status == "cancelling":
                self._schedule_cancellation_drain(run_id)
            return result

    async def _prepare_new_request(self, scope: RunScope) -> RunResult | None:
        """读取持久化活动运行，拒绝覆盖未完成的同归属工作。"""
        if not self._accepting_submissions:
            raise RuntimeError("宿主已停止接受新运行")
        active: AgentRun | None = await self._engine.active_run(scope)
        if active is None:
            return None
        result = await self._engine.get_run_result(active.run_id)
        if result is None:
            raise RuntimeError("活动运行缺少持久化结果")
        return RunResult(
            active.run_id,
            scope,
            result.state,
            error=RunError(RunErrorCode.SESSION_BUSY, "当前运行归属存在未终态运行，暂不接受新请求"),
            approval_id=result.approval_id,
            child_run_id=result.child_run_id,
            control_status=result.control_status,
        )

    async def _get_lock(self, scope_key: str | RunScope) -> asyncio.Lock:
        """按规范 scope key 创建或返回 FIFO 顺序锁。"""
        key = scope_key.key if isinstance(scope_key, RunScope) else scope_key
        async with self._locks_guard:
            lock: asyncio.Lock | None = self._locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[key] = lock
            return lock

    async def _get_scope_lock(self, scope_key: str) -> asyncio.Lock:
        """创建或返回只保护短状态操作的 scope 锁。"""
        async with self._locks_guard:
            lock = self._scope_locks.get(scope_key)
            if lock is None:
                lock = asyncio.Lock()
                self._scope_locks[scope_key] = lock
            return lock
