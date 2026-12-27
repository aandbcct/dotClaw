"""事务跟进与主动消息的 HTTP 路由。"""

from fastapi import APIRouter, Path, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ...assistant.schemas import FollowupWebOperation
from ...assistant.models import AssistantOperationResult
from ...assistant.service import AssistantConfigurationError
from ...assistant.sqlite_repository import AssistantRequestConflict
from ...personal_tasks.repository import (
    NotificationDeliveryConflict,
    NotificationInputLinkConflict,
    NotificationNotFound,
    PersonalTaskNotFound,
    PersonalTaskStorageError,
    PersonalTaskVersionConflict,
)
from ...personal_tasks.notification_models import Notification
from ...personal_tasks.service import InvalidPersonalTaskInput, InvalidPersonalTaskTransition
from .followup_schemas import (
    ContactPreferencesRequest,
    FollowupDeliverySummary,
    FollowupFeedbackRequest,
    FollowupMessageResponse,
    FollowupMessagesResponse,
    FollowupRetryRequest,
    FollowupSetRequest,
    FollowupStopRequest,
    FollowupTaskRef,
)
from .schemas import WebErrorCode
from .calendar_routes import FeedbackTimeChoice, calendar_error, reselect_time


router = APIRouter(tags=["assistant-followups"])


def _error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})


def _mapped_error(error: Exception) -> JSONResponse:
    if isinstance(error, (PersonalTaskNotFound, NotificationNotFound)):
        return _error(404, "not_found", "事务或通知不存在")
    if isinstance(error, PersonalTaskVersionConflict):
        return _error(409, "version_conflict", "事务或跟进已变化，请刷新后重试")
    if isinstance(error, InvalidPersonalTaskTransition):
        return _error(422, "invalid_transition", str(error))
    if isinstance(error, (AssistantRequestConflict, NotificationInputLinkConflict)):
        return _error(409, "key_conflict", "请求标识或通知状态已冲突")
    if isinstance(error, NotificationDeliveryConflict):
        return _error(409, "delivery_conflict", "通知当前状态不可重试")
    if isinstance(error, InvalidPersonalTaskInput):
        return _error(422, "invalid_arguments", str(error))
    if isinstance(error, ValidationError):
        return _error(422, "invalid_arguments", "跟进入参无效")
    if isinstance(error, (PersonalTaskStorageError, AssistantConfigurationError, OSError)):
        return _error(500, WebErrorCode.INTERNAL_ERROR.value, "跟进服务暂时无法完成请求")
    raise error


async def _write(
    request: Request,
    operation: FollowupWebOperation,
    body: FollowupSetRequest | FollowupFeedbackRequest | FollowupStopRequest | FollowupRetryRequest | ContactPreferencesRequest,
) -> AssistantOperationResult | JSONResponse:
    try:
        json_payload = body.model_dump(mode="json", exclude={"request_id"}, exclude_unset=True)
        result = await request.app.state.host.assistant_service.execute_web_followup(
            operation, body.request_id, json_payload,
        )
        if result.outcome != "succeeded":
            if result.error is None:
                raise RuntimeError("跟进写操作失败结果缺少错误详情")
            if result.calendar_review or result.error.code in (
                    "review_too_large", "review_changed", "review_not_presented", "forbidden"):
                return calendar_error(result.error.code, result.error.message, result.calendar_review)
            status_code = {
                "not_found": 404,
                "key_conflict": 409,
                "request_conflict": 409,
                "version_conflict": 409,
                "invalid_arguments": 422,
                "invalid_time": 422,
                "invalid_transition": 422,
            }.get(result.error.code, 500)
            return _error(status_code, result.error.code, result.error.message)
        return result
    except Exception as error:
        return _mapped_error(error)


def _message_response(notification: Notification) -> FollowupMessageResponse:
    counts = {"attempted": 0, "accepted": 0, "failed": 0, "skipped": 0}
    for delivery in notification.deliveries:
        counts[delivery.status] += 1
    return FollowupMessageResponse(
        id=notification.id,
        kind="followup",
        created_at=notification.created_at,
        body=notification.body,
        check_id=notification.check_id, strategy=notification.strategy, purpose=notification.purpose,
        attention_ids=list(notification.attention_ids), event_ids=list(notification.event_ids),
        basis_status=notification.basis_status, can_reply=notification.can_reply,
        superseded_by_id=notification.superseded_by_id, deliver_after=notification.deliver_after,
        task_refs=[FollowupTaskRef(id=item.task_id, title=item.title_snapshot) for item in notification.members],
        read_at=notification.read_at,
        superseded_at=notification.superseded_at,
        delivery_summary=FollowupDeliverySummary(**counts),
    )


