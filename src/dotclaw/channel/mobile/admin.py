"""电脑本机独占的管理入口。移动监听器永远不挂载此路由。"""

from __future__ import annotations

from ipaddress import IPv4Address, ip_address
import socket
import sqlite3

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field

from .api import MobileInput, NETWORKS
from .devices import MobileError
from .listener import MobileAccess


async def local_only(request: Request, response: Response) -> None:
    """同时验证真实对端、目标和浏览器同源写，拒绝转发来访。"""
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
