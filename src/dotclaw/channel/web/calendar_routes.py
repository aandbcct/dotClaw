"""日历读接口、本地展示回执与明确决定。"""

from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError

from ...assistant.calendar_inputs import (
    CalendarCheckInput, CalendarPreferencesGet, CalendarPresentedInput, CalendarReceiptInput,
    CalendarReselection, CalendarResolveInput, CalendarSubmission,
)
from ...assistant.calendar_reviews import CalendarFailure
from ...assistant.calendar_service import CalendarCaller, CalendarService
from ...assistant.models import (
    AssistantOperationResult, RequestCreateIntent, RequestStatusIntent, RequestUpdateIntent, StrictModel,
    TaskPatch, TaskPlanningInput,
)
from ...assistant.sqlite_repository import AssistantRequestConflict
from ...personal_tasks.calendar_models import CalendarPreferencesSet, CalendarQuery, Constraints
from ...personal_tasks.models import InvalidPersonalTaskInput
from .personal_task_schemas import (
    ChangePersonalTaskStatusRequest, CreatePersonalTaskRequest, UpdatePersonalTaskRequest, to_task_response,
)


router = APIRouter(prefix="/api/v1/calendar", tags=["calendar"])
Origin = Literal["web", "tool"]
OperationId = Annotated[str, Field(min_length=1, max_length=128)]


class PreferencesWrite(CalendarPreferencesSet):
    operation_id: OperationId


class TaskTimeChoice(CalendarReselection):
    operation_id: OperationId


class FeedbackTimeChoice(CalendarReselection):
    request_id: OperationId


class WebOperation(StrictModel):
    operation_id: OperationId


class Presentation(WebOperation):
    version: int = Field(ge=1)
    display_digest: str = Field(min_length=1)


class Resolve(CalendarResolveInput):
    operation_id: OperationId
    display_digest: str = Field(min_length=1)


def _calendar(request: Request) -> CalendarService:
    return request.app.state.host.assistant_service.calendar


def calendar_error(code: str, message: str, details=None) -> JSONResponse:
    error = {"code": code, "message": message}
    if details is not None:
        error["details"] = details.model_dump(mode="json")
    if code in ("forbidden", "approval_required"):
        status = 403
    elif code == "not_found":
        status = 404
    elif code in ("key_conflict", "request_conflict", "version_conflict", "review_changed",
                  "review_not_presented", "calendar_conflict", "calendar_uncertain", "invalid_transition"):
        status = 409
    else:
        status = 422
    return JSONResponse(status_code=status, content={"error": error})


def write_result(result: AssistantOperationResult):
    if result.error:
        return calendar_error(result.error.code, result.error.message, result.calendar_review)
    return result


async def submit_task(request: Request, task_id: str | None,
                      body: CreatePersonalTaskRequest | UpdatePersonalTaskRequest | ChangePersonalTaskStatusRequest):
    try:
        if isinstance(body, ChangePersonalTaskStatusRequest):
            intent = RequestStatusIntent(action="change_status", task_id=task_id, expected_version=body.expected_version,
                status=body.status.value, origin="web_reopen" if body.status.value in ("pending", "in_progress") else None)
        else:
            planning = (TaskPlanningInput.model_validate(body.planning.model_dump(mode="json", exclude_unset=True))
                        if body.planning else None)
            deadline = body.deadline.value.isoformat() if body.deadline else None
            if isinstance(body, CreatePersonalTaskRequest):
                intent = RequestCreateIntent(action="create_task", title=body.title, description=body.description,
                    deadline=deadline, planning=planning, reminders=[rule.model_dump() for rule in body.reminders])
            else:
                patch = TaskPatch(title=body.title, description=body.description, deadline=deadline, planning=planning)
                intent = RequestUpdateIntent(action="update_task", task_id=task_id,
                                             expected_version=body.expected_version, patch=patch)
        # 选用网页空档时编辑器带回查询窗口，手工补录历史不带窗口。
        constraints = body.constraints or Constraints()
        command = CalendarSubmission(intent=intent, constraints=constraints,
            from_suggestion=constraints != Constraints(),
            review_id=body.review_id, review_version=body.review_version,
            change_origin=body.change_origin if isinstance(body, UpdatePersonalTaskRequest) else "requested")
    except ValidationError as exc:
        raise InvalidPersonalTaskInput("事务安排或待决引用不完整") from exc
    result = await _calendar(request).submit(command, CalendarCaller.web(body.operation_id))
    return _task_result(result)


