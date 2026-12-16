"""共用工作台只投影真实工作；写请求与业务改变同事务重放。"""

from datetime import timedelta
from types import SimpleNamespace

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from dotclaw.assistant.sqlite_repository import AssistantRequestConflict
from dotclaw.awareness.reports import ReportService
from dotclaw.awareness.sources import SourceService
from dotclaw.awareness.work import InvalidCursor
from dotclaw.awareness.work_service import WorkService
from dotclaw.channel.web.awareness_routes import router
from dotclaw.personal_tasks.attention_repository import create_watch, stamp
from dotclaw.personal_tasks.notification_access import FollowupAccessDenied
from dotclaw.personal_tasks.service import PersonalTaskService
from .conftest import NOW, ZONE, populate_jobs
from .test_decision import _decision, _ready
from .test_review_store import reviews as reviews


@pytest.fixture
def work(reviews):
    db, reader, collector, store = reviews
    reader.list_grants.return_value = (reader.describe.return_value,)
    return WorkService(SourceService(db._db_path, reader), ReportService(db._db_path, reader), store, collector)


async def test_real_check_is_shared_but_second_execution_link_is_not_inherited(reviews, work, tmp_path):
    db, reader, _, store = reviews
    job, other, (one, two) = await populate_jobs(db, tmp_path)
    check = await store.prepare_next(NOW)
    create = {"op": "create", "target": "new1", "goal": "核实录用", "end_condition": "入职", "evidence": ["e1"]}
    decision = await _ready(store, check, _decision(create))
    await store.apply_check(check.id, decision, NOW, attempt=1)
    with db._connection_scope(write=True) as c:
        target = c.execute("SELECT attention_id FROM check_attentions WHERE check_id=?", (check.id,)).fetchone()[0]
        c.execute("INSERT INTO awareness_job_links(job_id,execution_id,check_id) VALUES(?,?,?)", (job, two, check.id))
        c.execute("INSERT INTO awareness_job_links(job_id,execution_id,attention_id) VALUES(?,?,?)", (job, two, target))
    for kind, key in (("source", "mail"), ("attention", target)):
        group = work.detail(kind, key)
        assert group["review_count"] == 1 and group["run_count"] == 2
        history = work.page(kind, key)["items"]
        review, = [r for r in history if r["kind"] == "event_review"]
        assert review["run_id"] == check.run_id and review["id"] == check.id
        assert [r["id"] for r in history if r["kind"] == "delegation"] == [two]
        assert len(work.page(kind, key, type="collection")["items"]) == 1
    assert [g["id"] for g in work.page(unlinked=True)["items"]] == [other]
    filtered, = work.page(type="delegation", source_id="mail")["items"]
    assert filtered["id"] == job and filtered["run_count"] == 1
    assert [r["id"] for r in work.page("job", job, unlinked=True)["items"]] == [one]
    selected, = work.page("job", job, attention_id=target)["items"]
    assert selected["id"] == two and {x["scope"] for x in selected["links"]} == {"execution"}
    assert len(selected["links"]) == 2 and work.page("job", job, execution_id=two)["items"] == [selected]
    with db._connection_scope(write=True) as c:
        c.execute("INSERT INTO awareness_job_links(job_id,attention_id) VALUES(?,?)", (job, target))
    both = work.page("job", job, attention_id=target)["items"]
    assert {r["id"] for r in both} == {one, two} and len(both) == 2
    assert work.page("job", job, unlinked=True)["items"] == []
    assert work.detail("check", check.id)["run_id"] == check.run_id
    reader.list_grants.return_value = ()
    assert work.page("job", job, execution_id=two)["items"][0]["links"] == []
    assert [g["id"] for g in work.page(unlinked=True)["items"]] == [other]
    with pytest.raises(FollowupAccessDenied):
        work.detail("check", check.id)


async def test_stable_pages_close_and_replay_with_current_authority(work, reviews):
    db, reader, _, _ = reviews
    task = (await PersonalTaskService(db, timezone=ZONE, clock=lambda: NOW).create(title="录用")).task
    with db._connection_scope(write=True) as c:
        targets = [create_watch(c, goal_key=f"test-{i}", goal="核实结果", task_id=task.id,
                   end_condition="确认", now=NOW, source_ids=["mail"])[0] for i in range(3)]
    first = work.page("task", task.id, task_id=task.id, limit=2)
    second = work.page("task", task.id, task_id=task.id, limit=2, cursor=first["next_cursor"])
    assert [row["id"] for row in first["items"]+second["items"]] == sorted(targets, reverse=True)
    with pytest.raises(InvalidCursor):
        work.page(cursor=first["next_cursor"])
    result = await work.change("attention", targets[0], "close", "close-1", 1)
    assert result.affected_ids == [targets[0]] and result.status == "stopped"
    assert await work.change("attention", targets[0], "close", "close-1", 1) == result
    with pytest.raises(AssistantRequestConflict):
        await work.change("attention", targets[1], "close", "close-1", 1)
    assert work.detail("attention", targets[1])["status"] == work.detail("source", "mail")["status"] == "active"
    reader.list_grants.return_value = ()
    with pytest.raises(FollowupAccessDenied):
        await work.change("attention", targets[0], "close", "close-1", 1)
    assert work.page("task", task.id, task_id=task.id)["items"] == []


