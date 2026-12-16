"""用真实创建、判断、执行与关联仓储核对整项和单轮边界。"""

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from dotclaw.assistant.history.work_refs import AssistantHistoryWorkRefs
from dotclaw.background.models import BackgroundConflict, BackgroundNotFound, SourceEntry, SourceRef
from dotclaw.background.schemas import CreateJobFields, CreateJobInput, LinkExecutionInput, LinkExecutionReceipt
from dotclaw.background.service import BackgroundService
from dotclaw.background.sqlite_repository import SqliteBackgroundRepository
from dotclaw.background.work_links import BackgroundAccessDenied
from dotclaw.channel.web.background_schemas import CreateJobRequest
from dotclaw.personal_tasks.attention_repository import create_watch
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.runtime.domain.tool_recovery import ToolOutcomeStatus
from dotclaw.tools.background_tools import register_background_tools
from dotclaw.tools.base import ToolErrorCode, ToolExecutionContext
from dotclaw.tools.registry import ToolRegistry
from tests.awareness.conftest import NOW, populate_jobs
from tests.awareness.test_decision import _decision, _ready
from tests.awareness.test_review_store import reviews as reviews


CREATE = dict(title="整理材料", objective="整理", instructions="核对材料", schedule={"kind": "immediate"})
ACTOR = "personal-assistant"


@pytest.fixture
async def work(reviews, tmp_path):
    db, _, _, store = reviews
    check = await store.prepare_next(NOW)
    decision = await _ready(store, check, _decision())
    await store.apply_check(check.id, decision, NOW, attempt=1)
    with db._connection_scope(write=True) as c:
        assert not c.execute("SELECT 1 FROM check_attentions WHERE check_id=?", (check.id,)).fetchone()
        ids = [create_watch(c, goal_key=f"message:x:{i}", goal=goal, end_condition="收到",
                            source_ids=["mail"], now=NOW, user=True)[0] for i, goal in enumerate(("结果", "材料"))]
    repo = SqliteBackgroundRepository(db)
    repo.bind_visibility(lambda c, actor, source: c.in_transaction and actor == ACTOR and source == "mail")
    service = BackgroundService(repo, workspace_root=tmp_path)
    registry = ToolRegistry()
    register_background_tools(registry, service)
    return db, repo, service, registry, ids, check.id


async def test_create_hash_and_job_level_links(work):
    db, repo, service, registry, ids, check_id = work
    source = SourceRef(SourceEntry.WORKBENCH, "session", "r", "old")
    original = await service.create_job(CreateJobInput(**CREATE), source, "r:old")
    empty = CreateJobInput(**CREATE, attention_ids=[], origin_check_id=None)
    assert await service.create_job(empty, source, "r:old") == original
    null_links = CreateJobInput.model_validate(CREATE | {"attention_ids": None, "origin_check_id": ""})
    assert await service.create_job(null_links, source, "r:old") == original
    with db._connection_scope() as c:
        old = c.execute("SELECT payload_hash FROM background_operations WHERE operation_key='r:old'").fetchone()[0]
        assert old == service._canonical_hash("create", None, None, CreateJobFields(**CREATE).model_dump(mode="json"))
        assert not c.execute("SELECT 1 FROM awareness_job_links").fetchone()
    with pytest.raises(ValidationError):
        CreateJobRequest(**CREATE, request_id="web", attention_ids=ids)
    tool = registry.get("builtin.background.jobs.create")
    context = ToolExecutionContext(agentrun_id="r", tool_call_id="create", agent_id=ACTOR,
                                   scope=RunScope(RunScopeKind.ASSISTANT, "personal", "foreground"))
    args = dict(**CREATE, attention_ids=ids + ids, origin_check_id=check_id)
    first = await tool.execute(args, context)
    receipt = json.loads(first.output)
    assert set(receipt) == {"id", "version", "lifecycle", "next_fire_at", "href"}
    assert (await tool.execute(args | {"attention_ids": ids[::-1]}, context)).output == first.output
    with db._connection_scope() as c:
        assert {tuple(r) for r in c.execute("SELECT * FROM awareness_job_links")} == {
            (receipt["id"], None, ids[0], None), (receipt["id"], None, ids[1], None),
            (receipt["id"], None, None, check_id)}
    standalone = CreateJobInput(**CREATE, origin_check_id=check_id)
    await service.create_job(standalone, SourceRef(SourceEntry.ASSISTANT, None, "r", "check"), "r:check", actor=ACTOR)
    repo.bind_visibility(lambda *_: False)
    assert (await tool.execute(args, context)).error_code == ToolErrorCode.POLICY_DENIED.value
    with pytest.raises(BackgroundAccessDenied):
        await service.create_job(standalone, SourceRef(SourceEntry.ASSISTANT, None, "r", "check"), "r:check", actor=ACTOR)


