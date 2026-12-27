"""手机复用原助理前台。接收回执与只读观察分离，网络断线不改变运行。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import asdict
from datetime import UTC, datetime
import logging
import sqlite3
from typing import Annotated

from fastapi import APIRouter, Path, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import Field, model_validator

from ...assistant.history.models import HistoryTurn
from ...assistant.history.repository import HistoryNotFound
from ...assistant.history.views import AssistantHistoryViews
from ...bootstrap.application_host import ApplicationHost
from ...personal_tasks.repository import PersonalTaskStorageError
from ...runtime.application.ports import RunPersistenceError
from ...runtime.application.run_watch_service import RunObservation, RunWatchCursor
from ...runtime.domain.cancellation import CancellationDisposition
from ..web.activity import _observation_activity
from ..web.assistant_routes import AssistantCancelInput
from ..web.schemas import AssistantMessageRequest, SSEEvent, SSEEventType
from ..web.sse import encode_sse_event
from .approval import Decision, card, pending_batch
from .boundary import check_device
from .devices import Device, MobileError
from .work import MobileWork

router = APIRouter()
logger = logging.getLogger(__name__)
_REQUEST_ID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


class MessageInput(AssistantMessageRequest):
    """不同设备的请求键由主机分别命名，手机只提供 UUID。"""

    client_request_id: str = Field(pattern=_REQUEST_ID)
    reply_to_notification_id: int | None = Field(default=None, ge=1, le=2**63 - 1)

    @model_validator(mode="after")
    def one_reference(self) -> MessageInput:
        if self.reply_to_notification_id is not None and self.continue_ref is not None:
            raise ValueError("请只选择一种回复目标")
        return self


def _key(device: Device, request_id: str) -> str:
    return f"mobile/{device.id}/{request_id}"


@router.get("/state")
async def state(request: Request) -> dict:
    host: ApplicationHost = request.app.state.host
    await host.assistant_entry_service.reconcile()
    current = await AssistantHistoryViews(host.assistant_history_service).state(host.preferred_chat_model)
    if current["active_turn"]:
        current["active_turn"].pop("error_message")
    return {"api_version": 1, "host_id": request.app.state.devices.host_id, "device_id": check_device(request).id,
            "server_time": datetime.now(UTC).isoformat(), "current_episode": current["current_episode"],
            "active_turn": current["active_turn"], "scheduler_enabled": host.scheduler_enabled, "push_enabled": False,
            "capabilities": ["chat", "tasks", "notifications", "batch_approval"]}


@router.get("/episodes")
async def episodes(request: Request, before: str | None = Query(default=None, min_length=1, max_length=200),
                   limit: int = Query(default=20, ge=1, le=50)) -> dict:
    views = AssistantHistoryViews(request.app.state.host.assistant_history_service)
    return await views.episodes(before, limit)


@router.get("/episodes/{episode_id}/turns")
async def turns(request: Request, episode_id: str, before_seq: int | None = Query(default=None, ge=1, le=2**63 - 1),
                limit: int = Query(default=30, ge=1, le=100)) -> dict:
    host: ApplicationHost = request.app.state.host
    await host.assistant_entry_service.reconcile()
    page = await AssistantHistoryViews(host.assistant_history_service).turns(episode_id, before_seq, limit)
    await asyncio.to_thread(MobileWork(host.assistant_history_service).filter_turns, page["items"])
    return page


def submit(request: Request, task: asyncio.Task[None]) -> None:
    """沿用宿主受管任务集合，返回 202 或接收事件后生产者继续运行。"""
    tasks: set[asyncio.Task[None]] = request.app.state.submission_tasks
    tasks.add(task)

    def finished(done: asyncio.Task[None]) -> None:
        tasks.discard(done)
        if not done.cancelled() and (error := done.exception()):
            logger.error("移动提交未正常收尾，需按原轮次核对（%s）", type(error).__name__)

    task.add_done_callback(finished)


@router.post("/messages")
async def message(request: Request, body: MessageInput) -> Response:
    host: ApplicationHost = request.app.state.host
    device = check_device(request)
    accepted = await host.assistant_entry_service.accept(
        body.content, _key(device, body.client_request_id), body.reply_to_notification_id, body.continue_ref)
    if not accepted.duplicate:
        async def drive() -> None:
            await host.assistant_entry_service.drive(accepted.run_id)

        submit(request, asyncio.create_task(drive(), name="mobile-assistant-drive"))
    # 收到原轮次定位后，客户端通过观察接口读同一运行，首包丢失也能按键回查。
    event = SSEEvent(SSEEventType.RUN_ACCEPTED, asdict(accepted))
    return Response(encode_sse_event(event), media_type="text/event-stream")


@router.get("/receipts/{client_request_id}")
async def receipt(request: Request, client_request_id: Annotated[str, Path(pattern=_REQUEST_ID)]) -> dict:
    host: ApplicationHost = request.app.state.host
    key = _key(check_device(request), client_request_id)
    turn = await host.assistant_history_service.repository.find_turn("personal", client_request_id=key)
    if not turn:
        raise HistoryNotFound(key)
    return {"episode_id": turn.episode_id, "turn_id": turn.id, "user_message_id": turn.user_message_id,
            "run_id": turn.run_id, "phase": turn.phase, "outcome": turn.outcome, "error_code": turn.error_code}


async def foreground(host: ApplicationHost, run_id: str) -> HistoryTurn:
    """先以真实个人助理轮次限定查询，任意子运行 ID 不构成授权。"""
    turn = await host.assistant_history_service.repository.find_turn("personal", run_id=run_id)
    if not turn:
        raise HistoryNotFound(run_id)
    return turn


async def observe(host: ApplicationHost, run_id: str) -> RunObservation:
    turn = await foreground(host, run_id)
    observation = await host.session_interaction.snapshot_run_by_id(run_id)
    if (observation.run.scope != host.assistant_entry_service.foreground_scope
            or observation.run.input_message_id != turn.user_message_id):
        raise HistoryNotFound(run_id)
    await host.assistant_entry_service.reconcile(run_id)
    return observation


async def _activity(host: ApplicationHost, observation: RunObservation) -> dict:
    value = _observation_activity(observation)
    approval_kind = None
    if value.approval_id:
        batch = await pending_batch(host, observation, value.approval_id, value.approval_call_id)
        approval_kind = "batch" if batch else "desktop"
    return {"run_id": value.run_id, "status": value.status, "event_sequence": observation.cursor.event_sequence,
            "control_revision": observation.cursor.control_revision, "terminal": observation.terminal,
            "committing": observation.committing, "approval_kind": approval_kind}


@router.get("/runs/{run_id}/activity")
async def activity(run_id: str, request: Request) -> dict:
    host = request.app.state.host
    return await _activity(host, await observe(host, run_id))


@router.get("/runs/{run_id}/approval")
async def approval(run_id: str, request: Request) -> dict:
    host: ApplicationHost = request.app.state.host
    return await card(host, await observe(host, run_id))


@router.post("/runs/{run_id}/approvals/{approval_id}", status_code=202)
async def decide(run_id: str, approval_id: str, request: Request, body: Decision) -> dict:
    host: ApplicationHost = request.app.state.host
    proposal = await card(host, await observe(host, run_id))
    claimed: set[str] = request.app.state.pending_approvals
    if (approval_id != body.approval_id or approval_id in claimed
            or any(proposal[key] != value for key, value in body.model_dump(exclude={"approved"}).items())):
        raise MobileError(409, "approval_changed", "审批目标已变化，请刷新")
    check_device(request)
    claimed.add(approval_id)

    async def resolve() -> None:
        try:
            await host.session_interaction.resolve_approval(approval_id, body.approved)
        finally:
            claimed.discard(approval_id)
            # 即使原运行拒绝了竞态中较晚的决定，也要同步已生效的电脑决定。
            await host.assistant_entry_service.reconcile(run_id)

    submit(request, asyncio.create_task(resolve(), name="mobile-approval"))
    return {"run_id": run_id, "status": "submitted"}


async def _events(host: ApplicationHost, device: Device, run_id: str,
                  cursor: RunWatchCursor | None) -> AsyncIterator[str]:
    """等待上游变化时也监听撤销，断连只取消本次观察。"""
    watch = host.session_interaction.watch_run_by_id(run_id, cursor)
    closed = asyncio.create_task(device.closed.wait())
    pending: asyncio.Task[RunObservation] | None = None
    try:
        while not device.closed.is_set():
            pending = asyncio.create_task(anext(watch))
            await asyncio.wait((pending, closed), return_when=asyncio.FIRST_COMPLETED)
            if device.closed.is_set():
                return
            observation = pending.result()
            await host.assistant_entry_service.reconcile(run_id)
            snapshot = await _activity(host, observation)
            if device.closed.is_set():
                return
            yield encode_sse_event(SSEEvent(SSEEventType.RUN_SNAPSHOT, snapshot, str(observation.cursor)))
            if observation.terminal:
                return
    except StopAsyncIteration:
        return
    except (OSError, ValueError, RunPersistenceError, PersonalTaskStorageError, sqlite3.Error) as exc:
        logger.error("移动运行观察中断（%s）", type(exc).__name__)
        if not device.closed.is_set():
            yield encode_sse_event(SSEEvent(SSEEventType.STREAM_ERROR, {"code": "unavailable"}))
    finally:
        closed.cancel()
        if pending:
            pending.cancel()
            await asyncio.gather(closed, pending, return_exceptions=True)


@router.get("/runs/{run_id}/events")
async def events(run_id: str, request: Request) -> StreamingResponse:
    host: ApplicationHost = request.app.state.host
    raw = request.headers.get("last-event-id")
    try:
        cursor = RunWatchCursor.parse(raw) if raw is not None else None
    except ValueError as exc:
        raise MobileError(422, "invalid_cursor", "请重新获取运行快照") from exc
    initial = await observe(host, run_id)
    if cursor and (cursor.event_sequence > initial.cursor.event_sequence
                   or cursor.control_revision > initial.cursor.control_revision):
        raise MobileError(422, "invalid_cursor", "游标超前，请重新获取运行快照")
    return StreamingResponse(_events(host, check_device(request), run_id, cursor),
                             media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})


@router.post("/runs/{run_id}/cancel")
async def cancel(run_id: str, request: Request, body: AssistantCancelInput) -> JSONResponse:
    host: ApplicationHost = request.app.state.host
    await foreground(host, run_id)
    check_device(request)
    value = await host.assistant_entry_service.cancel(run_id, body.reason)
    if value.disposition is CancellationDisposition.NOT_FOUND:
        raise HistoryNotFound(run_id)
    if value.disposition is CancellationDisposition.COMMITTING_SUCCESS:
        raise MobileError(409, "committing", "运行正在提交结果")
    ended = value.disposition is CancellationDisposition.ALREADY_ENDED
    return JSONResponse({"disposition": value.disposition.value}, status_code=200 if ended else 202)


@router.get("/runs/{run_id}/results")
async def results(run_id: str, request: Request) -> dict:
    host: ApplicationHost = request.app.state.host
    await foreground(host, run_id)
    await host.assistant_entry_service.reconcile(run_id)
    receipts = await host.assistant_service.get_run_results("personal", run_id)
    operations = []
    batch_calls = set()
    for item in receipts.operations:
        result = item.result
        # 同一批量调用同时留有内部结算和工具回执。只归并同调用的汇总，保留每一项的成败。
        if result.operation == "batch.apply":
            if item.call_id in batch_calls:
                continue
            batch_calls.add(item.call_id)
        changes = []
        # 批量操作的实际目标只在逐项回执中，不能把提案预览当作生效结果。
        for applied in (result, *result.items):
            changes.extend({"kind": "task", "id": ref.id, "title": ref.title, "status": ref.status}
                           for ref in applied.task_refs)
            changes.extend({"kind": "reminder", "id": ref.id, "task_id": ref.task_id, "status": ref.status,
                            "next_fire_at": ref.next_fire_at} for ref in applied.reminder_refs)
        changes.extend({"kind": "reminder", "id": change.id, "status": change.action,
                        "next_fire_at": change.next_fire_at} for change in result.changes)
        status = result.outcome
        summary = {"succeeded": "操作成功", "partial": "部分完成", "failed": "操作失败"}[status]
        if result.calendar_review:
            # 生成提案成功不代表日程已写入。只描述当时的结果，不转交电脑的确认材料。
            if status == "succeeded":
                status = "needs_attention"
            summary = "本次日程提案未应用，请在电脑核对当前状态"
        elif (status == "succeeded" and result.operation in ("tasks.update", "batch.prepare")
              and result.impacts and not changes and not result.request_id and not result.receipt_id):
            # 原时段与提议时段相同，日历只返回影响说明，没有待确认提案或写入回执。
            status = "unchanged"
            summary = "安排未变化，未写入事务"
        if result.error:
            reason = "权限不足" if result.error.code == "forbidden" else result.error.code
            summary += f"（{reason}）"
        if result.items:
            # 失败子项没有变更引用，沿用审批卡从 1 开始的项次供用户核对。
            failed = [str(sub.index + 1) for sub in result.items if sub.outcome == "failed"]
            summary += f"（{len(result.items) - len(failed)}/{len(result.items)} 项成功）"
            if failed:
                summary += f"第 {'、'.join(failed)} 项未生效"
        operations.append({"operation": result.operation, "status": status,
                           "summary": summary, "changes": changes})
    return {"run_id": run_id, "operations": operations}
