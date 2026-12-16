"""使用真实冻结、提交和查询路径核对严格的判断边界与事务副作用。"""

from datetime import timedelta
import json
import sqlite3

import pytest

from dotclaw.awareness.review import awareness_snapshot, parse_awareness_decision
from dotclaw.awareness.repository import AttentionRepository
from dotclaw.awareness.reports import ReportService
from dotclaw.awareness.work import WorkView
from dotclaw.background.work_links import attention_visible
from dotclaw.personal_tasks.attention_repository import create_watch, stamp
from dotclaw.personal_tasks.notification_access import FollowupAccessDenied
from .conftest import NOW
from .test_collection_contract import WAITING
from .test_review_store import reviews as reviews


def _decision(*changes, evidence="e1", contact=None):
    return {"schema": "awareness_v1", "summary": "甲公司已发录用函", "evidence": [evidence],
            "relation": {"kind": "new", "prior": None}, "changes": list(changes),
            "contact": contact, "suggestion": None}


def _report(target="a1", evidence="e1"):
    return {"purpose": "report", "message": "甲公司已发录用函。", "targets": [target],
            "evidence": [evidence], "replaces": []}


async def _ready(store, check, output):
    decision = parse_awareness_decision(json.dumps(output), check.input)
    await store.bind_request(check.id, 1, {"run_id": check.run_id}, check.input.now)
    await store.mark_run_completed(check.id, 1, check.input.now)
    return decision


async def test_reject_malformed_unknown_duplicate_and_untrusted_references(reviews):
    db, _, _, store = reviews
    check = await store.prepare_next(NOW)
    create = {"op": "create", "target": "new1", "goal": "核实录用", "end_condition": "入职", "evidence": ["e1"]}
    public = awareness_snapshot(check.input)
    assert "甲公司录用结果" in public and check.id not in public and "mail" not in public
    for output in [
        _decision() | {"execute": "发邮件"}, _decision(evidence="event"), _decision(create, create),
        _decision(create | {"report_at": stamp(NOW)}), _decision(create | {"task_id": "t1"}),
        _decision(create | {"source_ids": ["mail"]}), _decision(create | {"next_check_at": stamp(NOW)}),
        _decision() | {"relation": {"kind": "same", "prior": "c1"}},
        _decision(contact=_report()), _decision(contact=_report("new1")),
    ]:
        with pytest.raises(ValueError):
            parse_awareness_decision(json.dumps(output), check.input)
    with pytest.raises(ValueError):
        parse_awareness_decision('{"changes":[],' + json.dumps(_decision())[1:], check.input)
    decision = await _ready(store, check, _decision(create, contact=_report("new1")))
    result = await store.apply_check(check.id, decision, NOW, attempt=1)
    with db._connection_scope() as c:
        target, version, basis = c.execute("SELECT id,version,latest_basis FROM attentions").fetchone()
        assert version == 1 and basis == "event"
        assert tuple(c.execute("SELECT attention_id,source_id FROM attention_sources").fetchone()) == (target, "mail")
        meta = json.loads(c.execute("SELECT contact_meta_json FROM followup_checks").fetchone()[0])
        assert meta["targets"] == [{"attention_id": target, "version": 1}]
        assert meta["evidence_refs"] == ["event"] and result.notification_id
        assert not c.execute("SELECT * FROM notification_members").fetchone()


