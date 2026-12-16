"""主动汇报与事件证据的只读详情。"""

from fastapi import APIRouter, Path, Request
from fastapi.responses import JSONResponse

from ...personal_tasks.notification_access import FollowupAccessDenied
from ...personal_tasks.repository import NotificationNotFound


router = APIRouter(prefix="/api/v1/awareness", tags=["awareness"])


def _detail(read, key):
    try:
        return read(key)
    except FollowupAccessDenied:
        return JSONResponse({"error": {"code": "forbidden", "message": "无权读取该依据"}}, status_code=403)
    except NotificationNotFound:
        return JSONResponse({"error": {"code": "not_found", "message": "汇报或事件不存在"}}, status_code=404)


@router.get("/reports/{notification_id}")
def report_detail(request: Request, notification_id: int = Path(gt=0)):
    return _detail(request.app.state.host.report_service.resolve_report, notification_id)


@router.get("/events/{id}")
def event_detail(request: Request, id: str):
    return _detail(request.app.state.host.report_service.event, id)
