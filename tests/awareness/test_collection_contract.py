"""通过生产采集器和临时 SQLite 重放合成来源，仅替换外部读取端口。"""

import asyncio
from datetime import datetime, timedelta
import json
import sqlite3
from unittest.mock import AsyncMock, Mock

import pytest

from dotclaw.awareness.collector import Collector
from dotclaw.awareness.mapping import SourceConfig, parse_page
from dotclaw.awareness.reader import AwarenessReader, GrantBinding, SourceReadError
from dotclaw.awareness.review import parse_awareness_decision
from dotclaw.awareness.review_store import ReviewStore
from dotclaw.config.settings import ReadGrant
from dotclaw.personal_tasks.attention_repository import stamp
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.scheduler.reminder_scheduler import ReminderScheduler

from .conftest import NOW


WAITING = {
    "goal": "核对录用结果", "waiting_for": "甲公司的答复",
    "next_check_at": NOW + timedelta(hours=1), "report_at": NOW + timedelta(days=1),
}
FACT = "甲公司确认录用，周五入职"
CORRECTION = "甲公司更正为下周一入职"
PAGES = {
    ("mail", None): {"data": {"messages": [{"message_id": "m1", "version": "1", "summary": FACT}]},
                     "next_page": "p2", "sync_token": "c3"},
    ("mail", "p2"): {"data": {"messages": []}, "next_page": None, "sync_token": "c19"},
    ("mail", "corrected"): {"data": {"messages": [{"message_id": "m1", "version": "2", "summary": CORRECTION}]},
                            "next_page": None, "sync_token": "c51"},
    ("board", 1): {"items": [{"id": "b1", "revision": "7", "text": FACT}], "has_more": True, "page": 1},
    ("board", 2): {"items": [], "has_more": False, "page": 2},
}


def source_template(source):
    mail = source == "mail"
    grant = ReadGrant(id=source, agent_id="assistant", server=source, original_tool="list",
        account_binding="dedicated", page_arg="page", sync_arg="since" if mail else None,
        allowed_item_fields=(["message_id", "version", "summary"] if mail else
                             ["id", "revision", "text", "pull_request", "time"]), min_interval_seconds=60)
    binding = GrantBinding(grant=grant, tool=f"mcp.{source}.list", scope_key=source,
                           grant_fingerprint="grant", definition_hash="definition", output_schema=None)
    config = SourceConfig.model_validate({
        "grant_id": source, "tool": binding.tool, "interval_seconds": 600,
        "items": ["data", "messages"] if mail else ["items"],
        "id": ["message_id"] if mail else ["id"], "revision": ["version"] if mail else ["revision"],
        "fields": {"text": ["summary"]} if mail else {"text": ["text"], "occurred_at": ["time"]},
        "exclude_if_present": None if mail else ["pull_request"],
        "page": ({"kind": "token", "arg": "page", "next": ["next_page"]} if mail else
                 {"kind": "number", "arg": "page", "has_more": ["has_more"], "current": ["page"]}),
        "sync": {"kind": "cursor", "arg": "since", "next": ["sync_token"]} if mail else {"kind": "snapshot"},
    })
    return config, binding


@pytest.fixture
async def store(tmp_path):
    path = tmp_path / "collection.sqlite3"
    await SqlitePersonalTaskRepository(path).initialize(new_standalone=True)
    reader = Mock(spec=AwarenessReader)
    reader.actor_for.return_value = "assistant"
    bindings = {}
    db = sqlite3.connect(path, isolation_level=None)
    for name in ("mail", "board"):
        config, bindings[name] = source_template(name)
        db.execute("""INSERT INTO awareness_sources(id,owner,grant_id,scope_key,config_json,definition_hash,
            grant_fingerprint,status,interval,next_due) VALUES(?,'personal',?,?,?,'definition','grant','baselining',600,?)""",
            (name, name, name, config.model_dump_json(), stamp(NOW)))
    reader.describe.side_effect = lambda actor, grant_id: bindings[grant_id]
    clock = Mock(return_value=NOW)
    collector = Collector(path, reader, clock=clock)
    try:
        yield db, reader, clock, collector
    finally:
        db.close()


