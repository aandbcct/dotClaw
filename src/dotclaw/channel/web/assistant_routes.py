"""独立助理工作区HTTP接入、只读历史与明确重试动作。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
import logging
import sqlite3

from fastapi import APIRouter, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ...bootstrap.application_host import ApplicationHost
from ...llm.media import MediaError
from ...media.extract import extract
from ...assistant.entry_service import AssistantPrepareError
from ...assistant.history.models import HistoryReadQuery, HistorySearchQuery
from ...assistant.history.repository import HistoryConflict, HistoryNotFound, HistoryValidationError
from ...assistant.history.service import HistoryBudgetTooSmall
from ...assistant.history.views import AssistantHistoryViews
from ...assistant.service import AssistantConfigurationError, AssistantRequestNotFound, AssistantRequestSourceError
from ...assistant.sqlite_repository import AssistantRequestConflict
from ...personal_tasks.repository import NotificationNotFound, PersonalTaskStorageError
from ...personal_tasks.notification_access import FollowupAccessDenied
from ...runtime.application.dto import RunAcceptedEvent
from ...runtime.application.ports import RunPersistenceError
from ...runtime.application.run_coordinator import RunNotRecoverableError, SessionBusyError
from ...runtime.domain.cancellation import CancellationDisposition
from .activity import _observation_activity
from .schemas import AssistantMessageRequest, AssistantSettingsRequest, SSEEvent, SSEEventType
from .sse import SSEOutputAdapter, SSEStreamingResponse, result_event

logger = logging.getLogger("dotclaw.channel.web.assistant")
router = APIRouter(prefix="/api/v1/assistant")

_HTTP_ERRORS = (HistoryBudgetTooSmall, HistoryNotFound, HistoryConflict, HistoryValidationError,
                AssistantRequestNotFound, AssistantRequestSourceError, AssistantRequestConflict,
                AssistantPrepareError, AssistantConfigurationError, SessionBusyError,
                RunNotRecoverableError, NotificationNotFound, PersonalTaskStorageError,
                RunPersistenceError, OSError, sqlite3.Error, ValueError)


class AssistantCancelInput(BaseModel):
    """独立助理当前运行的停止原因。"""
    model_config = ConfigDict(extra="forbid", strict=True)
    reason: str = Field(default="用户从助理入口停止运行", min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("停止原因不能为空白")
        return value


def _error(error: Exception) -> JSONResponse:
    """按业务边界映射错误；不把存储故障伪装成无历史或请求未执行。"""
    if isinstance(error, HistoryBudgetTooSmall):
        return JSONResponse({"error": {"code": error.code, "message": str(error), "min_tokens": error.min_tokens}}, status_code=400)
    if isinstance(error, FollowupAccessDenied):
        code, message, status = "forbidden", "无权引用该主动消息", 403
    elif isinstance(error, (HistoryNotFound, AssistantRequestNotFound, AssistantRequestSourceError, NotificationNotFound)):
        code, message, status = "not_found", "引用的历史、通知或运行不存在", 404
    elif isinstance(error, (HistoryConflict, AssistantRequestConflict, SessionBusyError, RunNotRecoverableError)):
        code, message, status = "request_conflict", str(error), 409
    elif isinstance(error, HistoryValidationError):
        code, message, status = "invalid_request", str(error), 400
    elif isinstance(error, (PersonalTaskStorageError, RunPersistenceError, OSError, sqlite3.Error, AssistantPrepareError, AssistantConfigurationError, ValueError)):
        logger.error("助理接口暂时不可用", exc_info=error)
        code, message, status = "unavailable", "资料保存或运行接入暂时不可用；已提交的输入请保留原请求标识重试", 503
    else:
        code, message, status = "invalid_request", str(error), 400
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


async def _respond(operation: Awaitable[dict | BaseModel]) -> JSONResponse:
    try:
        return JSONResponse(jsonable_encoder(await operation))
    except _HTTP_ERRORS as error:
        return _error(error)


async def _state(host: ApplicationHost) -> dict:
    await host.assistant_entry_service.reconcile()
    state = await AssistantHistoryViews(host.assistant_history_service).state(host.preferred_chat_model)
    active = state["active_turn"]
    if active and active["phase"] == "preparing" and active["error_code"] == "prepare_failed":
        repository = host.assistant_history_service.repository
        turn = await repository.find_turn("personal", run_id=active["run_id"])
        if turn and turn.client_request_id.startswith("mobile/"):
            active["can_retry_mobile"] = True
            # 原请求可只写“按上次的办”。按保存的目标取回本人可见的标题或原文，绝不回传冻结请求。
            if target := turn.continue_ref:
                preview = target.model_dump()
                if target.kind == "turn":
                    source = await repository.get_turn("personal", target.id)
                    if source:
                        preview.update(label=source.user_text[:80], at=source.accepted_at)
                elif target.kind == "episode":
                    episode = await repository.get_episode("personal", target.id)
                    if episode:
                        preview.update(label=episode.title, at=episode.started_at)
                else:
                    topic = await repository.get_topic("personal", target.id)
                    if topic:
                        preview.update(label=topic.title, at=topic.created_at)
                active["mobile_continue"] = preview
    state["organizing"] = await _organizing(host)
    return state


async def _organizing(host: ApplicationHost) -> dict:
    status = await host.assistant_history_organizer.status()
    status["failed_batch_ids"] = await AssistantHistoryViews(host.assistant_history_service).failed_batch_ids()
    return status


@router.get("/state")
async def get_state(request: Request) -> JSONResponse:
    """以SQLite原文和真实运行结算恢复工作区，不创建会话或启动整理。"""
    return await _respond(_state(request.app.state.host))


_SCREENSHOT_SIGNATURES = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}


@router.post("/screenshot")
async def post_screenshot(request: Request) -> JSONResponse:
    """只读选定模型，图片及结果均不进入助理运行、历史和诊断。"""
    headers = {"Cache-Control": "no-store"}

    def failure(status: int, code: str, message: str) -> JSONResponse:
        return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)

    media_type = request.headers.get("content-type", "").lower()
    if media_type not in _SCREENSHOT_SIGNATURES:
        return failure(415, "invalid_image", "仅支持一张 PNG 或 JPEG 截图。")
    image = bytearray()
    async for chunk in request.stream():
        if len(image) + len(chunk) > 5 * 1024 * 1024:
            return failure(413, "image_too_large", "截图不能超过 5 MiB。")
        image.extend(chunk)
    if not image.startswith(_SCREENSHOT_SIGNATURES[media_type]):
        return failure(400, "invalid_image", "截图为空或文件头与图片类型不符。")

    host = request.app.state.host
    history = host.assistant_history_service
    expected = request.query_params.get("expected_model", "")

    async def check_model() -> JSONResponse | None:
        try:
            state = await history.repository.get_state(history.assistant_id)
        except (HistoryNotFound, sqlite3.Error, OSError, ValueError):
            return failure(503, "model_unavailable", "无法读取助理模型设置，请稍后重试。")
        if (state.model_id or host.preferred_chat_model) != expected:
            return failure(409, "model_conflict", "助理模型与选图时不一致，截图未转发。请刷新并确认模型后重新选图。")
        if expected not in host.chat_models:
            return failure(409, "model_unavailable", "当前助理模型不可用，请重新选择。")
        return None

    if unavailable := await check_model():
        return unavailable
    try:
        material = await asyncio.to_thread(extract, "screenshot." + media_type.removeprefix("image/"), bytes(image))
    except ValueError as error:
        return failure(400, "invalid_image", str(error))

    # 解码期间助理可能切换模型，转发前再次核对用户确认的选择。
    if unavailable := await check_model():
        return unavailable
    try:
        text = await host.llm_proxy.ask_media(
            expected, "只核对截图里的时间与对应事项，用中文纯文本简短列出。模糊或缺失的字段请向用户追问。",
            [], "", material.image, material.media_type,
        )
    except MediaError as error:
        if error.code in ("vision_unavailable", "unsupported_driver"):
            return failure(409, "vision_unavailable", "当前模型未启用截图识别，请选择支持图片的模型。")
        if error.code in ("model_unavailable", "rate_limited"):
            return failure(409 if error.status == 409 else 503, "model_unavailable", "当前助理模型暂不可用，请稍后重试。")
        if error.code == "media_rejected":
            return failure(502, "image_rejected", "模型服务拒绝了截图，请检查图片或更换模型。")
        if error.code == "empty_result":
            return failure(502, "empty_result", "模型未返回有效核对内容，请换一张清晰截图或更换模型。")
        return failure(502, "vision_failed", "模型服务暂时无法核对截图，请稍后重试。")
    return JSONResponse({"text": text}, headers=headers)


@router.post("/messages", response_model=None)
async def post_message(payload: AssistantMessageRequest, request: Request) -> StreamingResponse | JSONResponse:
    """响应建立前接受并prepare，生产者先accepted，重复请求只观察旧运行。"""
    host = request.app.state.host
    if payload.client_request_id.startswith("mobile/"):
        return _error(HistoryValidationError("请使用本机客户端请求标识"))
    try:
        accepted = await host.assistant_entry_service.accept(payload.content, payload.client_request_id,
                                                            payload.reply_to_notification_id, payload.continue_ref)
    except _HTTP_ERRORS as error:
        return _error(error)
    adapter = SSEOutputAdapter(assistant_accepted=accepted)

    async def finish_turn(event: SSEEvent) -> None:
        execution_id = await AssistantHistoryViews(host.assistant_history_service).background_execution_id(accepted.turn_id)
        if execution_id:
            event.data["background_execution_id"] = execution_id
        await adapter.finish(event)

    async def produce() -> None:
        try:
            await adapter.on_run_accepted(RunAcceptedEvent(host.assistant_entry_service.foreground_scope, accepted.run_id))
            if accepted.duplicate:
                # 不抢占旧端口、不重放token、不为重接启动第二个用户驱动。
                async for observation in host.session_interaction.watch_run_by_id(accepted.run_id):
                    await host.assistant_entry_service.reconcile(accepted.run_id)
                    event = SSEEvent(SSEEventType.RUN_SNAPSHOT, _observation_activity(observation).model_dump(mode="json"), str(observation.cursor))
                    if observation.terminal:
                        await finish_turn(event)
                        return
                    await adapter.publish(event)
                return
            result = await host.assistant_entry_service.drive(accepted.run_id, adapter)
            event = result_event(None, result, observing=True)
            if result.state.is_ended():
                await finish_turn(event)
            else:
                await adapter.finish(event)
        except Exception:
            # SSE已开始后不能改HTTP状态；保留服务端诊断并明确通知同步失败。
            logger.exception("助理消息流失败 run_id=%s", accepted.run_id)
            await adapter.finish(SSEEvent(SSEEventType.STREAM_ERROR, {
                "run_id": accepted.run_id, "status": "failed",
                "error": {"code": "unavailable", "message": "运行或原文同步暂时不可用，请查询原运行状态", "retryable": True},
            }))

    return SSEStreamingResponse(adapter, produce, request.app.state.submission_tasks, observer_only=accepted.duplicate)


@router.patch("/settings")
async def patch_settings(payload: AssistantSettingsRequest, request: Request) -> JSONResponse:
    async def update() -> dict:
        try:
            await request.app.state.host.assistant_entry_service.set_model(payload.model_id)
        except ValueError as error:
            raise HistoryValidationError(str(error)) from error
        return {"model_id": payload.model_id}
    return await _respond(update())


@router.get("/episodes")
async def get_episodes(request: Request, before: str | None = Query(default=None, min_length=1, max_length=200), limit: int = Query(default=20, ge=1, le=50)) -> JSONResponse:
    return await _respond(AssistantHistoryViews(request.app.state.host.assistant_history_service).episodes(before, limit))


@router.get("/episodes/{episode_id}/turns")
async def get_turns(episode_id: str, request: Request, before_seq: int | None = Query(default=None, ge=1), limit: int = Query(default=30, ge=1, le=100)) -> JSONResponse:
    async def read() -> dict:
        await request.app.state.host.assistant_entry_service.reconcile()
        return await AssistantHistoryViews(request.app.state.host.assistant_history_service).turns(episode_id, before_seq, limit)
    return await _respond(read())


@router.get("/topics")
async def get_topics(request: Request, query: str = Query(default="", max_length=500), cursor: str | None = Query(default=None, min_length=1, max_length=2048), limit: int = Query(default=20, ge=1, le=50)) -> JSONResponse:
    return await _respond(AssistantHistoryViews(request.app.state.host.assistant_history_service).topics(query, cursor, limit))


@router.get("/topics/{topic_id}")
async def get_topic(topic_id: str, request: Request) -> JSONResponse:
    return await _respond(AssistantHistoryViews(request.app.state.host.assistant_history_service).topic(topic_id))


@router.get("/topics/{topic_id}/sources")
async def get_sources(topic_id: str, request: Request, cursor: str | None = Query(default=None, min_length=1, max_length=8192), limit: int = Query(default=30, ge=1, le=50)) -> JSONResponse:
    return await _respond(AssistantHistoryViews(request.app.state.host.assistant_history_service).sources(topic_id, cursor, limit))


@router.post("/history/search")
async def search_history(payload: HistorySearchQuery, request: Request) -> JSONResponse:
    return await _respond(request.app.state.host.assistant_history_service.search(payload))


@router.post("/history/read")
async def read_history(payload: HistoryReadQuery, request: Request) -> JSONResponse:
    return await _respond(request.app.state.host.assistant_history_service.read(payload))


@router.get("/history/status")
async def get_history_status(request: Request) -> JSONResponse:
    """只读整理与索引积压，工作区可独立刷新简短状态。"""
    return await _respond(_organizing(request.app.state.host))


@router.get("/history/batches/{batch_id}")
async def get_batch(batch_id: str, request: Request) -> JSONResponse:
    return await _respond(request.app.state.host.assistant_history_organizer.get_status(batch_id))


@router.post("/history/batches/{batch_id}/retry")
async def retry_batch(batch_id: str, request: Request) -> JSONResponse:
    return await _respond(request.app.state.host.assistant_history_organizer.retry(batch_id))


@router.post("/history/turns/{turn_id}/retry-index")
async def retry_turn_index(turn_id: str, request: Request) -> JSONResponse:
    return await _respond(request.app.state.host.assistant_history_organizer.retry_turn_index(turn_id))


@router.post("/history/topics/{topic_id}/retry-index")
async def retry_topic_index(topic_id: str, request: Request) -> JSONResponse:
    return await _respond(request.app.state.host.assistant_history_organizer.retry_topic_index(topic_id))


@router.post("/runs/{run_id}/cancel")
async def cancel_assistant_run(run_id: str, payload: AssistantCancelInput, request: Request) -> JSONResponse:
    try:
        receipt = await request.app.state.host.assistant_entry_service.cancel(run_id, payload.reason)
    except _HTTP_ERRORS as error:
        return _error(error)
    if receipt.disposition is CancellationDisposition.NOT_FOUND:
        return _error(HistoryNotFound(run_id))
    if receipt.disposition is CancellationDisposition.COMMITTING_SUCCESS:
        return _error(HistoryConflict("运行正在提交结果，无法取消"))
    return JSONResponse(receipt.to_dict(), status_code=200 if receipt.disposition is CancellationDisposition.ALREADY_ENDED else 202)


@router.post("/runs/{run_id}/abandon")
async def abandon_assistant_run(run_id: str, request: Request) -> JSONResponse:
    async def abandon() -> BaseModel:
        await request.app.state.host.assistant_entry_service.abandon(run_id)
        return _observation_activity(await request.app.state.host.session_interaction.snapshot_run_by_id(run_id))
    return await _respond(abandon())


@router.get("/results")
async def get_assistant_results(request: Request, run_id: str = Query(min_length=1, max_length=200)) -> JSONResponse:
    async def read() -> BaseModel:
        await request.app.state.host.assistant_entry_service.reconcile(run_id)
        return await request.app.state.host.assistant_service.get_run_results("personal", run_id)
    return await _respond(read())


@router.get("/requests/{request_id}/proposal")
async def get_assistant_proposal(request_id: str, request: Request, version: int = Query(ge=1), hash: str = Query(pattern=r"^[0-9a-f]{64}$")) -> JSONResponse:
    return await _respond(request.app.state.host.assistant_service.get_proposal("personal", request_id, version, hash))
