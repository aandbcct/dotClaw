"""真实本机进程、隔离业务库和外部 HTTP 替身，禁止读取工作树私有配置。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from unittest.mock import patch

import httpx
import pytest
from pydantic import ValidationError

from dotclaw.bootstrap.storage_lock import StorageInUseError, acquire_storage
from dotclaw.desktop.gateway import DESKTOP_ORIGIN, protect, relay
from dotclaw.desktop.profile import Connection, Profile, ProfileError

ROOT = Path(__file__).resolve().parents[2]
WINDOWS = pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows 用户级 DPAPI")


def test_exclusive_lock_is_released_on_close(tmp_path: Path) -> None:
    db = tmp_path / "data" / "one.db"
    with acquire_storage(db):
        with pytest.raises(StorageInUseError):
            acquire_storage(db.parent / ".." / "data" / "one.db")
        with acquire_storage(tmp_path / "separate.db"):
            pass
    with acquire_storage(db):
        pass


@pytest.mark.parametrize("local", [True, False])
async def test_only_authenticated_local_requests_get_trusted_scope(local: bool) -> None:
    from starlette.responses import JSONResponse

    async def inspect(scope, receive, send):
        await JSONResponse(scope.get("dotclaw.local_desktop"))(scope, receive, send)

    gateway = protect(inspect, "session", 9012, local=local)
    headers = {"Origin": DESKTOP_ORIGIN, "Authorization": "Bearer session",
               "X-DotClaw-Local-Desktop": "true", "X-DotClaw-Operations": "1"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url="http://127.0.0.1:9012") as client:
        path = "/api/v1/notifications"
        assert (await client.get(path, headers=headers)).json() is (True if local else None)
        for invalid in ({"Host": "localhost:9012"}, {"Authorization": "Bearer other"}, {"Origin": "null"}):
            assert (await client.get(path, headers={**headers, **invalid})).status_code == 403


@pytest.mark.parametrize("url", [
    "https://example.org/path", "http://192.168.1.1", "file:///data", "https://name:key@host",
    "http://127.0.0.1@outside", "http://localhost?token=abc", "http://localhost#id", "https://example.org\\a",
])
def test_invalid_external_url(url: str) -> None:
    with pytest.raises(ValidationError):
        Connection.model_validate_json(json.dumps({"mode": "external", "endpoint": url}))


def test_secret_bound_to_origin_and_profile() -> None:
    def request(endpoint: str, key: str = "", reuse: bool = False) -> Connection:
        return Connection.model_validate_json(json.dumps({
            "mode": "external", "endpoint": endpoint, "secret": key, "reuseSecret": reuse,
        }))

    endpoint = "https://host.invalid"
    with pytest.raises(ProfileError):
        Profile.configure(request(endpoint), None)
    saved = Profile.configure(request(endpoint, "alpha"), None)
    assert Profile.configure(request(endpoint, reuse=True), saved).scope == saved.scope
    assert Profile.configure(request(endpoint, "beta"), saved).scope != saved.scope
    other = Profile.configure(request("https://elsewhere.invalid", "alpha"), saved)
    assert other.scope != saved.scope
    assert Profile.configure(request(endpoint, "alpha"), other).scope == saved.scope
    assert Profile.configure(request(endpoint, "beta"), other).scope != saved.scope
    with pytest.raises(ProfileError):
        Profile.configure(request("https://elsewhere.invalid", reuse=True), saved)


@WINDOWS
def test_dpapi_roundtrip_and_corruption(tmp_path: Path) -> None:
    path = tmp_path / "profile.bin"
    profile = Profile.configure(Connection.model_validate_json(
        '{"mode":"local","model":"local","endpoint":"http://localhost:9999","secret":"test-secret-123"}'
    ), None)
    profile.save(path)
    assert b"test-secret-123" not in path.read_bytes()
    assert Profile.load(path) == profile
    path.write_bytes(b"broken")
    with pytest.raises(ProfileError):
        Profile.load(path)


@WINDOWS
def test_desktop_notification_only_carries_checked_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from dotclaw.channel.windows_notifications import WindowsNotificationDelivery

    targets = []
    monkeypatch.setattr(WindowsNotificationDelivery, "_initialize_toaster", lambda self: None)
    monkeypatch.setattr(
        WindowsNotificationDelivery, "_deliver_on_worker",
        lambda self, title, body, target: targets.append(target),
    )
    origin = "http://127.0.0.1:8765"
    delivery = WindowsNotificationDelivery(origin, desktop_activation=True)
    try:
        delivery.deliver(123, "标题", "内容", origin + "/?workspace=assistant&notification=123")
        delivery.deliver(456, "标题", "内容", origin + "/?workspace=background&job=job1&execution=run2")
        with pytest.raises(ValueError):
            delivery.deliver(123, "标题", "内容", origin + "/?workspace=assistant&notification=999")
        assert targets == ["dotclaw://notification/123", "dotclaw://notification/456"]
    finally:
        delivery.close()


@contextmanager
def service(
    root: Path, resources: Path, connection: dict[str, str] | None, version: str = "1", *, update: bool = False,
) -> Iterator[dict]:
    """独立进程与真实父子管道，超时后只清理本测试创建的子进程。"""
    with tempfile.TemporaryFile() as log, subprocess.Popen(
        [sys.executable, "-X", "utf8", "-m", "dotclaw.desktop"], cwd=root,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
    ) as process:
        assert process.stdin and process.stdout
        try:
            process.stdin.write(json.dumps({
                "root": str(root), "resources": str(resources), "version": version, "connection": connection,
            }).encode() + b"\n")
            process.stdin.flush()
            with ThreadPoolExecutor(max_workers=1) as reader:
                try:
                    reply = reader.submit(process.stdout.readline).result(timeout=90)
                except TimeoutError:
                    process.kill()
                    raise
            if not reply:
                log.seek(0)
                pytest.fail(log.read().decode())
            assert b"synthetic-secret" not in reply
            result = json.loads(reply)
            yield result
            if update:
                process.stdin.write(b"U")
            process.stdin.close()
            status = process.wait(timeout=25)
            log.seek(0)
            assert status == (1 if result["state"] == "error" else 0), log.read().decode()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


@WINDOWS
def test_real_service_cold_start_auth_lock_restart_upgrade(tmp_path: Path) -> None:
    root = tmp_path / "用户数据"
    root.mkdir()
    resources = tmp_path / "安装目录"
    shutil.copytree(ROOT / ".dotclaw/agentConfig", resources / "agents")
    shutil.copyfile(ROOT / "config.example.yaml", resources / "config.example.yaml")
    workspace = tmp_path / "专用工作目录"
    settings = {
        "mode": "local", "endpoint": "http://127.0.0.1:1/v1", "model": "fixture",
        "secret": "synthetic-secret", "workspace": str(workspace),
        "vision": True, "transcription": "test-audio",
    }
    with service(root, resources, None) as reply:
        assert reply["state"] == "setup"
    with service(root, resources, settings) as reply:
        assert reply["state"] == "ready", reply["message"]
        headers = {"Origin": DESKTOP_ORIGIN, "Authorization": f"Bearer {reply['token']}"}
        with httpx.Client(base_url=f"http://127.0.0.1:{reply['port']}", trust_env=False, timeout=20) as client:
            assert client.get("/api/v1/options").status_code == 403
            assert client.get("/api/v1/options", headers={**headers, "Origin": "https://example.org"}).status_code == 403
            assert client.get("/", headers=headers).status_code == 403
            preflight = client.options("/api/v1/options", headers={
                "Origin": DESKTOP_ORIGIN, "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization,last-event-id",
            })
            assert preflight.headers["access-control-allow-origin"] == DESKTOP_ORIGIN
            assert client.get("/api/v1/options", headers=headers).json()["models"] == ["desktop-chat"]
            connectors = client.get("/api/v1/connectors", headers={**headers, "Sec-Fetch-Site": "cross-site"})
            assert connectors.status_code == 200 and isinstance(connectors.json()["items"], list)
            devices = client.get("/api/v1/mobile-admin/devices", headers={**headers, "Sec-Fetch-Site": "cross-site"})
            assert devices.status_code == 200 and devices.headers["Cache-Control"] == "no-store"
            assert devices.json() == {"active": None, "invitation": None}
            media = client.get("/api/v1/media/options?owner=new", headers=headers).json()
            assert media["model"] == "desktop-chat" and media["vision_models"] == ["desktop-chat"]
            assert media["transcription_model"] == "desktop-transcription"
            assert reply["settings"]["transcription"] == "test-audio"
            assert "synthetic-secret" not in client.get("/api/v1/settings", headers=headers).text
            result = client.post("/api/v1/personal-tasks", json={"title": "提交材料"}, headers=headers)
            result.raise_for_status()
            with service(root, resources, None) as duplicate:
                assert duplicate["state"] == "error" and "正在使用" in duplicate["message"]
                assert duplicate["settings"]["model"] == "fixture" and duplicate["hasSecret"]
    (workspace / "个人资料").write_text("不复制", encoding="utf-8")
    artifact = workspace / "dotclaw-background" / "result.txt"
    artifact.parent.mkdir(exist_ok=True)
    artifact.write_text("已登记产物", encoding="utf-8")
    with service(root, resources, None, "2", update=True) as again:
        assert again["state"] == "ready", again["message"]
        assert again["token"] != reply["token"]
        [backup] = list((root / "backups").iterdir())
        headers["Authorization"] = f"Bearer {again['token']}"
        result = httpx.get(f"http://127.0.0.1:{again['port']}/api/v1/personal-tasks", headers=headers, trust_env=False)
        assert result.json()["items"][0]["title"] == "提交材料"
    assert (backup / "complete").exists()
    assert (backup / "dotclaw-background/result.txt").read_text(encoding="utf-8") == "已登记产物"
    assert not list(backup.rglob("个人资料"))
    assert not (root / "model_router_config.yaml").exists()
    prepared = root / "backups" / (root / "pending-update").read_text(encoding="ascii")
    assert (prepared / "complete").is_file() and (prepared / "version").read_text() == "2"
    with service(root, resources, None, "3") as upgraded:
        assert upgraded["state"] == "ready"
    assert not (root / "pending-update").exists()
    assert set((root / "backups").iterdir()) == {backup, prepared}


class Upstream(BaseHTTPRequestHandler):
    """访问记录仅保存到内存，模拟带认证的已有服务。"""

    def do_POST(self) -> None:
        if self.headers.get("Authorization") != "Bearer upstream" or self.headers.get("Cookie"):
            self.send_error(401)
            return
        content = self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(201)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b"event: run.accepted\n" + b"data: " + content + b"\n\n")

    def do_GET(self) -> None:
        if (self.headers.get("Authorization") != "Bearer upstream"
                or self.headers.get("X-DotClaw-Operations") or self.headers.get("X-DotClaw-Local-Desktop")):
            self.send_error(401)
            return
        if self.path == "/api/v1/options":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"agents":[],"models":["one"],"default_model":"one","default_agent_id":"default"}')
        elif self.path == "/api/v1/move":
            self.send_response(302)
            self.send_header("Location", "http://localhost:1/")
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(f"data: {self.path} {self.headers.get('Last-Event-ID')}\n\n".encode())


async def test_relay_keeps_cursor_query_auth_and_rejects_redirect() -> None:
    with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        connection = Connection.model_validate_json(json.dumps({"mode": "external", "endpoint": url, "secret": "upstream"}))
        profile = Profile.configure(connection, None)
        try:
            async with relay(profile) as app:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://desktop") as client:
                    reply = await client.get("/api/v1/events?limit=5&before=2", headers={
                        "Authorization": "Bearer temporary", "Last-Event-ID": "e2-c4",
                        "X-DotClaw-Operations": "1", "X-DotClaw-Local-Desktop": "true",
                    })
                    assert reply.text == "data: /api/v1/events?limit=5&before=2 e2-c4\n\n"
                    assert reply.headers["content-type"].startswith("text/event-stream")
                    assert (await client.get("/api/v1/move")).status_code == 502
                    # 外部工作区即使在同一台电脑上，也不能收到本机专用请求。
                    with patch.object(Upstream, "log_request") as upstream:
                        for route in ("operations", "operations/health", "%6Fperations%2Fhealth",
                                      "/operations/health", "connectors", "connectors/google/confirmation",
                                      "mobile-admin", "mobile-admin/devices", "mobile-admin%2Faccess"):
                            assert (await client.get(f"/api/v1/{route}")).status_code == 403
                        assert (await client.post("/api/v1/operations/backup")).status_code == 403
                        retry = await client.post("/api/v1/mobile-admin/turns/original/retry-prepare",
                                                  json={"run_id": "test-run"})
                        assert retry.status_code == 403
                        upstream.assert_not_called()
                    created = await client.post(
                        "/api/v1/assistant/messages", content=b'{"key":"one"}',
                        headers={"Authorization": "Bearer temporary", "Cookie": "browser=not-forwarded"},
                    )
                    assert created.status_code == 201
                    assert created.text == 'event: run.accepted\ndata: {"key":"one"}\n\n'
            # 断开客户端转发后，原有服务仍应继续工作。
            assert httpx.get(url + "/api/v1/options", headers={"Authorization": "Bearer upstream"}, trust_env=False).is_success
            profile.secret = "wrong"
            with pytest.raises(ProfileError, match="拒绝访问"):
                async with relay(profile):
                    pytest.fail("错误令牌不能连接")
        finally:
            server.shutdown()
            thread.join()