async def test_baseline_empty_replay_and_correction(store):
    db, reader, clock, collector = store
    reader.read.side_effect = [PAGES["mail", None], PAGES["mail", "p2"], PAGES["mail", "p2"],
                               PAGES["mail", None], PAGES["mail", "p2"], PAGES["mail", "corrected"]]
    for index, expected in enumerate((1, 0, 0, 1)):
        clock.return_value = NOW + timedelta(minutes=index * 10)
        assert await collector.collect("mail", clock()) == expected
    assert [(call.kwargs["page_position"], call.kwargs["sync_position"]) for call in reader.read.await_args_list] == [
        (None, None), ("p2", None), (None, "c19"), (None, "c19"), ("p2", "c19"), (None, "c19")]
    first, changed = db.execute("""SELECT id,status,previous_event_id,selected_fields
        FROM awareness_events ORDER BY observed_at""").fetchall()
    assert first[1:3] == ("baseline", None)
    assert changed[1:3] == ("pending", first[0]) and json.loads(changed[3]) == {"text": CORRECTION}
    assert db.execute("SELECT sync_position,coverage_from FROM awareness_sources WHERE id='mail'").fetchone() == (
        '"c51"', stamp(NOW))
    assert db.execute("SELECT new_count FROM awareness_collections ORDER BY started").fetchall() == [(1,), (0,), (0,), (1,)]


@pytest.mark.parametrize(("code", "blocked", "delay"), [
    ("timeout", False, None), ("rate_limited", False, 900), ("invalid_cursor", True, None),
    ("permission_denied", True, None), ("missing_field", True, None), ("page_loop", True, None),
])
async def test_second_page_failure_preserves_checkpoint(store, code, blocked, delay):
    db, reader, clock, collector = store
    db.execute("""UPDATE awareness_sources SET status='active',sync_position='"old"',last_success=?
        WHERE id='mail'""", (stamp(NOW - timedelta(days=1)),))
    failure = SourceReadError(code, blocked=blocked, retry_after=delay)
    second = {"missing_field": {"data": {"messages": [{}]}}, "page_loop": PAGES["mail", None]}.get(code, failure)
    reader.read.side_effect = [PAGES["mail", None], second]
    assert await collector.collect("mail", NOW) is None
    assert reader.read.await_count == 2
    assert not db.execute("SELECT * FROM awareness_events").fetchall()
    assert db.execute("SELECT state,error_code FROM awareness_collections").fetchone() == ("failed", code)
    expected_due = None if blocked else stamp(NOW + timedelta(seconds=delay or 600))
    assert db.execute("""SELECT status,next_due,gap,sync_position,last_error
        FROM awareness_sources WHERE id='mail'""").fetchone() == (
            "blocked" if blocked else "active", expected_due, int(code == "invalid_cursor"), '"old"', code)
    assert await collector.collect("mail", NOW) is None
    assert reader.read.await_count == 2
    if not blocked:
        assert expected_due is not None
        clock.return_value = datetime.fromisoformat(expected_due)
        reader.read.side_effect = [PAGES["mail", "p2"]]
        assert await collector.collect("mail", clock()) == 0
        assert db.execute("SELECT last_error FROM awareness_sources WHERE id='mail'").fetchone() == (None,)


@pytest.mark.parametrize("change", ["stop", "version", "revoke", "last_page"])
async def test_source_changed_while_reading(store, change):
    db, reader, _, collector = store

    async def during_read(*args, **kwargs):
        if change == "revoke":
            reader.describe.side_effect = SourceReadError("revoked")
            return PAGES["mail", "corrected"]
        status = "stopped" if change == "stop" else "active"
        db.execute("UPDATE awareness_sources SET status=?,version=version+1 WHERE id='mail'", (status,))
        return PAGES["mail", "corrected" if change == "last_page" else None]

    reader.read.side_effect = during_read
    assert await collector.collect("mail", NOW) is None
    assert reader.read.await_count == 1
    assert db.execute("SELECT state FROM awareness_collections").fetchone() == (
        "failed" if change == "revoke" else "stale",)
    assert not db.execute("SELECT * FROM awareness_events").fetchall()
    assert db.execute("SELECT sync_position FROM awareness_sources WHERE id='mail'").fetchone() == (None,)


async def test_snapshot_filter_types_and_conflict_atomicity(store):
    db, reader, clock, collector = store
    item = {"id": 7, "revision": 1, "text": FACT, "time": stamp(NOW), "private": "不可保留"}
    reader.read.side_effect = [
        {"page": 1, "has_more": True, "items": [item, {"pull_request": None}]},
        {"page": 2, "has_more": True, "items": [{**item, "id": "7"}]},
        {"page": 3, "has_more": False, "items": []},
        {"page": 1, "has_more": False, "items": [{**item, "revision": 2}, {**item, "text": CORRECTION}]},
    ]
    assert await collector.collect("board", NOW) == 2
    assert [call.kwargs["page_position"] for call in reader.read.await_args_list] == [1, 2, 3]
    events = db.execute("SELECT item_key,revision,selected_fields FROM awareness_events").fetchall()
    assert {row[0] for row in events} == {"7", '"7"'}
    assert all(row[1] == "1" and "private" not in row[2] for row in events)
    clock.return_value += timedelta(minutes=10)
    assert await collector.collect("board", clock()) is None
    assert db.execute("SELECT count(*) FROM awareness_events").fetchone() == (2,)
    assert db.execute("SELECT last_error,last_success FROM awareness_sources WHERE id='board'").fetchone() == (
        "revision_conflict", stamp(NOW))


