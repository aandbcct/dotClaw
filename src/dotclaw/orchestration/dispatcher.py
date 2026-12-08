"""Runtime v2 delegation 的 Task 状态机门面。

模块作用：为 RuntimeDelegationAdapter 保存 Task / Broker 的编排事实。
子 Run 的实际创建、执行和取消由适配器及 RunCoordinator 处理，本模块
不依赖 Runtime、Journal 或本地 runner。
"""

from __future__ import annotations

from uuid import uuid4

from .message_broker import TaskMessageBroker
from ..runtime.domain.state import RunOutcome
from .task import (
    Task,
    TaskEndpoint,
    TaskEndpointBinding,
    TaskSpecification,
    TaskStatus,
)
from ..runtime.domain.scope import RunScope


class AgentDispatcher:
    """协调 Runtime v2 delegation 的 Task 状态投影。"""

    def __init__(self, broker: TaskMessageBroker) -> None:
        self._broker: TaskMessageBroker = broker

    @property
    def broker(self) -> TaskMessageBroker:
        """暴露 Broker 供 RuntimeDelegationAdapter 完成状态投影。"""
        return self._broker

    async def start_v2_delegation(
        self,
        source_identity_id: str,
        source_scope: RunScope,
        source_projection_session_id: str | None,
        source_run_id: str,
        target_identity_id: str,
        target_scope: RunScope,
        target_projection_session_id: str | None,
        specification: TaskSpecification,
    ) -> Task:
        """登记 Runtime v2 子运行对应的 Task，但不启动旧 Runtime runner。

        Task 的消息状态机仍由 Dispatcher/Broker 持有；实际子运行改由
        RuntimeDelegationAdapter 经 RunCoordinator 执行。
        """
        active_task: Task | None = await self._broker.active_task_for_source(source_scope)
        if active_task is not None:
            raise RuntimeError(f"当前 Session 已有活动 Task：{active_task.task_id}")
        task: Task = Task(
            task_id=uuid4().hex,
            specification=specification,
            source=TaskEndpointBinding(TaskEndpoint.SOURCE, source_identity_id, source_scope, source_projection_session_id),
            target=TaskEndpointBinding(TaskEndpoint.TARGET, target_identity_id, target_scope, target_projection_session_id),
        )
        await self._broker.create_task(task, source_run_id)
        return await self._broker.mark_target_running(task.task_id)

    async def restore_v2_delegation(self, task_id: str, source_agent_id: str, source_scope: RunScope,
        source_projection_session_id: str | None, target_agent_id: str, target_scope: RunScope,
        target_projection_session_id: str | None, input_message: str) -> Task:
        """从持久父子关联恢复固定 Task，不重启业务或伪造历史消息。"""
        task = Task(task_id, TaskSpecification("Runtime v2 delegation", input_message),
            TaskEndpointBinding(TaskEndpoint.SOURCE, source_agent_id, source_scope, source_projection_session_id),
            TaskEndpointBinding(TaskEndpoint.TARGET, target_agent_id, target_scope, target_projection_session_id), status=TaskStatus.RUNNING_TARGET)
        return await self._broker.restore_task(task)

    async def settle_v2_delegation(self, task_id: str, target_run_id: str, outcome: RunOutcome, output: str) -> Task:
        """真实 Run 终态才可投影到业务 Task，重复相同结果幂等。"""
        status = {RunOutcome.COMPLETED: TaskStatus.COMPLETED, RunOutcome.FAILED: TaskStatus.FAILED,
            RunOutcome.CANCELLED: TaskStatus.CANCELLED, RunOutcome.ABANDONED: TaskStatus.CANCELLED}[outcome]
        return await self._broker.settle_task(task_id, target_run_id, status, output)

    async def fail_v2_preparation(self, task_id: str, target_run_id: str, message: str) -> Task:
        """子 Run 尚未创建时记录本地准备失败，不伪造运行结果。"""
        return await self._broker.settle_task(task_id, target_run_id, TaskStatus.FAILED, message)
