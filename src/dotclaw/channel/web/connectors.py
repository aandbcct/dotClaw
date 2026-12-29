"""只有本机设置页可以写入连接配置。"""

from ipaddress import ip_address
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ...connectors.contracts import ConnectorError


router = APIRouter(prefix="/api/v1/connectors")


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    values: dict[str, str] | None = Field(default=None, repr=False)
    write_enabled: bool | None = None
    preview_ref: str | None = None
    page_binding: str | None = None
    subject: str | None = None


def _local(request: Request) -> bool:
    if request.scope.get("dotclaw.local_desktop") is True:
        return True
    if not request.client or request.url.hostname not in {"127.0.0.1", "localhost", "::1"}:
        return False
    try:
        if not ip_address(request.client.host).is_loopback:
            return False
    except ValueError:
        return False
    origin = request.headers.get("origin")
    return (origin is None or origin == f"{request.url.scheme}://{request.url.netloc}") and (
        request.headers.get("sec-fetch-site") in (None, "same-origin", "none")
    )


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "code": "connector_error"}}, status_code=status)


@router.get("")
async def directory(request: Request):
    if not _local(request):
        return _error("仅允许本机设置页访问连接器", 403)
    return JSONResponse({"items": await request.app.state.host.connectors.list_items()},
                        headers={"Cache-Control": "no-store"})


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str
    choice: str


@router.get("/google/confirmation")
async def pending(request: Request):
    if not _local(request):
        return _error("仅允许本机查看确认请求", 403)
    manager = request.app.state.host.connectors
    return JSONResponse({"pending": manager.confirmations.current(),
                         "enabled": any(key.startswith("google_") for key in manager.clients)},
                        headers={"Cache-Control": "no-store"})


@router.post("/google/confirmation")
async def decide(request: Request, body: Choice):
    if not _local(request) or request.headers.get("content-type", "").split(";")[0] != "application/json":
        return _error("仅允许本机确认", 403)
    try:
        request.app.state.host.connectors.confirmations.decide(body.id, body.choice)
    except ConnectorError as error:
        return _error(str(error), 409)
    return {"ok": True}


@router.post("/{key}/{action}")
async def change(request: Request, key: str, action: Literal[
    "install", "disconnect", "reconnect", "update", "uninstall", "preview", "watch", "unwatch", "explore", "unexplore"
], body: Change):
    if not _local(request) or request.headers.get("content-type", "").split(";")[0] != "application/json":
        return _error("仅允许本机设置页提交 JSON", 403)
    expected = {"install": {"values", "write_enabled"}, "watch": {"preview_ref"},
                "explore": {"page_binding", "subject"}, "unexplore": {"page_binding"}}.get(action, set())
    if body.model_fields_set != expected or any(getattr(body, name) is None for name in expected):
        return _error("请按操作提供正确的连接参数", 400)
    try:
        return await request.app.state.host.connectors.change(key, action, **body.model_dump(exclude_none=True))
    except ConnectorError as error:
        return _error(str(error), 400)
    except OSError:
        return _error("本机连接记录读写失败，请检查目录权限和磁盘空间", 503)