async def test_commit_rollback_and_restart(store):
    db, reader, _, collector = store
    db.execute("""CREATE TRIGGER crash BEFORE UPDATE OF sync_position ON awareness_sources
                  BEGIN SELECT RAISE(ABORT,'写入位置失败'); END""")
    reader.read.side_effect = [PAGES["mail", "corrected"]]
    with pytest.raises(sqlite3.IntegrityError, match="写入位置失败"):
        await collector.collect("mail", NOW)
    assert not db.execute("SELECT * FROM awareness_events").fetchall()
    assert db.execute("SELECT state,error_code FROM awareness_collections").fetchone() == ("failed", "storage")
    db.execute("DROP TRIGGER crash")
    assert collector.claim_collection("board", NOW, "scheduled")
    assert collector.claim_collection("board", NOW, "scheduled") is None
    ready = asyncio.Event()

    async def resumed(*args, **kwargs):
        ready.set()
        return PAGES["board", 1] | {"has_more": False}

    reader.read.side_effect = resumed
    await collector.start()
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
    finally:
        await collector.stop()
    assert db.execute("SELECT state FROM awareness_collections WHERE source_id='board' ORDER BY rowid").fetchall() == [
        ("interrupted",), ("completed",)]
    assert reader.read.await_count == 2


async def test_scheduler_with_pa4_disabled_coalesces_while_read_is_in_flight(store):
    db, reader, _, collector = store
    db.execute("UPDATE awareness_sources SET status='stopped' WHERE id='board'")
    started, resume = asyncio.Event(), asyncio.Event()

    async def slow_page(*args, **kwargs):
        started.set()
        await resume.wait()
        return PAGES["mail", "corrected"]

    reader.read.side_effect = slow_page
    reminders, followups = AsyncMock(), AsyncMock()
    scheduler = ReminderScheduler(reminders, followup_coordinator=followups, followup_enabled=False, collector=collector)
    await scheduler.start()
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await scheduler._tick()
        await scheduler._tick()
        assert reminders.scan.await_count >= 3 and reader.read.await_count == 1
        followups.start.assert_not_called()
        followups.wake.assert_not_called()
    finally:
        resume.set()
        await scheduler.stop()
    assert not db.execute("SELECT 1 FROM awareness_collections WHERE state='running'").fetchone()


def test_mapping_rejects_unauthorized_fields_and_non_boolean_boundary():
    config, binding = source_template("board")
    with pytest.raises(SourceReadError, match="grant_mismatch"):
        parse_page(config.model_copy(update={"fields": {"text": ["private"]}}), binding, PAGES["board", 1])
    with pytest.raises(SourceReadError, match="invalid_boundary"):
        parse_page(config, binding, PAGES["board", 1] | {"has_more": 1})


async def test_unwatched_sources_freeze_same_fact_before_correction(store, tmp_path):
    db, reader, clock, collector = store
    db.execute("UPDATE awareness_sources SET status='active',last_success=?", (stamp(NOW - timedelta(hours=1)),))
    reader.read.side_effect = [PAGES["mail", None], PAGES["mail", "p2"], PAGES["board", 1],
                               PAGES["board", 2], PAGES["mail", "corrected"]]
    for source in ("mail", "board"):
        assert await collector.collect(source, NOW) == 1
    assert not db.execute("SELECT 1 FROM attentions").fetchall()
    reviews = ReviewStore(tmp_path / "collection.sqlite3", reader, collector)
    events = dict(db.execute("SELECT source_id,id FROM awareness_events"))
    # 两次真实检查都先冻结并完成运行，暂停在提交前，后提交者必须发现新增前件。
    first = await reviews.prepare_event(events["mail"], NOW)
    second = await reviews.prepare_event(events["board"], NOW)
    assert first is not None and second is not None and first.id != second.id
    output = {"schema": "awareness_v1", "summary": FACT, "evidence": ["e1"],
              "relation": {"kind": "new", "prior": None}, "changes": [], "suggestion": None,
              "contact": {"purpose": "report", "targets": [], "message": FACT, "evidence": ["e1"], "replaces": []}}

    async def finish(check, decision):
        await reviews.bind_request(check.id, 1, {"run_id": check.run_id}, clock())
        await reviews.mark_run_completed(check.id, 1, clock())
        return parse_awareness_decision(json.dumps(decision), check.input)

    first_decision = await finish(first, output)
    second_decision = await finish(second, output)
    original = await reviews.apply_check(first.id, first_decision, NOW, attempt=1)
    stale = await reviews.apply_check(second.id, second_decision, NOW, attempt=1)
    assert original.notification_id is not None and stale.check.state.value == "stale"
    fresh = await reviews.prepare_event(events["board"], NOW)
    assert fresh is not None and fresh.id != second.id
    assert fresh.input.related["c1"]["id"] == first.id
    same = await finish(fresh, {**output, "relation": {"kind": "same", "prior": "c1"}, "contact": None})
    assert (await reviews.apply_check(fresh.id, same, NOW, attempt=1)).notification_id is None

    clock.return_value += timedelta(minutes=10)
    assert await collector.collect("mail", clock()) == 1
    corrected = await reviews.prepare_next(clock())
    assert corrected is not None and corrected.event_id != first.event_id
    assert corrected.input.events["e1"]["previous_event_id"] == first.event_id
    assert corrected.input.related["c1"]["id"] == first.id
    correction = await finish(corrected, {**output, "summary": CORRECTION,
        "relation": {"kind": "correction", "prior": "c1"},
        "contact": {**output["contact"], "message": CORRECTION, "purpose": "correction", "replaces": ["r1"]}})
    latest = await reviews.apply_check(corrected.id, correction, clock(), attempt=1)
    assert db.execute("SELECT body,superseded_by_id FROM notifications ORDER BY id").fetchall() == [
        (FACT, latest.notification_id), (CORRECTION, None)]
    assert db.execute("SELECT count(*) FROM awareness_events WHERE status='applied'").fetchone() == (3,)
    assert not db.execute("SELECT * FROM notification_members").fetchall()


