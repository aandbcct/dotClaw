"""Google Workspace 桌面授权。仅显式安装允许调用浏览器。"""

import asyncio
from base64 import urlsafe_b64encode
from hashlib import sha256
import secrets
import time
from urllib.parse import parse_qs, urlencode
import webbrowser

import httpx

from .contracts import ConnectorError, Field, Spec


# 每项分别给出只读和可写模式的完整范围，避免申请无关的管理权限。
_SCOPES = {
    "google_gmail": ("gmail.readonly", "gmail.readonly gmail.compose"),
    "google_calendar": (
        "calendar.calendarlist.readonly calendar.events.readonly calendar.events.freebusy",
        "calendar.calendarlist.readonly calendar.events",
    ),
    "google_drive": ("drive.readonly", "drive.readonly drive.file"),
    "google_docs": ("documents.readonly", "documents"),
    "google_sheets": ("spreadsheets.readonly", "spreadsheets"),
    "google_slides": ("presentations.readonly", "presentations"),
    "google_tasks": ("tasks.readonly", "tasks"),
    "google_chat": (
        "chat.spaces.readonly chat.memberships.readonly chat.messages.readonly chat.users.readstate.readonly",
        "chat.spaces.readonly chat.memberships.readonly chat.messages.readonly chat.users.readstate.readonly chat.messages.create",
    ),
    "google_people": ("directory.readonly userinfo.profile contacts.readonly", ""),
}
_FAILED = "Google 授权失败，请检查客户端配置或重新授权"
_FIELDS = (
    Field("client_id", "Google 桌面客户端 ID", required=False,
          hint="使用已启用 AI 代理的桌面客户端，安装时在本机浏览器授权。也可只填访问令牌。"),
    Field("client_secret", "客户端密钥", secret=True, required=False, hint="按桌面客户端配置填写。"),
    Field("access_token", "手动访问令牌", secret=True, required=False,
          hint="与桌面授权二选一，不含 Bearer 前缀，手填令牌过期后需重新填写。"),
)


def fields(spec: Spec) -> tuple[Field, ...]:
    return _FIELDS if spec.id in _SCOPES else spec.fields


async def _browser_code(params: dict[str, str]) -> tuple[str, str]:
    result = asyncio.get_running_loop().create_future()

    async def receive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(5):
                request = await reader.readuntil(b"\r\n\r\n")
            method, target, version = request.split(b"\r\n", 1)[0].decode("ascii").split()
            path, _, query = target.partition("?")
            args = parse_qs(query, keep_blank_values=True, max_num_fields=32)
            valid = (method == "GET" and path == "/" and version.startswith("HTTP/1.")
                     and args.get("state") == [params["state"]] and not result.done())
            if valid:
                codes = args.get("code", [])
                result.set_result(codes[0] if len(codes) == 1 and "error" not in args else "")
            status = b"200 OK" if valid else b"400 Bad Request"
            writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Type: text/plain; charset=utf-8\r\n"
                         b"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nConnection: close\r\n\r\n"
                         + ("请返回 dotClaw 查看授权结果。" if valid else "无效授权请求。").encode())
            await writer.drain()
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            # 浏览器预连接、损坏或超长的本地请求不能终止正在等待的授权。
            return
        finally:
            writer.close()

    try:
        async with asyncio.timeout(180):
            server = await asyncio.start_server(receive, "127.0.0.1", 0, limit=16384)
            async with server:
                redirect = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
                url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(
                    {**params, "redirect_uri": redirect}
                )
                if not await asyncio.to_thread(webbrowser.open, url):
                    raise ConnectorError("无法打开本机浏览器，请检查默认浏览器设置")
                code = await result
    except TimeoutError:
        raise ConnectorError("Google 授权超时，请重新安装") from None
    except (OSError, webbrowser.Error):
        raise ConnectorError("无法启动本机 Google 授权，请检查浏览器和本地端口") from None
    if not code:
        raise ConnectorError("Google 授权已取消或未获批准")
    return code, redirect


async def _exchange(values: dict[str, str], grant: dict[str, str], scopes: str = "") -> dict[str, str]:
    form = {"client_id": values["client_id"], **grant}
    if values.get("client_secret"):
        form["client_secret"] = values["client_secret"]
    try:
        async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
            response = await client.post("https://oauth2.googleapis.com/token", data=form)
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError, RecursionError):
        raise ConnectorError(_FAILED) from None
    if not isinstance(data, dict):
        raise ConnectorError(_FAILED)
    token = data.get("access_token")
    lifetime = data.get("expires_in")
    granted = data.get("scope", scopes)
    renewal = data.get("refresh_token", values.get("refresh_token"))
    if (not isinstance(token, str) or not token or not token.isascii() or not token.isprintable()
            or type(lifetime) is not int or lifetime <= 0
            or not isinstance(granted, str) or not set(scopes.split()).issubset(granted.split())
            or not isinstance(renewal, str) or not renewal):
        raise ConnectorError(_FAILED)
    return {**values, "access_token": token, "refresh_token": renewal,
            "expires_at": str(int(time.time()) + lifetime)}


async def authorize(spec: Spec, values: dict[str, str], write_enabled: bool) -> dict[str, str]:
    if spec.id not in _SCOPES:
        return values
    if values.keys() - {field.key for field in _FIELDS}:
        raise ConnectorError("Google 授权字段无效")
    if values.get("access_token"):
        if values.get("client_id") or values.get("client_secret"):
            raise ConnectorError("请只选择桌面授权或手动访问令牌其中一种方式")
        return {"access_token": values["access_token"]}
    if not values.get("client_id"):
        raise ConnectorError("请填写 Google 桌面客户端 ID 或访问令牌")

    names = _SCOPES[spec.id][bool(write_enabled and spec.writes)]
    scopes = " ".join(f"https://www.googleapis.com/auth/{name}" for name in names.split())
    verifier = secrets.token_urlsafe(48)
    challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    code, redirect = await _browser_code({
        "client_id": values["client_id"], "response_type": "code", "scope": scopes,
        "access_type": "offline", "prompt": "consent", "state": secrets.token_urlsafe(32),
        "code_challenge_method": "S256", "code_challenge": challenge,
    })
    return await _exchange(values, {
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": redirect, "code_verifier": verifier,
    }, scopes)


async def refresh(spec: Spec, values: dict[str, str]) -> dict[str, str]:
    if spec.id not in _SCOPES or not values.get("refresh_token"):
        return values
    if int(values["expires_at"]) > time.time() + 60:
        return values
    return await _exchange(values, {
        "grant_type": "refresh_token", "refresh_token": values["refresh_token"],
    })