async def test_retry_preserves_position_rejects_gap_and_respects_inflight(work, reviews):
    db, _, collector, _ = reviews
    with db._connection_scope(write=True) as c:
        c.execute("""UPDATE awareness_sources SET status='blocked',gap=1,last_error='invalid_cursor',
            sync_position='"old"' WHERE id='mail'""")
    with pytest.raises(AssistantRequestConflict):
        await work.change("source", "mail", "retry", "retry", 1)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_sources SET gap=0,last_error='temporary'")
        c.execute("UPDATE awareness_collections SET state='running',finished=NULL")
    with pytest.raises(AssistantRequestConflict):
        await work.change("source", "mail", "retry", "retry", 1)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_collections SET state='failed',finished=?", (stamp(NOW),))
    accepted = await work.change("source", "mail", "retry", "retry", 1)
    assert accepted.status == "active"
    assert await work.change("source", "mail", "retry", "retry", 1) == accepted
    collector.wake.assert_awaited_once()
    with db._connection_scope() as c:
        assert tuple(c.execute("SELECT version,sync_position,last_success FROM awareness_sources").fetchone()) == (
            2, '"old"', stamp(NOW))
        assert c.execute("SELECT count(*) FROM assistant_operations WHERE origin='web'").fetchone()[0] == 1


async def test_failed_judgment_retry_replaces_once_and_hides_prompt(work, reviews):
    db, _, _, store = reviews
    now = NOW
    check = None
    for attempt in range(1, 4):
        check = await store.prepare_next(now)
        assert check is not None and check.attempt == attempt
        await store.bind_request(check.id, attempt, {"run_id": check.run_id, "prompt": "不能外显"}, now)
        await store.fail_check(check.id, "invalid_decision", "内部错误", now, attempt=attempt)
        now += timedelta(minutes=6)
    assert check is not None and check.attempt == 3
    detail = work.detail("check", check.id)
    assert len(detail["attempts"]) == 3 and "不能外显" not in str(detail) and "内部错误" not in str(detail)
    assert work.detail("source", "mail")["run_count"] == 3
    with pytest.raises(AssistantRequestConflict):
        await work.change("check", check.id, "retry", "wrong", 2)
    result = await work.change("check", check.id, "retry", "try", 3)
    assert result.new_check_id and result.new_check_id != check.id
    assert await work.change("check", check.id, "retry", "try", 3) == result
    assert work.detail("check", check.id)["status"] == "stale"
    with db._connection_scope() as c:
        assert c.execute("SELECT count(*) FROM followup_checks WHERE previous_check_id=?", (check.id,)).fetchone()[0] == 1


async def test_http_detail_and_actions_are_separate(work, reviews):
    db, reader, _, _ = reviews
    with db._connection_scope(write=True) as c:
        target, _ = create_watch(c, goal_key="one", goal="核实", end_condition="完成", now=NOW, source_ids=["mail"])
    app = FastAPI()
    app.include_router(router)
    app.state.host = SimpleNamespace(work_service=work)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1/awareness/") as client:
        assert (await client.get("work?limit=101")).status_code == 422
        assert (await client.get("work?cursor=invalid")).status_code == 422
        assert (await client.get("work/source/mail/history")).json()["items"][0]["id"] == "batch"
        assert (await client.get("collections/batch")).json()["events"][0]["id"] == "event"
        assert (await client.get("checks/missing")).status_code == 404
        data = {"request_id": "stop", "expected_version": 1}
        assert (await client.post("sources/mail/stop", json=data)).json()["affected_ids"] == ["mail"]
        assert (await client.get(f"attentions/{target}")).json()["status"] == "active"
        assert (await client.post("sources/mail/stop", json=data | {"request_id": "another"})).status_code == 409
        reader.list_grants.return_value = ()
        assert (await client.get("sources/mail")).status_code == 403
        assert (await client.post("sources/mail/stop", json=data)).status_code == 403
