"""单项归属、版本竞争、运行树与明确委托使用实际文件数据库验证。"""

import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import sqlite3
from uuid import uuid4

import pytest

from dotclaw.background import handoff_schema
from dotclaw.background.handoff import HandoffInput
from dotclaw.background.models import BackgroundConflict, ExecutionOutcome, SourceEntry, SourceRef
from dotclaw.background.schemas import CreateJobInput
from dotclaw.background.service import BackgroundService
from dotclaw.background.sqlite_repository import SqliteBackgroundRepository
from dotclaw.background.work_links import BackgroundAccessDenied
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from tests.connectors.test_exploration import turn
from .test_execution_contract import _request

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def works(tmp_path):
    db = SqlitePersonalTaskRepository(tmp_path / "work.sqlite")
    await db.initialize()
    repo = SqliteBackgroundRepository(db)
    service = BackgroundService(repo)
    return db, repo, service


def active(db, text):
    key = turn(db, text, datetime.now(UTC))
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_turns SET phase='active',outcome=NULL,finished_at=NULL WHERE id=?", (key,))
    return SourceRef(SourceEntry.ASSISTANT, None, key, uuid4().hex)


async def create(service, source, title="查车"):
    return (await service.create_job(CreateJobInput(title=title, part=title, objective=title,
        instructions="查班次；查票价；查站点", schedule={"kind": "immediate"}), source, uuid4().hex,
        actor="personal-assistant")).id


def control(view, action="take", **kwargs):
    return HandoffInput(kind=view["kind"], target=view["target"], version=view["version"], action=action,
                        progress_version=view["progress_version"], request_id=uuid4().hex, **kwargs)


