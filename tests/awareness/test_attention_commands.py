"""固定用户输入与判断，核对 P1 的版本、节点、撤约与回执。"""

from dataclasses import replace
from datetime import timedelta
import json

import pytest

from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository
from dotclaw.awareness.models import (
    AttentionBasis, AttentionClose, AttentionContext, AttentionCreate, AttentionEvidence, AttentionPatch,
    AttentionUpdate,
)
from dotclaw.awareness.repository import AttentionRepository
from dotclaw.personal_tasks.attention_repository import (
    AttentionConflict, apply_node_resolution, apply_watch_review, stamp,
)
from dotclaw.personal_tasks.followup_models import (
    FollowupCheck, FollowupCheckpointInput, FollowupNodeKind, FollowupSetInput, FollowupSource, FollowupSourceKind,
)
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.personal_tasks.notification_access import FollowupAccessDenied
from .conftest import NOW, ZONE


DUE = NOW + timedelta(days=2)
BASIS = AttentionBasis(quote="等结果")
REQUEST = AttentionCreate(goal="录用", end_condition="收到结果", basis=BASIS,
                          next_check_at=NOW + timedelta(days=1), report_at=DUE, source_ids=["s"])
CONTEXT = AttentionContext(assistant_id="owner", run_id="run", call_id="call", input_message_id="msg",
                           operation_key="create", now=NOW, visible_source_ids=frozenset({"s"}))


