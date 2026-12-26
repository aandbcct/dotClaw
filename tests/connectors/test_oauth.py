"""以本地替身覆盖授权回调、令牌交换和刷新，不监听端口或访问 Google。"""

import asyncio
from base64 import urlsafe_b64encode
from hashlib import sha256
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from dotclaw.connectors import oauth
from dotclaw.connectors.catalog import SPECS
from dotclaw.connectors.contracts import ConnectorError


_GOOGLE = {spec.id: spec for spec in SPECS if spec.id.startswith("google_")}
_GMAIL = _GOOGLE["google_gmail"]


@pytest.fixture
def exchange(monkeypatch):
    post = AsyncMock(return_value=httpx.Response(
        200, request=httpx.Request("POST", "https://oauth2.googleapis.com/token"),
        json={"access_token": "new", "refresh_token": "renew", "expires_in": 3600},
    ))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(oauth.time, "time", lambda: 1000)
    return post


async def test_manual_and_non_google(monkeypatch):
    browser = AsyncMock()
    monkeypatch.setattr(oauth, "_browser_code", browser)
    assert {field.key for field in oauth.fields(_GMAIL)} == {"client_id", "client_secret", "access_token"}
    assert all(not field.required for field in oauth.fields(_GMAIL))
    other = next(spec for spec in SPECS if spec.id == "microsoft365")
    assert oauth.fields(other) == other.fields
    manual = {"access_token": "manual"}
    assert await oauth.authorize(_GMAIL, manual, False) == manual
    assert await oauth.refresh(_GMAIL, manual) is manual
    assert await oauth.authorize(other, manual, True) is manual
    for invalid in ({}, {"client_secret": "x"}, {**manual, "client_id": "x"},
                    {**manual, "expires_at": "5"}, {**manual, "refresh_token": "x"}):
        with pytest.raises(ConnectorError):
            await oauth.authorize(_GMAIL, invalid, False)
    browser.assert_not_awaited()


@pytest.mark.parametrize("service,read,write", [
    ("gmail", "gmail.readonly", "gmail.compose"),
    ("calendar", "calendar.events.readonly", "calendar.events"),
    ("drive", "drive.readonly", "drive.file"),
    ("docs", "documents.readonly", "documents"),
    ("sheets", "spreadsheets.readonly", "spreadsheets"),
    ("slides", "presentations.readonly", "presentations"),
    ("tasks", "tasks.readonly", "tasks"),
    ("chat", "chat.messages.readonly", "chat.messages.create"),
    ("people", "contacts.readonly", ""),
])
async def test_scope_and_pkce(service, read, write, monkeypatch, exchange):
    browser = AsyncMock(return_value=("demo-code", "http://127.0.0.1:50123/"))
    monkeypatch.setattr(oauth, "_browser_code", browser)
    spec = _GOOGLE[f"google_{service}"]
    values = {"client_id": "desktop", "client_secret": "private"}
    for enabled in (False, True):
        saved = await oauth.authorize(spec, values, enabled)
        params = browser.await_args.args[0]
        names = {s.removeprefix("https://www.googleapis.com/auth/") for s in params["scope"].split()}
        assert (write if enabled and write else read) in names
        if not enabled:
            assert write not in names
        assert params["access_type"] == "offline" and params["state"]
        assert "client_secret" not in params and "code_verifier" not in params
        grant = exchange.await_args.kwargs["data"]
        assert grant["code"] == "demo-code" and grant["client_secret"] == "private"
        digest = sha256(grant["code_verifier"].encode()).digest()
        assert params["code_challenge"] == urlsafe_b64encode(digest).decode().rstrip("=")
        assert params["code_challenge_method"] == "S256"
        assert saved == {**values, "access_token": "new", "refresh_token": "renew", "expires_at": "4600"}


async def test_refresh_preserves_or_rotates_token(exchange):
    values = {"client_id": "desktop", "refresh_token": "old", "access_token": "old-access", "expires_at": "1061"}
    assert await oauth.refresh(_GMAIL, values) is values
    exchange.assert_not_awaited()
    values["expires_at"] = "1060"
    assert (await oauth.refresh(_GMAIL, values))["refresh_token"] == "renew"
    assert exchange.await_args.kwargs["data"] == {
        "client_id": "desktop", "refresh_token": "old", "grant_type": "refresh_token",
    }
    exchange.return_value = httpx.Response(200, request=exchange.return_value.request,
                                          json={"access_token": "new", "expires_in": 120})
    assert (await oauth.refresh(_GMAIL, values))["refresh_token"] == "old"
    exchange.return_value = httpx.Response(400, request=exchange.return_value.request, text="private details")
    with pytest.raises(ConnectorError) as error:
        await oauth.refresh(_GMAIL, values)
    assert "private" not in str(error.value)


@pytest.mark.parametrize("answer", ["code=ok", "error=access_denied", "code=a&code=b"])
async def test_loopback_state_and_denial(monkeypatch, answer):
    server = MagicMock()
    server.sockets[0].getsockname.return_value = ("127.0.0.1", 50123)
    start = AsyncMock(return_value=server)
    monkeypatch.setattr(asyncio, "start_server", start)

    async def open_browser(function, url):
        assert start.await_args.args[1:] == ("127.0.0.1", 0)
        receive = start.await_args.args[0]
        query = parse_qs(urlsplit(url).query)
        assert query["redirect_uri"] == ["http://127.0.0.1:50123/"]
        for state, status in [("wrong", b"400"), ("correct", b"200")]:
            reader = asyncio.StreamReader()
            reader.feed_data(f"GET /?state={state}&{answer} HTTP/1.1\r\n\r\n".encode())
            writer = MagicMock()
            writer.drain = AsyncMock()
            await receive(reader, writer)
            assert status in writer.write.call_args.args[0]
            writer.close.assert_called_once()
        return True

    monkeypatch.setattr(asyncio, "to_thread", open_browser)
    if answer == "code=ok":
        assert await oauth._browser_code({"state": "correct"}) == ("ok", "http://127.0.0.1:50123/")
    else:
        with pytest.raises(ConnectorError):
            await oauth._browser_code({"state": "correct"})
    server.__aexit__.assert_awaited_once()
