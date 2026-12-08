"""把 Runtime 模型增量适配为单请求 SSE 流。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from enum import StrEnum

from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from ...runtime.application.dto import LLMOutputEvent, RunAcceptedEvent, RunResult
from ...runtime.application.ports import LLMOutputPort
from ...runtime.domain.facts import JSONMap, RunError, RunErrorCode
from ...runtime.domain.state import RunOutcome
from ...assistant.entry_service import AssistantAccepted
from .schemas import SSEEvent, SSEEventType, WebRunStatus


class _StreamSignal(StrEnum):
    """SSE 内部队列的结束信号。"""

    END = "end"


def encode_sse_event(event: SSEEvent) -> str:
    """把事件编码为标准 SSE 的 event/data 两行格式。"""
    payload = json.dumps(
        event.data,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    identifier = f"id: {event.id}\n" if event.id is not None else ""
    return f"{identifier}event: {event.event.value}\ndata: {payload}\n\n"


class SSEOutputAdapter(LLMOutputPort):
    """将单次 Run 的模型增量交给一个 SSE 订阅者。"""

    def __init__(self, queue_capacity: int = 64, *, projection_session_id: str | None = None, assistant_accepted: AssistantAccepted | None = None) -> None:
        """创建有界队列，避免慢订阅者导致无界内存增长。"""
        if queue_capacity <= 0:
            raise ValueError("SSE 队列容量必须大于 0")
        self._queue: asyncio.Queue[SSEEvent | _StreamSignal] = asyncio.Queue(
            maxsize=queue_capacity
        )
        self._disconnected: bool = False
        self._finished: bool = False
        self._accepted_run_id: str | None = None
        self._projection_session_id = projection_session_id
        self._assistant_accepted = assistant_accepted
        self._disconnect_signal = asyncio.Event()

    async def _enqueue(self, item: SSEEvent | _StreamSignal) -> None:
        """快路径直接排队；满队列等待同时观察断连，只取消队列等待。"""
        if self._disconnected:
            return
        try:
            self._queue.put_nowait(item)
            return
        except asyncio.QueueFull:
            pass
        put = asyncio.create_task(self._queue.put(item))
        disconnected = asyncio.create_task(self._disconnect_signal.wait())
        try:
            done, _ = await asyncio.wait((put, disconnected), return_when=asyncio.FIRST_COMPLETED)
            if put in done:
                put.result()
        finally:
            for task in (put, disconnected):
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

    async def on_run_accepted(self, event: RunAcceptedEvent) -> None:
        """在原有有界队列内发送一次接收确认，断连只丢弃通知。"""
        if not event.run_id.strip():
            raise ValueError("运行接收确认的运行 ID 不能为空")
        if self._disconnected or self._finished:
            return
        if self._accepted_run_id is not None:
            if self._accepted_run_id != event.run_id:
                raise RuntimeError("同一 SSE 订阅不能确认不同运行")
            return
        data = {"run_id": event.run_id}
        if self._assistant_accepted is not None:
            if event.run_id != self._assistant_accepted.run_id:
                raise ValueError("助理接收确认与运行不一致")
            data.update(asdict(self._assistant_accepted))
        if self._projection_session_id is not None:
            data["session_id"] = self._projection_session_id
        await self._enqueue(SSEEvent(
            event=SSEEventType.RUN_ACCEPTED,
            data=data,
        ))
        self._accepted_run_id = event.run_id

    async def emit(self, event: LLMOutputEvent) -> None:
        """按 Runtime 交付顺序发送非空模型增量。"""
        if not event.content or self._disconnected or self._finished:
            return
        data = {"run_id": event.run_id, "kind": event.kind.value, "content": event.content}
        if self._projection_session_id is not None:
            data["session_id"] = self._projection_session_id
        await self._enqueue(SSEEvent(event=SSEEventType.MESSAGE_DELTA, data=data))

    async def publish(self, event: SSEEvent) -> None:
        """向同一有界订阅发布已有运行观察，不重放模型输出。"""
        if not self._disconnected and not self._finished:
            await self._enqueue(event)

    async def finish(self, event: SSEEvent) -> None:
        """发送唯一终态事件并关闭当前流。"""
        if self._finished:
            raise RuntimeError("SSE 消息流已存在终态事件")
        self._finished = True
        if self._disconnected:
            return
        await self._enqueue(event)
        await self._enqueue(_StreamSignal.END)

    def disconnect(self) -> None:
        """关闭订阅并丢弃积压输出，不向 Runtime 发送取消。"""
        if self._disconnected:
            return
        self._disconnected = True
        self._disconnect_signal.set()
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            self._queue.put_nowait(_StreamSignal.END)
        except asyncio.QueueFull:
            # 队列已在上面的排空循环中清空；仅防御并发写入造成的瞬时竞争。
            pass

    async def stream(self) -> AsyncIterator[str]:
        """依次产出已编码事件，终态或断连后结束。"""
        if self._disconnected:
            return
        while True:
            item = await self._queue.get()
            if item is _StreamSignal.END or self._disconnected:
                return
            yield encode_sse_event(item)


class SSEStreamingResponse(StreamingResponse):
    """登记现有应用提交任务，并覆盖完整ASGI生命周期的订阅清理。"""

    def __init__(self, adapter: SSEOutputAdapter, produce: Callable[[], Awaitable[None]], tasks: set[asyncio.Task[None]], *, observer_only: bool = False) -> None:
        self._adapter = adapter
        task = asyncio.create_task(produce())
        self._task = task
        self._observer_only = observer_only
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        super().__init__(adapter.stream(), media_type="text/event-stream",
                         headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._adapter.disconnect()
            # 仅取消重复请求的只读观察；首次提交任务与Runtime驱动继续存活。
            if self._observer_only:
                self._task.cancel()


def result_event(session_id: str | None, result: RunResult, *, observing: bool = False) -> SSEEvent:
    """共享普通工作台与助理的运行结果事件；观察活跃运行不伪造失败。"""
    common: JSONMap = {"run_id": result.run_id}
    if session_id is not None:
        common["session_id"] = session_id
    if not result.state.is_ended() and result.control_status in {"cancelling", "recoverable"}:
        common["status"] = result.control_status
        if result.error is not None:
            common["error"] = result.error.to_dict()
        return SSEEvent(event=SSEEventType.RUN_SUSPENDED, data=common)
    outcome = result.state.outcome()
    if outcome is RunOutcome.COMPLETED:
        common.update({"status": WebRunStatus.COMPLETED.value,
                       "final_message": None if result.final_message is None else result.final_message.to_dict(),
                       "has_streamed_response": result.has_streamed_response})
        return SSEEvent(event=SSEEventType.RUN_COMPLETED, data=common)
    if outcome is RunOutcome.CANCELLED:
        common["status"] = WebRunStatus.CANCELLED.value
        return SSEEvent(event=SSEEventType.RUN_CANCELLED, data=common)
    if observing and outcome is RunOutcome.ABANDONED:
        common["status"] = WebRunStatus.ABANDONED.value
        return SSEEvent(event=SSEEventType.RUN_CANCELLED, data=common)
    if result.state.is_waiting_approval():
        common.update({"status": WebRunStatus.WAITING_APPROVAL.value, "approval_id": result.approval_id})
        return SSEEvent(event=SSEEventType.RUN_SUSPENDED, data=common)
    if result.state.is_waiting_delegation():
        common.update({"status": WebRunStatus.WAITING_DELEGATION.value, "child_run_id": result.child_run_id})
        return SSEEvent(event=SSEEventType.RUN_SUSPENDED, data=common)
    if observing and not result.state.is_ended():
        common["status"] = WebRunStatus.RUNNING.value
        return SSEEvent(event=SSEEventType.RUN_SUSPENDED, data=common)
    error = result.error or RunError(RunErrorCode.INVALID_STATE, "运行未返回可展示终态")
    common.update({"status": WebRunStatus.FAILED.value, "error": error.to_dict()})
    return SSEEvent(event=SSEEventType.RUN_FAILED, data=common)