async def test_prior_message_and_summary_require_all_original_visible_sources(reviews):
    db, reader, _, store = reviews
    old = await store.prepare_next(NOW)
    create = {"op": "create", "target": "new1", "goal": "核实录用", "end_condition": "入职", "evidence": ["e1"]}
    decision = await _ready(store, old, _decision(create, contact=_report("new1")))
    await store.apply_check(old.id, decision, NOW, attempt=1)
    with db._connection_scope(write=True) as c:
        # 模拟原判断还读过另一份现已不可见的材料，主事件本身仍有权读取。
        c.execute("""UPDATE followup_checks SET input_json=json_set(input_json,'$.sources.s2',
            json_object('id','revoked','visible',1)) WHERE id=?""", (old.id,))
        c.execute("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,previous_event_id,
            observed_at,selected_fields,status) VALUES('new','mail','batch','"item"','2','event',?,?,'pending')""",
            (stamp(NOW), json.dumps({"title": "录用复核"})))
    fresh = await store.prepare_next(NOW)
    assert fresh.input.related == {}
    target = fresh.input.attentions["a1"]
    assert target["last_contact"] is target["progress_summary"] is target["goal"] is None
    result = AttentionRepository(db._db_path).get(target["id"], visible_source_ids=frozenset({"mail"}))
    assert result["progress_summary"] is result["goal"] is None
    reader.list_grants.return_value = (reader.describe.return_value,)
    reports = ReportService(db._db_path, reader)
    with db._connection_scope(snapshot=True) as c:
        assert not attention_visible(c, target["id"], reports.visible)
        with pytest.raises(FollowupAccessDenied):
            WorkView(c, reports).detail("attention", target["id"])


@pytest.mark.parametrize("fact,notify", [
    ("你的申请缺少签名，请在周二前补交。", True),
    ("限时推广，周二前下单享折扣。", False),
])
async def test_unrelated_watch_does_not_constrain_standalone_contact(reviews, fact, notify):
    db, _, _, store = reviews
    with db._connection_scope(write=True) as c:
        target, _ = create_watch(c, goal_key="message:m:0", goal="等快递", end_condition="已签收",
                                 source_ids=["mail"], user=True, now=NOW)
        c.execute("UPDATE awareness_events SET selected_fields=?", (json.dumps({"title": fact}),))
    check = await store.prepare_next(NOW)
    assert check.input.attentions["a1"]["id"] == target
    contact = (_report() | {"targets": [], "message": fact}) if notify else None
    decision = await _ready(store, check, _decision(contact=contact) | {"summary": fact})
    result = await store.apply_check(check.id, decision, NOW, attempt=1)
    assert (result.notification_id is not None) == notify
    with db._connection_scope() as c:
        assert [tuple(row) for row in c.execute("SELECT id,status,version FROM attentions")] == [(target, "active", 1)]
        assert [row[0] for row in c.execute("SELECT body FROM notifications")] == ([fact] if notify else [])


async def test_fulfilled_early_retains_promise_until_atomic_due_report(reviews):
    db, _, _, store = reviews
    due = WAITING["report_at"]
    with db._connection_scope(write=True) as c:
        target, _ = create_watch(c, goal_key="message:m:0", goal=WAITING["goal"], end_condition="收到录用函",
            source_ids=["mail"], user=True, now=NOW, next_check_at=WAITING["next_check_at"], report_at=due)
    early = await store.prepare_next(NOW)
    change = {"op": "close", "target": "a1", "reason": "已收到", "evidence": ["e1"]}
    decision = await _ready(store, early, _decision(change))
    assert not (await store.apply_check(early.id, decision, NOW, attempt=1)).notification_id
    with db._connection_scope(write=True) as c:
        assert tuple(c.execute("SELECT status,fulfilled_event_id,next_check_at,report_at FROM attentions").fetchone()) == (
            "active", "event", None, stamp(due))
        c.execute("UPDATE awareness_sources SET last_success=?", (stamp(due),))
    promised = await store.prepare_next(due)
    assert json.loads(awareness_snapshot(promised.input))["report_due"]
    for invalid in (_decision(), _decision(contact=_report(evidence="a1"))):
        with pytest.raises(ValueError):
            parse_awareness_decision(json.dumps(invalid), promised.input)
    report = await _ready(store, promised, _decision(contact=_report()))
    with db._connection_scope(write=True) as c:
        c.execute("""CREATE TRIGGER interrupt_commit BEFORE UPDATE OF state ON followup_checks
            WHEN NEW.state='applied' BEGIN SELECT RAISE(ABORT,'模拟写入中断'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="模拟写入中断"):
        await store.apply_check(promised.id, report, due, attempt=1)
    with db._connection_scope(write=True) as c:
        assert tuple(c.execute("SELECT version,report_at FROM attentions").fetchone()) == (2, stamp(due))
        assert not c.execute("SELECT * FROM notifications").fetchone()
        c.execute("DROP TRIGGER interrupt_commit")
    result = await store.apply_check(promised.id, report, due, attempt=1)
    assert result.notification_id
    with db._connection_scope() as c:
        assert tuple(c.execute("SELECT status,stop_reason,report_at FROM attentions").fetchone()) == (
            "stopped", "fulfilled", None)
        meta = json.loads(c.execute("SELECT contact_meta_json FROM followup_checks WHERE id=?", (promised.id,)).fetchone()[0])
        assert meta["promised_at"] == stamp(due) and meta["targets"] == [{"attention_id": target, "version": 3}]


@pytest.mark.parametrize("promised", [False, True])
async def test_unavailable_coverage_consumes_only_due_time_without_inventing_result(reviews, promised):
    db, _, _, store = reviews
    due = NOW + timedelta(hours=1)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_events SET status='baseline'")
        c.execute("UPDATE awareness_sources SET status='blocked',last_error='timeout'")
        create_watch(c, goal_key="message:m:0", goal="等待录用", end_condition="收到录用函",
                     source_ids=["mail"], now=NOW, user=True, next_check_at=due, report_at=due if promised else None)
    check = await store.prepare_next(due)
    assert check.input.coverage == "unavailable"
    with pytest.raises(ValueError):
        parse_awareness_decision(json.dumps(_decision(
            {"op": "close", "target": "a1", "reason": "已经到了", "evidence": ["a1"]},
            evidence="a1", contact=_report(evidence="a1"))), check.input)
    decision = await _ready(store, check, _decision(evidence="a1", contact=_report(evidence="a1") if promised else None))
    result = await store.apply_check(check.id, decision, due, attempt=1)
    assert bool(result.notification_id) == promised
    with db._connection_scope() as c:
        assert tuple(c.execute("SELECT status,next_check_at,report_at,fulfilled_event_id FROM attentions").fetchone()) == (
            "active", None, None, None)
        if promised:
            body = c.execute("SELECT body FROM notifications").fetchone()[0]
            assert "等待录用" in body and "无法核实" in body and "已发录用函" not in body


