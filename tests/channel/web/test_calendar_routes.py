"""临时库上的日历 HTTP 合约、并发、恢复与回执。"""

import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from dotclaw.assistant import calendar_service
from dotclaw.assistant.service import AssistantService
from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository, SqliteAssistantTransaction
from dotclaw.channel.web.app import create_app
from dotclaw.personal_tasks.calendar_models import BusySource, Coverage, Interval
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.reminder_service import ReminderService
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from tests.personal_tasks.test_proactive_attention_discovery import _past_contact


ZONE = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 28, 9, tzinfo=ZONE)
CAL = "/api/v1/calendar"
TASKS = "/api/v1/personal-tasks"


def clock():
    return NOW


@pytest.fixture
async def web(tmp_path, request):
    zone = getattr(request, 'param', ZONE)
    path = tmp_path / "calendar.sqlite3"
    repo = SqlitePersonalTaskRepository(path, zone)
    await repo.initialize(new_standalone=True)
    host = SimpleNamespace(
        personal_task_service=PersonalTaskService(repo, timezone=zone, clock=clock),
        followup_service=FollowupService(SqliteFollowupRepository(path), timezone=zone, clock=clock),
        reminder_service=ReminderService(repo, timezone=zone, clock=clock),
        project_root=None, shutdown=AsyncMock(), scheduler_enabled=False,
    )

    async def restart():
        await repo.initialize()
        host.assistant_service = AssistantService(path, timezone=zone, repository=SqliteAssistantRepository(path), clock=clock)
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
    premature = await client.post(TASKS, json=create("early", "面试", "15:30", "16:30",
        review_id=review["request_id"], review_version=review["version"]))
    assert premature.status_code == 409 and premature.json()["error"]["code"] == "review_not_presented"
    assert len(await repo.list(None)) == 1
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


@pytest.mark.parametrize("reselect", [False, True])
async def test_feedback_is_all_or_nothing_with_original_source_and_mask(web, reselect):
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
    early = await client.post(url + "/feedback", json={**body, "request_id": "before-show",
        "scheduled_time": {"kind": "datetime", "value": at("16:00")},
        "review_id": review["request_id"], "review_version": review["version"]})
    assert early.status_code == 409 and early.json()["error"]["code"] == "review_not_presented"
    with closing(repo._connect()) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
    assert (await repo.list_reminders(task_id))[0].version == 1
    await present(client, review)
    if reselect:
        assert review["reselect"] == "followups.feedback"
        selection = {"review_id": review["request_id"], "review_version": review["version"],
            "display_digest": review["display_digest"], "request_id": "new-time", "task_id": task_id,
            "start": {"kind": "datetime", "value": at("16:00")}}
        saved = await client.post(url + "/feedback", json=selection)
        assert saved.status_code == 200, saved.text
        assert (await client.post(url + "/feedback", json=selection)).json() == saved.json()
    else:
        saved = await resolve(client, review)
        assert saved.status_code == 200, saved.text
        assert (await resolve(client, review)).json() == saved.json()
    assert (await repo.get(task_id)).planning.end_time.value == datetime.fromisoformat(at("17:00" if reselect else "16:00"))
    with closing(repo._connect()) as db:
        rows = db.execute("SELECT summary,source_json FROM task_progress").fetchall()
        assert len(rows) == 1 and rows[0][0] == "材料交了一半" and "feedback-original" in rows[0][1]
    reminder = (await repo.list_reminders(task_id))[0]
    assert reminder.version == 2
    assert saved.json()["changes"] == [{"id": reminder.id, "action": "rescheduled", "reason": reminder.reason,
        "next_fire_at": reminder.next_fire_at.isoformat().replace("+00:00", "Z"), "version": 2}]


