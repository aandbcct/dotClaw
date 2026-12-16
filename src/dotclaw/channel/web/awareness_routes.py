"""主动汇报、证据与统一后台工作的查询和显式用户操作。"""

from typing import Annotated, Literal

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ...assistant.sqlite_repository import AssistantRequestConflict
from ...awareness.reader import SourceReadError
from ...awareness.work import InvalidCursor
from ...personal_tasks.notification_access import FollowupAccessDenied
from ...personal_tasks.repository import NotificationNotFound


router = APIRouter(prefix="/api/v1/awareness", tags=["awareness"])


class WorkFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["collection", "task_review", "event_review", "delegation"] | None = None
    source_id: str | None = None
    attention_id: str | None = None
    task_id: str | None = None
    unlinked: bool = False
    status: str | None = None
    cursor: str | None = None
    limit: int = Field(default=20, ge=1, le=100)


class HistoryFilters(WorkFilters):
    execution_id: str | None = None


class WorkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    request_id: str = Field(min_length=1, max_length=200)


class VersionRequest(WorkRequest):
    expected_version: int = Field(ge=1)


class AttemptRequest(WorkRequest):
    expected_attempt: int = Field(ge=1)


def _error(exc):
    if isinstance(exc, (FollowupAccessDenied, SourceReadError)):
        status, code, message = 403, "forbidden", "当前身份无权引用该工作或来源"
    elif isinstance(exc, NotificationNotFound):
        status, code, message = 404, "not_found", "工作或依据不存在"
    elif isinstance(exc, InvalidCursor):
        status, code, message = 422, "invalid_cursor", str(exc)
    else:
        status, code, message = 409, "request_conflict", str(exc)
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _read(read, *args, **kwargs):
    try:
        return read(*args, **kwargs)
    except (FollowupAccessDenied, NotificationNotFound, InvalidCursor) as exc:
        return _error(exc)


@router.get("/reports/{notification_id}")
def report_detail(request: Request, notification_id: int = Path(gt=0)):
    return _read(request.app.state.host.report_service.resolve_report, notification_id)


@router.get("/events/{id}")
def event_detail(request: Request, id: str):
    return _read(request.app.state.host.report_service.event, id)


@router.get("/work")
def work(request: Request, filters: Annotated[WorkFilters, Query()]):
    return _read(request.app.state.host.work_service.page, **filters.model_dump())


@router.get("/work/{group_kind}/{id}/history")
def history(request: Request, group_kind: Literal["source", "attention", "job"], id: str,
            filters: Annotated[HistoryFilters, Query()]):
    return _read(request.app.state.host.work_service.page, group_kind, id, **filters.model_dump())


@router.get("/attentions")
def attentions(request: Request, task_id: str = Query(min_length=1), cursor: str | None = None,
               limit: int = Query(default=20, ge=1, le=100)):
    return _read(request.app.state.host.work_service.page, "task", task_id, task_id=task_id, cursor=cursor, limit=limit)


@router.get("/attentions/{id}")
def attention(request: Request, id: str):
    return _read(request.app.state.host.work_service.detail, "attention", id)


@router.get("/sources/{id}")
def source(request: Request, id: str):
    return _read(request.app.state.host.work_service.detail, "source", id)


@router.get("/collections/{id}")
def collection(request: Request, id: str):
    return _read(request.app.state.host.work_service.detail, "collection", id)


@router.get("/checks/{id}")
def check(request: Request, id: str):
    return _read(request.app.state.host.work_service.detail, "check", id)


async def _change(request, kind, key, action, body):
    expected = body.expected_attempt if isinstance(body, AttemptRequest) else body.expected_version
    try:
        receipt = await request.app.state.host.work_service.change(kind, key, action, body.request_id, expected)
        return receipt.model_dump(exclude={"kind"})
    except (FollowupAccessDenied, SourceReadError, NotificationNotFound, AssistantRequestConflict) as exc:
        return _error(exc)


@router.post("/sources/{id}/retry")
async def retry_source(request: Request, id: str, body: VersionRequest):
    return await _change(request, "source", id, "retry", body)


@router.post("/sources/{id}/stop")
async def stop_source(request: Request, id: str, body: VersionRequest):
    return await _change(request, "source", id, "stop", body)


@router.post("/checks/{id}/retry")
async def retry_check(request: Request, id: str, body: AttemptRequest):
    return await _change(request, "check", id, "retry", body)


@router.post("/attentions/{id}/close")
async def close_attention(request: Request, id: str, body: VersionRequest):
    return await _change(request, "attention", id, "close", body)
