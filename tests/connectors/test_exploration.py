"""单次授权、派发、恢复与展示使用真实隔离业务库，网络由计次替身控制。"""

import asyncio
from datetime import UTC, datetime, timedelta
import json
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from dotclaw.assistant.history.models import HistoryTarget
from dotclaw.assistant.history.repository import SqliteAssistantHistoryRepository
from dotclaw.assistant.history.service import AssistantHistoryService
from dotclaw.awareness.decision import awareness_snapshot, parse_awareness_decision
from dotclaw.awareness.exploration import Exploration
from dotclaw.awareness.reader import AwarenessReader
from dotclaw.awareness.reports import ReportService
from dotclaw.awareness.review_store import ReviewStore
from dotclaw.background.work_links import check_visible
from dotclaw.connectors import feeds
from dotclaw.connectors.contracts import ConnectorError
from dotclaw.personal_tasks.attention_repository import create_watch, stamp
from dotclaw.personal_tasks.notification_access import FollowupAccessDenied, can_deliver_followup
from dotclaw.tools.awareness_tools import AwarenessToolHandler
from dotclaw.tools.base import ToolExecutionContext
from tests.connectors.test_manager import manager as manager

pytestmark = pytest.mark.asyncio
PAGE = {"url": "https://example.org/beach"}
TEXT = "想带爸妈去看海，少走点路"
FACT = "接驳站已经迁至入口旁。"
DATA = {"items": [{"id": "x", "title": "公告", "text": FACT, "revision": "v1"}]}
REPORT = {"schema": "awareness_v1", "summary": FACT, "evidence": ["e1"], "changes": [],
          "relation": {"kind": "new", "prior": None}, "suggestion": None,
          "contact": {"purpose": "report", "targets": [], "message": "可能减少步行。",
                      "evidence": ["e1"], "replaces": []}}


def turn(db, text, now):
    key = uuid4().hex
    with db._connection_scope(write=True) as c:
        c.execute("""INSERT OR IGNORE INTO assistant_episodes(id,assistant_id,title,title_kind,started_at,revision)
            VALUES('first','personal','旅行','fallback',?,1)""", (stamp(now),))
        c.execute("""INSERT INTO assistant_turns(id,assistant_id,episode_id,client_request_id,request_hash,
            user_message_id,run_id,user_text,accepted_at,finished_at,phase,outcome,raw_revision,tokenizer_encoding,
            fragment_state,context_manifest_json) VALUES(?,'personal','first',?,'h',?,?,?,?,?,'ended',
            'completed',2,'cl100k_base','pending','{"episode_id":"first"}')""", (key, key, key, key, text, stamp(now), stamp(now)))
    return key


@pytest.fixture
async def scene(manager, monkeypatch):
    read = AsyncMock(return_value=DATA)
    monkeypatch.setattr(feeds, "call", read)
    item = await manager.change("webpage", "install", values=PAGE)
    now = datetime.now(UTC) + timedelta(seconds=1)
    flow = Exploration(manager, ZoneInfo("UTC"), lambda: now)
    await flow.tick()
    assert not item["exploration_subject"] and not read.called
    await manager.change("webpage", "explore", subject="看海", page_binding=item["page_binding"])
    assert not read.called and not manager.access.reads()
    reader = AwarenessReader(manager.config, manager.executor)
    store = ReviewStore(flow.db._db_path, reader, manager.collector)
    reports = ReportService(flow.db._db_path, reader)
    flow.db.bind_visibility(reports.visible)
    return flow, read, now, store, reports


async def share(scene):
    flow, read, now, store, reports = scene
    key = turn(flow.db, TEXT, now)
    await asyncio.gather(flow.tick(), flow.tick())
    read.assert_awaited_once_with("webpage", PAGE, "read_page", {})
    flow.recover()
    check = await store.prepare_next(now)
    assert check and check.trigger_kind == "exploration"
    snapshot = awareness_snapshot(check.input)
    assert FACT in snapshot and all(word not in snapshot for word in ("爸妈", key, "example.org", "personal"))
    assert (await store.prepare_next(now)).id == check.id
    await store.bind_request(check.id, 1, {"run_id": check.run_id}, now)
    await store.mark_run_completed(check.id, 1, now)
    decision = parse_awareness_decision(json.dumps(REPORT), check.input)
    receipt = await store.apply_check(check.id, decision, now, attempt=1)
    assert receipt.notification_id and (await store.apply_check(check.id, decision, now, attempt=1)) == receipt
    return key, receipt.notification_id


