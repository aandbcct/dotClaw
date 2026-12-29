"""主动汇报按当时依据回查，更正、普通提问、显式回复和撤权使用主线真实读写。"""

import asyncio
from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

import pytest

from dotclaw.assistant.context import AssistantContextReader
from dotclaw.assistant.history.repository import SqliteAssistantHistoryRepository
from dotclaw.assistant.history.service import AssistantHistoryService
from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository
from dotclaw.background.models import ExecutionOutcome, SourceEntry, SourceRef
from dotclaw.background.schemas import CreateJobInput, LinkExecutionInput
from dotclaw.background.service import BackgroundService
from dotclaw.background.sqlite_repository import SqliteBackgroundRepository
from dotclaw.personal_tasks.attention_repository import stamp
from dotclaw.personal_tasks.notification_service import NotificationService
from dotclaw.personal_tasks.service import PersonalTaskService
from tests.assistant.history.entry_support import entry_case
from tests.awareness.conftest import NOW, ZONE
from tests.awareness.test_decision import _decision, _ready, _report
from tests.awareness.test_reports import reports as reports, reviews as reviews


async def test_correction_exact_original_and_revoked_visibility(mobile, reviews, reports):
    db, reader, _, store = reviews
    service, key = reports
    history = SqliteAssistantHistoryRepository(db._db_path)
    case = entry_case(history)
    case.clock.now = NOW + timedelta(minutes=3)
    case.entry._notifications = NotificationService(db)
    case.entry._reader = AssistantContextReader(SqliteAssistantRepository(db._db_path), ZONE, True,
                                              notification_service=case.entry._notifications, reports=service)
    mobile.host.assistant_history_service = AssistantHistoryService(history, clock=lambda: case.clock.now)
    mobile.host.assistant_history_service.source_visible = service.visible
    mobile.host.assistant_entry_service = case.entry
    mobile.host.report_service = service
    phone = mobile.phone
    item = (await phone.get(f"notifications/{key}")).json()
    assert item["body"] == _report()["message"]
    with db._connection_scope(write=True) as c:
        c.execute("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,previous_event_id,
            observed_at,selected_fields,status) VALUES('later','mail','batch','"item"','2','event',?,?,'pending')""",
            (stamp(NOW + timedelta(minutes=1)), json.dumps({"title": "已更正"})))
    check = await store.prepare_next(NOW + timedelta(minutes=1))
    decision = await _ready(store, check, _decision() | {"summary": "录用仍需核实",
        "relation": {"kind": "correction", "prior": "c1"}})
    await store.apply_check(check.id, decision, NOW + timedelta(minutes=1), attempt=1)
    report = (await phone.get(f"reports/{key}")).json()
    assert report["body"] == item["body"] and report["can_reply"]
    assert report["current"]["summary"] == "录用仍需核实"
    assert report["events"][0]["fields"]["title"] == "甲公司录用结果"
    assert "coverage" not in report["events"][0]
    for explicit in (False, True):
        body = {"client_request_id": str(uuid4()), "content": "刚才为什么这样判断？"}
        if explicit:
            body["reply_to_notification_id"] = key
        response = await phone.post("messages", json=body)
        assert response.status_code == 200, response.text
        await asyncio.gather(*mobile.tasks)
        run_id = json.loads(response.text.splitlines()[1][6:])["run_id"]
        context = json.loads(case.runtime.requests[run_id].input_snapshot.assistant_context_text)["business"]
        if explicit:
            assert context["reports"]["explicit"]["original"] == item["body"]
        else:
            assert not context["reports"]["explicit"]
    with db._connection_scope() as c:
        assert c.execute("SELECT count(*) FROM assistant_input_links").fetchone()[0] == 1
    reader.list_grants.return_value = ()
    assert (await phone.get(f"reports/{key}")).status_code == 403
    assert (await phone.get(f"notifications/{key}")).status_code == 404
    assert (await phone.get("notifications")).json()["unread_count"] == 0
    assert (await phone.post(f"notifications/{key}/read", json={"expected_revision": item["revision"]})).status_code == 404
    denied = await phone.post("messages", json={"client_request_id": str(uuid4()), "content": "继续",
                                               "reply_to_notification_id": key})
    assert denied.status_code == 403 and len(case.runtime.starts) == 2
    with db._connection_scope() as c:
        assert c.execute("SELECT read_at FROM notifications WHERE id=?", (key,)).fetchone()[0] is None
        assert not c.execute("SELECT 1 FROM notification_deliveries").fetchone()


@pytest.mark.parametrize("job_link", [True, False], ids=["job", "one-execution"])
async def test_revocation_hides_linked_work_and_notification_before_count_and_read(
    mobile, reviews, reports, tmp_path, job_link,
):
    db, reader, _, _ = reviews
    service, key = reports
    history = SqliteAssistantHistoryRepository(db._db_path)
    case = entry_case(history)
    accepted = await case.entry.accept("请登记委托检查回信", "computer")
    mobile.host.assistant_history_service = AssistantHistoryService(history, clock=lambda: case.clock.now)
    mobile.host.assistant_history_service.source_visible = service.visible
    tasks = PersonalTaskService(db, timezone=ZONE)
    task = (await tasks.create(title="核对邮件")).task
    repo = SqliteBackgroundRepository(db)
    repo.bind_visibility(lambda c, actor, source: service.visible(c, source))
    jobs = BackgroundService(repo, workspace_root=tmp_path)
    with db._connection_scope() as c:
        check_id = c.execute("SELECT followup_check_id FROM notifications WHERE id=?", (key,)).fetchone()[0]
    call = uuid4().hex
    job = await jobs.create_job(CreateJobInput.model_validate({
        "title": "检查回信", "part": "检查回信", "objective": "检查", "instructions": "核对", "task_id": task.id,
        "schedule": {"kind": "immediate"}, "notification_mode": "each",
        "origin_check_id": check_id if job_link else None,
    }), SourceRef(SourceEntry.ASSISTANT, None, accepted.run_id, call), call, actor="assistant")
    await case.entry.drive(accepted.run_id)
    now = datetime.now(UTC) + timedelta(seconds=1)
    await repo.enqueue_due_job(job.id, now, False)
    run = await repo.claim_execution(job.id, now)
    if not job_link:
        await jobs.link_execution(LinkExecutionInput(job_id=job.id, execution_id=run.id,
                                  origin_check_id=check_id), uuid4().hex, actor="assistant")
    await repo.settle_execution(run.id, ExecutionOutcome.FAILED, None, "internal_failure", "内部错误", now, False)
    phone = mobile.phone
    work = f"tasks/{task.id}/jobs"
    detail = f"jobs/{job.id}/executions"
    assert (await phone.get(work)).json()["items"][0]["id"] == job.id
    assert (await phone.get(detail)).json()["items"][0]["id"] == run.id
    before = (await phone.get("notifications?limit=1")).json()
    notice = before["items"][0]
    assert before["unread_count"] == 2 and notice["background_execution_id"] == run.id

    reader.list_grants.return_value = ()
    assert (await phone.get("notifications?limit=1")).json() == {
        "items": [], "unread_count": 0, "next_before_id": None,
    }
    assert (await phone.get(f"executions/{run.id}")).status_code == 404
    assert (await phone.get(f"{detail}?before_id={run.id}")).status_code == 404
    page = (await phone.get(work)).json()
    if job_link:
        assert not page["items"] and (await phone.get(detail)).status_code == 404
    else:
        assert page["items"][0]["id"] == job.id and not (await phone.get(detail)).json()["items"]
    path = f"notifications/{notice['id']}"
    assert (await phone.get(path)).status_code == 404
    assert (await phone.post(path + "/read", json={"expected_revision": notice["revision"]})).status_code == 404
    with db._connection_scope() as c:
        assert not c.execute("SELECT 1 FROM notifications WHERE read_at IS NOT NULL").fetchone()
        assert not c.execute("SELECT 1 FROM notification_deliveries").fetchone()