async def test_coverage_request_respects_throttle_and_inflight_work(store):
    db, reader, clock, collector = store
    future = stamp(NOW + timedelta(minutes=10))
    db.execute("""UPDATE awareness_sources SET status='active',last_success=?,next_due=?""",
               (stamp(NOW - timedelta(seconds=30)), future))
    db.execute("UPDATE awareness_sources SET last_error='rate_limited' WHERE id='board'")
    began, resume = asyncio.Event(), asyncio.Event()
    await collector.start()
    try:
        await collector.ensure_coverage(("mail", "board"), NOW)
        assert dict(db.execute("SELECT id,next_due FROM awareness_sources")) == {
            "mail": stamp(NOW + timedelta(seconds=30)), "board": future}
        reader.read.assert_not_awaited()
        clock.return_value += timedelta(seconds=30)

        async def slow(*args, **kwargs):
            began.set()
            await resume.wait()
            return PAGES["mail", "p2"]

        reader.read.side_effect = slow
        await collector.ensure_coverage(("mail",), NOW)
        await asyncio.wait_for(began.wait(), timeout=5)
        await collector.ensure_coverage(("mail",), NOW)
        assert reader.read.await_count == 1
    finally:
        resume.set()
        await collector.stop()
    assert db.execute("SELECT last_success FROM awareness_sources WHERE id='mail'").fetchone() == (stamp(clock()),)


async def test_resync_preserves_seen_revisions_and_records_gap_repair(store):
    db, reader, clock, collector = store
    reader.read.side_effect = [PAGES["mail", None], PAGES["mail", "p2"], SourceReadError("invalid_cursor"),
                               PAGES["mail", None], PAGES["mail", "corrected"]]
    assert await collector.collect("mail", NOW) == 1
    clock.return_value += timedelta(minutes=10)
    assert await collector.collect("mail", clock()) is None
    assert db.execute("SELECT gap,status,sync_position FROM awareness_sources WHERE id='mail'").fetchone() == (
        1, "blocked", '"c19"')
    db.execute("""UPDATE awareness_sources SET status='active',sync_position=NULL,version=version+1,
        next_due=? WHERE id='mail'""", (stamp(clock()),))
    assert await collector.collect("mail", clock()) == 1
    assert db.execute("SELECT gap,coverage_from FROM awareness_sources WHERE id='mail'").fetchone() == (0, stamp(clock()))
    assert db.execute("SELECT new_count FROM awareness_collections WHERE trigger='resync'").fetchone() == (1,)
    assert db.execute("SELECT status FROM awareness_events ORDER BY rowid").fetchall() == [("baseline",), ("pending",)]


async def test_page_limit_aborts_without_partial_commit(store):
    db, reader, _, collector = store

    async def endless(*args, **kwargs):
        return {"items": [], "page": kwargs["page_position"], "has_more": True}

    reader.read.side_effect = endless
    assert await collector.collect("board", NOW) is None
    assert reader.read.await_count == 100
    assert db.execute("SELECT last_error,last_success FROM awareness_sources WHERE id='board'").fetchone() == (
        "collection_limit", None)
