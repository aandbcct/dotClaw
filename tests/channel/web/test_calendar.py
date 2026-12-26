"""临时库上的日历 HTTP 合约、并发、恢复与回执。"""

import asyncio
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from dotclaw.assistant.service import AssistantService
from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository
from dotclaw.channel.web.app import create_app
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.reminder_service import ReminderService
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


ZONE = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 28, 9, tzinfo=ZONE)
CAL = "/api/v1/calendar"
TASKS = "/api/v1/personal-tasks"


def clock():
    return NOW


@pytest.fixture
async def web(tmp_path):
    path = tmp_path / "calendar.sqlite3"
    repo = SqlitePersonalTaskRepository(path, ZONE)
    await repo.initialize()
    host = SimpleNamespace(
        personal_task_service=PersonalTaskService(repo, timezone=ZONE, clock=clock),
        followup_service=FollowupService(SqliteFollowupRepository(path), timezone=ZONE, clock=clock),
        reminder_service=ReminderService(repo, timezone=ZONE, clock=clock),
        project_root=None, shutdown=AsyncMock(), scheduler_enabled=False,
    )

    async def restart():
        await repo.initialize()
        host.assistant_service = AssistantService(path, timezone=ZONE, repository=SqliteAssistantRepository(path), clock=clock)
        return host

    app = create_app(host_factory=restart)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, repo, restart


def at(value):
    return f"2026-12-29T{value}:00+08:00"


def plan(start, end, *, event=False):
    return {"kind": "event" if event else "task",
            "event_time" if event else "scheduled_time": {"kind": "datetime", "value": at(start)},
            "end_time": {"kind": "datetime", "value": at(end)}}


def create(key, title, start, end, **extra):
    return {"title": title, "planning": plan(start, end), "operation_id": key, **extra}


async def present(client, review, key="shown"):
    response = await client.post(f"{CAL}/reviews/{review['request_id']}/presented", json={
        "version": review["version"], "display_digest": review["display_digest"], "operation_id": key})
    assert response.status_code == 200, response.text


async def resolve(client, review, decision="accept_overlap", key="decide"):
    return await client.post(CAL + "/resolve", json={"request_id": review["request_id"], "operation_id": key,
        "expected_version": review["version"], "display_digest": review["display_digest"], "decision": decision})


async def test_query_then_commit_and_replay_preserves_original_response(web):
    client, repo, _ = web
    for i, (start, end) in enumerate([("13:00", "14:00"), ("15:00", "16:00")]):
        response = await client.post(TASKS, json=create(str(i), f"会议{i}", start, end))
        assert response.status_code == 201, response.text
    window = {"from": at("13:00"), "until": at("18:00")}
    result = await client.post(CAL + "/freebusy", json={**window, "duration_minutes": 90})
    assert result.status_code == 200, result.text
    assert result.json()["candidates"][0]["start"] == "2026-12-29T08:00:00Z"
    body = create("gym", "健身", "16:00", "17:30")
    check = await client.post(CAL + "/check", json={"changes": [
        {"action": "create", "row": 1, "title": "健身", "deadline": None, "planning": body["planning"]}]})
    assert check.status_code == 200 and not check.json()["conflicts"]
    with closing(repo._connect()) as db:
        assert db.execute("SELECT count(*) FROM personal_tasks").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM assistant_requests").fetchone()[0] == 0
    created = await client.post(TASKS, json=body)
    assert created.status_code == 201 and created.json()["receipt_id"]
    duplicate = await client.post(TASKS, json=body)
    assert duplicate.json() == created.json()
    changed = await client.post(TASKS, json={**body, "title": "其他"})
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "key_conflict"
    agenda = (await client.get(CAL, params=window)).json()
    assert agenda["items"][-1]["task_id"] == created.json()["id"]
    assert agenda["items"][-1]["end"]["value"] == at("17:30")
    assert (await client.get(CAL + "/reviews")).json()["items"] == []


