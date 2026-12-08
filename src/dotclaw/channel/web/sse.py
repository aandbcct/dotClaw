"""把 Runtime 模型增量适配为单请求 SSE 流。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from enum import StrEnum

from ...runtime.application.dto import LLMOutputEvent, RunAcceptedEvent
from ...runtime.application.ports import LLMOutputPort
from .schemas import SSEEvent, SSEEventType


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

    def __init__(self, queue_capacity: int = 64, *, projection_session_id: str | None = None) -> None:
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
        if self._projection_session_id is not None:
            data["session_id"] = self._projection_session_id
        await self._queue.put(SSEEvent(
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
        await self._queue.put(SSEEvent(event=SSEEventType.MESSAGE_DELTA, data=data))

    async def finish(self, event: SSEEvent) -> None:
        """发送唯一终态事件并关闭当前流。"""
        if self._finished:
            raise RuntimeError("SSE 消息流已存在终态事件")
        self._finished = True
        if self._disconnected:
            return
        await self._queue.put(event)
        await self._queue.put(_StreamSignal.END)

    def disconnect(self) -> None:
        """关闭订阅并丢弃积压输出，不向 Runtime 发送取消。"""
        if self._disconnected:
            return
        self._disconnected = True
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