@pytest.mark.parametrize("resolved", [True, False])
async def test_consumed_task_question_only_superseded_by_matching_answer(reviews, resolved):
    from dotclaw.personal_tasks.followup_models import (
        FollowupCheck, FollowupCheckpointInput, FollowupNodeKind, FollowupSetInput, FollowupSource, FollowupSourceKind,
    )
    from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
    from dotclaw.personal_tasks.followup_service import FollowupService
    from dotclaw.personal_tasks.service import PersonalTaskService
    from tests.personal_tasks.test_proactive_attention_checks import _run_check
    from .conftest import ZONE

    db, _, _, store = reviews
    tasks = PersonalTaskService(db, timezone=ZONE, clock=lambda: NOW)
    followups = FollowupService(SqliteFollowupRepository(db._db_path), timezone=ZONE, clock=lambda: NOW)
    task = (await tasks.create(title="录用结果")).task
    await followups.set(FollowupSetInput(
        task_id=task.id, expected_task_version=task.version, expected_followup_version=None,
        agreement="关注录用进度", source_quote="请跟进",
        first_checkpoint=FollowupCheckpointInput(kind=FollowupNodeKind.PROGRESS,
            at=NOW - timedelta(minutes=1), purpose="检查录用进展", explicit_time=False)),
        FollowupSource(FollowupSourceKind.WEB_INPUT, NOW, input_message_id="input-a"), "set")
    old = await followups.prepare_check(task.id, NOW)
    assert isinstance(old, FollowupCheck)
    question = await _run_check(followups, old, NOW, contact=True)
    check = await store.prepare_next(NOW)
    frozen = json.loads(awareness_snapshot(check.input))
    assert frozen["attentions"]["a1"]["nodes"]["a1.p1"]["consumed"]
    assert old.id not in json.dumps(frozen)
    change = {"op": "resolve_nodes", "target": "a1", "nodes": ["a1.p1"] if resolved else [],
              "evidence": ["e1"], "reason": "录用结果"}
    decision = await _ready(store, check, _decision(change))
    assert not (await store.apply_check(check.id, decision, NOW, attempt=1)).notification_id
    with db._connection_scope() as c:
        old_row = c.execute("SELECT superseded_at FROM notifications WHERE id=?", (question.notification_id,)).fetchone()
        assert bool(old_row[0]) == resolved
        assert not c.execute("SELECT * FROM task_progress").fetchall()
        assert tuple(c.execute("SELECT latest_basis,waiting,next_check_at FROM attentions").fetchone()) == (
            "event", "none", None)


@pytest.mark.parametrize("relation", ["correction", "older", "conflict"])
async def test_retracted_fulfillment_or_late_evidence_preserves_appointment(reviews, relation):
    db, _, _, store = reviews
    due = NOW + timedelta(days=1)
    with db._connection_scope(write=True) as c:
        create_watch(c, goal_key="message:m:1", goal="录用", end_condition="收到录用函",
                     source_ids=["mail"], now=NOW, user=True, report_at=due)
    first = await store.prepare_next(NOW)
    early = _decision({"op": "close", "target": "a1", "reason": "已收到", "evidence": ["e1"]},
                      contact=_report())
    original = await store.apply_check(first.id, await _ready(store, first, early), NOW, attempt=1)
    with db._connection_scope(write=True) as c:
        c.execute("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,previous_event_id,
            observed_at,selected_fields,status) SELECT 'revision',source_id,collection_id,item_key,'2',id,
            observed_at,?,'pending' FROM awareness_events WHERE id='event'""", (json.dumps({"title": "待确认"}),))
    check = await store.prepare_next(NOW)
    change = {"op": "update", "target": "a1", "fulfilled": False, "evidence": ["e1"]}
    next_fact = _decision() | {"summary": "录用结果待确认", "relation": {"kind": relation, "prior": "c1"}}
    with pytest.raises(ValueError):
        parse_awareness_decision(json.dumps(next_fact | {"contact": _report()}), check.input)
    if relation == "correction":
        next_fact["changes"] = [change]
    else:
        with pytest.raises(ValueError):
            parse_awareness_decision(json.dumps(next_fact | {"changes": [change]}), check.input)
    result = await store.apply_check(check.id, await _ready(store, check, next_fact), NOW, attempt=1)
    assert result.notification_id is None
    with db._connection_scope() as c:
        old = c.execute("SELECT * FROM notifications WHERE id=?", (original.notification_id,)).fetchone()
        assert old["body"] == _report()["message"] and old["superseded_by_id"] is None
        assert bool(old["superseded_at"]) == (relation == "correction")
        row = c.execute("SELECT status,report_at,fulfilled_event_id,latest_basis FROM attentions").fetchone()
        assert row["status"] == "active" and row["report_at"] == stamp(due)
        assert row["fulfilled_event_id"] == (None if relation == "correction" else "event")
        assert row["latest_basis"] == ("revision" if relation == "correction" else "event")