async def test_conflict_restart_display_and_single_use(web):
    client, repo, restart = web
    assert (await client.post(TASKS, json=create("a", "组会", "14:30", "15:30"))).status_code == 201
    body = create("b", "面试", "15:00", "16:00", reminders=[{"kind": "before_scheduled", "offset_minutes": 30}])
    conflict = await client.post(TASKS, json=body)
    assert conflict.status_code == 409, conflict.text
    review = conflict.json()["error"]["details"]
    assert review["alternatives"][0]["start"] == "2026-12-29T07:30:00Z"
    assert review["conflicts"][0]["title"] == "组会"
    assert (await client.post(TASKS, json=body)).json() == conflict.json()
    assert (await resolve(client, review, key="unshown")).json()["error"]["code"] == "review_not_presented"
    await restart()
    assert (await client.get(CAL + "/reviews")).json()["items"] == [review]
    await present(client, review)
    await present(client, review, "shown-again")
    assert (await resolve(client, review, decision="accept_risk", key="wrong")).status_code == 422
    result = await resolve(client, review)
    assert result.status_code == 200, result.text
    assert result.json()["receipt_id"]
    assert (await resolve(client, review)).json() == result.json()
    assert (await resolve(client, review, key="again")).status_code == 409
    with closing(repo._connect()) as db:
        assert db.execute("SELECT count(*) FROM personal_tasks").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM task_reminders").fetchone()[0] == 1
        assert db.execute("SELECT status FROM assistant_requests").fetchone()[0] == "resolved"


async def test_race_then_conflict_version_changes_and_abandon(web):
    client, repo, _ = web
    responses = await asyncio.gather(*[client.post(TASKS, json=create(i, i, "10:00", "11:00")) for i in ("a", "b")])
    saved, conflict = sorted(responses, key=lambda r: r.status_code)
    assert [saved.status_code, conflict.status_code] == [201, 409]
    review = conflict.json()["error"]["details"]
    await present(client, review)
    task = saved.json()
    change = await client.put(f"{TASKS}/{task['id']}", json={"title": task["title"], "deadline": None,
        "expected_version": 1, "description": "", "operation_id": "extend", "planning": plan("10:00", "11:30")})
    assert change.status_code == 200, change.text
    stale = await resolve(client, review)
    assert stale.status_code == 409, stale.text
    new = stale.json()["error"]["details"]
    assert new["version"] == 2 and new["display_digest"] != review["display_digest"]
    await present(client, new, "show2")
    assert (await resolve(client, new, "abandon", "give-up")).status_code == 200
    assert len(await repo.list(None)) == 1


async def test_preferences_keep_contact_settings_and_compare_version(web):
    client, repo, _ = web
    settings = (await client.get(CAL + "/preferences")).json()
    assert settings["version"] == 1 and not settings["windows"]
    body = {"operation_id": "rules", "expected_version": 1, "timezone": "Asia/Shanghai",
            "windows": [{"weekday": 2, "start": "19:00", "end": "22:00", "mode": "allow"}]}
    updated = await client.put(CAL + "/preferences", json=body)
    assert updated.status_code == 200 and updated.json()["version"] == 2
    assert (await client.put(CAL + "/preferences", json=body)).json() == updated.json()
    assert (await client.put(CAL + "/preferences", json={**body, "operation_id": "old"})).status_code == 409
    assert (await client.post(TASKS, json=create("a", "会议", "18:45", "19:30"))).status_code == 422
    clear = await client.put(CAL + "/preferences", json={**body, "expected_version": 2, "operation_id": "clear", "windows": []})
    assert clear.json()["windows"] == []
    with closing(repo._connect()) as db:
        assert db.execute("SELECT version FROM assistant_contact_preferences").fetchone()[0] == 1


