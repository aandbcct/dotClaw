"""核对感知检查的冻结、重试、竞争和历史重放，不执行外部读取。"""

from datetime import timedelta
import json
from unittest.mock import Mock

import pytest

from dotclaw.awareness.collector import Collector
from dotclaw.awareness.reader import AwarenessReader, SourceReadError
from dotclaw.awareness.review import parse_awareness_decision
from dotclaw.awareness.review_store import ReviewStore
from dotclaw.personal_tasks.attention_repository import create_watch, stamp
from dotclaw.personal_tasks.followup_models import FollowupCheckState, FollowupSkip
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from .conftest import NOW, ZONE
from .test_collection_contract import source_template


@pytest.fixture
async def reviews(tmp_path):
    path = tmp_path / "reviews.db"
    db = SqlitePersonalTaskRepository(path)
    await db.initialize(new_standalone=True)
    reader = Mock(spec=AwarenessReader)
    config, binding = source_template("mail")
    reader.actor_for.return_value = "assistant"
    reader.describe.return_value = binding
    collector = Mock(spec=Collector)
    with db._connection_scope(write=True) as c:
        c.execute("""INSERT INTO awareness_sources(id,owner,grant_id,scope_key,config_json,definition_hash,
            grant_fingerprint,status,interval,last_success) VALUES('mail','personal','mail','mail',?,
            'definition','grant','active',600,?)""", (config.model_dump_json(), stamp(NOW)))
        c.execute("""INSERT INTO awareness_collections(id,source_id,source_version,trigger,due,started,finished,state)
            VALUES('batch','mail',1,'scheduled',?,?,?,'completed')""", (stamp(NOW),)*3)
        c.execute("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,observed_at,
            selected_fields,status) VALUES('event','mail','batch','"item"','1',?,?,'pending')""",
            (stamp(NOW), json.dumps({"title": "甲公司录用结果"})))
    return db, reader, collector, ReviewStore(path, reader, collector, timezone=ZONE)


async def _complete(store, check):
    await store.bind_request(check.id, check.attempt, {"run_id": check.run_id}, NOW)
    await store.mark_run_completed(check.id, check.attempt, NOW)


async def test_recover_and_replay_committed_event(reviews):
    db, reader, collector, store = reviews
    check = await store.prepare_next(NOW)
    assert not check.input.attentions and check.input.events["e1"]["id"] == "event"
    assert await store.prepare_event("event", NOW) is None
    await _complete(store, check)
    restored = ReviewStore(db._db_path, reader, collector, timezone=ZONE)
    (running,) = await restored.list_recoverable()
    assert running.attempts[-1].outcome == "completed"
    assert running.request == {"run_id": check.run_id} and running.input == check.input
    decision = parse_awareness_decision(json.dumps({
        "schema": "awareness_v1", "summary": "收到录用", "evidence": ["e1"],
        "relation": {"kind": "new", "prior": None}, "changes": [], "suggestion": None,
        "contact": {"purpose": "report", "targets": [], "message": "录用结果已到。",
                    "evidence": ["e1"], "replaces": []}}), check.input)
    result = await restored.apply_check(check.id, decision, NOW, attempt=1)
    assert result.notification_id and result.check.state is FollowupCheckState.APPLIED
    assert (await restored.apply_check(check.id, decision, NOW, attempt=1)).notification_id == result.notification_id
    assert await restored.prepare_next(NOW) is None
    with db._connection_scope() as c:
        assert c.execute("SELECT count(*) FROM notifications").fetchone()[0] == 1
        assert c.execute("SELECT status FROM awareness_events").fetchone()[0] == "applied"


async def test_stale_after_attention_and_authorization_change(reviews):
    db, reader, _, store = reviews
    check = await store.prepare_next(NOW)
    await _complete(store, check)
    with db._connection_scope(write=True) as c:
        target, _ = create_watch(c, goal_key="message:1:0", goal="录用", end_condition="收到",
                                 source_ids=["mail"], now=NOW)
    result = await store.apply_check(check.id, None, NOW, attempt=1)
    assert result.check.state is FollowupCheckState.STALE
    fresh = await store.prepare_next(NOW)
    assert fresh.event_id == check.event_id and fresh.id != check.id
    assert fresh.input.attentions["a1"]["id"] == target
    reader.describe.side_effect = SourceReadError("grant_unavailable")
    assert isinstance(await store.validate_check(fresh.id, 1, NOW), FollowupSkip)
    assert await store.prepare_next(NOW) is None
    with db._connection_scope() as c:
        assert c.execute("SELECT status FROM awareness_events").fetchone()[0] == "pending"
        assert c.execute("SELECT count(*) FROM notifications").fetchone()[0] == 0


async def test_attempt_cap_and_explicit_retry_recheck(reviews):
    db, _, _, store = reviews
    now = NOW
    first = await store.prepare_next(now)
    for attempt in (1, 2, 3):
        check = await store.prepare_next(now)
        assert (check.id, check.attempt) == (first.id, attempt)
        await store.bind_request(check.id, attempt, {"run_id": check.run_id}, now)
        failed = await store.fail_check(check.id, "invalid_decision", "无效依据", now, attempt=attempt)
        assert len(failed.attempts) == attempt
        assert await store.prepare_next(now) is None
        now += timedelta(minutes=6)
    assert failed.retry_at is None and await store.prepare_next(now) is None
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_contact_preferences SET version=version+1")
    retry = await store.retry_check(first.id, now)
    assert retry.id != first.id and retry.attempt == 1
    assert retry.input.preference_version == first.input.preference_version + 1
    with db._connection_scope() as c:
        assert c.execute("SELECT previous_check_id FROM followup_checks WHERE id=?", (retry.id,)).fetchone()[0] == first.id
        assert tuple(c.execute("SELECT state,error_code FROM followup_checks WHERE id=?", (first.id,)).fetchone()) == (
            "stale", "invalid_decision")
        assert c.execute("SELECT count(*) FROM awareness_collections").fetchone()[0] == 1


async def test_due_coverage_waits_for_refresh_and_rechecks_new_event(reviews):
    db, _, collector, store = reviews
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_events SET status='baseline'")
        target, _ = create_watch(c, goal_key="message:1:0", goal="录用", end_condition="收到",
                                 source_ids=["mail"], now=NOW, next_check_at=NOW+timedelta(minutes=1))
    due = NOW+timedelta(minutes=1)
    assert await store.prepare_next(due) is None
    collector.ensure_coverage.assert_awaited_once_with(("mail",), due)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_sources SET last_success=?", (stamp(due),))
    frozen = await store.prepare_next(due)
    assert frozen.attention_id == target and frozen.input.coverage == "covered"
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_events SET status='pending'")
    assert isinstance(await store.validate_check(frozen.id, 1, due), FollowupSkip)
    assert (await store.prepare_next(due)).event_id == "event"


async def test_due_without_source_and_unreadable_oversized_evidence(reviews):
    db, _, _, store = reviews
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_events SET selected_fields=?", (json.dumps({"text": "甲"*20000}),))
        target, _ = create_watch(c, goal_key="message:1:0", goal="等结果", end_condition="收到", source_ids=[],
                                 now=NOW, report_at=NOW+timedelta(days=1), user=True)
    due = await store.prepare_next(NOW+timedelta(days=1))
    assert due.attention_id == target and not due.input.events and not due.input.sources
    with db._connection_scope() as c:
        assert tuple(c.execute("SELECT state,error_code FROM followup_checks WHERE event_id='event'").fetchone()) == (
            "failed", "input_too_large")


async def test_recovery_covers_both_due_points_and_marks_late_baseline(reviews):
    db, _, collector, store = reviews
    early = NOW + timedelta(minutes=2)
    promised = early + timedelta(minutes=3)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_events SET status='baseline'")
        c.execute("UPDATE awareness_sources SET last_success=?", (stamp(early),))
        target, _ = create_watch(c, goal_key="message:recovery:0", goal="录用", end_condition="收到",
            source_ids=["mail"], now=NOW, next_check_at=early, report_at=promised, user=True)
    assert await store.prepare_next(promised) is None
    collector.ensure_coverage.assert_awaited_once_with(("mail",), promised)
    later = promised + timedelta(minutes=1)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_sources SET last_success=?,coverage_from=?", (stamp(later), stamp(later)))
    check = await store.prepare_next(later)
    assert check.attention_id == target and check.input.coverage == "unavailable"


async def test_conditional_review_crossing_promise_gets_new_frozen_input(reviews):
    db, _, _, store = reviews
    due = NOW + timedelta(minutes=1)
    promised = due + timedelta(minutes=2)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_events SET status='baseline'")
        create_watch(c, goal_key="message:1:0", goal="等结果", end_condition="收到", source_ids=[],
                     now=NOW, next_check_at=due, report_at=promised, user=True)
    early = await store.prepare_next(due)
    assert isinstance(await store.validate_check(early.id, 1, promised), FollowupSkip)
    mandatory = await store.prepare_next(promised)
    assert mandatory.id != early.id and mandatory.input.now == promised
    assert mandatory.input.attentions["a1"]["report_at"] == stamp(promised)


async def test_candidate_limit_and_node_references_are_global(reviews):
    db, _, _, store = reviews
    service = PersonalTaskService(db, timezone=ZONE, clock=lambda: NOW)
    tasks = [(await service.create(title=f"录用结果{index}")).task for index in range(11)]
    with db._connection_scope(write=True) as c:
        for index, task in enumerate(tasks):
            key = f"task:{task.id}"
            nodes = [dict(id=f"node-{index}", kind="progress", at=stamp(NOW), purpose="录用结果",
                          explicit_time=False, basis_ref="basis")]
            c.execute("""INSERT INTO attentions(id,owner,kind,goal_key,goal,agreement,mode,source_json,
                status,version,created_at,updated_at,waiting,checkpoints_json,next_check_at,task_id)
                VALUES(?,'personal','task_progress',?,'录用结果','等候','explicit','{}','active',1,?,?,
                       'checkpoint',?,?,?)""", (key, key, stamp(NOW), stamp(NOW), json.dumps(nodes), stamp(NOW), task.id))
    check = await store.prepare_next(NOW)
    assert check.input.truncated and len(check.input.attentions) == 10
    assert set(check.input.attentions["a1"]["nodes"]) == {"n1"}
    assert set(check.input.attentions["a2"]["nodes"]) == {"n2"}
    with pytest.raises(ValueError):
        parse_awareness_decision(json.dumps({
            "schema": "awareness_v1", "summary": "收到结果", "evidence": ["e1"],
            "relation": {"kind": "new", "prior": None}, "contact": None, "suggestion": None,
            "changes": [{"op": "resolve_nodes", "target": "a1", "nodes": ["n2"],
                         "reason": "收到结果", "evidence": ["e1"]}]}), check.input)


@pytest.mark.parametrize("minutes,linked,expect_event", [
    (-1, False, False), (0, False, False), (1, False, True), (-1, True, True),
])
async def test_due_and_event_order_respects_coverage(reviews, minutes, linked, expect_event):
    db, _, collector, store = reviews
    due = NOW + timedelta(minutes=minutes)
    with db._connection_scope(write=True) as c:
        target, _ = create_watch(c, goal_key="message:order:0", goal="等待答复", end_condition="收到",
                                 source_ids=["mail"] if linked else [], now=NOW-timedelta(days=1),
                                 report_at=due, user=True)
        c.executemany("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,observed_at,
            selected_fields,status) VALUES(?,'mail','batch',?,'1',?,'{"title":"另一条消息"}','pending')""",
            ((f"other-{i}", str(i), stamp(NOW)) for i in range(100)))
    check = await store.prepare_next(NOW+timedelta(minutes=2))
    if expect_event:
        assert check.event_id == "event"
    else:
        assert check.attention_id == target
    if linked:
        collector.ensure_coverage.assert_awaited_once_with(("mail",), due)
    else:
        collector.ensure_coverage.assert_not_awaited()
    with db._connection_scope() as c:
        assert c.execute("SELECT count(*) FROM followup_checks").fetchone()[0] == 1


async def test_running_event_keeps_priority_over_older_promise(reviews):
    db, _, _, store = reviews
    event = await store.prepare_event("event", NOW)
    await store.bind_request(event.id, 1, {"run_id": event.run_id}, NOW)
    with db._connection_scope(write=True) as c:
        create_watch(c, goal_key="message:unrelated:0", goal="报销", end_condition="到账",
                     source_ids=[], now=NOW-timedelta(days=1), report_at=NOW-timedelta(minutes=5), user=True)
    resumed = await store.prepare_next(NOW)
    assert resumed.id == event.id and resumed.state is FollowupCheckState.RUNNING
