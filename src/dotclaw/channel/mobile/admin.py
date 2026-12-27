"""电脑本机独占的管理入口。移动监听器永远不挂载此路由。"""

from __future__ import annotations

from ipaddress import IPv4Address, ip_address
import socket
import sqlite3

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field

from ...assistant.entry_service import AssistantPrepareError
from ...assistant.history.repository import HistoryConflict, HistoryNotFound
from ...personal_tasks.repository import PersonalTaskStorageError
from .boundary import MobileInput, NETWORKS
from .devices import MobileError
from .listener import MobileAccess


async def local_only(request: Request, response: Response) -> None:
    """受管桌面由宿主验证，其余请求同时核对真实对端、目标和浏览器同源写。"""
    if request.scope.get("dotclaw.local_desktop") is True:
        response.headers["Cache-Control"] = "no-store"
        return
    try:
        local = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        local = False
    headers = request.headers
    origin = headers.get("origin")
    expected = f"{request.scope['scheme']}://{request.url.netloc}"
    if (not local or request.url.hostname not in {"127.0.0.1", "localhost", "::1"}
            or len(headers.getlist("host")) != 1
            or any(key == "forwarded" or key.startswith("x-forwarded-") for key in headers)
            or headers.get("sec-fetch-site") not in (None, "none", "same-origin")
            or origin not in (None, expected)
            or request.method != "GET" and (origin != expected
                or headers.get("content-type", "").split(";")[0] != "application/json")):
        raise MobileError(403, "local_only", "请在电脑本机设置页操作")
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/v1/mobile-admin", dependencies=[Depends(local_only)])


class AccessInput(MobileInput):
    enabled: bool
    lan_address: str | None = None


class ConfirmInput(MobileInput):
    device_id: str = Field(min_length=1, max_length=100)


class RetryInput(MobileInput):
    run_id: str = Field(min_length=1, max_length=200)


def _access(request: Request) -> MobileAccess:
    access: MobileAccess | None = request.app.state.mobile_access
    if access is None:
        raise MobileError(503, "unavailable", "宿主缺少本机数据目录")
    return access


def _state(access: MobileAccess) -> dict:
    try:
        candidates = socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except socket.gaierror:
        # 本机名无法解析时仍可手动指定本机网卡，bind 会校验归属。
        candidates = []
    addresses = sorted({item[4][0] for item in candidates if any(
        IPv4Address(item[4][0]) in net for net in NETWORKS) and not IPv4Address(item[4][0]).is_loopback})
    return {"enabled": access.url is not None, "url": access.url, "lan_address": access.devices.address,
            "addresses": addresses, "error": access.error}


@router.get("/access")
async def access_state(request: Request) -> dict:
    return _state(_access(request))


@router.put("/access")
async def configure(request: Request, body: AccessInput) -> dict:
    access = _access(request)
    if body.enabled:
        try:
            IPv4Address(body.lan_address or "")
        except ValueError as exc:
            raise MobileError(400, "invalid_address", "请指定本机局域网 IPv4 地址") from exc
    try:
        await access.configure(body.lan_address if body.enabled else None)
    except sqlite3.Error as exc:
        raise MobileError(503, "storage_error", "无法保存开关，请检查本机存储") from exc
    return _state(access)


@router.post("/invites")
async def invite(request: Request) -> dict:
    access = _access(request)
    if not access.url:
        raise MobileError(409, "disabled", "请先开启手机访问")
    return access.devices.invite(access.url)


@router.get("/devices")
async def devices(request: Request) -> dict:
    devices = _access(request).devices
    invitation = devices.pending()
    claimed = invitation.applicant if invitation else None
    return {"active": {"id": devices.active.id, "label": devices.active.label} if devices.active else None,
            "invitation": {"id": invitation.id, "expires_at": invitation.expires_at.isoformat(),
                           "pending": {"id": claimed.id, "label": claimed.label,
                                       "code": invitation.code} if claimed else None} if invitation else None}


@router.post("/invites/{invite_id}/confirm")
async def confirm(request: Request, invite_id: str, body: ConfirmInput) -> dict:
    try:
        _access(request).devices.confirm(invite_id, body.device_id)
    except sqlite3.Error as exc:
        raise MobileError(503, "storage_error", "设备绑定未保存") from exc
    return {"confirmed": True}


@router.delete("/invites/{invite_id}")
async def reject(request: Request, invite_id: str) -> dict:
    devices = _access(request).devices
    devices.check_invite(invite_id)
    devices.invitation = None
    return {"cancelled": True}


@router.delete("/devices/{device_id}")
async def revoke(request: Request, device_id: str) -> dict:
    try:
        _access(request).devices.revoke(device_id)
    except sqlite3.Error as exc:
        raise MobileError(503, "storage_error", "撤销未保存，请停用移动访问并检查本机存储") from exc
    return {"revoked": True}


@router.post("/turns/{turn_id}/retry-prepare")
async def retry_prepare(request: Request, turn_id: str, body: RetryInput) -> dict:
    """手机已失效也可从电脑恢复，不借用已撤销凭证或覆盖旧正文。"""
    host = request.app.state.host
    try:
        turn = await host.assistant_history_service.repository.find_turn("personal", run_id=body.run_id)
        if not turn or turn.id != turn_id or not turn.client_request_id.startswith("mobile/"):
            raise MobileError(404, "not_found", "未找到对应的手机请求")
        accepted = await host.assistant_entry_service.retry_preparation(turn_id, body.run_id)
    except (HistoryConflict, HistoryNotFound) as exc:
        raise MobileError(409, "conflict", "当前轮次已变化，请刷新") from exc
    except (AssistantPrepareError, PersonalTaskStorageError, sqlite3.Error, OSError) as exc:
        raise MobileError(503, "unavailable", "请修复主机依赖后继续原请求") from exc
    return {"run_id": accepted.run_id, "turn_id": accepted.turn_id, "phase": accepted.phase}
