"""同一请求与同一运行的可恢复性、控制边界与断开观察。"""

import asyncio
from dataclasses import replace
from datetime import timedelta
import json
import sqlite3
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from dotclaw.channel.web.app import create_app
from dotclaw.desktop.gateway import DESKTOP_ORIGIN, protect
from dotclaw.runtime.domain.cancellation import CancellationDisposition, CancellationReceipt
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind

from .test_pairing import ADMIN, LOCAL


def _accepted(response: httpx.Response) -> dict:
    assert response.status_code == 200 and response.text.startswith("event: run.accepted\n")
    return json.loads(response.text.splitlines()[1].removeprefix("data: "))


async def test_lost_first_response_reconnect_and_single_drive(mobile):
    phone, runtime = mobile.phone, mobile.case.runtime
    key = str(uuid4())
    body = {"client_request_id": key, "content": "  明天提醒我发邮件  "}
    assert (await phone.get(f"receipts/{key}")).status_code == 404
    assert (await phone.post("messages", json={**body, "session_id": "x"})).status_code == 422
    assert (await phone.post("messages", json={**body, "reply_to_notification_id": 12,
            "continue_ref": {"kind": "turn", "id": "x"}})).status_code == 422
    first = _accepted(await phone.post("messages", json=body))
    await asyncio.gather(*mobile.tasks)
    run_id = first["run_id"]
    receipt = (await phone.get(f"receipts/{key}")).json()
    assert receipt["phase"] == "ended" and receipt["outcome"] == "completed"
    assert set(receipt) == {"episode_id", "turn_id", "user_message_id", "run_id", "phase", "outcome", "error_code"}
    assert receipt["run_id"] == run_id
    duplicate = _accepted(await phone.post("messages", json=body))
    assert duplicate["duplicate"] and duplicate["run_id"] == run_id
    assert (await phone.post("messages", json={**body, "content": "不同内容"})).status_code == 409
    assert (await phone.post("messages", json={**body, "reply_to_notification_id": 42})).status_code == 409
    assert len(runtime.prepares) == len(runtime.starts) == 1
    state = (await phone.get("state")).json()
    assert state["current_episode"]["id"] == first["episode_id"] and not state["active_turn"]
    assert (await phone.get("episodes")).json()["items"][0]["turn_count"] == 1
    turns = (await phone.get(f"episodes/{first['episode_id']}/turns")).json()["items"]
    assert len(turns) == 1 and turns[0]["user_text"] == body["content"] and turns[0]["assistant_text"] == "已收到"
    assert "error_message" not in turns[0] and "frozen_request_json" not in turns[0]
    events = f"runs/{run_id}/events"
    for cursor in ("bad", "e6-c2", "e5-c3"):
        assert (await phone.get(events, headers={"Last-Event-ID": cursor})).status_code == 422
    stream = await phone.get(events, headers={"Last-Event-ID": "e3-c1"})
    assert "id: e5-c2\nevent: run.snapshot" in stream.text
    snapshot = json.loads(stream.text.splitlines()[2].removeprefix("data: "))
    assert snapshot["terminal"] and snapshot == (await phone.get(f"runs/{run_id}/activity")).json()
    assert "tools" not in snapshot and "steps" not in snapshot