async def test_first_read_no_persistent_watch_or_second_dispatch(scene, manager):
    flow, read, now, store, reports = scene
    key, notification = await share(scene)
    turn(flow.db, "我还想带爸妈去看海，步行少一点", now)
    await flow.tick()
    assert not await store.prepare_next(now)
    assert read.await_count == 1
    with flow.db._connection_scope() as c:
        for table in ("awareness_events", "awareness_sources", "attentions", "background_jobs", "personal_tasks"):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM notifications").fetchone()[0] == 1
    report = reports.resolve_report(notification)
    assert FACT in report["body"] and PAGE["url"] in report["body"]
    await manager.change("webpage", "unexplore", page_binding=manager.records["webpage"].binding)
    with pytest.raises(FollowupAccessDenied):
        reports.resolve_report(notification)
    with flow.db._connection_scope() as c:
        assert not check_visible(c, report["check_id"], reports.visible)
    assert not reports.context("能少走多少", now, None)["recent"]


@pytest.mark.parametrize("text", ["如果想去看海少走路", "朋友想去看海少走路", "不想去看海走路", "想去看海", "想进城少走路", "能少走多少？"])
async def test_no_inference(scene, text):
    flow, read, now, *_ = scene
    turn(flow.db, text, now)
    await flow.tick()
    read.assert_not_called()


@pytest.mark.parametrize("seconds,expected", [(-3, 0), (604799, 1), (604800, 0)])
async def test_time_window(scene, seconds, expected):
    flow, read, now, *_ = scene
    turn(flow.db, TEXT, now + timedelta(seconds=min(seconds, 0)))
    flow.clock = lambda: now + timedelta(seconds=max(seconds, 0))
    await flow.tick()
    assert read.await_count == expected


@pytest.mark.parametrize("change", ["revoke", "replace", "cancel"])
async def test_late_results_discarded(scene, manager, change):
    flow, read, now, store, _ = scene
    turn(flow.db, TEXT, now)
    async def during(*args):
        if change == "revoke":
            await manager.change("webpage", "unexplore", page_binding=manager.records["webpage"].binding)
        elif change == "replace":
            await manager.change("webpage", "install", values=PAGE)
        else:
            turn(flow.db, "改期了", now)
        return DATA
    read.side_effect = during
    await flow.tick()
    assert not await store.prepare_next(now)
    with flow.db._connection_scope() as c:
        assert tuple(c.execute("SELECT status,excerpt FROM explorations").fetchone()) == ("invalid", None)


@pytest.mark.parametrize("error,state", [(TimeoutError(), "unknown"), (ConnectorError("页面错误"), "failed")])
async def test_no_retry_after_error(scene, error, state):
    flow, read, now, *_ = scene
    turn(flow.db, TEXT, now)
    read.side_effect = error
    await flow.tick()
    flow.recover()
    await flow.tick()
    assert read.await_count == 1
    with flow.db._connection_scope() as c:
        assert c.execute("SELECT status FROM explorations").fetchone()[0] == state


@pytest.mark.parametrize("reserve", [False, True])
async def test_crash_before_or_after_reserved_never_reissues(scene, manager, reserve):
    flow, read, now, *_ = scene
    turn(flow.db, TEXT, now)
    key = flow._candidate(manager.exploration_page())
    if reserve:
        assert flow._transition(key, "candidate", "reserved")
    flow.recover()
    await flow.tick()
    read.assert_not_awaited()
    with flow.db._connection_scope() as c:
        assert c.execute("SELECT status FROM explorations").fetchone()[0] == ("unknown" if reserve else "invalid")


