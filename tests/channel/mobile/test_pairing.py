"""配对通过真实本机管理路由和临时 HTTPS 端口，不使用账号或现有数据。"""

import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import socket
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import httpx
import pytest

from dotclaw.channel.mobile.listener import MobileAccess
from dotclaw.channel.web.app import create_app

ADMIN = "/api/v1/mobile-admin"
ROOT = "/mobile/v1"
LOCAL = "http://127.0.0.1:8765"
CREDENTIAL = "ad" * 32
BEARER = {"Authorization": "Bearer " + CREDENTIAL}


@pytest.fixture
async def desktop(tmp_path):
    host = SimpleNamespace(project_root=tmp_path, shutdown=AsyncMock())
    factory = AsyncMock(return_value=host)
    app = create_app(host_factory=factory)
    async with app.router.lifespan_context(app):
        access = app.state.mobile_access
        access._port = 0
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=LOCAL,
                                    headers={"Origin": LOCAL, "Content-Type": "application/json"}) as admin:
            yield admin, access
    factory.assert_awaited_once()
    host.shutdown.assert_awaited_once()


async def _pinned(qr: dict) -> ssl.SSLContext:
    # 只读取对端公开证书，校验扫码指纹且验证 IP 后才允许发送凭证。
    url = urlsplit(qr["url"])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    _, writer = await asyncio.open_connection(url.hostname, url.port, ssl=context)
    cert = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    writer.close()
    await writer.wait_closed()
    public = x509.load_der_x509_certificate(cert).public_key()
    assert sha256(public.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).hexdigest() == qr["spki_sha256"]
    return ssl.create_default_context(cadata=ssl.DER_cert_to_PEM_cert(cert))


async def _enable(admin: httpx.AsyncClient) -> dict:
    result = await admin.put(ADMIN + "/access", json={"enabled": True, "lan_address": "127.0.0.1"})
    assert result.json()["enabled"], result.text
    invite = (await admin.post(ADMIN + "/invites", json={})).json()
    assert invite["qr"].startswith("data:image/png;base64,")
    return invite


async def test_real_tls_binding_management_and_reboot(desktop):
    admin, access = desktop
    assert not (await admin.get(ADMIN + "/access")).json()["enabled"]
    assert not access.devices.path.exists()
    assert (await admin.post(ADMIN + "/invites", json={})).status_code == 409
    invite = await _enable(admin)
    qr = json.loads(invite["payload"])
    payload = {"label": "测试手机", "invite": qr["invite"], "credential": CREDENTIAL}
    async with httpx.AsyncClient(base_url=qr["url"], verify=await _pinned(qr), trust_env=False) as phone:
        assert (await phone.get(ROOT + "/pair/status")).status_code == 401
        assert (await phone.post(ROOT + "/pair", json={**payload, "desktop": True})).status_code == 422
        pending = (await phone.post(ROOT + "/pair", json=payload)).json()
        assert pending["status"] == "pending" and len(pending["code"]) == 6
        assert (await phone.post(ROOT + "/pair", json=payload)).json() == pending
        assert (await phone.post(ROOT + "/pair", json={**payload, "credential": "bc" * 32})).status_code == 409
        assert (await phone.get(ROOT + "/state", headers=BEARER)).status_code == 401
        assert (await phone.get(ROOT + "/pair/status", headers=BEARER)).json() == pending
        devices = (await admin.get(ADMIN + "/devices")).json()
        assert devices["invitation"]["pending"]["code"] == pending["code"]
        url = ADMIN + f"/invites/{invite['id']}/confirm"
        assert (await admin.post(url, json={"device_id": "wrong"})).status_code == 409
        assert (await admin.post(url, json={"device_id": pending["device_id"]})).status_code == 200
        assert (await phone.post(ROOT + "/pair", json=payload)).status_code == 401
        assert (await phone.get(ROOT + "/pair/status", headers=BEARER)).json()["status"] == "active"
        assert (await admin.post(ADMIN + "/invites", json={})).status_code == 409
        # 不仅检查虚构资源返回 404，还核对实际监听应用没有挂载电脑路由。
        paths = access._server.config.app.openapi()["paths"]
        assert ROOT + "/state" in paths and all(path.startswith(ROOT + "/") for path in paths)
        for path in (ADMIN + "/access", "/api/v1/connectors", "/api/v1/sessions", "/api/v1/media/options",
                     "/api/v1/calendar", "/api/v1/sessions/test/runs/test/sandbox/export", "/docs", "/openapi.json"):
            assert (await phone.get(path, headers=BEARER)).status_code == 404
        for path in (ADMIN + "/turns/old/retry-prepare", "/api/v1/approvals/test",
                     "/api/v1/assistant/screenshot", "/api/v1/media/ask"):
            assert (await phone.post(path, headers=BEARER, json={})).status_code == 404
        assert (await phone.get(ROOT + "/pair/status", headers={**BEARER, "X-Forwarded-For": "127.0.0.1"})).status_code == 403
        assert (await phone.get(ROOT + "/pair/status", headers={**BEARER, "Origin": LOCAL})).status_code == 403
    assert CREDENTIAL.encode() not in access.devices.path.read_bytes()
    old = access.devices.active
    await access.close()
    assert old.closed.is_set()
    restored = MobileAccess(access._host, set(), access.devices.directory, 0)
    await restored.restore()
    try:
        assert restored.devices.pin == qr["spki_sha256"] and restored.devices.host_id == qr["host_id"]
        async with httpx.AsyncClient(base_url=restored.url, verify=await _pinned({**qr, "url": restored.url}),
                                    trust_env=False, headers=BEARER) as phone:
            assert (await phone.get(ROOT + "/pair/status")).json()["device_id"] == pending["device_id"]
            live = restored.devices.active
            restored.devices.revoke(live.id)
            assert live.closed.is_set()
            denied = await phone.get(ROOT + "/pair/status")
            assert denied.status_code == 401 and denied.json()["error"]["code"] == "device_revoked"
    finally:
        await restored.close()


