"""通知历史与浏览器投递 HTTP 路由。"""

from fastapi import APIRouter, Path, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from .notification_schemas import (ClaimDeliveryRequest, NotificationChangesResponse, NotificationDeliveryResponse,
    NotificationListResponse, NotificationMemberResponse, NotificationResponse, ReportDeliveryRequest)
from .notification_schemas import NotificationCapabilitiesResponse, VerifyDeliveryRequest
from ...personal_tasks.repository import NotificationNotFound, NotificationDeliveryConflict, InvalidReminderInput
from .operations_access import maintenance_access

router = APIRouter(prefix="/api/v1/notifications", tags=["notifications"])


def _response(notification) -> NotificationResponse:
    return NotificationResponse(
        id=notification.id, kind=notification.kind, occurrence_id=notification.occurrence_id,
        created_at=notification.created_at, read_at=notification.read_at, title=notification.title,
        body=notification.body,
        check_id=notification.check_id, strategy=notification.strategy, purpose=notification.purpose,
        attention_ids=list(notification.attention_ids), event_ids=list(notification.event_ids),
        basis_status=notification.basis_status, can_reply=notification.can_reply,
        superseded_by_id=notification.superseded_by_id, deliver_after=notification.deliver_after,
        superseded_at=notification.superseded_at,
        background_job_id=notification.background_job_id,
        background_execution_id=notification.background_execution_id,
        members=[NotificationMemberResponse(
            task_id=member.task_id, title_snapshot=member.title_snapshot, missed=member.missed,
            overdue=member.overdue, current_status=member.current_status,
            current_is_overdue=member.current_is_overdue,
        ) for member in notification.members],
        deliveries=[NotificationDeliveryResponse(
            notification_id=delivery.notification_id, channel=delivery.channel,
            claim_id=delivery.claim_id, status=delivery.status, attempted_at=delivery.attempted_at,
            reported_at=delivery.reported_at, error=delivery.error,
            attempt_count=delivery.attempt_count,
        ) for delivery in notification.deliveries],
    )


@router.get("", response_model=NotificationListResponse)
async def list_notifications(request: Request, response: Response, unread_only: bool = False, before_id: int | None = Query(default=None, ge=1), limit: int = Query(default=50, ge=1, le=100)):
    response.headers["Cache-Control"] = "no-store"
    page = await request.app.state.host.notification_service.list(unread_only=unread_only, before_id=before_id, limit=limit, operations=maintenance_access(request))
    return NotificationListResponse(items=[_response(item) for item in page.items], next_before_id=page.next_before_id, unread_count=page.unread_count, watermark=page.watermark)


@router.get("/changes", response_model=NotificationChangesResponse)
async def notification_changes(request: Request, response: Response, after_id: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=100)):
    response.headers["Cache-Control"] = "no-store"
    page = await request.app.state.host.notification_service.changes(after_id=after_id, limit=limit, operations=maintenance_access(request))
    return NotificationChangesResponse(items=[_response(item) for item in page.items], next_after_id=page.next_after_id, has_more=page.has_more, unread_count=page.unread_count, watermark=page.watermark)


@router.get("/capabilities", response_model=NotificationCapabilitiesResponse)
async def notification_capabilities(request: Request):
    return request.app.state.host.notification_service.capabilities()


@router.get("/background-pending")
async def list_background_pending(request: Request, limit: int = Query(default=100, ge=1, le=100)):
    items = await request.app.state.host.notification_service.list_background_pending(limit=limit)
    return {"items": [_response(item) for item in items]}


@router.get("/followup-pending")
async def list_followup_pending(request: Request, limit: int = Query(default=100, ge=1, le=100)):
    items = await request.app.state.host.notification_service.list_followup_pending(limit=limit)
    return {"items": [_response(item) for item in items]}


@router.get("/{notification_id}", response_model=NotificationResponse)
async def get_notification(request: Request, response: Response, notification_id: int = Path(ge=1)):
    response.headers["Cache-Control"] = "no-store"
    item = await request.app.state.host.notification_service.get(notification_id, operations=maintenance_access(request))
    if item.kind == "followup" and not item.can_reply:
        return JSONResponse(status_code=403, content={"error": {"code": "forbidden", "message": "无权查看该主动消息"}})
    return _response(item)


@router.post("/{notification_id}/read", response_model=NotificationResponse)
async def mark_notification_read(request: Request, response: Response, notification_id: int):
    response.headers["Cache-Control"] = "no-store"
    return _response(await request.app.state.host.notification_service.mark_read(notification_id, operations=maintenance_access(request)))


@router.post("/{notification_id}/deliveries/claim")
async def claim_delivery(request: Request, notification_id: int, body: ClaimDeliveryRequest):
    return await request.app.state.host.notification_service.claim_delivery(notification_id, channel=body.channel)


@router.post("/{notification_id}/deliveries/verify")
async def verify_followup_delivery(request: Request, body: VerifyDeliveryRequest, notification_id: int = Path(ge=1)):
    allowed = await request.app.state.host.notification_service.verify_followup_delivery(
        notification_id, channel="browser", claim_id=body.claim_id,
    )
    return {"can_deliver": allowed}


@router.post("/{notification_id}/deliveries/report")
async def report_delivery(request: Request, notification_id: int, body: ReportDeliveryRequest):
    return await request.app.state.host.notification_service.report_delivery(notification_id, claim_id=body.claim_id, status=body.status, error=body.error)


@router.post("/{notification_id}/retry-native")
async def retry_native_notification(request: Request, notification_id: int = Path(ge=1)):
    try:
        delivery = await request.app.state.host.notification_service.retry_native(notification_id)
        return jsonable_encoder(delivery)
    except NotificationNotFound:
        return JSONResponse(status_code=404, content={"error": {"code": "not_found", "message": "通知不存在"}})
    except NotificationDeliveryConflict:
        return JSONResponse(status_code=409, content={"error": {"code": "delivery_conflict", "message": "通知当前状态不可重试"}})
    except InvalidReminderInput:
        return JSONResponse(status_code=409, content={"error": {"code": "delivery_conflict", "message": "原生通知重试当前不可用"}})