async def test_g23_busy_storage_has_no_effect_and_original_key_can_retry(web):
    client, repo, _ = web
    body = create("blocked", "锁定检查", "10:00", "11:00")
    with closing(repo._connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        unavailable = await client.post(TASKS, json=body)
        assert unavailable.status_code == 500
        assert "事务暂时无法" in unavailable.json()["error"]["message"]
        assert connection.execute("SELECT count(*) FROM personal_tasks").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM assistant_operations").fetchone()[0] == 0
        connection.rollback()
    saved = await client.post(TASKS, json=body)
    assert saved.status_code == 201
    assert (await client.post(TASKS, json=body)).json() == saved.json()
    assert len(await repo.list(None)) == 1


async def test_g14_preview_uses_local_time_and_detects_reminder_changes_before_confirmation(web):
    client, repo, _ = web
    item = (await client.post(TASKS, json=create("report", "汇报", "10:00", "11:00",
        reminders=[{"kind": "before_scheduled", "offset_minutes": 30}]))).json()
    task_id = item["id"]
    await client.post(TASKS, json=create("busy", "组会", "15:00", "16:00"))
    patch = {"title": "汇报", "description": "", "deadline": None, "planning": plan("15:00", "16:00")}
    preview = await client.post(CAL + "/check", json={"changes": [
        {"action": "update", "task_id": task_id, "expected_version": 1, "patch": patch}]})
    assert preview.status_code == 200, preview.text
    assert preview.json()["timezone"] == ZONE.key
    assert any(at("14:30") in s for s in preview.json()["impacts"])
    conflict = await client.put(f"{TASKS}/{task_id}", json={**patch, "expected_version": 1, "operation_id": "move"})
    card = conflict.json()["error"]["details"]
    assert card["timezone"] == ZONE.key and preview.json()["impacts"][0] in card["impacts"]
    await present(client, card)
    assert (await client.post(f"{TASKS}/{task_id}/reminders", json={"expected_task_version": 1,
        "rule": {"kind": "before_scheduled", "offset_minutes": 10}})).status_code == 201
    response = await resolve(client, card)
    assert response.status_code == 409 and response.json()["error"]["code"] == "review_changed"
    assert (await repo.get(task_id)).version == 1
    updated = response.json()["error"]["details"]
    assert any(at("14:50") in s for s in updated["impacts"])
    await present(client, updated, key="shown-latest")
    saved = await resolve(client, updated, key="accepted-latest")
    assert saved.status_code == 200
    receipt = (await client.get(CAL + "/receipts/" + saved.json()["receipt_id"])).json()
    assert receipt["timezone"] == ZONE.key
    assert all(any(at(when) in msg for msg in receipt["impacts"]) for when in ("14:30", "14:50"))
    assert {r.next_fire_at for r in await repo.list_reminders(task_id)} == {
        datetime.fromisoformat(at("14:30")), datetime.fromisoformat(at("14:50"))}


async def test_g29_payload_measured_in_utf8_never_truncates_or_replaces_a_review(web):
    client, repo, restart = web
    await client.post(TASKS, json=create("block", "组会", "10:00", "11:00"))
    sample = create("draft", "面试", "10:30", "11:30", description="汉字")
    original = (await client.post(TASKS, json=sample)).json()["error"]["details"]

    def size(request_id):
        with closing(repo._connect()) as db:
            return db.execute("SELECT length(CAST(payload_json AS BLOB)) FROM assistant_requests WHERE id=?",
                              (request_id,)).fetchone()[0]

    limit = "汉字" + "x" * (16 * 1024 - size(original["request_id"]))
    response = await client.post(TASKS, json={**sample, "operation_id": "exact", "description": limit})
    assert response.status_code == 409, response.text
    accepted = response.json()["error"]["details"]
    assert size(accepted["request_id"]) == 16384
    await restart()
    await present(client, accepted)
    oversized = await client.post(TASKS, json={**sample, "operation_id": "large", "description": limit + "y",
        "review_id": accepted["request_id"], "review_version": accepted["version"]})
    assert oversized.status_code == 422 and oversized.json()["error"]["code"] == "review_too_large"
    saved = await client.get(f"{CAL}/reviews/{accepted['request_id']}")
    assert saved.json() == accepted
    assert len(await repo.list(None)) == 1


async def test_g23_extended_fields_require_an_operation_key(web):
    client, repo, _ = web
    body = create("tmp", "占用", "10:00", "11:00")
    del body["operation_id"]
    for extra in ({"review_id": "old", "review_version": 1}, {"constraints": {"until": at("09:00")}}):
        assert (await client.post(TASKS, json={**body, **extra})).status_code == 422
    assert not await repo.list(None)
    assert (await client.post(TASKS, json=body)).status_code == 201


async def test_report_changes_only_an_existing_events_time_and_keeps_its_occupancy(web):
    client, repo, _ = web
    original = (await client.post(TASKS, json=create("event", "面试", "10:00", "11:00",
        description="带纸质简历", planning=plan("10:00", "11:00", event=True)))).json()
    task = (await client.post(TASKS, json=create("task", "整理", "12:00", "13:00"))).json()
    body = {"title": "不应覆盖", "expected_version": 1, "description": "", "deadline": None,
        "operation_id": "report-new", "change_origin": "reported",
        "planning": {**plan("15:00", "16:00", event=True), "busy": False}}
    response = await client.put(f"{TASKS}/{original['id']}", json=body)
    assert response.status_code == 200, response.text
    current = await repo.get(original["id"])
    assert (current.title, current.description, current.planning.busy) == ("面试", "带纸质简历", True)
    assert current.planning.event_time.value == datetime.fromisoformat(at("15:00"))
    for other, version in [(task, 1), (original, 2)]:
        invalid = await client.put(f"{TASKS}/{other['id']}", json={
            **body, "operation_id": f"bad-report-{version}", "expected_version": version})
        assert invalid.status_code == 422, invalid.text
        assert (await repo.get(other["id"])).version == version


@pytest.mark.parametrize("web", [ZoneInfo("America/New_York")], indirect=True)
async def test_g07_g22_g30_business_zone_gap_fold_old_payload_and_corrupt_storage(web):
    client, repo, restart = web
    for index, value in enumerate(["2025-03-09T02:30:00-05:00", "2025-03-09T02:30:00-04:00",
                                   "2025-11-02T01:30:00", "2025-11-02T01:30:00-06:00"]):
        rejected = await client.post(TASKS, json={"title": "无效当地时刻", "operation_id": f"reject-{index}",
            "planning": {"scheduled_time": {"kind": "datetime", "value": value}}})
        assert rejected.status_code == 422, rejected.text
        legacy = await client.post(TASKS, json={"title": "旧编辑器输入",
            "planning": {"scheduled_time": {"kind": "datetime", "value": value}}})
        assert legacy.status_code == 422, legacy.text
    assert not await repo.list(None)
    records = []
    for hour in (4, 5):
        start = f"2025-11-02T01:30:47.500-0{hour}:00"
        end = f"2025-11-02T01:45:47.500-0{hour}:00"
        row = await client.post(TASKS, json={"title": "回拨时间", "operation_id": f"fold-{hour}", "planning": {
            "kind": "task", "scheduled_time": {"kind": "datetime", "value": start},
            "end_time": {"kind": "datetime", "value": end}, "busy": False, "estimated": True}})
        assert row.status_code == 201, row.text
        records.append(await repo.get(row.json()["id"]))
    assert (records[1].planning.start.value - records[0].planning.start.value).total_seconds() == 3600
    task = records[1]
    path = f"{TASKS}/{task.id}"
    rejected = await client.put(path, json={"expected_version": 1, "title": "旧编辑器改期", "description": "",
        "deadline": None, "planning": {"scheduled_time": {"kind": "datetime", "value": "2025-03-09T02:30:00-05:00"}}})
    assert rejected.status_code == 422 and (await repo.get(task.id)).version == 1
    payload = {"expected_version": 1, "title": "只改名字", "description": "", "deadline": None,
               "planning": {"kind": "task", "scheduled_time": {"kind": "datetime", "value": start},
                            "event_time": None, "time_text": "", "related_task_id": None}}
    edited = await client.put(path, json=payload)
    assert edited.status_code == 200, edited.text
    await restart()
    assert (await repo.get(task.id)).planning == task.planning
    payload["expected_version"] = 2
    payload["planning"]["scheduled_time"]["value"] = "2025-11-02T01:33:47.500-05:00"
    moved = await client.put(path, json={**payload, "operation_id": "legacy-move"})
    assert moved.status_code == 200, moved.text
    plan_after = (await repo.get(task.id)).planning
    assert plan_after.estimated and not plan_after.busy
    assert plan_after.end_time.value == datetime.fromisoformat("2025-11-02T06:48:47.500Z")
    with closing(repo._connect()) as db:
        db.execute("""UPDATE personal_tasks SET planning_json=json_remove(planning_json,'$.busy') WHERE id=?""", (task.id,))
    broken = await client.get(path)
    assert broken.status_code == 500 and "error" in broken.json()


@pytest.mark.parametrize("end", ["delete", "replace", "abandon"])
async def test_g30_repeated_report_only_marks_the_latest_risk_until_replaced(web, end):
    client, repo, restart = web
    task = (await client.post(TASKS, json=create("orig", "面试", "10:00", "11:00",
        planning=plan("10:00", "11:00", event=True)))).json()
    await client.post(TASKS, json=create("busy", "会议", "13:00", "17:00"))
    path = f"{TASKS}/{task['id']}"
    base = {"title": "面试", "description": "", "deadline": None, "expected_version": 1}
    cards = []
    for i in (13, 15):
        result = await client.put(path, json={**base, "operation_id": f"report-{i}", "change_origin": "reported",
                                             "planning": plan(f"{i}:00", f"{i + 1}:00", event=True)})
        assert result.status_code == 409, result.text
        cards.append(result.json()["error"]["details"])
        await present(client, cards[-1], f"seen-{i}")
    await restart()
    assert (await resolve(client, cards[0])).status_code == 409
    assert (await client.get(CAL + "/reviews")).json()["items"] == [cards[1]]
    window = {"from": at("09:00"), "until": at("18:00")}
    agenda = (await client.get(CAL, params=window)).json()
    assert [row["start"]["value"] for row in agenda["uncertain"]] == [at("15:00")]
    if end == "delete":
        assert (await client.delete(path, params={"expected_version": 1})).status_code == 204
    elif end == "replace":
        result = await client.put(path, json={**base, "operation_id": "actual",
                                              "planning": plan("11:00", "12:00", event=True)})
        assert result.status_code == 200, result.text
    else:
        assert (await resolve(client, cards[1], "abandon", "drop")).status_code == 200
        assert (await repo.get(task["id"])).version == 1
    assert not (await client.get(CAL + "/reviews")).json()["items"]
    assert not (await client.get(CAL, params=window)).json()["uncertain"]


async def test_g21_changed_external_version_and_lost_access_invalidate_acceptance(web, monkeypatch):
    client, repo, _ = web
    read = calendar_service.read_snapshot
    source = BusySource(Coverage(source="work", from_=at("09:00"), until=at("18:00"),
        as_of=NOW, status="complete"), "v1", (Interval(start=at("11:00"), end=at("12:00")),))

    def snapshot(db, zone, now):
        return replace(read(db, zone, now), sources=(source,))

    monkeypatch.setattr(calendar_service, "read_snapshot", snapshot)
    body = create("new", "健身", "11:30", "12:30", constraints={"sources": ["work"]})
    result = await client.post(TASKS, json=body)
    assert result.status_code == 409, result.text
    review = result.json()["error"]["details"]
    assert review["conflicts"][0]["title"] == "外部忙碌"
    await present(client, review)
    source = replace(source, version="v2")
    changed = await resolve(client, review)
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "review_changed"
    second = changed.json()["error"]["details"]
    assert second["version"] > review["version"] and second["conflicts"] == review["conflicts"]
    await present(client, second, "shown-v2")
    source = replace(source, coverage=source.coverage.model_copy(update={"status": "denied"}))
    denied = await resolve(client, second, key="accept-v2")
    assert denied.status_code == 409, denied.text
    latest = denied.json()["error"]["details"]
    assert latest["decisions"] == ["abandon"] and not latest["conflicts"]
    assert any("未完整核对" in reason for reason in latest["risks"])
    assert not await repo.list(None)


async def test_g01_calendar_reads_beyond_task_page_and_keeps_deadline_and_reminder_separate(web):
    client, repo, _ = web
    sample = await client.post(TASKS, json={"title": "旧项目", "operation_id": "older",
        "deadline": {"kind": "datetime", "value": "2026-12-28T12:00:00+08:00"}})
    older = await repo.get(sample.json()["id"])
    with repo._connection_scope(write=True) as db:
        db.executemany("INSERT INTO personal_tasks VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       [repo._encode(replace(older, id=f"older-{index}")) for index in range(100)])
    night = plan("23:00", "01:00", event=True)
    night["event_time"]["value"] = "2026-12-28T23:00:00+08:00"
    overnight = (await client.post(TASKS, json={"operation_id": "night", "title": "夜间活动",
                                                "planning": night})).json()
    due = (await client.post(TASKS, json={"operation_id": "due", "title": "交材料",
        "deadline": {"kind": "datetime", "value": at("00:30")},
        "reminders": [{"kind": "at", "at": at("01:30")}]})).json()
    first = (await client.get(TASKS, params={"limit": 100})).json()
    assert len(first["items"]) == 100 and first["has_more"]
    assert overnight["id"] not in {t["id"] for t in first["items"]}
    filtered = (await client.get(TASKS, params={"deadline_from": "2026-12-29", "deadline_until": "2026-12-30"})).json()
    assert [item["id"] for item in filtered["items"]] == [due["id"]]
    assert filtered["items"][0]["reminder_summary"]["active_count"] == 1
    scope = {"from": at("00:00"), "until": at("02:00")}
    result = (await client.get(CAL, params=scope)).json()
    assert [item["task_id"] for item in result["items"]] == [overnight["id"]]
    assert [item["task_id"] for item in result["deadlines"]] == [due["id"]]
    free = (await client.post(CAL + "/freebusy", json=scope)).json()["free"]
    assert free == [{"start": "2026-12-28T17:00:00Z", "end": "2026-12-28T18:00:00Z"}]


async def test_g07_g25_check_labels_use_application_time_even_with_utc_input(web):
    client, _, _ = web
    locked = (await client.post(TASKS, json=create("class", "晚课", "19:00", "20:00"))).json()
    checked = await client.post(CAL + "/check", json={"locked_task_ids": [locked["id"]], "changes": [
        {"action": "create", "row": 1, "title": "阅读", "planning": {
            "scheduled_time": {"kind": "datetime", "value": "2026-12-29T13:00:00Z"}}}]})
    assert checked.status_code == 200, checked.text
    preview = checked.json()
    assert preview["timezone"] == ZONE.key
    assert at("21:00") in preview["changes"][0]["reason"]
    assert any("晚课" in line and at("19:00") in line and at("20:00") in line for line in preview["impacts"])


async def test_g10_replaced_report_invalidates_another_pending_risk_even_with_same_target(web):
    client, repo, restart = web
    await client.post(TASKS, json=create("group", "组会", "13:00", "15:00"))
    interview = (await client.post(TASKS, json=create("interview", "面试", "10:00", "11:00",
        planning=plan("10:00", "11:00", event=True)))).json()
    path = f"{TASKS}/{interview['id']}"
    report = {"title": "面试", "expected_version": 1, "description": "", "deadline": None, "change_origin": "reported"}
    first = await client.put(path, json={**report, "operation_id": "first", "planning": plan("14:00", "16:00", event=True)})
    assert first.status_code == 409
    pending = (await client.post(TASKS, json=create("trial", "复习", "15:30", "17:00"))).json()["error"]["details"]
    await present(client, pending)
    replacement = await client.put(path, json={**report, "operation_id": "next",
                                               "planning": plan("14:30", "16:30", event=True)})
    assert replacement.status_code == 409
    await restart()
    response = await resolve(client, pending, "accept_risk")
    assert response.status_code == 409, response.text
    updated = response.json()["error"]["details"]
    assert updated["version"] > pending["version"] and updated["display_digest"] != pending["display_digest"]
    assert any("面试" in s and "14:30" in s and "16:30" in s and "复习" in s for s in updated["risks"])
    assert len(await repo.list(None)) == 2
    await present(client, updated, "reveal")
    assert (await resolve(client, updated, "accept_risk", "accept-latest")).status_code == 200


async def test_g29_exact_report_limit_rename_and_oversize_refresh_isolated_from_other_reviews(web):
    client, repo, restart = web
    await client.post(TASKS, json=create("group", "组会", "13:00", "15:00"))
    item = (await client.post(TASKS, json=create("interview", "面试", "10:00", "11:00",
        planning=plan("10:00", "11:00", event=True)))).json()
    path = f"{TASKS}/{item['id']}"
    report = await client.put(path, json={"title": "面试", "expected_version": 1, "description": "", "deadline": None,
        "operation_id": "report", "planning": plan("14:00", "16:00", event=True), "change_origin": "reported"})
    prior = report.json()["error"]["details"]
    other = (await client.post(TASKS, json=create("other", "讨论", "13:00", "14:00"))).json()["error"]["details"]
    # 用原摘录填到精确字节上限，模拟大量重叠和接近上限的合法凭据。
    params = (prior["request_id"],)
    sql = "SELECT payload_json FROM assistant_requests WHERE id=?"
    with closing(repo._connect()) as db:
        value = db.execute(sql, params).fetchone()[0]
        value = value.replace('"source_quote":null', '"source_quote":"xx"')
        value = value.replace('"source_quote":"xx"', '"source_quote":"' + 'x' * (2 + 16384 - len(value.encode())) + '"')
        assert len(value.encode()) == 16384
        db.execute("UPDATE assistant_requests SET payload_json=? WHERE id=?", (value, *params))
        db.commit()
    await present(client, prior)
    renamed = await client.put(path, json={"title": "复试", "expected_version": 1, "description": "", "deadline": None,
                                           "operation_id": "rename"})
    assert renamed.status_code == 200, renamed.text
    with closing(repo._connect()) as db:
        assert db.execute(sql, params).fetchone()[0] == value
    assert (await resolve(client, prior)).status_code == 409
    # 等长改名不额外写刷新标记。再把标题改长，重算后的完整依据已放不下。
    longer = await client.put(path, json={"title": "第二轮面试", "expected_version": 2, "description": "",
                                          "deadline": None, "operation_id": "longer"})
    assert longer.status_code == 200
    await restart()
    response = await client.get(CAL + "/reviews")
    assert response.status_code == 200, response.text
    reviews = {r["request_id"]: r for r in response.json()["items"]}
    assert reviews[other["request_id"]] == other
    limited = reviews[prior["request_id"]]
    assert limited["decisions"] == ["abandon"] and not limited["alternatives"]
    assert "16 KiB" in " ".join(limited["risks"])
    await present(client, limited, "display-block")
    query = {"from": at("15:00"), "until": at("16:00")}
    assert (await client.get(CAL, params=query)).json()["uncertain"]
    assert (await resolve(client, limited, "accept_overlap", "reject")).status_code != 200
    with closing(repo._connect()) as db:
        assert db.execute(sql, params).fetchone()[0] == value
    assert (await resolve(client, limited, "abandon", "release")).status_code == 200
    assert not (await client.get(CAL, params=query)).json()["uncertain"]
    assert (await client.get(CAL + "/reviews")).json()["items"] == [other]


async def test_g23_confirmation_clock_is_sampled_after_obtaining_the_write_lock(web, monkeypatch):
    client, repo, restart = web
    await client.post(TASKS, json=create("busy", "开会", "10:00", "11:00"))
    conflict = await client.post(TASKS, json=create("target", "健身", "10:00", "11:00"))
    pending = conflict.json()["error"]["details"]
    await present(client, pending)
    service = (await restart()).assistant_service
    current = NOW
    monkeypatch.setattr(service, "_clock", lambda: current)
    entering = asyncio.Event()
    acquire = SqliteAssistantTransaction.__aenter__

    async def wait_for_lock(transaction):
        entering.set()
        return await acquire(transaction)

    monkeypatch.setattr(SqliteAssistantTransaction, "__aenter__", wait_for_lock)
    with closing(repo._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        decision = asyncio.create_task(resolve(client, pending))
        await asyncio.wait_for(entering.wait(), timeout=3)
        current = datetime.fromisoformat(at("10:01"))
        db.rollback()
    response = await decision
    assert response.status_code == 422 and response.json()["error"]["code"] == "invalid_time", response.text
    assert len(await repo.list(None)) == 1
    assert (await client.get(CAL + "/reviews")).json()["items"] == [pending]


@pytest.mark.parametrize("changed", [{}, {"constraints": {}}, {"constraints": {"until": at("19:00")}},
                                    {"constraints": {"duration_minutes": 30}}, {"planning": {"kind": "task"}}])
async def test_g09_reselection_cannot_broaden_original_window_or_change_duration(web, changed):
    client, repo, restart = web
    await client.post(TASKS, json=create("busy", "组会", "14:30", "15:30"))
    rules = {"from": at("13:00"), "until": at("16:00"), "duration_minutes": 60}
    response = await client.post(TASKS, json=create("first", "面试", "15:00", "16:00", constraints=rules))
    review = response.json()["error"]["details"]
    assert all(datetime.fromisoformat(c["end"]) <= datetime.fromisoformat(at("16:00")) for c in review["alternatives"])
    await present(client, review)
    await restart()
    link = {"review_id": review["request_id"], "review_version": review["version"]}
    start, end = ("13:00", "13:30") if changed.get("constraints", {}).get("duration_minutes") else ("16:00", "17:00")
    later = await client.post(TASKS, json=create("later", "面试", start, end, **link, **changed))
    assert later.status_code == 422, later.text
    assert len(await repo.list(None)) == 1
    assert (await client.get(CAL + "/reviews")).json()["items"] == [review]
    valid = await client.post(TASKS, json=create("earlier", "面试", "13:00", "14:00", **link))
    assert valid.status_code == 201, valid.text
    assert len(await repo.list(None)) == 2


@pytest.mark.parametrize("event", [False, True])
async def test_g14_new_past_offset_is_paused_in_review_and_receipt(web, monkeypatch, event):
    client, repo, restart = web
    rule = {"kind": "before_event" if event else "before_scheduled", "offset_minutes": 30}
    monkeypatch.setitem(globals(), "NOW", datetime.fromisoformat(at("09:20")))
    await client.post(TASKS, json=create("busy", "组会", "10:00", "11:00"))
    body = create("new", "面试", "10:00", "11:00", planning=plan("10:00", "11:00", event=event), reminders=[rule])
    review = (await client.post(TASKS, json=body)).json()["error"]["details"]
    assert any("将在开始前 30 分钟提醒" in s for s in review["impacts"])
    await present(client, review)
    monkeypatch.setitem(globals(), "NOW", datetime.fromisoformat(at("09:31")))
    await restart()
    changed = await resolve(client, review)
    assert changed.status_code == 409, changed.text
    updated = changed.json()["error"]["details"]
    assert any("暂停" in s for s in updated["impacts"])
    assert len(await repo.list(None)) == 1
    await present(client, updated, "new-shown")
    saved = (await resolve(client, updated, key="new-accept")).json()
    assert any("暂停" in s for s in saved["impacts"])
    assert not any("将在开始前" in s for s in saved["impacts"])
    direct = await client.post(TASKS, json=create("later", "复习", "11:00", "12:00",
        planning=plan("11:00", "12:00", event=event), reminders=[{**rule, "offset_minutes": 90}]))
    assert direct.status_code == 201, direct.text
    assert any("暂停" in s for s in direct.json()["impacts"])
    with closing(repo._connect()) as db:
        assert db.execute("SELECT count(*) FROM task_reminders WHERE status='paused' AND next_fire_at IS NULL").fetchone()[0] == 2


async def test_g17_finish_and_reopen_preserves_delivered_contacts_and_fired_reminder(web, monkeypatch):
    client, repo, restart = web
    item = (await client.post(TASKS, json=create("new", "备课", "10:00", "11:00",
        reminders=[{"kind": "before_scheduled", "offset_minutes": 10}]))).json()
    task_id = item["id"]
    url = f"{TASKS}/{task_id}"
    setup = await client.put(url + "/followup", json={"task_id": task_id, "request_id": "start",
        "expected_task_version": 1, "expected_followup_version": None, "agreement": "请跟进", "source_quote": "请跟进"})
    assert setup.status_code == 200, setup.text
    monkeypatch.setitem(globals(), "NOW", datetime.fromisoformat(at("09:50")))
    await repo.process_due(now=NOW - timedelta(seconds=10), timezone=ZONE, startup=False)
    await repo.process_due(now=NOW, timezone=ZONE, startup=False)
    assert (await repo.list_reminders(task_id))[0].status.value == "fired"
    with closing(repo._connect()) as db, db:
        basis = f"task:{task_id}:scheduled:{at('10:00')}"
        waiting, delivered, read = [_past_contact(db, task_id, NOW, "planned_result", basis, "备课", body)
                                    for body in ("待投递", "已投递", "已读")]
        db.execute("""INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at)
                      VALUES(?,'browser','done','accepted',?,?)""", (delivered, NOW.isoformat(), NOW.isoformat()))
        db.execute("UPDATE notifications SET read_at=? WHERE id=?", (NOW.isoformat(), read))
    stop = await client.post(url + "/status", json={"operation_id": "end", "status": "completed", "expected_version": 1})
    assert stop.status_code == 200, stop.text
    assert (await client.post(TASKS, json=create("busy", "组会", "10:00", "11:00"))).status_code == 201
    reopen = await client.post(url + "/status", json={"operation_id": "reopen", "status": "pending", "expected_version": 2})
    assert reopen.status_code == 409
    assert (await repo.get(task_id)).status.value == "completed"
    await restart()
    review = reopen.json()["error"]["details"]
    await present(client, review)
    assert (await resolve(client, review)).status_code == 200
    assert (await repo.get(task_id)).status.value == "pending"
    await repo.process_due(now=NOW, timezone=ZONE, startup=True)
    assert (await repo.list_reminders(task_id))[0].status.value == "fired"
    with closing(repo._connect()) as db:
        assert db.execute("SELECT count(*) FROM reminder_occurrences").fetchone()[0] == 1
        assert db.execute("SELECT status FROM attentions WHERE kind='task_progress' AND task_id=?", (task_id,)).fetchone()[0] == "stopped"
        assert [tuple(row) for row in db.execute("""SELECT id,body,superseded_at IS NOT NULL FROM notifications
                WHERE kind='followup' ORDER BY id""")] == [(waiting, "待投递", 1), (delivered, "已投递", 0), (read, "已读", 0)]


@pytest.mark.parametrize("existing", [False, True])
async def test_g23_reload_reselect_only_time_keeps_content_range_and_reminders(web, existing):
    client, repo, restart = web
    await client.post(TASKS, json=create("busy", "组会", "15:00", "16:00"))
    body = create("new", "面试", "15:00", "16:00", planning=plan("15:00", "16:00", event=True),
        description="会议链接", deadline=None, constraints={"from": at("14:00"), "until": at("17:00"), "duration_minutes": 60})
    reminders = [{"kind": "before_event", "offset_minutes": 10}]
    if existing:
        task = (await client.post(TASKS, json=create("initial", "面试", "10:00", "11:00",
            planning=plan("10:00", "11:00", event=True), reminders=reminders))).json()
        task_id, send, path = task["id"], client.put, f"{TASKS}/{task['id']}"
        body["expected_version"] = 1
    else:
        task_id, send, path = None, client.post, TASKS
        body["reminders"] = reminders
    blocked = await send(path, json=body)
    assert blocked.status_code == 409, blocked.text
    await restart()
    review, = (await client.get(CAL + "/reviews")).json()["items"]
    assert review["reselect"] == ("tasks.update" if existing else "tasks.create")
    choice = {"operation_id": "select", "review_id": review["request_id"], "review_version": review["version"],
              "task_id": task_id, "display_digest": review["display_digest"],
              "start": {"kind": "datetime", "value": at("16:00")}}
    early = await send(path, json={**choice, "operation_id": "early"})
    assert early.status_code == 409 and early.json()["error"]["code"] == "review_not_presented"
    await present(client, review)
    assert (await send(path, json={**choice, "operation_id": "bad", "display_digest": "stale"})).status_code == 409
    assert (await send(path, json={**choice, "operation_id": "outside",
        "start": {"kind": "datetime", "value": at("16:01")}})).status_code == 422
    assert (await send(path, json={**choice, "operation_id": "wrong", "title": "另一事项"})).status_code == 422
    await client.post(TASKS, json=create("race", "临时会议", "16:00", "16:30"))
    changed = await send(path, json=choice)
    assert changed.status_code == 409, changed.text
    updated = changed.json()["error"]["details"]
    assert updated["version"] > review["version"] and updated["request_id"] == review["request_id"]
    assert (await resolve(client, review)).status_code == 409
    await present(client, updated, "latest")
    choice.update(review_version=updated["version"], display_digest=updated["display_digest"],
                  operation_id="final", start={"kind": "datetime", "value": at("14:00")})
    ok = await send(path, json=choice)
    assert ok.status_code == (200 if existing else 201), ok.text
    assert ok.json()["receipt_id"] and ok.json()["description"] == "会议链接"
    assert ok.json()["id"] == review["changes"][0]["task_id"]
    assert (await send(path, json=choice)).json() == ok.json()
    assert (await send(path, json={**choice, "operation_id": "repeat"})).status_code == 409
    saved = await repo.get(ok.json()["id"])
    assert saved.planning.event_time.value == datetime.fromisoformat(at("14:00"))
    assert saved.planning.end_time.value == datetime.fromisoformat(at("15:00"))
    reminder, = await repo.list_reminders(saved.id)
    assert reminder.next_fire_at == datetime.fromisoformat(at("13:50"))


@pytest.mark.parametrize("keyed", [False, True])
async def test_g04_start_only_preparation_after_exam_is_not_saved(web, keyed):
    client, repo, _ = web
    exam = (await client.post(TASKS, json=create("exam", "考试", "14:00", "14:30",
        planning=plan("14:00", "14:30", event=True)))).json()
    payload = {"title": "复习", "planning": {"kind": "task", "related_task_id": exam["id"],
               "scheduled_time": {"kind": "datetime", "value": at("15:00")}}}
    if keyed:
        payload["operation_id"] = "late-preparation"
    response = await client.post(TASKS, json=payload)
    assert response.status_code == 422 and "关联事件" in response.text
    assert [t.id for t in await repo.list(None)] == [exam["id"]]
    assert not (await client.get(CAL + "/reviews")).json()["items"]


async def test_g23_editor_review_rechecks_the_current_time_after_display(web):
    client, repo, _ = web
    await client.post(TASKS, json=create("busy", "组会", "14:30", "15:30"))
    collision = await client.post(TASKS, json=create("first", "面试", "15:00", "16:00"))
    card = collision.json()["error"]["details"]
    await present(client, card)
    link = {"review_id": card["request_id"], "review_version": card["version"]}
    past = plan("16:00", "17:00")
    for field in ("scheduled_time", "end_time"):
        past[field]["value"] = past[field]["value"].replace("12-29", "12-27")
    response = await client.post(TASKS, json={"operation_id": "late", "title": "面试", "planning": past, **link})
    assert response.status_code == 422 and "时间" in response.text
    assert len(await repo.list(None)) == 1
    assert (await client.get(CAL + "/reviews")).json()["items"] == [card]
    assert (await client.post(TASKS, json=create("new", "面试", "16:00", "17:00", **link))).status_code == 201
    assert len(await repo.list(None)) == 2


async def test_g22_early_v12_report_refresh_flag_is_read_without_writing_it_back(web):
    client, repo, restart = web
    await client.post(TASKS, json=create("group", "组会", "13:00", "15:00"))
    event = (await client.post(TASKS, json=create("interview", "面试", "10:00", "11:00",
        planning=plan("10:00", "11:00", event=True)))).json()
    pending = await client.put(f"{TASKS}/{event['id']}", json={"expected_version": 1, "title": "面试",
        "change_origin": "reported", "operation_id": "report", "description": "", "deadline": None,
        "planning": plan("14:00", "16:00", event=True)})
    key = pending.json()["error"]["details"]["request_id"]
    edited = await client.put(f"{TASKS}/{event['id']}", json={"title": "复试", "expected_version": 1,
        "description": "", "deadline": None, "operation_id": "rename"})
    assert edited.status_code == 200
    with closing(repo._connect()) as db:
        db.execute("""UPDATE assistant_requests SET payload_json=json_set(payload_json,
            '$.calendar_review.refresh',json('true')) WHERE id=?""", (key,))
        db.commit()
    await restart()
    current = (await client.get(CAL + "/reviews")).json()["items"][0]
    assert current["changes"][0]["title"] == "复试" and current["request_id"] == key
    with closing(repo._connect()) as db:
        assert db.execute("""SELECT json_type(payload_json,'$.calendar_review.refresh')
            FROM assistant_requests WHERE id=?""", (key,)).fetchone()[0] is None


@pytest.mark.parametrize("web", [ZoneInfo("America/New_York")], indirect=True)
async def test_g07_g18_followup_rejects_a_missing_wall_time_before_recording_progress(web):
    client, repo, _ = web
    created = await client.post(TASKS, json={"operation_id": "entry", "title": "论文", "planning": {
        "scheduled_time": {"kind": "datetime", "value": "2027-03-14T10:00:00-04:00"},
        "end_time": {"kind": "datetime", "value": "2027-03-14T11:00:00-04:00"}}})
    task_id = created.json()["id"]
    url = f"{TASKS}/{task_id}/followup"
    setup = await client.put(url, json={"task_id": task_id, "request_id": "start",
        "expected_task_version": 1, "expected_followup_version": None, "agreement": "请跟进", "source_quote": "请跟进"})
    assert setup.status_code == 200
    body = dict(task_id=task_id, expected_task_version=1, expected_followup_version=1, report="updated",
                source_quote="改到凌晨两点半", summary="初稿")
    response = await client.post(url + "/feedback", json={**body, "request_id": "gap",
        "scheduled_time": {"kind": "datetime", "value": "2027-03-14T02:30:00-05:00"}})
    assert response.status_code == 422 and "偏移" in response.text
    assert (await repo.get(task_id)).version == 1
    with closing(repo._connect()) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
    real = await client.post(url + "/feedback", json={**body, "request_id": "valid", "source_quote": "改到凌晨三点半",
        "scheduled_time": {"kind": "datetime", "value": "2027-03-14T03:30:00-04:00"}})
    assert real.status_code == 200 and (await repo.get(task_id)).version == 2


async def test_g18_feedback_receipt_reports_paused_and_cancelled_reminder(web):
    client, repo, _ = web
    created = await client.post(TASKS, json=create("entry", "论文", "10:00", "11:00",
        reminders=[{"kind": "before_scheduled", "offset_minutes": 30}]))
    task_id = created.json()["id"]
    url = f"{TASKS}/{task_id}/followup"
    setup = await client.put(url, json={"task_id": task_id, "request_id": "start",
        "expected_task_version": 1, "expected_followup_version": None, "agreement": "请跟进", "source_quote": "请跟进"})
    assert setup.status_code == 200
    move = {"task_id": task_id, "request_id": "now", "expected_task_version": 1, "expected_followup_version": 1,
            "report": "updated", "source_quote": "十分钟后做", "scheduled_time": {
                "kind": "datetime", "value": (NOW + timedelta(minutes=10)).isoformat()}}
    saved = (await client.post(url + "/feedback", json=move)).json()
    reminder = (await repo.list_reminders(task_id))[0]
    assert saved["changes"] == [{"id": reminder.id, "action": "paused", "reason": "scheduled_moved_past",
                                  "next_fire_at": None, "version": reminder.version}]
    done = {"task_id": task_id, "request_id": "end", "expected_task_version": 2,
            "expected_followup_version": saved["data"]["detail"]["arrangement"]["version"],
            "report": "completed", "source_quote": "完成论文"}
    result = (await client.post(url + "/feedback", json=done)).json()
    assert result["changes"] == [{"id": reminder.id, "action": "cancelled", "reason": "task_ended",
                                   "next_fire_at": None, "version": reminder.version + 1}]


@pytest.mark.parametrize("save_time", ["16:00", "16:10"])
async def test_g02_g23_web_first_save_rechecks_chosen_slot_without_blocking_backfill(web, monkeypatch, save_time):
    client, repo, restart = web
    service = (await restart()).assistant_service
    current = datetime.fromisoformat(at("15:50"))
    monkeypatch.setattr(service, "_clock", lambda: current)
    window = {"from": at("16:00"), "until": at("18:00"), "duration_minutes": 90}
    result = await client.post(CAL + "/freebusy", json=window)
    assert result.json()["candidates"][0]["start"] == "2026-12-29T08:00:00Z"
    body = create("slot", "健身", "16:00", "17:30", constraints=window,
                  reminders=[{"kind": "before_scheduled", "offset_minutes": 10}])
    current = datetime.fromisoformat(at(save_time))
    stale = await client.post(TASKS, json=body)
    assert stale.status_code == 422 and stale.json()["error"]["code"] == "invalid_time", stale.text
    await restart()
    assert (await client.post(TASKS, json=body)).json() == stale.json()
    with closing(repo._connect()) as db:
        for table in ("personal_tasks", "assistant_requests", "task_reminders"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
    assert (await client.post(TASKS, json=create("history", "补记", "10:00", "11:00"))).status_code == 201
    fresh = await client.post(TASKS, json=create("fresh", "健身", "16:30", "18:00", constraints=window))
    assert fresh.status_code == 201, fresh.text


@pytest.mark.parametrize("empty_first", [True, False])
async def test_g23_empty_and_omitted_constraints_have_identical_backfill_and_replay_semantics(web, empty_first):
    client, repo, restart = web
    body = create("past", "补记", "10:00", "11:00")
    body["planning"]["scheduled_time"]["value"] = "2026-12-27T10:00:00+08:00"
    body["planning"]["end_time"]["value"] = "2026-12-27T11:00:00+08:00"
    empty = {**body, "constraints": {}}
    original, again = (empty, body) if empty_first else (body, empty)
    result = await client.post(TASKS, json=original)
    assert result.status_code == 201, result.text
    await restart()
    replay = await client.post(TASKS, json=again)
    assert replay.status_code == 201 and replay.json() == result.json()
    assert len(await repo.list(None)) == 1


@pytest.mark.parametrize("reload", [False, True])
async def test_g10_g23_g30_web_reselection_rechecks_linked_event_before_creation(web, reload):
    client, repo, restart = web
    interview = (await client.post(TASKS, json=create("interview", "面试", "14:00", "15:00",
        planning=plan("14:00", "15:00", event=True)))).json()
    await client.post(TASKS, json=create("busy", "组会", "10:00", "11:00"))
    linked = {"related_task_id": interview["id"]}
    original = create("prep", "复习", "10:00", "11:00", planning={**plan("10:00", "11:00"), **linked})
    review = (await client.post(TASKS, json=original)).json()["error"]["details"]
    await present(client, review)
    renamed = await client.put(f"{TASKS}/{interview['id']}", json={
        "operation_id": "rename", "title": "复诊", "expected_version": 1, "description": "", "deadline": None})
    assert renamed.status_code == 200, renamed.text
    if reload:
        await restart()
        choice = {"task_id": None, "display_digest": review["display_digest"],
                  "start": {"kind": "datetime", "value": at("11:00")}}
    else:
        choice = {**original, "planning": {**plan("11:00", "12:00"), **linked}}
    choice.update(review_id=review["request_id"], review_version=review["version"], operation_id="choose")
    result = await client.post(TASKS, json=choice)
    assert result.status_code == 409 and result.json()["error"]["code"] == "review_changed", result.text
    current = result.json()["error"]["details"]
    assert current["version"] == review["version"] + 1 and any("复诊" in x for x in current["impacts"])
    assert len(await repo.list(None)) == 2 and (await client.post(TASKS, json=choice)).json() == result.json()
    await present(client, current, "show-new")
    saved = await resolve(client, current, decision="accept_change")
    assert saved.status_code == 200 and saved.json()["receipt_id"]
    assert (await resolve(client, current, decision="accept_change")).json() == saved.json()
    assert len(await repo.list(None)) == 3
