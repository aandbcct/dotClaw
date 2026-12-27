"""封闭的桌面 API 边界。页面只持有当前回环会话令牌。"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from pydantic import ValidationError
from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from ..channel.workspace_options import WorkspaceOptionsResponse
from .profile import Profile, ProfileError

DESKTOP_ORIGIN = "http://tauri.localhost"


def protect(app: ASGIApp, token: str, port: int, *, local: bool) -> ASGIApp:
    """仅向内置页面开放带令牌的业务路由，跨域预检由外层处理。"""
    async def authenticated(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            if (headers.get("host") != f"127.0.0.1:{port}"
                    or headers.get("origin") != DESKTOP_ORIGIN
                    or not scope["path"].startswith("/api/v1/")
                    or not secrets.compare_digest(headers.get("authorization", "").encode(), f"Bearer {token}".encode())):
                await Response(status_code=403)(scope, receive, send)
                return
            if local:
                # 仅受管服务可授予本机身份，客户端请求头不能声明此权限。
                scope["dotclaw.local_desktop"] = True
        await app(scope, receive, send)

    return CORSMiddleware(
        authenticated, allow_origins=[DESKTOP_ORIGIN],
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Last-Event-ID"],
        expose_headers=["Content-Disposition"],
    )


async def check_service(client: httpx.AsyncClient) -> None:
    """用无副作用的工作区选项契约识别服务，拒绝登录 HTML 和重定向。"""
    try:
        response = await client.get("/api/v1/options", timeout=8)
        if response.status_code in (401, 403):
            raise ProfileError("服务拒绝访问，请核对访问令牌。")
        if response.status_code != 200:
            raise ProfileError(f"服务未提供工作区接口（HTTP {response.status_code}）。")
        WorkspaceOptionsResponse.model_validate_json(response.content)
    except httpx.RequestError as error:
        raise ProfileError("无法连接指定服务，请检查地址、证书和网络。") from error
    except ValidationError as error:
        raise ProfileError("该地址没有返回兼容的 dotClaw 工作区。") from error


@asynccontextmanager
async def relay(profile: Profile) -> AsyncIterator[FastAPI]:
    """目标只取自已验证的连接配置，不允许页面指定转发主机或访问非 API 路径。"""
    auth = {"Authorization": f"Bearer {profile.secret}"} if profile.secret else {}
    async with httpx.AsyncClient(
        base_url=profile.settings.endpoint, headers=auth, trust_env=False,
        follow_redirects=False, timeout=httpx.Timeout(10, read=None),
    ) as client:
        await check_service(client)
        app = FastAPI(openapi_url=None)

        @app.api_route("/api/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
        async def forward(request: Request, path: str) -> Response:
            # 外部代理即使指向回环地址，也不能执行本机运维、连接器授权或手机管理。
            if path.lstrip("/").partition("/")[0] in {"operations", "connectors", "mobile-admin"}:
                return Response(status_code=403)
            if "\\" in path or any(s in {".", ".."} for s in path.split("/")):
                return Response(status_code=400)
            # 保留转义和游标，由固定的源构建 URL。绝不透传页面的回环密钥、Cookie 或 Host。
            raw_path = request.scope["raw_path"]
            if request.scope["query_string"]:
                raw_path += b"?" + request.scope["query_string"]
            url = client.base_url.copy_with(raw_path=raw_path)
            headers = {key: request.headers[key] for key in ("content-type", "last-event-id", "accept") if key in request.headers}
            req = client.build_request(request.method, url, headers=headers, content=await request.body())
            try:
                upstream = await client.send(req, stream=True)
            except httpx.RequestError:
                return JSONResponse({"error": {"code": "disconnected", "message": "服务连接中断，请检查连接后查询原请求。"}}, status_code=502)
            if upstream.is_redirect:
                await upstream.aclose()
                return Response(status_code=502)

            async def stream() -> AsyncIterator[bytes]:
                try:
                    async for chunk in upstream.aiter_bytes():
                        yield chunk
                finally:
                    await upstream.aclose()

            selected = {key: upstream.headers[key] for key in ("content-type", "content-disposition") if key in upstream.headers}
            return StreamingResponse(stream(), headers=selected, status_code=upstream.status_code)

        yield app
