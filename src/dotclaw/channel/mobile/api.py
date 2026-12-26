"""仅在独立端口装配的移动 API。身份来自设备绑定，禁止透传本机与代理标志。"""

from __future__ import annotations

import asyncio
from ipaddress import IPv4Address, IPv4Network
import re
import sqlite3

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import ASGIApp, Receive, Scope, Send, Message

from ...bootstrap.application_host import ApplicationHost
from .devices import Device, Devices, MobileError

NETWORKS = tuple(IPv4Network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8"))
PREFIX = "/mobile/v1"


class MobileInput(BaseModel):
    """边界只接受声明过的字段，错误响应不带输入值。"""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class PairInput(MobileInput):
    invite: str = Field(pattern=r"^[a-zA-Z0-9_-]{43}$", repr=False)
    label: str = Field(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")
    credential: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)


def failure(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status,
                        headers={"Cache-Control": "no-store"})


async def mobile_error(request: Request, exc: MobileError) -> JSONResponse:
    return failure(exc.status, exc.code, str(exc))


async def unavailable(request: Request, exc: Exception) -> JSONResponse:
    return failure(503, "unavailable", "主机资料暂时不可用，请核对原请求")


def credential(request: Request) -> str:
    values = request.headers.getlist("authorization")
    match = re.fullmatch(r"Bearer ([0-9a-f]{64})", values[0]) if len(values) == 1 else None
    if not match:
        raise MobileError(401, "invalid_credential", "请先绑定设备")
    return match[1]


def check_device(request: Request) -> Device:
    """有查询等待的写操作在交给业务服务之前重验入场时的绑定。"""
    device: Device = request.state.device
    if device.closed.is_set():
        raise MobileError(401, "invalid_credential", "连接已关闭，请重新核对设备状态")
    return device


class MobileGate:
    """在解析正文前校验来源和凭证，等待业务读取期间失效的绑定不能再取得响应。"""

    def __init__(self, app: ASGIApp, devices: Devices, generation: int) -> None:
        self.app = app
        self.devices = devices
        self.generation = generation

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        try:
            self._admit(request)
        except MobileError as exc:
            await failure(exc.status, exc.code, str(exc))(scope, receive, send)
            return
        denied = False

        async def guarded_send(message: Message) -> None:
            nonlocal denied
            if message["type"] == "http.response.start":
                if hasattr(request.state, "device") and request.state.device.closed.is_set():
                    denied = True
                    await failure(401, "invalid_credential", "连接已关闭")(scope, receive, send)
                    return
                message["headers"].append((b"cache-control", b"no-store"))
            if not denied:
                await send(message)

        await self.app(scope, receive, guarded_send)

    def _admit(self, request: Request) -> None:
        headers = request.headers
        if self.generation != self.devices.generation:
            raise MobileError(503, "unavailable", "本机已停用移动访问")
        if (not request.client or request.scope["scheme"] != "https" or "origin" in headers
                or any(key == "forwarded" or key.startswith("x-forwarded-") for key in headers)):
            raise MobileError(403, "not_allowed", "仅允许直连本机的移动客户端")
        try:
            remote = IPv4Address(request.client.host)
        except ValueError as exc:
            raise MobileError(403, "not_allowed", "仅允许局域网访问") from exc
        if not any(remote in net for net in NETWORKS):
            raise MobileError(403, "not_allowed", "仅允许局域网访问")
        path = request.scope["path"]
        if path == PREFIX + "/pair" and request.method == "POST":
            length = headers.get("content-length", "")
            if not length.isdigit() or len(length) > 4 or int(length) > 2048:
                raise MobileError(413, "invalid_request", "配对内容过长")
        elif path != PREFIX + "/pair/status" or request.method != "GET":
            request.state.device = self.devices.authenticate(credential(request))
        if request.method == "POST" and headers.get("content-type", "").split(";")[0] != "application/json":
            raise MobileError(415, "invalid_request", "需要 JSON 请求")


def create_mobile_app(host: ApplicationHost, devices: Devices, tasks: set[asyncio.Task[None]]) -> FastAPI:
    """移动监听不挂载原 Web 应用，也不持有第二份宿主生命周期。"""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.state.host = host
    app.state.devices = devices
    app.state.submission_tasks = tasks
    app.add_middleware(MobileGate, devices=devices, generation=devices.generation)
    app.add_exception_handler(MobileError, mobile_error)
    app.add_exception_handler(sqlite3.Error, unavailable)
    app.add_exception_handler(OSError, unavailable)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return failure(422, "invalid_request", "请核对请求内容")

    @app.post(PREFIX + "/pair")
    async def pair(body: PairInput) -> dict:
        return devices.apply(body.invite, body.label, body.credential)

    @app.get(PREFIX + "/pair/status")
    async def pair_status(request: Request) -> dict:
        return devices.status(credential(request))

    return app