async def test_review_reselection_retires_old_version_and_keeps_only_the_new_interval(web):
    client, repo, _ = web
    await client.post(TASKS, json=create("meeting", "组会", "14:30", "15:30"))
    first = await client.post(TASKS, json=create("interview", "面试", "15:00", "16:00"))
    review = first.json()["error"]["details"]
    await present(client, review)
    result = await client.post(TASKS, json=create("reselect", "面试", "15:30", "16:30",
        review_id=review["request_id"], review_version=review["version"]))
    assert result.status_code == 201, result.text
    assert not (await client.get(CAL + "/reviews")).json()["items"]
    assert (await resolve(client, review)).status_code == 409
    assert len(await repo.list(None)) == 2


async def test_reopen_never_revives_a_cancelled_reminder(web):
    client, repo, restart = web
    initial = await client.post(TASKS, json=create("a", "备课", "10:00", "11:00",
        reminders=[{"kind": "before_scheduled", "offset_minutes": 10}]))
    task_id = initial.json()["id"]
    path = f"{TASKS}/{task_id}/status"
    assert (await client.post(path, json={"operation_id": "stop", "status": "cancelled", "expected_version": 1})).status_code == 200
    await client.post(TASKS, json=create("b", "组会", "10:00", "11:00"))
    result = await client.post(path, json={"operation_id": "reopen", "status": "pending", "expected_version": 2})
    assert result.status_code == 409
    assert (await repo.get(task_id)).status.value == "cancelled"
    await restart()
    review = result.json()["error"]["details"]
    await present(client, review)
    saved = await resolve(client, review)
    assert saved.status_code == 200 and saved.json()["task_refs"][0]["id"] == task_id
    assert (await repo.get(task_id)).status.value == "pending"
    assert (await repo.list_reminders(task_id))[0].status.value == "cancelled"


async def test_report_survives_rename_and_cancellation_until_exact_change_accepted(web):
    client, repo, restart = web
    original = await client.post(TASKS, json=create("a", "面试", "10:00", "11:00",
        planning=plan("10:00", "11:00", event=True), reminders=[{"kind": "before_event", "offset_minutes": 30}]))
    meeting = (await client.post(TASKS, json=create("b", "组会", "15:00", "16:00"))).json()
    task_id = original.json()["id"]
    path = f"{TASKS}/{task_id}"
    report = await client.put(path, json={"title": "面试", "expected_version": 1, "description": "", "deadline": None,
        "operation_id": "report", "planning": plan("15:00", "16:00", event=True), "change_origin": "reported"})
    assert report.status_code == 409, report.text
    review = report.json()["error"]["details"]
    await present(client, review)
    await restart()
    rename = await client.put(path, json={"title": "复试", "expected_version": 1, "description": "带材料",
        "deadline": None, "operation_id": "rename"})
    assert rename.status_code == 200, rename.text
    assert (await resolve(client, review)).status_code == 409
    stopped = await client.post(f"{TASKS}/{meeting['id']}/status",
        json={"operation_id": "release", "expected_version": 1, "status": "cancelled"})
    assert stopped.status_code == 200
    query = {"from": at("14:00"), "until": at("17:00")}
    agenda = (await client.get(CAL, params=query)).json()
    assert len(agenda["uncertain"]) == 1 and agenda["uncertain"][0]["title"] == "复试"
    assert not (await client.post(CAL + "/freebusy", json={**query, "duration_minutes": 120})).json()["candidates"]
    assert (await repo.list_reminders(task_id))[0].version == 1
    latest = (await client.get(CAL + "/reviews")).json()["items"][0]
    assert latest["version"] > review["version"] and latest["decisions"] == ["accept_change", "abandon"]
    await present(client, latest, "show-latest")
    saved = await resolve(client, latest, "accept_change", "save-latest")
    assert saved.status_code == 200, saved.text
    task = await repo.get(task_id)
    assert (task.title, task.description, task.version) == ("复试", "带材料", 3)
    assert task.planning.event_time.value == datetime.fromisoformat(at("15:00"))
    assert (await repo.list_reminders(task_id))[0].next_fire_at == datetime.fromisoformat(at("14:30"))
    assert not (await client.get(CAL, params=query)).json()["uncertain"]