@pytest.mark.parametrize("desktop", [False, True], ids=["web", "desktop"])
async def test_recover_preparation_from_computer_after_lost_phone(mobile, desktop):
    runtime = mobile.case.runtime
    runtime.prepare_error = True
    key = str(uuid4())
    body = {"client_request_id": key, "content": "保留原请求，只做一次"}
    assert (await mobile.phone.post("messages", json=body)).status_code == 503
    receipt = (await mobile.phone.get(f"receipts/{key}")).json()
    assert receipt["phase"] == "preparing" and receipt["error_code"] == "prepare_failed"
    assert len(runtime.prepares) == 1 and not runtime.runs
    mobile.devices.revoke(mobile.devices.active.id)
    assert (await mobile.phone.get(f"receipts/{key}")).status_code == 401
    await mobile.entry.recover()
    assert len(runtime.prepares) == 1
    app = create_app(host_factory=AsyncMock(return_value=mobile.host))
    run, turn = receipt["run_id"], receipt["turn_id"]
    url = f"{ADMIN}/turns/{turn}/retry-prepare"
    async with app.router.lifespan_context(app):
        target = protect(app, "fixture", 8765, local=True) if desktop else app
        headers = {"Origin": DESKTOP_ORIGIN, "Authorization": "Bearer fixture"} if desktop else {"Origin": LOCAL}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=target), base_url=LOCAL,
                                    headers=headers) as admin:
            state = (await admin.get("/api/v1/assistant/state")).json()
            assert state["active_turn"]["can_retry_mobile"] is True
            if not desktop:
                claimed = {"Origin": DESKTOP_ORIGIN, "X-DotClaw-Local-Desktop": "true"}
                assert (await admin.post(url, json={"run_id": run}, headers=claimed)).status_code == 403
                assert len(runtime.prepares) == 1
            assert (await admin.post(url, json={"run_id": str(uuid4())})).status_code == 404
            assert (await admin.post(url, json={"run_id": run, "content": "替换"})).status_code == 422
            assert (await admin.post(url, json={"run_id": run})).status_code == 503
            runtime.prepare_error = False
            success = await admin.post(url, json={"run_id": run})
            assert success.json() == {"turn_id": turn, "run_id": run, "phase": "active"}
            assert (await admin.post(url, json={"run_id": run})).status_code == 200
            assert runtime.prepares[-1].to_dict() == runtime.prepares[0].to_dict()
            assert runtime.scheduled == [run]
            await mobile.entry.drive(run)
            assert len(runtime.starts) == 1
            following = await mobile.entry.accept("下一条可以输入", "computer")
            assert following.run_id != run
            assert (await admin.post(url, json={"run_id": run})).status_code == 409


@pytest.mark.parametrize("kind", ["turn", "episode"])
async def test_recovery_shows_selected_original_not_latest_input(mobile, kind):
    first = await mobile.entry.accept("整理出差的邀请函", "first")
    await mobile.entry.drive(first.run_id)
    original = await mobile.history.get_turn("personal", first.turn_id)
    episode = await mobile.history.get_episode("personal", first.episode_id)
    target = {"kind": kind, "id": original.id if kind == "turn" else episode.id}
    mobile.case.runtime.prepare_error = True
    body = {"client_request_id": str(uuid4()), "content": "按上次的办", "continue_ref": target}
    assert (await mobile.phone.post("messages", json=body)).status_code == 503
    assert "mobile_continue" not in (await mobile.phone.get("state")).json()["active_turn"]
    mobile.devices.revoke(mobile.devices.active.id)
    app = create_app(host_factory=AsyncMock(return_value=mobile.host))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=LOCAL) as web:
            state = (await web.get("/api/v1/assistant/state")).json()
            preview = state["active_turn"]["mobile_continue"]
            assert preview == {**target, "label": original.user_text if kind == "turn" else episode.title,
                               "at": original.accepted_at if kind == "turn" else episode.started_at}
            assert "frozen_request_json" not in str(state)


async def test_failure_status_distinguishes_missing_and_unavailable(mobile, monkeypatch):
    monkeypatch.setattr(mobile.history, "find_turn", AsyncMock(side_effect=sqlite3.OperationalError("私有错误")))
    response = await mobile.phone.get(f"receipts/{uuid4()}")
    assert response.status_code == 503 and "私有错误" not in response.text
    assert not mobile.case.runtime.prepares


async def test_mobile_rejects_undeclared_scope_and_duplicate_or_invalid_cursor(mobile):
    for path in ("state?session_id=private", "episodes?limit=1&limit=20", "tasks?desktop=true",
                 f"notifications/{2**63}", f"tasks?offset={2**63}"):
        response = await mobile.phone.get(path)
        assert response.status_code == 422 and response.json()["error"]["code"] == "invalid_request"
        assert "private" not in response.text
    assert (await mobile.phone.get("episodes?limit=1")).status_code == 200
    response = await mobile.phone.post("messages?assistant_id=other", json={
        "client_request_id": str(uuid4()), "content": "不能代入额外身份"})
    assert response.status_code == 422 and not mobile.case.runtime.prepares
    for path in ("desktop/maintenance", "connectors/confirm", "browser/approve"):
        denied = await mobile.phone.post(path, json={"desktop": True})
        assert denied.status_code == 404 and denied.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize("revoke", [False, True], ids=["disabled", "revoked"])