async def test_reauthorization_and_pre_dispatch_cancellation(scene, manager):
    flow, read, now, *_ = scene
    turn(flow.db, TEXT, now)
    key = flow._candidate(manager.exploration_page())
    binding = manager.records["webpage"].binding
    await manager.change("webpage", "unexplore", page_binding=binding)
    await manager.change("webpage", "explore", page_binding=binding, subject="看海")
    assert not flow._transition(key, "candidate", "reserved")
    turn(flow.db, "我想去看海，步行少点", now)
    await flow.tick()
    read.assert_not_awaited()


async def test_visibility_after_changed_intention_and_revocation(scene, manager):
    flow, read, now, store, reports = scene
    original, key = await share(scene)
    turn(flow.db, "只整理接驳提示，不要外查，不要预订。", now)
    turn(flow.db, "今天不想买奶茶", now)
    assert reports.resolve_report(key)["withdrawn_reason"] is None
    assert not reports.context("今天要买什么奶茶", now, None)["recent"]
    assert not reports.context("少走几步操作退款怎么做？", now, None)["recent"]
    assert not reports.context("今天的奶茶多少钱？", now, None)["recent"]
    assert reports.context("我已经改期了", now, key)["explicit"]["current"] is None
    target = HistoryTarget(kind="turn", id=original)
    past = reports.context("还能少走多少", now+timedelta(days=7), None, target)["recent"][0]
    assert past["withdrawn_reason"] and not past["current"]
    turn(flow.db, "我改期了", now)
    item = await flow.db.get_notification(key)
    assert "撤下" in item.body and FACT in item.body and item.superseded_at
    assert "撤下" in (await flow.db.query_followup_messages(after_id=None, before_id=None, limit=5)).items[0].body
    assert not reports.search(events=False)["items"][0]["current"]
    with flow.db._connection_scope() as c:
        row = c.execute("SELECT * FROM notifications WHERE id=?", (key,)).fetchone()
        assert not can_deliver_followup(c, row, now, reports.visible, ZoneInfo("UTC"))
    await manager.change("webpage", "disconnect")
    assert FACT not in (await flow.db.get_notification(key)).body
    assert not reports.search(events=False)["items"]
    assert read.await_count == 1


async def test_unread_original_outside_recent_three_and_ambiguity(scene):
    flow, read, now, store, reports = scene
    original, key = await share(scene)
    with flow.db._connection_scope(write=True) as c:
        c.execute("PRAGMA defer_foreign_keys=ON")
        for i in range(3):
            other = f"other{i}"
            attention, _ = create_watch(c, goal_key=other, goal=other, end_condition="到期", now=now, source_ids=[])
            notification = c.execute("""INSERT INTO notifications(kind,created_at,title,body,contact_keys_json,
                followup_check_id) VALUES('followup',?,'图书馆交通','公交绕行','[]',?) RETURNING id""",
                (stamp(now), other)).fetchone()[0]
            c.execute("""INSERT INTO followup_checks(id,strategy,trigger_kind,trigger_key,state,attempt,attempts_json,
                created_at,updated_at,notification_id,input_json,contact_meta_json,decision_json,attention_id)
                VALUES(?,'awareness','watch_due',?,'applied',1,'[]',?,?,?,'{"sources":{}}',
                '{"purpose":"report","targets":[]}', '{"summary":"公交绕行"}',?)""",
                (other, other, stamp(now), stamp(now), notification, attention))
    restored = ReportService(flow.db._db_path, store._reader)
    answer = restored.context("能少走多少？", now, None, HistoryTarget(kind="turn", id=original))
    item, = answer["recent"]
    assert item["notification_id"] == key and item["exploration"]["quote"] == TEXT
    assert item["exploration"]["excerpt"] == FACT and item["exploration"]["observed_at"] == stamp(now)
    assert not (await flow.db.get_notification(key)).read_at
    ambiguous = restored.context("那条消息说的是什么？", now, None, HistoryTarget(kind="episode", id="first"))
    assert not ambiguous["ambiguous"]
    with flow.db._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_turns SET context_manifest_json=? WHERE id=?",
                  (json.dumps({"episode_id": "first", "exploration_reports": [notification]}), original))
    choices = restored.context("那条消息呢？", now, None, HistoryTarget(kind="episode", id="first"))
    assert choices["ambiguous"] and len(choices["recent"]) == 2
    assert all(set(item) == {"hint", "notification_id", "created_at"} for item in choices["recent"])
    assert FACT not in str(choices)
    assert read.await_count == 1