def _unchanged(db):
    with db._connection_scope() as c:
        return {table: [tuple(row) for row in c.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in ("background_jobs", "background_executions", "background_control_requests", "notifications")}


async def test_link_only_second_execution_and_replay_rechecks_permissions(work, tmp_path):
    db, repo, service, registry, ids, check_id = work
    job, other, (first, second) = await populate_jobs(db, tmp_path)
    before = _unchanged(db)
    args = dict(job_id=job, execution_id=second, attention_ids=ids + ids, origin_check_id=check_id)
    tool = registry.get("builtin.background.executions.link")
    context = ToolExecutionContext(agentrun_id="r", tool_call_id="link", agent_id=ACTOR,
                                   scope=RunScope(RunScopeKind.ASSISTANT, "personal", "foreground"))
    result = await tool.execute(args, context)
    assert json.loads(result.output) == args | {"attention_ids": sorted(ids), "added_count": 3}
    assert (await tool.execute(args | {"attention_ids": ids[::-1]}, context)).output == result.output
    command = LinkExecutionInput(**args)
    assert (await service.link_execution(command, "r:duplicate", actor=ACTOR)).added_count == 0
    for change, error in [({"execution_id": first}, BackgroundConflict), ({"job_id": other}, BackgroundConflict),
                          ({"origin_check_id": "batch"}, BackgroundNotFound), ({"execution_id": "missing"}, BackgroundNotFound)]:
        with pytest.raises(error):
            await service.link_execution(LinkExecutionInput(**(args | change)), "r:link", actor=ACTOR)
    with db._connection_scope() as c:
        assert {tuple(r) for r in c.execute("SELECT * FROM awareness_job_links")} == {
            (job, second, ids[0], None), (job, second, ids[1], None), (job, second, None, check_id)}
    assert _unchanged(db) == before
    repo.bind_visibility(lambda *_: False)
    assert (await tool.execute(args, context)).error_code == ToolErrorCode.POLICY_DENIED.value


async def test_final_insert_aborts_entire_operation(work, tmp_path):
    db, _, service, _, ids, check_id = work
    job, _, (_, second) = await populate_jobs(db, tmp_path)
    before = _unchanged(db)
    with db._connection_scope(write=True) as c:
        c.execute("""CREATE TRIGGER reject_check BEFORE INSERT ON awareness_job_links
            WHEN NEW.check_id IS NOT NULL BEGIN SELECT RAISE(ABORT, '拒绝最后一项'); END""")
    links = dict(attention_ids=ids, origin_check_id=check_id)
    with pytest.raises(sqlite3.IntegrityError, match="拒绝最后一项"):
        await service.create_job(CreateJobInput(**CREATE, **links), SourceRef(SourceEntry.ASSISTANT, None, "r", "create"),
                                 "r:create", actor=ACTOR)
    with pytest.raises(sqlite3.IntegrityError, match="拒绝最后一项"):
        await service.link_execution(LinkExecutionInput(job_id=job, execution_id=second, **links), "r:link", actor=ACTOR)
    assert _unchanged(db) == before
    with db._connection_scope() as c:
        assert not c.execute("SELECT 1 FROM awareness_job_links").fetchone()
        assert not c.execute("SELECT 1 FROM background_operations WHERE operation_key IN ('r:create','r:link')").fetchone()


async def test_tool_and_history_only_accept_real_execution_receipts(work, tmp_path):
    db, _, _, registry, _, check_id = work
    job, _, (_, second) = await populate_jobs(db, tmp_path)
    tool = registry.get("builtin.background.executions.link")
    context = ToolExecutionContext(agentrun_id="child", root_run_id="root", tool_call_id="link", agent_id="worker",
                                   scope=RunScope(RunScopeKind.BACKGROUND, job, second))
    args = dict(job_id=job, execution_id=second, origin_check_id=check_id)
    assert (await tool.execute(args, context)).error_code == ToolErrorCode.POLICY_DENIED.value
    context.scope = RunScope(RunScopeKind.SESSION, "session", "turn")
    assert (await tool.execute(args, context)).error_code == ToolErrorCode.POLICY_DENIED.value
    context.agent_id = ACTOR
    for change in ({"origin_check_id": None}, {"operation_key": "fake"}, {"actor": ACTOR}, {"approved": True}):
        assert (await tool.execute(args | change, context)).error_code == ToolErrorCode.INVALID_ARGUMENTS.value
    result = await tool.execute(args, context)
    body = json.loads(result.output)
    for invalid in ({"added_count": True}, {"added_count": 2}, {"added_count": -1}, {"unexpected": 1}):
        with pytest.raises(ValidationError):
            LinkExecutionReceipt.model_validate(body | invalid)
    record = SimpleNamespace(call=SimpleNamespace(name=tool.name, call_id="link"),
                             result=SimpleNamespace(status=ToolOutcomeStatus.COMPLETED, output=result.output))
    refs = AssistantHistoryWorkRefs(SimpleNamespace(list_run_results=AsyncMock(return_value=(None, []))),
        SimpleNamespace(load_tool_ledger=AsyncMock(return_value=SimpleNamespace(calls=[record]))),
        SqliteBackgroundRepository(db))
    turn = SimpleNamespace(assistant_id="personal", run_id="child", user_message_id="m", id="t")
    run = SimpleNamespace(run_id="child", input_message_id="m", scope=context.scope)
    (ref,) = await refs.extract(turn, run)
    assert (ref.kind, ref.entity_id, ref.relation) == ("background_execution", second, "updated")
    with db._connection_scope(write=True) as c:
        c.execute("""UPDATE background_operations SET response_json=json_set(response_json,'$.value.execution_id','wrong')
                     WHERE operation_key='child:link'""")
    assert (await tool.execute(args, context)).is_error