@pytest.fixture
async def store(tmp_path):
    path = tmp_path / "attention.sqlite"
    tasks = SqlitePersonalTaskRepository(path)
    await tasks.initialize()
    with tasks._connection_scope(write=True) as c:
        c.execute("""INSERT INTO assistant_episodes(id,assistant_id,title,title_kind,started_at,revision)
            VALUES('e','owner','录用','fallback',?,1)""", (stamp(NOW),))
        c.execute("""INSERT INTO assistant_turns(id,assistant_id,episode_id,client_request_id,request_hash,
            user_message_id,run_id,user_text,accepted_at,phase,raw_revision,tokenizer_encoding,fragment_state,
            context_manifest_json) VALUES('t','owner','e','req','hash','msg','run',
            '等结果，后天务必汇报',?,'active',1,'o200k_base','pending','{}')""", (stamp(NOW),))
        c.execute("""INSERT INTO awareness_sources(id,owner,grant_id,scope_key,config_json,definition_hash,
            status,interval) VALUES('s','personal','grant','scope','{}','hash','active',300)""")
        c.execute("""INSERT INTO awareness_collections(id,source_id,source_version,trigger,due,started,state)
            VALUES('c','s',1,'manual',?,?,'completed')""", (stamp(NOW), stamp(NOW)))
        for eid in ("event", "correction"):
            c.execute("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,observed_at,
                selected_fields,status) VALUES(?,'s','c','offer',?,?,'{}','applied')""", (eid, eid, stamp(NOW)))
    return tasks, AttentionRepository(path), SqliteAssistantRepository(path)


async def test_receipt_same_goal_and_user_stop(store):
    tasks, repo, operations = store
    first = await repo.create(REQUEST, CONTEXT)
    assert (await operations.get_operation("create")).result.data == first
    with pytest.raises(FollowupAccessDenied):
        await repo.create(REQUEST, replace(CONTEXT, visible_source_ids=frozenset()))
    assert repo.list(source_id="s", visible_source_ids=CONTEXT.visible_source_ids)["items"][0]["id"] == first.id
    with pytest.raises(AttentionConflict):
        await repo.create(REQUEST.model_copy(update={"goal": "不同"}), CONTEXT)
    stop = AttentionClose(id=first.id, expected_version=1, basis=BASIS, reason="停止")
    await repo.close(stop, replace(CONTEXT, operation_key="stop", call_id="stop"))
    assert await repo.create(REQUEST, CONTEXT) == first
    reused = await repo.create(REQUEST, replace(CONTEXT, operation_key="same", call_id="same"))
    assert reused.reused and reused.status == "stopped" and reused.version == 2
    assert repo.get(first.id)["next_check_at"] is repo.get(first.id)["report_at"] is None
    resume = AttentionUpdate(id=first.id, expected_version=2, patch=AttentionPatch(status="active"), basis=BASIS)
    with pytest.raises(AttentionConflict):
        await repo.update(resume, replace(CONTEXT, operation_key="invalid"))
    with tasks._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_turns SET phase='ended',outcome='completed',finished_at=?", (stamp(NOW),))
        c.execute("""INSERT INTO assistant_turns(id,assistant_id,episode_id,client_request_id,request_hash,
            user_message_id,run_id,user_text,accepted_at,phase,raw_revision,tokenizer_encoding,fragment_state,
            context_manifest_json) VALUES('t2','owner','e','req2','hash','msg2','run2','请重新等结果',
            ?,'active',1,'o200k_base','pending','{}')""", (stamp(NOW),))
    resumed = await repo.update(resume, replace(CONTEXT, run_id="run2", input_message_id="msg2",
                                               operation_key="resume"))
    assert resumed.version == 3 and resumed.status == "active"
    assert len(repo.get(first.id)["history"]) == 4


async def test_basis_and_floor(store):
    tasks, repo, _ = store
    with pytest.raises(ValueError, match="本轮"):
        await repo.create(REQUEST, replace(CONTEXT, input_message_id="fake"))
    with pytest.raises(ValueError, match="关联来源"):
        await repo.create(REQUEST, replace(CONTEXT, visible_source_ids=frozenset()))
    first = await repo.create(REQUEST, CONTEXT)
    with tasks._connection_scope(write=True) as c:
        c.execute("UPDATE attentions SET contact_after=?", (stamp(DUE),))
    with pytest.raises(ValueError, match="早于"):
        await repo.update(AttentionUpdate(id=first.id, expected_version=1, basis=BASIS,
                          patch=AttentionPatch(report_at=DUE - timedelta(minutes=1))),
                          replace(CONTEXT, operation_key="early"))
    assert repo.get(first.id)["version"] == 1


async def test_fulfilled_corrected_and_cancelled(store):
    tasks, repo, _ = store
    target = (await repo.create(REQUEST, CONTEXT)).id
    event = AttentionEvidence(check_id="check", event_id="event", summary="通过", now=NOW)
    with tasks._connection_scope(write=True) as c:
        apply_watch_review(c, target, 1, event, fulfilled=True)
        assert c.execute("SELECT status,next_check_at,report_at FROM attentions").fetchone()[:] == (
            "active", None, stamp(DUE))
        apply_watch_review(c, target, 2, replace(event, event_id="correction", summary="待核实"), fulfilled=False)
        assert c.execute("SELECT fulfilled_event_id,report_at FROM attentions").fetchone()[:] == (None, stamp(DUE))
        apply_watch_review(c, target, 3, event, fulfilled=True)
    assert repo.get(target)["progress_summary"] is None
    cancel = AttentionUpdate(id=target, expected_version=4, patch=AttentionPatch(report_at=None), basis=BASIS)
    assert (await repo.update(cancel, replace(CONTEXT, operation_key="cancel"))).status == "stopped"


async def test_only_committed_report_consumes_promise(store):
    tasks, repo, _ = store
    target = (await repo.create(REQUEST, CONTEXT)).id
    event = AttentionEvidence(check_id="check", event_id="event", summary="通过", now=NOW)
    with tasks._connection_scope(write=True) as c:
        apply_watch_review(c, target, 1, event, fulfilled=True)
        c.execute("""INSERT INTO followup_checks(id,state,attempt,attempts_json,created_at,updated_at,
            strategy,trigger_kind,trigger_key,attention_id,contact_meta_json)
            VALUES('due','running',1,'[]',?,?,'awareness','watch_due','key',?,'{"purpose":"report"}')""",
            (stamp(DUE), stamp(DUE), target))
    due = replace(event, check_id="due", event_id=None, now=DUE)
    with pytest.raises(ValueError, match="汇报"), tasks._connection_scope(write=True) as c:
        apply_watch_review(c, target, 2, due, report_notification_id=42)
    assert repo.get(target)["report_at"] == stamp(DUE)
    with tasks._connection_scope(write=True) as c:
        c.execute("""INSERT INTO notifications(id,kind,followup_check_id,contact_keys_json,created_at,title,body)
            VALUES(42,'followup','due','[]',?,'结果','通过')""", (stamp(DUE),))
        apply_watch_review(c, target, 2, due, report_notification_id=42)
        c.execute("UPDATE followup_checks SET notification_id=42,state='applied' WHERE id='due'")
    assert repo.get(target)["status"] == "stopped" and repo.get(target)["report_at"] is None


async def test_progress_and_two_independent_goals(store):
    tasks, repo, operations = store
    service = PersonalTaskService(tasks, timezone=ZONE, clock=lambda: NOW)
    task = (await service.create(title="面试")).task
    followups = FollowupService(SqliteFollowupRepository(operations.db_path), timezone=ZONE, clock=lambda: NOW)
    await followups.set(FollowupSetInput(
        task_id=task.id, expected_task_version=task.version, expected_followup_version=None,
        agreement="关注录用进度", source_quote="请跟进",
        first_checkpoint=FollowupCheckpointInput(kind=FollowupNodeKind.PROGRESS, at=NOW - timedelta(minutes=1),
                                                purpose="等结果", explicit_time=False)),
        FollowupSource(FollowupSourceKind.WEB_INPUT, NOW, input_message_id="input"), "set")
    check = await followups.prepare_check(task.id, NOW)
    assert isinstance(check, FollowupCheck)
    target = "task:" + task.id
    first = await repo.create(REQUEST.model_copy(update={"task_id": task.id}), CONTEXT)
    second = await repo.create(REQUEST.model_copy(update={"goal": "报销", "task_id": task.id}),
                               replace(CONTEXT, operation_key="expense", call_id="expense", goal_index=1))
    assert len(repo.list(task_id=task.id)["items"]) == 3
    event = AttentionEvidence(check_id="check", event_id="event", summary="通过", now=NOW)
    with tasks._connection_scope(write=True) as c:
        row = c.execute("SELECT * FROM attentions WHERE id=?", (target,)).fetchone()
        nodes = json.loads(row["checkpoints_json"])
        protected = [dict(nodes[0], kind=kind, id=kind, at=stamp(DUE), explicit_time=kind=="user_time")
                     for kind in ("user_time", "deadline_result")]
        c.execute("UPDATE attentions SET checkpoints_json=? WHERE id=?", (json.dumps(nodes + protected), target))
        for forbidden in ("user_time", "deadline_result", "foreign"):
            with pytest.raises(ValueError):
                apply_node_resolution(c, target, row["version"], [nodes[0]["id"], forbidden], event)
        apply_node_resolution(c, target, row["version"], [nodes[0]["id"]], event)
        assert c.execute("SELECT state FROM followup_checks WHERE id=?", (check.id,)).fetchone()[0] == "stale"
        assert c.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
        with pytest.raises(AttentionConflict):
            apply_node_resolution(c, target, row["version"], [], event)
    assert repo.get(target)["checkpoints"] == protected
    await service.delete(task.id, expected_version=task.version)
    assert repo.get(target)["status"] == "stopped"
    for ref in (first, second):
        item = repo.get(ref.id)
        assert item["status"] == "active" and item["task_id"] is None and item["report_at"] == stamp(DUE)


@pytest.mark.parametrize("end", ["expired", "revoked", "withdrawn"])
async def test_watch_requires_current_scope_deadline_and_stops(store, end):
    from dotclaw.awareness.review_store import ReviewStore

    tasks, repo, _ = store
    command = REQUEST.model_copy(update={
        "basis": AttentionBasis(quote="线路"), "goal": "蓝桥线路公告", "end_condition": "到周五晚",
        "until": DUE + timedelta(hours=2), "report_at": None,
    })
    text = "每天看蓝桥线路公告，到周五晚上8点，变更才告诉我"
    with tasks._connection_scope(write=True) as c:
        c.execute("UPDATE calendar_preferences SET timezone='Asia/Shanghai'")
        c.execute("UPDATE assistant_turns SET user_text='蓝桥线路有多远？'")
    with pytest.raises(ValueError):
        await repo.create(command, CONTEXT)
    with tasks._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_turns SET user_text=?", (text,))
    for patch in [{"until": DUE + timedelta(days=7, hours=2)}, {"source_ids": []}, {"until": None}]:
        with pytest.raises(ValueError):
            await repo.create(command.model_copy(update=patch), CONTEXT)
    with tasks._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_turns SET user_text=?", (text.replace("晚上8点", "晚"),))
    with pytest.raises(ValueError, match="钟点"):
        await repo.create(command, CONTEXT)
    with tasks._connection_scope(write=True) as c:
        c.execute("UPDATE assistant_turns SET user_text=?", (text,))
    receipt = await repo.create(command, CONTEXT)
    assert (await repo.create(command, CONTEXT)).id == receipt.id
    with tasks._connection_scope(write=True) as c:
        assert tuple(c.execute("SELECT quote,frequency,end_at FROM work_consents").fetchone()) == (
            text, "daily", stamp(command.until))
        if end == "withdrawn":
            c.execute("""INSERT INTO assistant_turns(id,assistant_id,episode_id,client_request_id,request_hash,
                user_message_id,run_id,user_text,accepted_at,phase,raw_revision,tokenizer_encoding,fragment_state,
                context_manifest_json) VALUES('stop','personal','e','stop','hash','msg2','run2',
                '取消蓝桥线路公告',?,'active',1,'o200k_base','pending','{}')""", (stamp(NOW),))
        review = ReviewStore(tasks._db_path, None, None)
        review.visible = lambda connection, source: end != "revoked"
        review._expire_watches(c, command.until if end == "expired" else NOW)
        assert c.execute("SELECT status FROM attentions WHERE id=?", (receipt.id,)).fetchone()[0] == "stopped"
        assert c.execute("SELECT state FROM work_controls").fetchone()[0] == "completed"