async def test_review_limits_and_recovery(scene):
    flow, read, now, store, _ = scene
    turn(flow.db, TEXT, now)
    await flow.tick()
    check = await store.prepare_next(now)
    for bad in ({"summary": "凭空杜撰一个数字"}, {"contact": REPORT["contact"] | {"targets": ["a1"]}},
                {"contact": REPORT["contact"] | {"purpose": "question"}},
                {"changes": [{"op": "create", "target": "new1", "goal": "盯梢", "evidence": ["e1"],
                              "end_condition": "明天"}]}, {"valid_until": stamp(now)}):
        with pytest.raises(ValueError):
            parse_awareness_decision(json.dumps(REPORT | bad), check.input)
    await store.fail_check(check.id, "model", "判断失败", now, attempt=1)
    flow.recover()
    retry = await store.prepare_next(now+timedelta(minutes=1))
    assert retry.id == check.id and retry.attempt == 2 and read.await_count == 1
    await store.bind_request(check.id, 2, {"run_id": retry.run_id}, now)
    await store.mark_run_completed(check.id, 2, now)
    silent = parse_awareness_decision(json.dumps(REPORT | {"contact": None}), retry.input)
    assert not (await store.apply_check(check.id, silent, now, attempt=2)).notification_id


@pytest.mark.parametrize("tool", ["reports.get", "reports.search"])
async def test_derived_answer_is_not_released_after_revocation(scene, manager, tool):
    flow, _, now, _, reports = scene
    _, key = await share(scene)
    follow = turn(flow.db, "能少走多少？", now)
    with flow.db._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_turns SET phase='active',finished_at=NULL,outcome=NULL WHERE id=?", (follow,))
    handler = AwarenessToolHandler(manager.watches.sources, None, tool)
    result = await handler.execute({"notification_id": key} if tool == "reports.get" else {},
        ToolExecutionContext(agentrun_id=follow, agent_id="personal-assistant", tool_call_id="call"))
    assert FACT in result.output
    with flow.db._connection_scope(write=True) as c:
        c.execute("""UPDATE assistant_turns SET assistant_text=?,phase='ended',finished_at=?,outcome='completed'
                     WHERE id=?""", (FACT, stamp(now), follow))
    history = AssistantHistoryService(SqliteAssistantHistoryRepository(flow.db._db_path))
    history.source_visible = reports.visible
    with flow.db._connection_scope() as c:
        row = c.execute("SELECT * FROM assistant_turns WHERE id=?", (follow,)).fetchone()
        assert history.project_answer(c, row) == FACT
    await manager.change("webpage", "unexplore", page_binding=manager.records["webpage"].binding)
    with flow.db._connection_scope() as c:
        assert FACT not in history.project_answer(c, row)


@pytest.mark.parametrize("relation", ["correction", "same", "older", "conflict", "new"])
async def test_silent_correction_and_repeated_evidence(scene, relation):
    flow, read, now, store, reports = scene
    _, key = await share(scene)
    text = "接驳站迁移已取消。" if relation == "correction" else FACT
    read.return_value = {"items": [dict(DATA["items"][0], text=text, revision="v2")]}
    turn(flow.db, "我计划另一趟看海，需要确认入口的开放时间", now)
    await flow.tick()
    check = await store.prepare_next(now)
    assert check and check.input.related["c1"]["notification_id"] == key
    await store.bind_request(check.id, 1, {"run_id": check.run_id}, now)
    await store.mark_run_completed(check.id, 1, now)
    answer = REPORT if relation == "new" else REPORT | {
        "contact": None, "summary": text, "relation": {"kind": relation, "prior": "c1"}}
    decision = parse_awareness_decision(json.dumps(answer), check.input)
    assert not (await store.apply_check(check.id, decision, now, attempt=1)).notification_id
    original = reports.resolve_report(key)
    assert bool(original["withdrawn_reason"]) == (relation == "correction")
    assert original["current"]["summary"] == text and FACT in original["body"]
