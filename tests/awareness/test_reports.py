"""前台按真实通知回查原话、补充和未联系事实，读取不改变投递或反馈。"""

from datetime import timedelta
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from dotclaw.assistant.context import AssistantContextReader
from dotclaw.assistant.history.repository import SqliteAssistantHistoryRepository
from dotclaw.assistant.history.service import AssistantHistoryService
from dotclaw.assistant.history.views import AssistantHistoryViews
from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository
from dotclaw.awareness.reports import ReportService
from dotclaw.awareness.sources import SourceService
from dotclaw.channel.web.awareness_routes import router
from dotclaw.personal_tasks.attention_repository import stamp
from dotclaw.personal_tasks.notification_access import FollowupAccessDenied
from dotclaw.personal_tasks.notification_service import NotificationService
from dotclaw.tools.awareness_tools import register_awareness_tools
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.registry import ToolRegistry
from tests.assistant.history.entry_support import entry_case
from .conftest import NOW, ZONE
from .test_decision import _decision, _ready, _report
from .test_review_store import reviews as reviews


@pytest.fixture
async def reports(reviews):
    db, reader, _, store = reviews
    reader.list_grants.return_value = (reader.describe.return_value,)
    service = ReportService(db._db_path, reader)
    db.bind_visibility(service.visible)
    check = await store.prepare_next(NOW)
    message = _report() | {"targets": []}
    decision = await _ready(store, check, _decision(contact=message))
    receipt = await store.apply_check(check.id, decision, NOW, attempt=1)
    return service, receipt.notification_id