async def test_local_only_expiry_rejection_and_disable(desktop):
    admin, access = desktop
    for headers in ({"Host": "example.net"}, {"Origin": "http://127.0.0.1:1234"},
                    {"X-Forwarded-Host": "localhost"}, {"Sec-Fetch-Site": "cross-site"},
                    {"Content-Type": "text/plain"}):
        assert (await admin.put(ADMIN + "/access", json={"enabled": False}, headers=headers)).status_code == 403
    for address in ("0.0.0.0", "8.8.8.8", "::", "localhost"):
        assert (await admin.put(ADMIN + "/access", json={"enabled": True, "lan_address": address})).status_code == 400
    invite = await _enable(admin)
    qr = json.loads(invite["payload"])
    async with httpx.AsyncClient(base_url=qr["url"], verify=await _pinned(qr), trust_env=False) as phone:
        data = {"invite": qr["invite"], "label": "测试", "credential": CREDENTIAL}
        assert (await phone.post(ROOT + "/pair", json=data)).status_code == 200
        assert (await admin.delete(ADMIN + f"/invites/{invite['id']}")).status_code == 200
        assert (await phone.get(ROOT + "/pair/status", headers=BEARER)).status_code == 401
        again = await _enable(admin)
        access.devices.invitation.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        data["invite"] = json.loads(again["payload"])["invite"]
        assert (await phone.post(ROOT + "/pair", json=data)).status_code == 401
        assert not (await admin.put(ADMIN + "/access", json={"enabled": False})).json()["enabled"]
        # 复用的 HTTP 长连接可能已经被服务器主动关闭，另建 TCP 连接验证端口停用。
        target = urlsplit(qr["url"])
        with pytest.raises(ConnectionRefusedError):
            await asyncio.open_connection(target.hostname, target.port)


async def test_busy_port_does_not_kill_web_or_replace_lost_key(desktop):
    admin, access = desktop
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        access._port = occupied.getsockname()[1]
        request = {"enabled": True, "lan_address": "127.0.0.1"}
        failed = (await admin.put(ADMIN + "/access", json=request)).json()
        assert not failed["enabled"] and failed["error"]
    assert (await admin.put(ADMIN + "/access", json=request)).json()["enabled"]
    await access.close()
    (access.devices.directory / "mobile.key").unlink()
    restored = MobileAccess(access._host, set(), access.devices.directory, 0)
    await restored.restore()
    try:
        assert restored.url is None and restored.error
    finally:
        await restored.close()
