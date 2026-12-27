"""建立设备端的独立路由和稳定的错误协议。"""

from __future__ import annotations

import asyncio
import sqlite3

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException

from ...assistant.entry_service import AssistantPrepareError
from ...assistant.history.repository import HistoryConflict, HistoryNotFound, HistoryValidationError
from ...assistant.service import AssistantConfigurationError, AssistantRequestNotFound, AssistantRequestSourceError
from ...assistant.sqlite_repository import AssistantRequestConflict
from ...bootstrap.application_host import ApplicationHost
from ...personal_tasks.notification_access import FollowupAccessDenied
from ...personal_tasks.repository import (
    NotificationNotFound, PersonalTaskNotFound, PersonalTaskStorageError, PersonalTaskVersionConflict,
)
from ...personal_tasks.service import InvalidPersonalTaskTransition
from ...runtime.application.ports import RunPersistenceError
from ...runtime.application.run_coordinator import RunNotRecoverableError, SessionBusyError
from .boundary import MobileGate, PREFIX, PairInput, credential, failure, mobile_error, unavailable
from .chat import router as chat_router
from .devices import Devices, MobileError
from .inbox import router as inbox_router
from .tasks import router as tasks_router


async def not_found(request: Request, exc: Exception) -> JSONResponse:
    return failure(404, "not_found", "原记录不存在或已不可用")


async def conflict(request: Request, exc: Exception) -> JSONResponse:
    return failure(409, "conflict", "当前状态已变化或已有运行，请核对原请求")


async def declared_query(request: Request) -> None:
    """查询参数也只接受路由声明的单值字段，不能用额外的身份或来源切换权限。"""
    query = request.query_params
    if not query:
        return
    route: APIRoute = request.scope["route"]
    allowed = {field.alias for field in route.dependant.query_params}
    if not allowed.issuperset(query) or len(query.multi_items()) != len(query):
        raise MobileError(422, "invalid_request", "查询字段未知或重复")


def create_mobile_app(host: ApplicationHost, devices: Devices, tasks: set[asyncio.Task[None]]) -> FastAPI:
    """移动监听不挂载原 Web 应用，也不持有第二份宿主生命周期。"""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False,
                  dependencies=[Depends(declared_query)])
    app.state.host = host
    app.state.devices = devices
    app.state.pending_approvals = set()
    app.state.submission_tasks = tasks
    app.add_middleware(MobileGate, devices=devices, generation=devices.generation)
    app.add_exception_handler(MobileError, mobile_error)
    app.include_router(chat_router, prefix=PREFIX)
    app.include_router(inbox_router, prefix=PREFIX)
    app.include_router(tasks_router, prefix=PREFIX)
    for error in (PersonalTaskStorageError, RunPersistenceError, AssistantPrepareError, AssistantConfigurationError,
                  sqlite3.Error, OSError, ValueError):
        app.add_exception_handler(error, unavailable)
    for error in (HistoryNotFound, AssistantRequestNotFound, AssistantRequestSourceError,
                  FileNotFoundError, NotificationNotFound, PersonalTaskNotFound):
        app.add_exception_handler(error, not_found)
    for error in (HistoryConflict, AssistantRequestConflict, RunNotRecoverableError, SessionBusyError,
                  PersonalTaskVersionConflict, InvalidPersonalTaskTransition):
        app.add_exception_handler(error, conflict)

    @app.exception_handler(FollowupAccessDenied)
    async def forbidden(request: Request, exc: FollowupAccessDenied) -> JSONResponse:
        return failure(403, "forbidden", "原汇报已不可访问")

    @app.exception_handler(HistoryValidationError)
    async def invalid(request: Request, exc: HistoryValidationError) -> JSONResponse:
        return failure(400, "invalid_request", "请核对原文或所选引用")

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return failure(422, "invalid_request", "请核对请求内容")

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        if exc.status_code == 404:
            return await not_found(request, exc)
        return failure(exc.status_code, "invalid_request", "请核对请求方式和内容")

    @app.post(PREFIX + "/pair")
    async def pair(body: PairInput) -> dict:
        return devices.apply(body.invite, body.label, body.credential)

    @app.get(PREFIX + "/pair/status")
    async def pair_status(request: Request) -> dict:
        return devices.status(credential(request))

    return app