@pytest.mark.parametrize("append_reminder", [False, True])
async def test_receipt_undo_checks_independent_reminders_after_restart(web, append_reminder):
    client, repo, restart = web
    task = (await client.post(TASKS, json=create("item", "论文", "10:00", "11:00"))).json()
    task_id = task["id"]
    update = await client.put(f"{TASKS}/{task_id}", json={"title": "论文", "description": "", "deadline": None,
        "expected_version": 1, "planning": {"scheduled_time": {"kind": "datetime", "value": at("15:00")}},
        "operation_id": "move"})
    assert update.status_code == 200
    assert (await repo.get(task_id)).planning.end_time.value == datetime.fromisoformat(at("16:00"))
    await restart()
    if append_reminder:
        reminder = await client.post(f"{TASKS}/{task_id}/reminders",
            json={"expected_task_version": 2, "rule": {"kind": "before_scheduled", "offset_minutes": 15}})
        assert reminder.status_code == 201
    receipt = f"{CAL}/receipts/{update.json()['receipt_id']}"
    assert (await client.get(receipt)).json()["can_undo"] is not append_reminder
    undo = await client.post(receipt + "/undo", json={"operation_id": "undo"})
    assert undo.status_code == (409 if append_reminder else 200), undo.text
    saved = await repo.get(task_id)
    assert saved.planning.start.value == datetime.fromisoformat(at("15:00" if append_reminder else "10:00"))
    assert saved.version == (2 if append_reminder else 3)
    assert (await client.post(receipt + "/undo", json={"operation_id": "undo"})).json() == undo.json()
    assert (await client.post(receipt + "/undo", json={"operation_id": "again"})).status_code == 409


async def test_feedback_is_all_or_nothing_with_original_source_and_mask(web):
    client, repo, restart = web
    base = await client.post(TASKS, json=create("a", "论文", "09:00", "10:00",
        reminders=[{"kind": "before_scheduled", "offset_minutes": 30}]))
    task_id = base.json()["id"]
    await client.post(TASKS, json=create("b", "组会", "15:00", "16:00"))
    url = f"{TASKS}/{task_id}/followup"
    setup = await client.put(url, json={"task_id": task_id, "request_id": "start",
        "expected_task_version": 1, "expected_followup_version": None, "agreement": "请跟进", "source_quote": "请跟进"})
    assert setup.status_code == 200, setup.text
    body = {"task_id": task_id, "request_id": "feedback-original", "expected_task_version": 1,
            "expected_followup_version": 1, "report": "updated", "summary": "材料交了一半",
            "source_quote": "材料交了一半，改到三点，明早再问",
            "scheduled_time": {"kind": "datetime", "value": at("15:00")},
            "next_contact": {"at": "2026-12-30T09:00:00+08:00", "purpose": "确认进度"}}
    response = await client.post(url + "/feedback", json=body)
    assert response.status_code == 409, response.text
    review = response.json()["error"]["details"]
    await restart()
    assert (await client.get(f"{CAL}/reviews/{review['request_id']}")).json() == review
    with closing(repo._connect()) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
    assert (await repo.list_reminders(task_id))[0].version == 1
    await present(client, review)
    saved = await resolve(client, review)
    assert saved.status_code == 200, saved.text
    assert (await resolve(client, review)).json() == saved.json()
    assert (await repo.get(task_id)).planning.end_time.value == datetime.fromisoformat(at("16:00"))
    with closing(repo._connect()) as db:
        rows = db.execute("SELECT summary,source_json FROM task_progress").fetchall()
        assert len(rows) == 1 and rows[0][0] == "材料交了一半" and "feedback-original" in rows[0][1]
    assert (await repo.list_reminders(task_id))[0].version == 2