async def test_interrupted_read_distinguishes_disabling_access_from_revocation(mobile, revoke):
    turn = await mobile.entry.accept("读取中切换绑定", "computer")
    reading = asyncio.Event()
    release = asyncio.Event()
    interaction = mobile.host.session_interaction
    original = interaction.snapshot_run_by_id

    async def paused(run_id):
        result = await original(run_id)
        reading.set()
        await release.wait()
        return result

    interaction.snapshot_run_by_id = paused
    response = asyncio.create_task(mobile.phone.get(f"runs/{turn.run_id}/activity"))
    await asyncio.wait_for(reading.wait(), 3)
    device = mobile.devices.active
    if revoke:
        mobile.devices.revoke(device.id)
    else:
        mobile.devices.invalidate()
    release.set()
    result = await asyncio.wait_for(response, 3)
    assert turn.run_id not in result.text
    if revoke:
        assert result.status_code == 401 and result.json()["error"]["code"] == "device_revoked"
        assert (await mobile.phone.get("pair/status")).json()["error"]["code"] == "device_revoked"
    else:
        assert result.status_code == 503 and result.json()["error"]["code"] == "unavailable"
        assert mobile.devices.active.id == device.id and not mobile.devices.active.closed.is_set()


async def test_device_revocation_interrupts_quiet_observer_only(mobile):
    accepted = await mobile.entry.accept("电脑已接收", "computer")
    assert (await mobile.phone.post("messages", json={"content": "并发", "client_request_id": str(uuid4())})).status_code == 409
    run = accepted.run_id
    assert len(await mobile.history.list_turns("personal")) == 1
    waiting = asyncio.Event()
    stopped = asyncio.Event()

    async def watch(run_id, cursor):
        try:
            yield await mobile.host.session_interaction.snapshot_run_by_id(run_id)
            waiting.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    mobile.host.session_interaction.watch_run_by_id = watch
    request = asyncio.create_task(mobile.phone.get(f"runs/{run}/events"))
    await asyncio.wait_for(waiting.wait(), 3)
    mobile.devices.revoke(mobile.devices.active.id)
    response = await asyncio.wait_for(request, 3)
    assert response.text.count("event: run.snapshot") == 1 and stopped.is_set()
    assert not mobile.case.runtime.runs[run].state.is_ended()
    assert not mobile.case.runtime.starts
    assert (await mobile.phone.get(f"runs/{run}/activity")).status_code == 401


async def test_run_id_alone_does_not_grant_access(mobile):
    for endpoint in ("activity", "events", "results"):
        assert (await mobile.phone.get(f"runs/unknown/{endpoint}")).status_code == 404
    accepted = await mobile.entry.accept("电脑请求", "computer")
    run_id = accepted.run_id
    runtime = mobile.case.runtime
    runtime.runs[run_id] = replace(runtime.runs[run_id], scope=RunScope(RunScopeKind.BACKGROUND, "unrelated", "x"))
    assert (await mobile.phone.get(f"runs/{run_id}/activity")).status_code == 404
    assert (await mobile.phone.post(f"runs/{run_id}/resume", json={})).status_code == 404


async def test_confirmed_retry_resumes_frozen_request_and_survives_episode_cut(mobile):
    runtime = mobile.case.runtime
    runtime.prepare_error = True
    body = {"client_request_id": str(uuid4()), "content": "第一段"}
    assert (await mobile.phone.post("messages", json=body)).status_code == 503
    runtime.prepare_error = False
    accepted = _accepted(await mobile.phone.post("messages", json=body))
    assert accepted["duplicate"] and accepted["phase"] == "active"
    assert not runtime.starts
    await mobile.entry.recover()
    assert runtime.scheduled == [accepted["run_id"]]
    await mobile.entry.drive(accepted["run_id"])
    mobile.case.clock.now += timedelta(hours=8)
    assert (await mobile.phone.get("state")).json()["current_episode"] is None
    assert (await mobile.phone.get("receipts/" + body["client_request_id"])).json()["outcome"] == "completed"
    assert (await mobile.phone.get("episodes")).json()["items"][0]["id"] == accepted["episode_id"]
    assert len(runtime.starts) == 1


@pytest.mark.parametrize(("disposition", "status"), [
    (CancellationDisposition.ACCEPTED, 202), (CancellationDisposition.COMMITTING_SUCCESS, 409),
    (CancellationDisposition.ALREADY_ENDED, 200)])
async def test_cancel_admission_is_not_a_terminal_result(mobile, disposition, status):
    accepted = await mobile.entry.accept("取消边界", "computer")
    run_id = accepted.run_id
    mobile.case.runtime.cancel = AsyncMock(return_value=CancellationReceipt(run_id, disposition, None, 1, None, None))
    result = await mobile.phone.post(f"runs/{run_id}/cancel", json={"reason": "本人停止"})
    mobile.case.runtime.cancel.assert_awaited_once_with(run_id, "本人停止")
    assert result.status_code == status and "outcome" not in result.json()