async def test_original_and_silent_correction_are_separate(reviews, reports):
    db, _, _, store = reviews
    service, key = reports
    with db._connection_scope(write=True) as c:
        c.execute("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,previous_event_id,
            observed_at,selected_fields,status) VALUES('later','mail','batch','"item"','2','event',?,?,'pending')""",
            (stamp(NOW+timedelta(minutes=1)), json.dumps({"title": "录用尚待确认"})))
    check = await store.prepare_next(NOW+timedelta(minutes=1))
    decision = await _ready(store, check, _decision() | {"summary": "仍需核实",
        "relation": {"kind": "correction", "prior": "c1"}})
    await store.apply_check(check.id, decision, NOW+timedelta(minutes=1), attempt=1)
    report = service.resolve_report(key)
    assert report["body"] == _report()["message"] and report["summary"] == "甲公司已发录用函"
    assert report["current"]["summary"] == "仍需核实" and report["current"]["notification_id"] is None
    assert report["superseded_at"] and report["superseded_by_id"] is None
    assert report["events"][0]["current"] == report["current"] and report["attentions"] == []
    page = service.search(events=True, limit=1)
    assert page["items"][0]["id"] == "later" and page["items"][0]["notification_id"] is None
    assert service.search(events=True, cursor=page["next_cursor"])["items"][0]["id"] == "event"
    with pytest.raises(ValueError, match="游标"):
        service.search(events=False, cursor=page["next_cursor"])
    with db._connection_scope() as c:
        assert c.execute("SELECT read_at FROM notifications").fetchone()[0] is None
        assert not c.execute("SELECT 1 FROM notification_deliveries").fetchone()
        assert not c.execute("SELECT 1 FROM task_progress").fetchone()


async def test_real_report_routes_and_tool_revocation(reviews, reports):
    db, reader, _, _ = reviews
    service, key = reports
    app = FastAPI()
    app.include_router(router)
    app.state.host = SimpleNamespace(report_service=service)
    registry = ToolRegistry()
    register_awareness_tools(registry, SourceService(db._db_path, reader), set())
    tool = registry.get("builtin.awareness.reports.get")
    assert tool is not None
    assert tool.definition().policy_profile == "assistant.read"
    ctx = ToolExecutionContext(agent_id="personal-assistant", agentrun_id="run", tool_call_id="call")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        base = "/api/v1/awareness"
        report = await client.get(f"{base}/reports/{key}")
        assert report.status_code == 200 and report.json()["events"][0]["id"] == "event"
        assert (await client.get(f"{base}/events/event")).json()["fields"]["title"] == "甲公司录用结果"
        assert (await client.get(f"{base}/events/missing")).status_code == 404
        assert json.loads((await tool.execute({"notification_id": key}, ctx)).output) == report.json()
        event = registry.get("builtin.awareness.events.get")
        assert event is not None
        result = json.loads((await event.execute({"event_id": "event"}, ctx)).output)
        assert result["coverage"]["status"] == "active"
        reader.list_grants.return_value = ()
        assert (await client.get(f"{base}/reports/{key}")).status_code == 403
        assert (await client.get(f"{base}/events/event")).status_code == 403
    assert (await tool.execute({"notification_id": key}, ctx)).is_error
    assert service.search(events=False)["items"] == service.search(events=True)["items"] == []
    assert service.context("录用", NOW, None)["recent"] == []
    with pytest.raises(FollowupAccessDenied):
        service.resolve_report(key)


async def test_turn_freezes_explicit_and_filters_history_after_revocation(reviews, reports):
    db, reader, _, _ = reviews
    service, key = reports
    history = SqliteAssistantHistoryRepository(db._db_path)
    case = entry_case(history)
    case.clock.now = NOW
    case.entry._notifications = NotificationService(db)
    case.entry._reader = AssistantContextReader(SqliteAssistantRepository(db._db_path), ZONE, True,
        notification_service=case.entry._notifications, reports=service)
    accepted = await case.entry.accept("这条现在怎么样？", "reply", key)
    snapshot = case.runtime.requests[accepted.run_id].input_snapshot
    context = json.loads(snapshot.assistant_context_text)["business"]
    assert context["input_notification"] is None and context["pending_contacts"] == []
    assert context["reports"]["explicit"]["original"] == _report()["message"]
    assert context["reports"]["recent"] == []
    reader.list_grants.return_value = ()
    duplicate = await case.entry.accept("这条现在怎么样？", "reply", key)
    assert duplicate.duplicate and duplicate.run_id == accepted.run_id
    history_service = AssistantHistoryService(history)
    history_service.source_visible = service.visible
    page = await AssistantHistoryViews(history_service).turns(accepted.episode_id, None, 20)
    assert page["items"][0]["reply_to_notification"] is None
    with db._connection_scope() as c:
        assert c.execute("SELECT count(*) FROM assistant_input_links").fetchone()[0] == 1


async def test_legacy_empty_reference_and_implicit_recent_are_independent(reviews, reports):
    db, _, _, _ = reviews
    service, key = reports
    with db._connection_scope(write=True) as c:
        old = c.execute("""INSERT INTO notifications(kind,contact_keys_json,created_at,title,body)
            VALUES('followup','[]',?,'原提醒','原文仍可查')""", (stamp(NOW-timedelta(days=30)),)).lastrowid
    result = service.resolve_report(old)
    assert result["basis_status"] == "unavailable" and result["body"] == "原文仍可查"
    assert result["events"] == result["attentions"] == [] and result["current"] is None
    context = service.context("录用", NOW, old)
    assert context["explicit"]["notification_id"] == old
    assert [r["notification_id"] for r in context["recent"]] == [key]
    assert service.context("", NOW+timedelta(days=8), None)["recent"] == []


async def test_relevant_recent_reports_have_a_separate_three_item_budget(reviews, reports):
    db, _, _, store = reviews
    service, first = reports
    ids = []
    now = NOW
    for index in range(1, 5):
        now += timedelta(minutes=1)
        text = f"第{index}次列车提醒"
        with db._connection_scope(write=True) as c:
            c.execute("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,
                observed_at,selected_fields,status) VALUES(?,'mail','batch',?,'1',?,?,'pending')""",
                (f"train{index}", json.dumps(f"train{index}"), stamp(now), json.dumps({"title": text})))
        check = await store.prepare_next(now)
        message = _report() | {"targets": [], "message": text}
        decision = await _ready(store, check, _decision(contact=message) | {"summary": text})
        result = await store.apply_check(check.id, decision, now, attempt=1)
        assert result.notification_id is not None
        ids.append(result.notification_id)
    context = service.context("甲公司录用", now, ids[-1])
    assert context["explicit"]["notification_id"] == ids[-1]
    assert [r["notification_id"] for r in context["recent"]] == [first, ids[2], ids[1]]
    assert [r["notification_id"] for r in service.context("", now, None)["recent"]] == ids[:0:-1]