async def reselect_time(request: Request, task_id: str | None, body: TaskTimeChoice | FeedbackTimeChoice):
    if body.task_id != task_id:
        return calendar_error("invalid_arguments", "路径事务 ID 与请求不一致")
    service = _calendar(request)
    if isinstance(body, FeedbackTimeChoice):
        result = await service.reselect_web(body, "followups.feedback", CalendarCaller.web(body.request_id, feedback=True))
        return write_result(result)
    action = "tasks.create" if task_id is None else "tasks.update"
    return _task_result(await service.reselect_web(body, action, CalendarCaller.web(body.operation_id)))


def _task_result(result: AssistantOperationResult):
    if result.error:
        return write_result(result)
    return to_task_response(result.web_task).model_copy(update={
        "receipt_id": result.receipt_id, "impacts": result.impacts,
    })


@router.get("")
async def calendar(request: Request, from_: Annotated[str, Query(alias="from")], until: str,
                   include_ended: bool = False, sources: Annotated[list[str] | None, Query()] = None):
    try:
        query = CalendarQuery(from_=from_, until=until, include_ended=include_ended, sources=sources or [])
    except ValidationError as exc:
        raise InvalidPersonalTaskInput("查询范围必须使用带偏移的 RFC3339 时刻") from exc
    return await _calendar(request).read(query)


@router.post("/freebusy")
async def freebusy(request: Request, body: Constraints):
    return await _calendar(request).read(body)


@router.post("/check")
async def check(request: Request, body: CalendarCheckInput):
    return await _calendar(request).read(body)


@router.get("/preferences")
async def preferences(request: Request):
    return await _calendar(request).read(CalendarPreferencesGet())


@router.put("/preferences")
async def update_preferences(request: Request, body: PreferencesWrite):
    result = await _calendar(request).preferences(body, CalendarCaller.web(body.operation_id))
    return write_result(result) if result.error else result.data


@router.get("/reviews")
async def reviews(request: Request, origin: Origin = "web"):
    try:
        return {"items": await _calendar(request).reviews(origin)}
    except CalendarFailure as error:
        return calendar_error(error.code, str(error))
    except AssistantRequestConflict as error:
        return calendar_error("request_conflict", str(error))


@router.get("/reviews/{request_id}")
async def review(request: Request, request_id: str, origin: Origin | None = None):
    try:
        return (await _calendar(request).reviews(origin, request_id))[0]
    except CalendarFailure as error:
        return calendar_error(error.code, str(error))
    except AssistantRequestConflict as error:
        return calendar_error("request_conflict", str(error))


@router.post("/reviews/{request_id}/presented")
async def presented(request: Request, request_id: str, body: Presentation):
    value = CalendarPresentedInput(request_id=request_id, version=body.version, display_digest=body.display_digest)
    result = await _calendar(request).presented(value, CalendarCaller.web(body.operation_id))
    return write_result(result) if result.error else {"presented": True}


@router.post("/resolve")
async def resolve(request: Request, body: Resolve):
    result = await _calendar(request).resolve(body, CalendarCaller.web(body.operation_id))
    return write_result(result)


@router.get("/receipts")
async def receipt_list(request: Request, origin: Origin = "web"):
    return await _calendar(request).read(CalendarReceiptInput(), origin)


@router.get("/receipts/{receipt_id}")
async def receipt(request: Request, receipt_id: str, origin: Origin = "web"):
    try:
        return (await _calendar(request).read(CalendarReceiptInput(receipt_id=receipt_id), origin)).items[0]
    except CalendarFailure as error:
        return calendar_error(error.code, str(error))


@router.post("/receipts/{receipt_id}/undo")
async def undo(request: Request, receipt_id: str, body: WebOperation):
    result = await _calendar(request).undo(CalendarReceiptInput(receipt_id=receipt_id),
                                           CalendarCaller.web(body.operation_id))
    return write_result(result)
