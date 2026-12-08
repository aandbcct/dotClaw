"""dotClaw 本地 GUI 的 FastAPI 应用与 HTTP/SSE 适配。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit, urlunsplit

from fastapi import FastAPI, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from ...bootstrap.application_host import ApplicationHost
from ...bootstrap.session_interaction import (
    ReservedAssistantSessionError,
    SessionDeletionRejected,
    UnknownIdentityError,
)
from ...assistant.entry_service import AssistantSessionInvalidError, AssistantSessionMissingError
from ...assistant.history.repository import HistoryNotFound
from ...assistant.service import ASSISTANT_AGENT_ID, ASSISTANT_SESSION_ID
from ...common.logging_setup import exception_diagnostic
from ...runtime.application.run_coordinator import RunNotRecoverableError, SessionBusyError
from ...runtime.application.dto import RunResult
from ...runtime.domain.scope import RunScopeKind
from ...runtime.application.run_watch_service import RunObservation, RunWatchCursor
from ...runtime.application.ports import RUN_SCOPE_MISMATCH_REASON, RunPersistenceError
from ...runtime.domain.cancellation import CancellationDisposition, CancellationPhase
from ...runtime.domain.events import RunEvent, RunEventType
from ...runtime.domain.facts import AgentRun, JSONMap, MessageRole, RunError, RunErrorCode, RunMessage, RunMessageKind
from ...runtime.domain.state import RunOutcome, Suspended
from ...session.session import Conversation, Session
from ...personal_tasks.repository import (PersonalTaskNotFound, PersonalTaskStorageError, PersonalTaskVersionConflict,
    ReminderNotFound, ReminderVersionConflict, InvalidReminderInput, InvalidReminderTransition,
    NotificationNotFound, NotificationDeliveryConflict)
from ...personal_tasks.service import InvalidPersonalTaskInput, InvalidPersonalTaskTransition
from .schemas import (
    CancelSessionRequest,
    CancellationActivityResponse,
    CreateSessionRequest,
    AgentOptionResponse,
    ResolveApprovalRequest,
    RunActivityResponse,
    RunStepResponse,
    RuntimeSettingsResponse,
    GeneralSettingResponse,
    McpServerSettingResponse,
    ModelSettingResponse,
    SkillSettingResponse,
    SSEEvent,
    SSEEventType,
    SessionDetailResponse,
    SessionMessageResponse,
    SessionSummaryResponse,
    SubmitMessageRequest,
    ToolExecutionResponse,
    ToolSettingResponse,
    ToggleSettingRequest,
    UpdateSessionRequest,
    WebErrorCode,
    WebRunStatus,
    WorkspaceOptionsResponse,
    SwitchModelRequest,
    SearchHitResponse,
    SearchSessionsResponse,
)
from .sse import SSEOutputAdapter, encode_sse_event
from .personal_task_routes import router as personal_task_router
from .reminder_routes import router as reminder_router
from .notification_routes import router as notification_router
from .assistant_routes import assistant_session_detail, router as assistant_router
from .followup_routes import router as followup_router
from .background_routes import router as background_router

logger = logging.getLogger("dotclaw.channel.web")

HostFactory = Callable[[], Awaitable[ApplicationHost]]
_DEFAULT_CANCEL_REASON = "用户从 GUI 停止运行"
_LOCAL_WEB_HOST = "127.0.0.1"
_DEFAULT_WEB_PORT = 8765


def create_app(
    *,
    host_factory: HostFactory | None = None,
    frontend_dir: Path | None = None,
) -> FastAPI:
    """创建可注入 Host 工厂的本地 Web 应用。"""
    factory: HostFactory = host_factory or ApplicationHost.build

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """持有唯一 ApplicationHost，退出时先请求停止再有界等待提交。"""
        host = await factory()
        _load_runtime_preferences(host)
        app.state.host = host
        app.state.submission_tasks = set()
        try:
            yield
        finally:
            # 先让宿主拒绝新提交并请求停止，不能在此无限等待仍阻塞的生产者。
            await host.shutdown()
            tasks = _submission_tasks(app)
            if tasks:
                await asyncio.wait(tuple(tasks), timeout=1.0)

    app = FastAPI(title="dotClaw GUI", version="0.1.0", lifespan=lifespan)
    app.include_router(assistant_router)
    app.include_router(followup_router)
    app.include_router(background_router)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request,
        error: RequestValidationError,
    ) -> JSONResponse:
        """把框架校验详情收敛为不泄露内部结构的稳定错误。"""
        if request.url.path.startswith("/api/v1/background/"):
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"error": {"code": "invalid_arguments", "message": "请求参数无效"}},
            )
        del request, error
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            WebErrorCode.INVALID_REQUEST,
            "请求参数无效",
        )

    @app.exception_handler(PersonalTaskNotFound)
    async def personal_task_not_found_handler(request: Request, error: PersonalTaskNotFound) -> JSONResponse:
        del request, error
        return _error_response(404, WebErrorCode.PERSONAL_TASK_NOT_FOUND, "事务不存在")

    @app.exception_handler(PersonalTaskVersionConflict)
    async def personal_task_conflict_handler(request: Request, error: PersonalTaskVersionConflict) -> JSONResponse:
        del request, error
        return _error_response(409, WebErrorCode.PERSONAL_TASK_VERSION_CONFLICT, "事务已被修改，请刷新后重试")

    @app.exception_handler(InvalidPersonalTaskTransition)
    async def personal_task_transition_handler(request: Request, error: InvalidPersonalTaskTransition) -> JSONResponse:
        del request, error
        return _error_response(409, WebErrorCode.PERSONAL_TASK_INVALID_TRANSITION, "当前状态不允许此操作")

    @app.exception_handler(InvalidPersonalTaskInput)
    async def personal_task_input_handler(request: Request, error: InvalidPersonalTaskInput) -> JSONResponse:
        del request
        return _error_response(422, WebErrorCode.INVALID_REQUEST, str(error))

    @app.exception_handler(PersonalTaskStorageError)
    async def personal_task_storage_handler(request: Request, error: PersonalTaskStorageError) -> JSONResponse:
        del request
        logger.error("个人事务存储失败", exc_info=error)
        return _error_response(500, WebErrorCode.PERSONAL_TASK_STORAGE_FAILED, "事务暂时无法保存或读取")

    @app.exception_handler(ReminderNotFound)
    async def reminder_not_found_handler(request: Request, error: ReminderNotFound) -> JSONResponse:
        del request, error
        return _error_response(404, WebErrorCode.REMINDER_NOT_FOUND, "提醒不存在")

    @app.exception_handler(ReminderVersionConflict)
    async def reminder_conflict_handler(request: Request, error: ReminderVersionConflict) -> JSONResponse:
        del request, error
        return _error_response(409, WebErrorCode.REMINDER_VERSION_CONFLICT, "提醒已被修改，请刷新后重试")

    @app.exception_handler(InvalidReminderTransition)
    async def reminder_transition_handler(request: Request, error: InvalidReminderTransition) -> JSONResponse:
        del request
        return _error_response(409, WebErrorCode.REMINDER_INVALID_TRANSITION, str(error))

    @app.exception_handler(InvalidReminderInput)
    async def reminder_input_handler(request: Request, error: InvalidReminderInput) -> JSONResponse:
        del request
        return _error_response(422, WebErrorCode.INVALID_REQUEST, str(error))

    @app.exception_handler(NotificationNotFound)
    async def notification_not_found_handler(request: Request, error: NotificationNotFound) -> JSONResponse:
        del request, error
        return _error_response(404, WebErrorCode.NOTIFICATION_NOT_FOUND, "通知不存在")

    @app.exception_handler(NotificationDeliveryConflict)
    async def notification_delivery_conflict_handler(request: Request, error: NotificationDeliveryConflict) -> JSONResponse:
        del request, error
        return _error_response(409, WebErrorCode.NOTIFICATION_DELIVERY_CONFLICT, "通知投递状态冲突")

    @app.get("/api/v1/sessions", response_model=list[SessionSummaryResponse])
    async def list_sessions(request: Request) -> list[SessionSummaryResponse]:
        """按更新时间倒序返回会话摘要。"""
        sessions = await _host(request).session_manager.list_all()
        sessions = [item for item in sessions if item.id != ASSISTANT_SESSION_ID and item.agent_id != ASSISTANT_AGENT_ID]
        sessions.sort(key=lambda item: item.updated_at, reverse=True)
        return [_session_summary(item) for item in sessions]

    @app.get("/api/v1/sessions/search", response_model=SearchSessionsResponse)
    async def search_sessions(
        request: Request,
        q: str = Query(min_length=1, max_length=100),
        archived: Literal["all", "true", "false"] = "all",
        limit: int = Query(default=30, ge=1, le=50),
    ) -> SearchSessionsResponse | JSONResponse:
        """按更新时间顺序扫描标题和完整问答，不创建额外检索索引。"""
        query = q.strip().casefold()
        if not query:
            return _error_response(422, WebErrorCode.INVALID_REQUEST, "搜索词不能为空")
        sessions = await _host(request).session_manager.list_all()
        sessions = [item for item in sessions if item.id != ASSISTANT_SESSION_ID and item.agent_id != ASSISTANT_AGENT_ID]
        sessions.sort(key=lambda item: item.updated_at, reverse=True)
        hits: list[SearchHitResponse] = []
        for session in sessions:
            if archived != "all" and session.archived != (archived == "true"):
                continue
            matched_message = False
            for message in _session_detail(session).messages:
                position = message.content.casefold().find(query)
                if position < 0:
                    continue
                matched_message = True
                hits.append(SearchHitResponse(
                    session_id=session.id, title=session.title,
                    updated_at=session.updated_at, archived=session.archived,
                    message_id=message.id, role=message.role,
                    snippet=message.content[max(0, position - 80):position + len(query) + 80],
                ))
            if not matched_message and query in session.title.casefold():
                hits.append(SearchHitResponse(
                    session_id=session.id, title=session.title,
                    updated_at=session.updated_at, archived=session.archived,
                    snippet=session.title,
                ))
            if len(hits) > limit:
                break
        return SearchSessionsResponse(items=hits[:limit], has_more=len(hits) > limit)

    @app.patch("/api/v1/sessions/{session_id}/model", response_model=SessionSummaryResponse)
    async def switch_session_model(
        session_id: str, payload: SwitchModelRequest, request: Request,
    ) -> SessionSummaryResponse | JSONResponse:
        """通过应用服务在会话租约内重读并切换模型。"""
        try:
            session = await _host(request).session_interaction.switch_model(session_id, payload.model)
        except SessionBusyError:
            return _error_response(409, WebErrorCode.SESSION_BUSY, "会话正在运行，请结束后再切换")
        except LookupError:
            return _session_not_found()
        except ValueError as error:
            return _error_response(422, WebErrorCode.INVALID_REQUEST, str(error))
        return _session_summary(session)

    @app.delete("/api/v1/sessions/{session_id}", status_code=204, response_model=None)
    async def delete_session(session_id: str, request: Request) -> Response:
        """删除完整会话，幂等且保留应用层清理与运行保护。"""
        if session_id == ASSISTANT_SESSION_ID:
            return _error_response(409, WebErrorCode.RESERVED_ASSISTANT_SESSION, "助理固定会话不能删除")
        try:
            await _host(request).session_interaction.delete_session(session_id)
        except (SessionBusyError, SessionDeletionRejected):
            return _error_response(409, WebErrorCode.SESSION_BUSY, "会话仍有未结束运行，请打开会话处理后再删除")
        return Response(status_code=204)

    @app.get("/api/v1/options", response_model=WorkspaceOptionsResponse)
    async def workspace_options(request: Request) -> WorkspaceOptionsResponse:
        """返回新建会话可用的 Agent 与 chat 模型。"""
        host = _host(request)
        identities = host.agent_registry.list_all()
        return WorkspaceOptionsResponse(
            agents=[
                AgentOptionResponse(
                    id=item.agent_id,
                    name=item.agent_name or item.agent_id,
                    description=item.description,
                )
                for item in identities
                if item.agent_id != ASSISTANT_AGENT_ID
            ],
            models=list(host.chat_models),
            default_agent_id=host.session_interaction.default_agent_id,
            default_model=host.preferred_chat_model,
        )

    @app.get("/api/v1/settings", response_model=RuntimeSettingsResponse)
    async def runtime_settings(request: Request) -> RuntimeSettingsResponse:
        """返回模型、工具、Skill 与 MCP 的脱敏运行时快照。"""
        return _runtime_settings(_host(request))

    @app.patch("/api/v1/settings/tools/{tool_name}", response_model=RuntimeSettingsResponse)
    async def toggle_tool(
        tool_name: str, payload: ToggleSettingRequest, request: Request,
    ) -> RuntimeSettingsResponse | JSONResponse:
        """让工具开关立即作用于后续 Run 的工具快照。"""
        host = _host(request)
        executor = host.tool_executor
        if executor is None or not executor.registry.set_enabled(tool_name, payload.enabled):
            return _error_response(status.HTTP_404_NOT_FOUND, WebErrorCode.INVALID_REQUEST, "工具不存在")
        _save_runtime_preferences(host)
        return _runtime_settings(host)

    @app.patch("/api/v1/settings/skills/{skill_name}", response_model=RuntimeSettingsResponse)
    async def toggle_skill(
        skill_name: str, payload: ToggleSettingRequest, request: Request,
    ) -> RuntimeSettingsResponse | JSONResponse:
        """让 Skill 开关立即作用于后续匹配与提示词注入。"""
        host = _host(request)
        registry = host.skill_registry
        if registry is None or not registry.set_enabled(skill_name, payload.enabled):
            return _error_response(status.HTTP_404_NOT_FOUND, WebErrorCode.INVALID_REQUEST, "Skill 不存在")
        _save_runtime_preferences(host)
        return _runtime_settings(host)

    @app.post("/api/v1/settings/mcp/reconnect", response_model=RuntimeSettingsResponse)
    async def reconnect_mcp(request: Request) -> RuntimeSettingsResponse | JSONResponse:
        """重新连接当前配置中的全部 MCP server。"""
        host = _host(request)
        provider = host.mcp_provider
        if provider is None:
            return _error_response(status.HTTP_409_CONFLICT, WebErrorCode.INVALID_REQUEST, "MCP 未启用或未配置 server")
        await provider.reconnect()
        return _runtime_settings(host)

    @app.patch("/api/v1/sessions/{session_id}", response_model=SessionSummaryResponse)
    async def update_session(
        session_id: str, payload: UpdateSessionRequest, request: Request,
    ) -> SessionSummaryResponse | JSONResponse:
        """通过会话交互入口持久化重命名或归档，不改变历史内容。"""
        if session_id == ASSISTANT_SESSION_ID:
            return _error_response(409, WebErrorCode.RESERVED_ASSISTANT_SESSION, "助理固定会话不能修改")
        try:
            session = await _host(request).session_interaction.update_session(
                session_id, title=payload.title, archived=payload.archived,
            )
        except LookupError:
            return _session_not_found()
        except ValueError:
            return _error_response(
                status.HTTP_409_CONFLICT, WebErrorCode.SESSION_BUSY,
                "会话正在运行，请结束后再修改",
            )
        return _session_summary(session)

    @app.post(
        "/api/v1/sessions",
        response_model=SessionSummaryResponse,
        status_code=status.HTTP_201_CREATED,
    )
    async def create_session(
        payload: CreateSessionRequest,
        request: Request,
    ) -> SessionSummaryResponse | JSONResponse:
        """通过现有会话交互入口创建并持久化 Session。"""
        try:
            session = await _host(request).session_interaction.create_session(
                agent_id=payload.agent_id,
                title=payload.title,
                model=payload.model,
            )
        except UnknownIdentityError as error:
            return _error_response(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                WebErrorCode.UNKNOWN_IDENTITY,
                str(error),
            )
        except ReservedAssistantSessionError:
            return _error_response(
                status.HTTP_409_CONFLICT,
                WebErrorCode.RESERVED_ASSISTANT_SESSION,
                "助理固定会话只能通过助理入口管理",
            )
        except ValueError:
            return _error_response(
                status.HTTP_409_CONFLICT,
                WebErrorCode.SESSION_CREATION_FAILED,
                "无法创建 Session",
            )
        return _session_summary(session)

    @app.get(
        "/api/v1/sessions/{session_id}",
        response_model=SessionDetailResponse,
    )
    async def get_session(
        session_id: str,
        request: Request,
    ) -> SessionDetailResponse | JSONResponse:
        """返回会话摘要和已成功投影的完整问答历史。"""
        host = _host(request)
        session = await host.session_manager.load(session_id)
        if session is None:
            return _session_not_found()
        if session_id == ASSISTANT_SESSION_ID:
            return await assistant_session_detail(host, session)
        return _session_detail(session)

    @app.post(
        "/api/v1/sessions/{session_id}/messages",
        response_model=None,
    )
    async def submit_message(
        session_id: str,
        payload: SubmitMessageRequest,
        request: Request,
    ) -> StreamingResponse:
        """提交一条消息，并以 SSE 返回模型增量与唯一终态。"""
        host = _host(request)
        logger.info("web.message.received content_length=%d", len(payload.content), extra={"session_id": session_id})
        if not host.session_manager.exists(session_id):
            return _session_not_found()
        if session_id == ASSISTANT_SESSION_ID:
            try:
                await host.assistant_entry_service.before_submit()
            except (PersonalTaskStorageError, AssistantSessionInvalidError, AssistantSessionMissingError, OSError, ValueError) as error:
                logger.error("助理提交前状态同步失败: %s", error)
                return _error_response(500, WebErrorCode.INTERNAL_ERROR, "助理会话暂时无法提交")
        elif payload.reply_to_notification_id is not None:
            return _error_response(422, WebErrorCode.INVALID_REQUEST, "通知引用仅适用于固定助理会话")

        if payload.reply_to_notification_id is not None:
            try:
                await host.notification_service.get_followup_message(payload.reply_to_notification_id)
            except NotificationNotFound:
                return _error_response(404, WebErrorCode.NOTIFICATION_NOT_FOUND, "跟进通知不存在或已删除")

        async def bind_input_link(input_message_id: str, notification_id: int) -> None:
            await host.notification_service.bind_input_link(
                input_message_id,
                ASSISTANT_SESSION_ID,
                notification_id,
            )

        return _run_stream(
            request,
            session_id,
            lambda adapter: host.session_interaction.submit(
                session_id,
                payload.content,
                adapter,
                reply_to_notification_id=payload.reply_to_notification_id,
                input_link_binder=bind_input_link if payload.reply_to_notification_id is not None else None,
            ),
        )

    @app.get(
        "/api/v1/sessions/{session_id}/activity",
        response_model=RunActivityResponse | None,
    )
    async def get_run_activity(
        session_id: str,
        request: Request,
        run_id: str | None = None,
    ) -> RunActivityResponse | JSONResponse | None:
        """查询当前或指定运行的真实状态和工具执行证据。"""
        host = _host(request)
        if await host.session_manager.load(session_id) is None:
            return _session_not_found()
        try:
            run = await host.session_interaction.get_run(session_id, run_id)
        except (OSError, ValueError, RunPersistenceError) as error:
            return _run_storage_error(error)
        if run is None:
            if run_id is not None:
                return _error_response(404, WebErrorCode.RUN_NOT_FOUND, "运行不存在或不属于此会话")
            return None
        try:
            observation = await host.session_interaction.snapshot_run(session_id, run.run_id)
        except (OSError, ValueError, RunPersistenceError) as error:
            return _run_storage_error(error)
        return _observation_activity(observation)

    @app.get("/api/v1/sessions/{session_id}/runs/{run_id}/events")
    async def watch_run_activity(session_id: str, run_id: str, request: Request) -> Response:
        """先校验游标与归属，响应开始后只持有当前订阅，不取消业务。"""
        service = _host(request).session_interaction
        try:
            raw_cursor = request.headers.get("Last-Event-ID")
            cursor = RunWatchCursor.parse(raw_cursor) if raw_cursor is not None else None
        except ValueError as error:
            return _error_response(422, WebErrorCode.INVALID_CURSOR, str(error))
        try:
            initial = await service.snapshot_run(session_id, run_id)
        except FileNotFoundError:
            return _error_response(404, WebErrorCode.RUN_NOT_FOUND, "运行不存在")
        except (OSError, ValueError, RunPersistenceError) as error:
            return _run_storage_error(error)
        if cursor is not None and (cursor.event_sequence > initial.cursor.event_sequence
                or cursor.control_revision > initial.cursor.control_revision):
            return _error_response(422, WebErrorCode.INVALID_CURSOR, "运行观察游标超出当前事实")
        async def body() -> AsyncIterator[str]:
            try:
                async for observation in service.watch_run(session_id, run_id, cursor):
                    if await request.is_disconnected():
                        return
                    yield encode_sse_event(SSEEvent(SSEEventType.RUN_SNAPSHOT,
                        _observation_activity(observation).model_dump(mode="json"), str(observation.cursor)))
            except (OSError, ValueError, RunPersistenceError) as error:
                logger.error("web.run.watch_failed diagnostic=%s", exception_diagnostic(error))
                yield encode_sse_event(_stream_error_event(session_id))
        return StreamingResponse(body(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/v1/runs/{run_id}/events")
    async def watch_run_by_id(run_id: str, request: Request) -> Response:
        """通过持久运行关系观察父子或后台运行，不接受客户端 scope。"""
        service = _host(request).session_interaction
        try:
            raw_cursor = request.headers.get("Last-Event-ID")
            cursor = RunWatchCursor.parse(raw_cursor) if raw_cursor is not None else None
            initial = await service.snapshot_run_by_id(run_id)
        except FileNotFoundError:
            return _error_response(404, WebErrorCode.RUN_NOT_FOUND, "运行不存在")
        except ValueError as error:
            return _error_response(422, WebErrorCode.INVALID_CURSOR, str(error))
        except (OSError, RunPersistenceError) as error:
            return _run_storage_error(error)
        if cursor is not None and (cursor.event_sequence > initial.cursor.event_sequence
                or cursor.control_revision > initial.cursor.control_revision):
            return _error_response(422, WebErrorCode.INVALID_CURSOR, "运行观察游标超出当前事实")

        async def body() -> AsyncIterator[str]:
            try:
                async for observation in service.watch_run_by_id(run_id, cursor):
                    if await request.is_disconnected():
                        return
                    yield encode_sse_event(SSEEvent(SSEEventType.RUN_SNAPSHOT,
                        _observation_activity(observation).model_dump(mode="json"), str(observation.cursor)))
            except (OSError, ValueError, RunPersistenceError) as error:
                logger.error("web.run.watch_failed diagnostic=%s", exception_diagnostic(error))
                yield encode_sse_event(_stream_error_event(""))

        return StreamingResponse(body(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/v1/sessions/{session_id}/runs/{run_id}/abandon", response_model=RunActivityResponse)
    async def abandon_run(session_id: str, run_id: str, request: Request) -> RunActivityResponse | JSONResponse:
        """严格放弃可恢复运行；归属预检后，协调器在同一租约内重新校验并执行。"""
        host = _host(request)
        if await host.session_manager.load(session_id) is None:
            return _session_not_found()
        owned_run = await host.session_interaction.get_run(session_id, run_id)
        if owned_run is None:
            return _error_response(status.HTTP_404_NOT_FOUND, WebErrorCode.RUN_NOT_FOUND, "运行不存在或不属于此会话")
        if owned_run.scope.kind is RunScopeKind.BACKGROUND:
            return _error_response(409, WebErrorCode.UNSUPPORTED_BACKGROUND_CONTROL, "后台运行本期仅支持停止")
        try:
            result = await host.session_interaction.abandon_run(run_id, only_recoverable=True)
        except SessionBusyError:
            return _error_response(status.HTTP_409_CONFLICT, WebErrorCode.SESSION_BUSY, "会话正在运行，不能放弃")
        except RunNotRecoverableError:
            return _error_response(status.HTTP_409_CONFLICT, WebErrorCode.RUN_NOT_RECOVERABLE, "只能放弃当前可恢复运行")
        if result.state.outcome() is not RunOutcome.ABANDONED:
            return _error_response(status.HTTP_409_CONFLICT, WebErrorCode.RUN_NOT_RECOVERABLE, "运行未被放弃，请查询状态")
        if session_id == ASSISTANT_SESSION_ID:
            try:
                await host.assistant_service.reconcile_controls(session_id)
            except (PersonalTaskStorageError, OSError, ValueError) as error:
                logger.error("放弃运行后助理状态同步失败: %s", error)
                return _error_response(500, WebErrorCode.INTERNAL_ERROR, "助理请求状态暂时无法同步")
        run = await host.session_interaction.get_run(session_id, run_id)
        if run is None:
            return _error_response(status.HTTP_404_NOT_FOUND, WebErrorCode.RUN_NOT_FOUND, "运行记录不存在")
        return _observation_activity(await host.session_interaction.snapshot_run(session_id, run_id))

    @app.post("/api/v1/approvals/{approval_id}", response_model=None)
    async def resolve_approval(
        approval_id: str,
        payload: ResolveApprovalRequest,
        request: Request,
    ) -> StreamingResponse | JSONResponse:
        """提交网页审批决定，并继续以 SSE 返回恢复后的运行。"""
        host = _host(request)
        try:
            approval_run = await host.session_interaction.get_approval_run(approval_id)
        except LookupError:
            return _error_response(404, WebErrorCode.NOT_FOUND, "审批记录不存在")
        except RunPersistenceError as error:
            return _run_storage_error(error)

        if approval_run.scope.kind is RunScopeKind.BACKGROUND:
            return _error_response(409, WebErrorCode.UNSUPPORTED_BACKGROUND_CONTROL, "后台运行本期仅支持停止")

        async def resolve_and_reconcile(adapter: SSEOutputAdapter) -> RunResult:
            result = await host.session_interaction.resolve_approval(approval_id, payload.approved, adapter)
            if result.run_id:
                run = await host.session_interaction.get_run_by_id(result.run_id)
                if run is not None and run.scope.kind is RunScopeKind.ASSISTANT:
                    await _reconcile_assistant_run(host, result.run_id)
            return result

        return _run_stream(
            request,
            approval_run.projection_session_id or "",
            resolve_and_reconcile,
        )

    @app.post("/api/v1/delegations/{child_run_id}/resume", response_model=None)
    async def resume_delegation(
        child_run_id: str,
        request: Request,
    ) -> StreamingResponse | JSONResponse:
        """将已完成的子运行结果回灌并恢复父运行。"""
        host = _host(request)
        child_run = await host.session_interaction.get_run_by_id(child_run_id)
        if child_run is None:
            return _error_response(404, WebErrorCode.RUN_NOT_FOUND, "委派子运行不存在")
        if child_run.scope.kind is RunScopeKind.BACKGROUND:
            return _error_response(409, WebErrorCode.UNSUPPORTED_BACKGROUND_CONTROL, "后台运行本期仅支持停止")
        parent_run = await host.session_interaction.get_run_by_id(child_run.parent_run_id) if child_run.parent_run_id else None
        return _run_stream(
            request,
            parent_run.projection_session_id if parent_run is not None and parent_run.projection_session_id is not None else "",
            lambda adapter: host.session_interaction.resume_delegation(
                child_run_id, adapter,
            ),
        )

    @app.post("/api/v1/runs/{run_id}/resume", response_model=None)
    async def resume_run(run_id: str, request: Request) -> StreamingResponse | JSONResponse:
        """恢复进程重启后留下的未结束运行。"""
        host = _host(request)
        run = await host.session_interaction.get_run_by_id(run_id)
        if run is None:
            return _error_response(404, WebErrorCode.RUN_NOT_FOUND, "运行不存在")
        if run.scope.kind is RunScopeKind.BACKGROUND:
            return _error_response(409, WebErrorCode.UNSUPPORTED_BACKGROUND_CONTROL, "后台运行本期仅支持停止")
        return _run_stream(
            request,
            run.projection_session_id or "",
            lambda adapter: host.session_interaction.resume_run(run_id, adapter),
        )

    @app.post(
        "/api/v1/sessions/{session_id}/cancel",
        status_code=status.HTTP_202_ACCEPTED,
        response_model=None,
    )
    async def cancel_session(
        session_id: str,
        request: Request,
        payload: CancelSessionRequest,
    ) -> JSONMap | JSONResponse:
        """只请求明确目标停止，受理与真实终态使用不同回执。"""
        host = _host(request)
        if await host.session_manager.load(session_id) is None:
            return _session_not_found()
        try:
            receipt = await host.session_interaction.cancel_session(session_id, payload.reason, expected_run_id=payload.run_id)
        except (OSError, ValueError, RunPersistenceError) as error:
            return _run_storage_error(error)
        if receipt.disposition is CancellationDisposition.NOT_FOUND:
            return _error_response(404, WebErrorCode.RUN_NOT_FOUND, "运行不存在")
        if receipt.disposition is CancellationDisposition.COMMITTING_SUCCESS:
            return _error_response(409, WebErrorCode.COMMITTING_SUCCESS, "运行正在提交结果，无法取消")
        ended = receipt.disposition is CancellationDisposition.ALREADY_ENDED
        return JSONResponse({"session_id": session_id, **receipt.to_dict(),
            "status": receipt.outcome.value if ended and receipt.outcome else "cancelling"}, status_code=200 if ended else 202)

    static_directory = frontend_dir or _frontend_dist_directory()
    app.include_router(personal_task_router)
    app.include_router(reminder_router)
    app.include_router(notification_router)
    if (static_directory / "index.html").is_file():
        # API 路由必须先注册；根挂载只负责构建后的前端文件。
        app.mount(
            "/",
            StaticFiles(directory=static_directory, html=True),
            name="frontend",
        )

    return app


def _frontend_dist_directory() -> Path:
    """定位源码工作区中的 Vite 构建目录。"""
    return Path(__file__).resolve().parents[4] / "frontend" / "dist"


def _host(request: Request) -> ApplicationHost:
    """取得 lifespan 已初始化的唯一应用宿主。"""
    return cast(ApplicationHost, request.app.state.host)


def _runtime_settings(host: ApplicationHost) -> RuntimeSettingsResponse:
    """把宿主持有的真实配置和目录投影为脱敏网页数据。"""
    config = host.config
    router = host.router_config
    preferred = host.preferred_chat_model
    models = []
    for name, model in router.models.items():
        provider = router.providers.get(model.provider)
        models.append(ModelSettingResponse(
            name=name,
            provider=model.provider,
            model_id=model.model_id,
            context_window=model.context_window,
            capabilities=list(model.capabilities),
            status=model.status,
            reasoning_mode=model.reasoning.mode,
            api_key_configured=bool(provider and provider.api_key),
            preferred=name == preferred,
        ))

    executor = host.tool_executor
    tools = []
    if executor is not None:
        tools = [
            ToolSettingResponse(
                name=item.name,
                description=item.description,
                source=item.source.value,
                enabled=executor.registry.is_enabled(item.name),
                needs_approval=item.needs_approval or item.name in config.tools.approval_commands,
            )
            for item in executor.registry.catalog_snapshot()
        ]

    skill_registry = host.skill_registry
    skills = []
    if skill_registry is not None:
        skills = [
            SkillSettingResponse(
                name=item.name,
                description=item.truncated_description(100),
                emoji=item.emoji,
                enabled=skill_registry.is_enabled(item.name),
                always_load=item.always_load,
            )
            for item in skill_registry.list_catalog()
        ]

    provider = host.mcp_provider
    states = provider.get_server_states() if provider is not None else {}
    mcp_servers = []
    for server in config.tools.mcp_servers:
        state, detail = states.get(server.name, (None, "未连接"))
        prefix = f"mcp.{server.name}."
        mcp_servers.append(McpServerSettingResponse(
            name=server.name,
            transport=server.transport,
            endpoint=_safe_mcp_endpoint(server.transport, server.command, server.url),
            state=state.value if state is not None else "disconnected",
            detail=detail,
            tool_count=sum(1 for item in tools if item.name.startswith(prefix)),
        ))

    return RuntimeSettingsResponse(
        general=GeneralSettingResponse(
            stream=config.llm.stream,
            max_context_tokens=config.agent.max_context_tokens,
            keep_recent_messages=config.agent.keep_recent_messages,
            exec_timeout=config.tools.exec_timeout,
            scheduler_enabled=config.scheduler.enabled,
        ),
        models=models,
        tools=sorted(tools, key=lambda item: (item.source, item.name)),
        skills=sorted(skills, key=lambda item: item.name),
        mcp_enabled=config.tools.mcp_enabled,
        mcp_servers=mcp_servers,
    )


def _safe_mcp_endpoint(transport: str, command: str, url: str) -> str:
    """隐藏 HTTP 查询参数，避免设置页泄露令牌。"""
    if transport == "stdio":
        return command
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _runtime_preferences_path(host: ApplicationHost) -> Path | None:
    """定位 Web 运行开关文件；测试替身未声明项目根时跳过持久化。"""
    root = getattr(host, "project_root", None)
    return Path(root) / "data" / "web-settings.json" if root is not None else None


def _load_runtime_preferences(host: ApplicationHost) -> None:
    """在网页服务启动时恢复工具与 Skill 的关闭列表。"""
    path = _runtime_preferences_path(host)
    if path is None or not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as error:
        logger.warning("Web 运行设置读取失败，已使用默认状态: %s", error)
        return
    executor = host.tool_executor
    if executor is not None:
        for name in payload.get("disabled_tools", []):
            if isinstance(name, str):
                executor.registry.set_enabled(name, False)
    registry = host.skill_registry
    if registry is not None:
        for name in payload.get("disabled_skills", []):
            if isinstance(name, str):
                registry.set_enabled(name, False)


def _save_runtime_preferences(host: ApplicationHost) -> None:
    """原子写入当前关闭列表，避免进程中断留下半个 JSON 文件。"""
    path = _runtime_preferences_path(host)
    if path is None:
        return
    executor = host.tool_executor
    disabled_tools = []
    if executor is not None:
        disabled_tools = [
            item.name for item in executor.registry.catalog_snapshot()
            if not executor.registry.is_enabled(item.name)
        ]
    registry = host.skill_registry
    disabled_skills = []
    if registry is not None:
        disabled_skills = [
            item.name for item in registry.list_catalog()
            if not registry.is_enabled(item.name)
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({
            "disabled_tools": sorted(disabled_tools),
            "disabled_skills": sorted(disabled_skills),
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _submission_tasks(app: FastAPI) -> set[asyncio.Task[None]]:
    """取得用于保证断连后任务存活的强引用集合。"""
    return cast(set[asyncio.Task[None]], app.state.submission_tasks)


def _run_stream(
    request: Request,
    session_id: str,
    operation: Callable[[SSEOutputAdapter], Awaitable[RunResult]],
) -> StreamingResponse:
    """把提交、审批和恢复统一包装为断连不取消的 SSE 运行。"""
    adapter = SSEOutputAdapter(projection_session_id=session_id or None)

    async def produce() -> None:
        """独立执行运行控制；HTTP 订阅断开不取消任务。"""
        try:
            result = await operation(adapter)
            if result.run_id and result.scope.kind is RunScopeKind.ASSISTANT:
                await _reconcile_assistant_run(_host(request), result.run_id)
            result_session_id: str | None = session_id or None
            if result_session_id is None and result.run_id:
                run = await _host(request).session_interaction.get_run_by_id(result.run_id)
                result_session_id = None if run is None else run.projection_session_id
            if result.run_id and result_session_id is not None:
                observation = await _host(request).session_interaction.snapshot_run(result_session_id, result.run_id)
                if observation.committing:
                    await adapter.finish(_stream_error_event(result_session_id))
                    return
            logger.log(logging.INFO if result.error is None else logging.WARNING, "web.run.result outcome=%s error_code=%s", result.state.outcome().value if result.state.outcome() is not None else "suspended", result.error.code.value if result.error is not None else "null", extra={"session_id": result_session_id or "-", "run_id": result.run_id or "-"})
            await adapter.finish(_result_event(result_session_id, result))
        except Exception as error:
            logger.error(
                "web.run.exception session_id=%s diagnostic=%s",
                session_id,
                exception_diagnostic(error),
            )
            await adapter.finish(_stream_error_event(session_id or ""))

    async def body() -> AsyncIterator[str]:
        """在响应生命周期内消费事件，断连时只关闭订阅。"""
        try:
            async for chunk in adapter.stream():
                yield chunk
        finally:
            adapter.disconnect()

    # 响应body尚未首次迭代就断开，也必须保留已接受工作的生产者。
    task = asyncio.create_task(produce())
    tasks = _submission_tasks(request.app)
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return _DisconnectingStreamingResponse(
        body(),
        adapter=adapter,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _reconcile_assistant_run(host: ApplicationHost, run_id: str) -> None:
    """按是否存在对应原文轮次结算；普通工作台没有助理记录时保持原行为。"""
    try:
        await host.assistant_entry_service.reconcile(run_id)
    except HistoryNotFound:
        return


class _DisconnectingStreamingResponse(StreamingResponse):
    """覆盖整个ASGI生命周期，确保未启动body的取消也释放有界输出队列。"""

    def __init__(self, *args, adapter: SSEOutputAdapter, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._adapter = adapter

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._adapter.disconnect()


def _session_summary(session: Session) -> SessionSummaryResponse:
    """从现有 Session 投影稳定的 Web 摘要。"""
    return SessionSummaryResponse(
        id=session.id,
        title=session.title,
        archived=session.archived,
        agent_id=session.agent_id,
        model=session.model,
        created_at=session.created_at,
        updated_at=session.updated_at,
    )


def _session_detail(session: Session) -> SessionDetailResponse:
    """把每条完整 Conversation 展开为 user/assistant 两条消息。"""
    messages: list[SessionMessageResponse] = []
    conversation: Conversation
    for conversation in session.conversations:
        messages.extend(
            (
                SessionMessageResponse(
                    id=conversation.conversation_id,
                    role=MessageRole.USER,
                    content=conversation.user_query,
                    created_at=conversation.created_at,
                ),
                SessionMessageResponse(
                    id=f"{conversation.conversation_id}:assistant",
                    role=MessageRole.ASSISTANT,
                    content=conversation.final_answer,
                    created_at=conversation.created_at,
                    run_ids=list(conversation.agent_run_ids),
                ),
            )
        )
    summary = _session_summary(session)
    return SessionDetailResponse(**summary.model_dump(), messages=messages)


def _run_activity(
    run: AgentRun,
    events: tuple[RunEvent, ...],
    messages: tuple[RunMessage, ...],
    executing: bool,
    *, observation: RunObservation | None = None,
) -> RunActivityResponse:
    """把运行事实整理为前端可增量刷新的工具执行视图。"""
    calls = {
        call.call_id: call
        for message in messages
        for call in message.tool_calls
    }
    results = {
        message.tool_call_id: message.content
        for message in messages
        if message.kind is RunMessageKind.TOOL_RESULT and message.tool_call_id
    }
    steps: dict[str, ToolExecutionResponse] = {}
    for event in sorted(events, key=lambda item: item.sequence):
        if event.event_type not in {
            RunEventType.TOOL_STARTED,
            RunEventType.TOOL_COMPLETED,
            RunEventType.TOOL_RECOVERY_BLOCKED,
            RunEventType.WAITING_APPROVAL,
            RunEventType.APPROVAL_RESOLVED,
        }:
            continue
        call_id = str(event.data.get("call_id", ""))
        if not call_id:
            continue
        call = calls.get(call_id)
        current = steps.get(call_id)
        if current is None:
            current = ToolExecutionResponse(
                call_id=call_id,
                name=str(event.data.get("tool_name") or (call.name if call is not None else "工具")),
                status="running",
                started_at=event.occurred_at if event.event_type is RunEventType.TOOL_STARTED else "",
                arguments={} if call is None else call.arguments,
            )
            steps[call_id] = current
        if event.event_type is RunEventType.TOOL_STARTED:
            current.name = str(event.data.get("tool_name") or current.name)
            current.started_at = current.started_at or event.occurred_at
            current.status = "running"
            current.completed_at = ""
            current.result = ""
            current.error = ""
        elif event.event_type is RunEventType.WAITING_APPROVAL:
            current.status = "approval_required"
            current.completed_at = ""
            current.result = ""
            current.error = ""
        elif event.event_type is RunEventType.APPROVAL_RESOLVED:
            continue
        elif event.event_type is RunEventType.TOOL_RECOVERY_BLOCKED:
            current.completed_at = event.occurred_at
            current.status = "uncertain"
            current.error = "工具结果待确认：外部操作可能已生效，请先核对。"
        elif event.data.get("status") == "approval_required":
            current.status = "approval_required"
            current.completed_at = ""
            current.result = ""
            current.error = ""
        else:
            current.completed_at = event.occurred_at
            current.status = str(event.data.get("status", "completed"))
            current.result = results.get(call_id, "")
            current.error = str(event.data.get("error_summary", ""))

    approval_id: str | None = None
    approval_call_id: str | None = None
    child_run_id: str | None = None
    committing = observation.committing if observation else False
    cancellation = observation.cancellation if observation else None
    if run.state.is_ended() and not committing:
        outcome = run.state.outcome()
        status_value = outcome.value if outcome is not None else WebRunStatus.FAILED.value
    elif cancellation is not None:
        status_value = WebRunStatus.CANCELLING.value
    elif committing:
        status_value = WebRunStatus.RUNNING.value
    elif run.state.is_waiting_approval() and isinstance(run.state.mode, Suspended):
        status_value = WebRunStatus.WAITING_APPROVAL.value
        approval_id = run.state.mode.control_id
        for event in sorted(events, key=lambda item: item.sequence):
            if event.event_type is RunEventType.WAITING_APPROVAL and event.data.get("approval_id") == approval_id:
                value = event.data.get("call_id")
                approval_call_id = value if isinstance(value, str) and value else None
    elif run.state.is_waiting_delegation() and isinstance(run.state.mode, Suspended):
        status_value = WebRunStatus.WAITING_DELEGATION.value
        child_run_id = run.state.mode.control_id
    elif run.state.is_ended():
        outcome = run.state.outcome()
        status_value = outcome.value if outcome is not None else WebRunStatus.FAILED.value
    else:
        status_value = (
            WebRunStatus.RUNNING.value if executing else WebRunStatus.RECOVERABLE.value
        )
    return RunActivityResponse(
        run_id=run.run_id,
        status=status_value,
        approval_id=approval_id,
        approval_call_id=approval_call_id,
        child_run_id=child_run_id,
        child_run_ids=list(dict.fromkeys(
            value for event in events
            if event.event_type is RunEventType.DELEGATION_SUBMITTED
            and isinstance(value := event.data.get("child_run_id"), str) and value
        )),
        tools=list(steps.values()),
        error=None if committing else run.error,
        steps=_run_steps(run, events, terminal_committed=not committing),
        event_sequence=max((event.sequence for event in events), default=0),
        control_revision=observation.cursor.control_revision if observation else 0,
        generation=observation.generation if observation else "",
        committing=committing,
        cancellation=CancellationActivityResponse(request_id=cancellation.request.request_id,
            requested_at=cancellation.request.requested_at, phase=cancellation.phase,
            pending_operation_count=len(cancellation.pending_operation_ids), pending_child_count=len(cancellation.pending_child_run_ids),
            effect=cancellation.effect, diagnostic="停止尚未完成，请确认相关操作是否已经停止" if cancellation.phase is CancellationPhase.BLOCKED else None) if cancellation else None,
    )


def _observation_activity(observation: RunObservation) -> RunActivityResponse:
    """统一普通GET和SSE的事实投影，屏蔽未完成提交的终态事件。"""
    terminal_types = {RunEventType.RUN_COMPLETED, RunEventType.RUN_CANCELLED, RunEventType.RUN_FAILED, RunEventType.RUN_ABANDONED}
    events = tuple(event for event in observation.events if not observation.committing or event.event_type not in terminal_types)
    return _run_activity(observation.run, events, observation.messages, observation.executing, observation=observation)


def _run_storage_error(error: OSError | ValueError | RunPersistenceError) -> JSONResponse:
    """归属拒绝只匹配稳定标识；磁盘和格式错误保留服务端失败并脱敏记录。"""
    if isinstance(error, PermissionError) and error.args == (RUN_SCOPE_MISMATCH_REASON,):
        return _error_response(404, WebErrorCode.RUN_NOT_FOUND, "运行不属于此会话")
    logger.error("web.run.storage_failed diagnostic=%s", exception_diagnostic(error))
    return _error_response(500, WebErrorCode.INTERNAL_ERROR, "运行记录暂时无法读取，请稍后重试")


def _run_steps(run: AgentRun, events: tuple[RunEvent, ...], *, terminal_committed: bool = True) -> list[RunStepResponse]:
    """只投影允许展示的步骤事实，保留并行工具及不完整历史的真实状态。"""
    steps: list[RunStepResponse] = []
    models: list[RunStepResponse] = []
    tools: dict[str, RunStepResponse] = {}
    seen: set[int] = set()
    for event in sorted(events, key=lambda item: item.sequence):
        if event.sequence in seen:
            continue
        seen.add(event.sequence)
        if event.event_type not in {
            RunEventType.LLM_STARTED, RunEventType.LLM_COMPLETED,
            RunEventType.TOOL_STARTED, RunEventType.TOOL_COMPLETED,
            RunEventType.TOOL_RECOVERY_BLOCKED,
            RunEventType.WAITING_APPROVAL, RunEventType.APPROVAL_RESOLVED,
        }:
            continue
        is_model = event.event_type in {RunEventType.LLM_STARTED, RunEventType.LLM_COMPLETED}
        started = event.event_type in {RunEventType.LLM_STARTED, RunEventType.TOOL_STARTED}
        call_id = None if is_model else str(event.data.get("call_id", ""))
        if not is_model and not call_id:
            continue
        if is_model:
            current = models.pop(0) if not started and models else None
        else:
            current = tools.get(call_id or "")
        if event.event_type is RunEventType.APPROVAL_RESOLVED:
            continue
        if current is None:
            current = RunStepResponse(id=f"{run.run_id}:{event.sequence}", sequence=event.sequence, kind="model" if is_model else "tool", status="running", started_at=event.occurred_at if started else "", call_id=call_id)
            steps.append(current)
        if started:
            if is_model:
                models.append(current)
            else:
                tools[call_id or ""] = current
                current.status = "running"
                current.completed_at = ""
        elif event.event_type is RunEventType.WAITING_APPROVAL or event.data.get("status") == "approval_required":
            tools[call_id or ""] = current
            current.status = "approval_required"
            current.completed_at = ""
        elif event.event_type is RunEventType.TOOL_RECOVERY_BLOCKED:
            current.completed_at = event.occurred_at
            current.status = "uncertain"
        else:
            current.completed_at = event.occurred_at
            value = str(event.data.get("status", "completed"))
            current.status = value if value in {"completed", "failed", "cancelled", "approval_required", "uncertain"} else "interrupted"
            if not is_model:
                tools.pop(call_id or "", None)
    if run.state.is_ended() and terminal_committed:
        outcome = run.state.outcome()
        for step in steps:
            if step.status == "running":
                step.status = "failed" if outcome is RunOutcome.FAILED else "cancelled" if outcome is RunOutcome.CANCELLED else "interrupted"
    return steps


def _result_event(session_id: str | None, result: RunResult) -> SSEEvent:
    """把 Runtime 结果映射为完成、失败、取消或非终态挂起事件。"""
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
        common.update(
            {
                "status": WebRunStatus.COMPLETED.value,
                "final_message": (
                    None if result.final_message is None else result.final_message.to_dict()
                ),
                "has_streamed_response": result.has_streamed_response,
            }
        )
        return SSEEvent(event=SSEEventType.RUN_COMPLETED, data=common)
    if outcome is RunOutcome.CANCELLED:
        common["status"] = WebRunStatus.CANCELLED.value
        return SSEEvent(event=SSEEventType.RUN_CANCELLED, data=common)
    if result.state.is_waiting_approval():
        common.update(
            {
                "status": WebRunStatus.WAITING_APPROVAL.value,
                "approval_id": result.approval_id,
            }
        )
        return SSEEvent(event=SSEEventType.RUN_SUSPENDED, data=common)
    if result.state.is_waiting_delegation():
        common.update(
            {
                "status": WebRunStatus.WAITING_DELEGATION.value,
                "child_run_id": result.child_run_id,
            }
        )
        return SSEEvent(event=SSEEventType.RUN_SUSPENDED, data=common)

    error = result.error or RunError(
        RunErrorCode.INVALID_STATE,
        "运行未返回可展示终态",
    )
    common.update({"status": WebRunStatus.FAILED.value, "error": error.to_dict()})
    return SSEEvent(event=SSEEventType.RUN_FAILED, data=common)


def _stream_error_event(session_id: str) -> SSEEvent:
    """生成不携带异常正文的 Web 适配层失败事件。"""
    return SSEEvent(
        event=SSEEventType.STREAM_ERROR,
        data={
            "session_id": session_id,
            "run_id": "",
            "status": WebRunStatus.FAILED.value,
            "error": {
                "code": WebErrorCode.INTERNAL_ERROR.value,
                "message": "Web 消息流执行失败",
                "retryable": False,
            },
        },
    )


def _session_not_found() -> JSONResponse:
    """返回统一的 Session 不存在错误。"""
    return _error_response(
        status.HTTP_404_NOT_FOUND,
        WebErrorCode.SESSION_NOT_FOUND,
        "Session 不存在",
    )


def _error_response(
    status_code: int,
    code: WebErrorCode,
    message: str,
) -> JSONResponse:
    """构造统一且脱敏的 JSON 错误结构。"""
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code.value, "message": message}},
    )


def main() -> None:
    """仅在本机回环地址启动 GUI 后端。"""
    # Uvicorn 是 gui 可选依赖，延迟导入避免普通 CLI 启动依赖 Web 服务器。
    import uvicorn

    uvicorn.run(
        "dotclaw.channel.web.app:create_app",
        factory=True,
        host=_LOCAL_WEB_HOST,
        port=_DEFAULT_WEB_PORT,
    )