@router.get("/api/v1/personal-tasks/{task_id}/followup")
async def get_followup(request: Request, task_id: str):
    try:
        detail = await request.app.state.host.followup_service.get(task_id)
        if detail.arrangement is None:
            return {"followup": None}
        next_contact = next((
            {"at": node.at, "purpose": node.purpose}
            for node in detail.arrangement.checkpoints
            if node.kind.value == "user_time" and node.basis_ref.startswith(f"next-contact:{task_id}:")
        ), None)
        followup = jsonable_encoder(detail)
        followup["arrangement"]["next_contact"] = jsonable_encoder(next_contact)
        return {"followup": followup}
    except Exception as error:
        return _mapped_error(error)


@router.put("/api/v1/personal-tasks/{task_id}/followup", response_model=AssistantOperationResult)
async def set_followup(request: Request, task_id: str, body: FollowupSetRequest) -> AssistantOperationResult | JSONResponse:
    if body.task_id != task_id:
        return _error(422, "invalid_arguments", "路径事务 ID 与请求事务 ID 不一致")
    return await _write(request, FollowupWebOperation.SET, body)


@router.post("/api/v1/personal-tasks/{task_id}/followup/feedback", response_model=AssistantOperationResult)
async def followup_feedback(request: Request, task_id: str, body: FollowupFeedbackRequest | FeedbackTimeChoice) -> AssistantOperationResult | JSONResponse:
    if isinstance(body, FeedbackTimeChoice):
        return await reselect_time(request, task_id, body)
    if body.task_id != task_id:
        return _error(422, "invalid_arguments", "路径事务 ID 与请求事务 ID 不一致")
    return await _write(request, FollowupWebOperation.FEEDBACK, body)


@router.post("/api/v1/personal-tasks/{task_id}/followup/stop", response_model=AssistantOperationResult)
async def stop_followup(request: Request, task_id: str, body: FollowupStopRequest) -> AssistantOperationResult | JSONResponse:
    if body.task_id != task_id:
        return _error(422, "invalid_arguments", "路径事务 ID 与请求事务 ID 不一致")
    return await _write(request, FollowupWebOperation.STOP, body)


@router.post("/api/v1/personal-tasks/{task_id}/followup/retry", response_model=AssistantOperationResult)
async def retry_followup(request: Request, task_id: str, body: FollowupRetryRequest) -> AssistantOperationResult | JSONResponse:
    if body.task_id != task_id:
        return _error(422, "invalid_arguments", "路径事务 ID 与请求事务 ID 不一致")
    return await _write(request, FollowupWebOperation.RETRY, body)


@router.get("/api/v1/assistant/contact-preferences")
async def get_contact_preferences(request: Request):
    try:
        preferences = await request.app.state.host.followup_service.get_preferences()
        return jsonable_encoder({"preferences": preferences})
    except Exception as error:
        return _mapped_error(error)


@router.put("/api/v1/assistant/contact-preferences", response_model=AssistantOperationResult)
async def update_contact_preferences(request: Request, body: ContactPreferencesRequest) -> AssistantOperationResult | JSONResponse:
    return await _write(request, FollowupWebOperation.PREFERENCES_UPDATE, body)


@router.get("/api/v1/assistant/followup-messages", response_model=FollowupMessagesResponse)
async def list_followup_messages(
    request: Request,
    after_id: int | None = Query(default=None, ge=0),
    before_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=50),
):
    if after_id is not None and before_id is not None:
        return _error(422, "invalid_arguments", "after_id 与 before_id 不能同时提供")
    try:
        page = await request.app.state.host.notification_service.query_followup_messages(
            after_id=after_id,
            before_id=before_id,
            limit=limit,
        )
        return FollowupMessagesResponse(
            items=[_message_response(item) for item in page.items],
            next_after_id=page.next_after_id,
            next_before_id=page.next_before_id,
        )
    except Exception as error:
        return _mapped_error(error)


@router.get("/api/v1/assistant/followup-messages/{notification_id}", response_model=FollowupMessageResponse)
async def get_followup_message(request: Request, notification_id: int = Path(ge=1)):
    try:
        item = await request.app.state.host.notification_service.get_followup_message(notification_id)
        if not item.can_reply:
            return _error(403, "forbidden", "无权查看该主动消息")
        return _message_response(item)
    except Exception as error:
        return _mapped_error(error)