async def dispatch(repo, key, now):
    await repo.enqueue_due_job(key, now, False)
    execution = await repo.claim_execution(key, now)
    request = _request(execution)
    data = json.dumps(request.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    await repo.save_execution_request(execution.id, data, sha256(data.encode()).hexdigest())
    await repo.mark_execution_dispatched(execution.id, now, now+timedelta(minutes=5))
    return request


async def test_direct_items_partial_failure_retry_and_scope(works):
    db, repo, service = works
    user = active(db, "帮我查车和找住处")
    a = await create(service, user)
    with pytest.raises(BackgroundAccessDenied):
        await create(service, user, "预订")
    with pytest.raises(BackgroundAccessDenied):
        await service.create_job(CreateJobInput(title="查车", objective="查车", instructions="查班次",
            schedule={"kind": "immediate"}), user, uuid4().hex, actor="personal-assistant")
    assert await create(service, user) == a
    b = await create(service, user, "找住处")
    assert a != b
    with db._connection_scope() as c:
        assert not c.execute("SELECT 1 FROM awareness_job_links").fetchall()
        assert c.execute("SELECT count(*) FROM background_jobs").fetchone()[0] == 2
    now = datetime.now(UTC)
    await repo.enqueue_due_job(a, now, False)
    await repo.enqueue_due_job(b, now, False)
    v = service.handoff.detail("job", a)
    results = await asyncio.gather(*(service.control_work(control(v)) for _ in range(2)), return_exceptions=True)
    assert sum(isinstance(r, BackgroundConflict) for r in results) == 1
    assert service.handoff.detail("job", a)["state"] == "user"
    assert await repo.claim_execution(a, now) is None
    assert await repo.claim_execution(b, now)


@pytest.mark.parametrize("unknown", [False, True])
async def test_running_child_restart_and_partial_return(works, unknown):
    db, repo, service = works
    job = await create(service, active(db, "帮我查车"))
    now = datetime.now(UTC)
    request = await dispatch(repo, job, now)
    scope = request.scope
    assert service.handoff.admit(scope, "child", "call", "save", True)
    take = control(service.handoff.detail("job", job))
    first = await service.control_work(take)
    assert first["current"]["state"] == "pausing"
    assert not service.handoff.admit(scope, request.run_id, "late", "save", True)
    assert (await service.control_work(take))["receipt"] == first["receipt"]
    with pytest.raises(BackgroundConflict):
        await service.control_work(take.model_copy(update={"note": "换参数"}))
    if not unknown:
        service.handoff.finish(scope, "child", "call", "returned")
    await db.initialize()
    restored = BackgroundService(SqliteBackgroundRepository(db))
    restored.handoff.recover()
    assert not restored.handoff.permitted(scope)
    await repo.settle_execution(scope.context_id, ExecutionOutcome.CANCELLED, None, None, None, now, False)
    view = restored.handoff.detail("job", job)
    if unknown:
        assert view["state"] == "verify" and "call" in view["reason"]
        with pytest.raises(BackgroundConflict):
            await restored.control_work(control(view, "return", remaining=["查班次"]))
        return
    assert view["state"] == "user"
    progress = control(view, "progress", done=["查班次"], retain=["查票价"], note="我处理了一部分")
    current = (await restored.control_work(progress))["current"]
    with pytest.raises(BackgroundConflict):
        await restored.control_work(control(view, "return", remaining=["查站点"]))
    for invalid in ([], ["查班次"], ["查票价"], ["新操作"]):
        with pytest.raises(BackgroundConflict):
            await restored.control_work(control(current, "return", remaining=invalid))
    back = control(current, "return", remaining=["查站点"])
    receipt = await restored.control_work(back)
    assert receipt["current"]["generation"] == 2
    await db.initialize()
    assert (await restored.control_work(back))["receipt"] == receipt["receipt"]
    assert (await repo.get_job(job)).instructions == "查站点"
    assert not restored.handoff.permitted(scope)
    new = await dispatch(repo, job, datetime.now(UTC))
    assert new.scope != scope and restored.handoff.permitted(new.scope)
    assert await repo.enqueue_due_job(job, datetime.now(UTC), True) is None


async def test_preparing_and_natural_target(works):
    db, repo, service = works
    job = await create(service, active(db, "帮我查车"))
    now = datetime.now(UTC)
    await repo.enqueue_due_job(job, now, False)
    execution = await repo.claim_execution(job, now)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_turns SET phase='ended',outcome='completed',finished_at=accepted_at")
    user = active(db, "我来处理")
    cmd = control(service.handoff.detail("job", job))
    with pytest.raises(BackgroundAccessDenied):
        await service.control_work(cmd, user.run_id)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_turns SET user_text='查车我来' WHERE id=?", (user.run_id,))
    result = await service.control_work(cmd, user.run_id)
    assert result["current"]["state"] == "pausing"
    assert (await repo.load_execution_record(execution.id)).cancel_requested_at


async def test_v14_rollback_and_reopen(works, monkeypatch):
    db, repo, service = works
    key = await create(service, active(db, "请查车"))
    with db._connection_scope(write=True) as c:
        for name in reversed(handoff_schema._TABLES):
            c.execute(f"DROP TABLE {name}")
        c.execute("PRAGMA user_version=13")
    c = db._connect()
    try:
        with monkeypatch.context() as patch:
            patch.setitem(handoff_schema._TABLES, "broken", "syntax (")
            with pytest.raises(sqlite3.OperationalError):
                handoff_schema.migrate_v14(c)
        assert c.execute("PRAGMA user_version").fetchone()[0] == 13
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='work_controls'").fetchone()
        handoff_schema.migrate_v14(c)
        handoff_schema.migrate_v14(c)
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
        assert c.execute("SELECT id FROM background_jobs").fetchone()[0] == key
    finally:
        c.close()


async def test_topic_and_original_turn_link_work_without_guessing_from_title(works):
    from dotclaw.assistant.history.repository import SqliteAssistantHistoryRepository
    from dotclaw.assistant.history.service import AssistantHistoryService
    from dotclaw.assistant.history.views import AssistantHistoryViews

    db, _, service = works
    source = active(db, "帮我查车和找住处")
    jobs = [await create(service, source, part) for part in ["查车", "找住处"]]
    views = AssistantHistoryViews(AssistantHistoryService(SqliteAssistantHistoryRepository(db._db_path)))
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_turns SET phase='ended',outcome='completed',finished_at=accepted_at")
        for job in jobs:
            c.execute("INSERT INTO assistant_turn_work_refs VALUES(?,'background_job',?,?,?,'created','{}')",
                      (source.run_id, job, job, source.run_id))
    expected = [{"kind": "job", "target": job} for job in sorted(jobs)]
    assert views._turns("first", None, 10)["items"][0]["related_work"] == expected
    second = turn(db, "继续看这段讨论", datetime.now(UTC))
    third = turn(db, "查车和找住处", datetime.now(UTC))
    with db._connection_scope(write=True) as c:
        c.execute("""INSERT INTO assistant_episodes(id,assistant_id,title,title_kind,started_at,revision)
            SELECT 'second',assistant_id,title,title_kind,started_at,1 FROM assistant_episodes WHERE id='first'""")
        c.execute("""INSERT INTO assistant_topics SELECT 'topic','personal','旅行','出行',1,NULL,
            'missing',accepted_at,accepted_at FROM assistant_turns WHERE id=?""", (source.run_id,))
        c.execute("""INSERT INTO assistant_history_fragments VALUES('fragment',?,2,'user',0,4,3,0,
            'processed','[]',NULL)""", (source.run_id,))
        c.execute("INSERT INTO assistant_topic_sources VALUES('topic','fragment',NULL,NULL,1)")
        c.execute("UPDATE assistant_turns SET episode_id='second',continue_ref_json=? WHERE id=?",
                  (json.dumps({"kind": "topic", "id": "topic"}), second))
    assert views._turns("second", None, 10)["items"][0]["related_work"] == expected
    unrelated = next(item for item in views._turns("first", None, 10)["items"] if item["id"] == third)
    assert "related_work" not in unrelated


async def test_failure_to_stop_remains_frozen_and_cannot_start_again(works):
    db, repo, service = works
    key = await create(service, active(db, "帮我查车"))
    request = await dispatch(repo, key, datetime.now(UTC))
    await service.control_work(control(service.handoff.detail("job", key)))
    assert service.handoff.failed_stop(key, request.run_id, "TimeoutError")
    service.handoff.recover()
    view = service.handoff.detail("job", key)
    assert view["state"] == "verify" and request.run_id in view["reason"]
    assert not service.handoff.permitted(request.scope)
    retry = await service.control_work(control(view, "verify"))
    assert retry["current"]["state"] == "pausing"
    assert not service.handoff.permitted(request.scope)
    await repo.settle_execution(request.scope.context_id, ExecutionOutcome.CANCELLED, None, None, None,
                                datetime.now(UTC), False)
    assert service.handoff.detail("job", key)["state"] == "user"


async def test_child_gate_uses_persisted_root_instead_of_latest_execution(works):
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from dotclaw.runtime.domain.scope import WorkFrozen

    db, repo, service = works
    key = await create(service, active(db, "帮我查车"))
    request = await dispatch(repo, key, datetime.now(UTC))
    scope = replace(request.scope, context_id="delegation:child")
    runs = {"child": SimpleNamespace(scope=scope, root_run_id=request.run_id), request.run_id: request}
    runtime = SimpleNamespace(find_run=AsyncMock(side_effect=runs.get), current_grants=lambda: frozenset({"read"}))
    service.bind_runtime(runtime)
    async with service.release_guard(scope):
        assert await service.execution_scope(scope) == request.scope
    assert service.handoff.admit(await service.execution_scope(scope), "child", "call", "read", False)
    service.handoff.finish(request.scope, "child", "call", "returned")
    await service.control_work(control(service.handoff.detail("job", key)))
    with pytest.raises(WorkFrozen):
        async with service.release_guard(scope):
            pytest.fail("已冻结的子运行不能继续")
    await repo.settle_execution(request.scope.context_id, ExecutionOutcome.CANCELLED, None, None, None,
                                datetime.now(UTC), False)
    back = control(service.handoff.detail("job", key), "return", remaining=["查站点"])
    runtime.current_grants = frozenset
    with pytest.raises(BackgroundAccessDenied):
        await service.control_work(back)
    assert service.handoff.detail("job", key)["state"] == "user"
    runtime.current_grants = lambda: frozenset({"read"})
    await service.control_work(back)
    await dispatch(repo, key, datetime.now(UTC))
    with pytest.raises(WorkFrozen):
        async with service.release_guard(scope):
            pytest.fail("旧子运行不能搭上新一代执行")


async def test_periodic_job_deadline_control_and_no_catchup(works):
    from dotclaw.background.schemas import UpdateJobInput

    db, repo, service = works
    now = datetime.now(UTC)
    deadline = (now + timedelta(days=4)).replace(hour=20, minute=0, second=0, microsecond=0)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE calendar_preferences SET timezone='UTC'")
    source = active(db, f"请每天整理日报，到{deadline:%Y-%m-%d} 20:00")
    entry = CreateJobInput(title="整理日报", part="整理日报", objective="整理日报", instructions="汇总报告",
        schedule={"kind": "daily", "local_time": "08:00", "timezone": "UTC"}, valid_until=deadline)
    with pytest.raises(ValueError, match="截止"):
        await service.create_job(entry.model_copy(update={"valid_until": deadline + timedelta(days=7)}),
                                 source, "bad", actor="personal-assistant")
    key = (await service.create_job(entry, source, "ok", actor="personal-assistant")).id
    with pytest.raises(BackgroundAccessDenied):
        await service.update_job(key, UpdateJobInput(valid_until=deadline + timedelta(days=1)), 1, "extend")
    take = await service.control_work(control(service.handoff.detail("job", key)))
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE background_jobs SET next_fire_at=? WHERE id=?",
                  ((now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.000000Z"), key))
    assert await repo.enqueue_due_job(key, now, True) is None
    await service.control_work(control(take["current"], "return", remaining=["汇总报告"]))
    job = await repo.get_job(key)
    assert now < job.next_fire_at < deadline
    assert await repo.enqueue_due_job(key, now, True) is None
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_turns SET phase='ended',outcome='completed',finished_at=accepted_at")
    turn(db, "请取消整理日报", now)
    assert await repo.enqueue_due_job(key, job.next_fire_at, False) is None
    assert (await repo.get_job(key)).lifecycle.value == "stopped"
