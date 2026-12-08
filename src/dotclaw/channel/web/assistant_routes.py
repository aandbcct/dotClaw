"""自然语言助理固定会话与只读结果路由。"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ...bootstrap.application_host import ApplicationHost
from ...assistant.entry_service import AssistantSessionInvalidError, AssistantSessionMissingError
from ...assistant.models import AssistantProposalPreview, AssistantRunResults
from ...assistant.service import (
    ASSISTANT_SESSION_ID,
    AssistantConfigurationError,
    AssistantRequestNotFound,
    AssistantRequestSourceError,
)
from ...assistant.sqlite_repository import AssistantRequestConflict
from ...assistant.history.repository import HistoryConflict, HistoryNotFound
from ...personal_tasks.repository import PersonalTaskStorageError
from ...runtime.domain.facts import MessageRole
from ...runtime.domain.cancellation import CancellationDisposition
from ...runtime.application.run_coordinator import RunNotRecoverableError, SessionBusyError
from ...runtime.application.ports import RunPersistenceError
from ...session.session import Session
from .schemas import ReplyToNotificationResponse, SessionDetailResponse, SessionMessageResponse, WebErrorCode

logger = logging.getLogger("dotclaw.channel.web.assistant")
router = APIRouter()


class AssistantCancelInput(BaseModel):
    """独立助理当前运行的停止原因。"""

    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="用户从助理入口停止运行", min_length=1, max_length=500)


@router.post("/api/v1/assistant/runs/{run_id}/cancel")
async def cancel_assistant_run(run_id: str, payload: AssistantCancelInput, request: Request) -> JSONResponse:
    """只控制有真实助理轮次关联的当前前台运行。"""
    try:
        receipt = await request.app.state.host.assistant_entry_service.cancel(run_id, payload.reason)
    except HistoryNotFound:
        return _error(404, WebErrorCode.RUN_NOT_FOUND, "助理运行不存在")
    except HistoryConflict:
        return _error(409, WebErrorCode.SESSION_BUSY, "该运行不是当前前台轮次")
    except (PersonalTaskStorageError, RunPersistenceError, OSError) as error:
        logger.error("助理停止状态同步失败: %s", error)
        return _error(503, WebErrorCode.INTERNAL_ERROR, "停止请求或原文同步暂时不可用，请查询原运行状态")
    if receipt.disposition is CancellationDisposition.NOT_FOUND:
        return _error(404, WebErrorCode.RUN_NOT_FOUND, "助理运行尚未准备成功")
    if receipt.disposition is CancellationDisposition.COMMITTING_SUCCESS:
        return _error(409, WebErrorCode.COMMITTING_SUCCESS, "运行正在提交结果，无法取消")
    return JSONResponse(receipt.to_dict(), status_code=200 if receipt.disposition is CancellationDisposition.ALREADY_ENDED else 202)


@router.post("/api/v1/assistant/runs/{run_id}/abandon")
async def abandon_assistant_run(run_id: str, request: Request) -> JSONResponse:
    """复用运行协调器的放弃条件，并在响应前补历史结算。"""
    try:
        result = await request.app.state.host.assistant_entry_service.abandon(run_id)
    except HistoryNotFound:
        return _error(404, WebErrorCode.RUN_NOT_FOUND, "助理运行不存在")
    except (HistoryConflict, SessionBusyError):
        return _error(409, WebErrorCode.SESSION_BUSY, "当前运行不能放弃")
    except RunNotRecoverableError:
        return _error(409, WebErrorCode.RUN_NOT_RECOVERABLE, "只能放弃当前可恢复运行")
    except (PersonalTaskStorageError, RunPersistenceError, OSError) as error:
        logger.error("助理放弃状态同步失败: %s", error)
        return _error(503, WebErrorCode.INTERNAL_ERROR, "放弃请求或原文同步暂时不可用，请查询原运行状态")
    return JSONResponse(result.to_dict())


async def assistant_session_detail(host: ApplicationHost, session: Session) -> SessionDetailResponse:
    """用已保存的root运行输入关联恢复助理历史引用。"""
    links = await host.notification_service.list_reply_notifications(session.id)
    references: dict[str, ReplyToNotificationResponse] = {}
    if links:
        for conversation in session.conversations:
            if not conversation.agent_run_ids:
                continue
            run = await host.session_interaction.get_run(session.id, conversation.agent_run_ids[0])
            if run is None:
                continue
            notification = links.get(run.input_message_id)
            if notification is not None:
                notification_id, title, body = notification
                references[conversation.conversation_id] = ReplyToNotificationResponse(
                    notification_id=notification_id,
                    title=title,
                    body=body,
                )

    messages: list[SessionMessageResponse] = []
    for conversation in session.conversations:
        messages.extend((
            SessionMessageResponse(
                id=conversation.conversation_id,
                role=MessageRole.USER,
                content=conversation.user_query,
                created_at=conversation.created_at,
                reply_to_notification=references.get(conversation.conversation_id),
            ),
            SessionMessageResponse(
                id=f"{conversation.conversation_id}:assistant",
                role=MessageRole.ASSISTANT,
                content=conversation.final_answer,
                created_at=conversation.created_at,
                run_ids=list(conversation.agent_run_ids),
            ),
        ))
    return SessionDetailResponse(
        id=session.id,
        title=session.title,
        archived=session.archived,
        agent_id=session.agent_id,
        model=session.model,
        created_at=session.created_at,
        updated_at=session.updated_at,
        messages=messages,
    )


def _error(status_code: int, code: WebErrorCode, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code.value, "message": message}})


@router.post("/api/v1/assistant/session", response_model=SessionDetailResponse)
async def ensure_assistant_session(request: Request) -> SessionDetailResponse | JSONResponse:
    """确保助理固定会话存在并同步已结束控制。"""
    host = request.app.state.host
    try:
        session = await host.assistant_entry_service.ensure_session()
        await host.assistant_service.reconcile_controls(ASSISTANT_SESSION_ID)
    except AssistantSessionMissingError as error:
        logger.error("助理业务数据缺少固定会话: %s", error)
        return _error(409, WebErrorCode.ASSISTANT_SESSION_MISSING, "助理会话记录缺失，请检查存储")
    except AssistantSessionInvalidError as error:
        logger.error("固定助理会话不可用: %s", error)
        return _error(500, WebErrorCode.INTERNAL_ERROR, "助理会话暂时无法打开")
    except (AssistantConfigurationError, PersonalTaskStorageError, OSError, ValueError) as error:
        logger.error("助理入口读取失败: %s", error)
        return _error(500, WebErrorCode.INTERNAL_ERROR, "助理会话暂时无法读取")
    return await assistant_session_detail(host, session)


@router.get("/api/v1/assistant/results", response_model=AssistantRunResults)
async def get_assistant_results(
    request: Request,
    run_id: str = Query(min_length=1, max_length=200),
) -> AssistantRunResults | JSONResponse:
    """按真实助理轮次补结算并返回已持久化回执与结果快照。"""
    host = request.app.state.host
    try:
        await host.assistant_entry_service.reconcile(run_id)
        return await host.assistant_service.get_run_results("personal", run_id)
    except (AssistantRequestSourceError, HistoryNotFound):
        return _error(404, WebErrorCode.RUN_NOT_FOUND, "运行不存在或不属于助理会话")
    except (AssistantConfigurationError, PersonalTaskStorageError, OSError, ValueError) as error:
        logger.error("助理运行结果读取失败: %s", error)
        return _error(500, WebErrorCode.INTERNAL_ERROR, "助理运行结果暂时无法读取")


@router.get("/api/v1/assistant/requests/{request_id}/proposal", response_model=AssistantProposalPreview)
async def get_assistant_proposal(
    request_id: str,
    request: Request,
    version: int = Query(ge=1),
    hash: str = Query(pattern=r"^[0-9a-f]{64}$"),
) -> AssistantProposalPreview | JSONResponse:
    """仅返回版本与哈希匹配的已保存提案快照。"""
    host = request.app.state.host
    try:
        return await host.assistant_service.get_proposal("personal", request_id, version, hash)
    except AssistantRequestNotFound:
        return _error(404, WebErrorCode.INVALID_REQUEST, "助理请求不存在")
    except AssistantRequestConflict:
        return _error(409, WebErrorCode.REQUEST_CONFLICT, "提案已变化，请刷新后重试")
    except AssistantRequestSourceError:
        return _error(404, WebErrorCode.RUN_NOT_FOUND, "提案来源运行不存在")
    except (AssistantConfigurationError, PersonalTaskStorageError, OSError, ValueError) as error:
        logger.error("助理提案读取失败: %s", error)
        return _error(500, WebErrorCode.INTERNAL_ERROR, "助理提案暂时无法读取")
