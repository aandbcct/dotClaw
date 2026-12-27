"""通过真实检查仓储与运行协调器核对两类判断的恢复边界。"""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from dotclaw.assistant.followup_coordinator import FollowupCoordinator
from dotclaw.assistant.followup_prompt import parse_followup_decision
from dotclaw.assistant.followup_runner import RuntimeFollowupRunner, _snapshot_json
from dotclaw.awareness.reader import AwarenessReader, SourceReadError
from dotclaw.awareness.review_input import AwarenessCheck
from dotclaw.awareness.review_store import ReviewStore
from dotclaw.context.defaults import build_context_provider
from dotclaw.context.ports import ContextDependencies
from dotclaw.personal_tasks.attention_repository import stamp
from dotclaw.personal_tasks.followup_models import (
    FollowupCheck, FollowupCheckContextV3, FollowupCheckpointInput, FollowupCheckState, FollowupNodeKind, FollowupSetInput, FollowupSkip,
    FollowupSource, FollowupSourceKind,
)
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.runtime.adapters import ApprovalRepositoryAdapter, CheckpointRepositoryAdapter, RunRepositoryAdapter
from dotclaw.runtime.application.approval_service import ApprovalService
from dotclaw.runtime.application.cancellation_service import CancellationService
from dotclaw.runtime.application.engine import RuntimeEngine
from dotclaw.runtime.application.tool_recovery import ToolRecoveryService
from dotclaw.runtime.application.dto import InputSnapshot, RunMessage
from dotclaw.runtime.application.run_change_notifier import RunChangeNotifier
from dotclaw.runtime.application.run_coordinator import RunCoordinator
from dotclaw.runtime.domain.facts import MessageRole, RunMessageKind
from dotclaw.runtime.domain.scope import ExecutionBinding
from tests.assistant.test_followup_runtime import _SessionModelPolicy
from tests.runtime_v2.test_e4_runtime_safety import NoTool, ScriptedCompactor, ScriptedCounter


DUE = datetime(2030, 1, 2, 10, tzinfo=UTC)
ZONE = ZoneInfo("UTC")


async def _seed(path, *, task):
    db = SqlitePersonalTaskRepository(path, ZONE)
    await db.initialize(new_standalone=True)
    reader = Mock(spec=AwarenessReader)
    reader.actor_for.return_value = "personal"
    reader.describe.return_value = SimpleNamespace(scope_key="scope", definition_hash="def", grant_fingerprint="fp")
    collector = AsyncMock()
    store = ReviewStore(path, reader, collector)
    now = DUE - timedelta(minutes=1)
    service = FollowupService(SqliteFollowupRepository(path, review_store=store), timezone=ZONE, clock=lambda: now)
    task_id = None
    if task:
        created = await PersonalTaskService(db, timezone=ZONE, clock=lambda: now).create(title="面试")
        task_id = created.task.id
        await service.set(FollowupSetInput(
            task_id=task_id, expected_task_version=created.task.version, expected_followup_version=None,
            agreement="到时告诉我面试结果", source_quote="十点告诉我",
            first_checkpoint=FollowupCheckpointInput(kind=FollowupNodeKind.USER_TIME, at=DUE,
                                                      purpose="汇报结果", explicit_time=True),
        ), FollowupSource(FollowupSourceKind.WEB_INPUT, now, request_id="user"), "set")
    with sqlite3.connect(path) as c:
        c.execute("""INSERT INTO awareness_sources(id,owner,grant_id,scope_key,config_json,definition_hash,
            status,interval,last_success,grant_fingerprint)
            VALUES('s','personal','g','scope','{}','def','active',600,?,'fp')""", (stamp(DUE),))
        c.execute("""INSERT INTO awareness_collections(id,source_id,source_version,trigger,due,started,finished,state)
            VALUES('batch','s',1,'scheduled',?,?,?,'completed')""", (stamp(DUE),) * 3)
        c.execute("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,observed_at,
            selected_fields,status) VALUES('event-id','s','batch','1','1',?,?,?)""",
            (stamp(DUE), json.dumps({"title": "面试通过"}), "applied" if task else "pending"))
        if task:
            c.execute("""UPDATE attentions SET latest_basis='event-id',progress_summary='面试通过',
                version=version+1 WHERE task_id=?""", (task_id,))
            c.execute("INSERT INTO attention_sources VALUES(?,'s')", (f"task:{task_id}",))
    return store, service, task_id, reader, collector


def _report(check):
    return dict(action="contact", reason="约定时间已到", evidence_refs=["event-id"], message="面试通过。",
                node_results=[dict(node_id=check.input.due_checkpoints[0].id, outcome="contact", reason="按时汇报")],
                next_plan=None, waiting_reason="等待下一次委托")


@pytest.mark.asyncio
@pytest.mark.parametrize("task", [True, False])
async def test_recover_bound_review_without_second_model_or_projection(tmp_path, task):
    path = tmp_path / "assistant.sqlite3"
    store, service, task_id, _, _ = await _seed(path, task=task)
    if task:
        assert task_id is not None
        check = await service.prepare_check(task_id, DUE)
        assert isinstance(check, FollowupCheck) and isinstance(check.input, FollowupCheckContextV3)
        assert check.input.schema_version == 3
        decision = _report(check)
        assert "event-id" in json.loads(_snapshot_json(check.input))["allowed_evidence_refs"]
        for patch in ({"evidence_refs": []}, {"evidence_refs": ["event-id", "fake"]}, {"message": "通过了吗？"}):
            with pytest.raises(ValueError):
                parse_followup_decision(json.dumps(decision | patch), check.input)
    else:
        check = await store.prepare_next(DUE)
        assert isinstance(check, AwarenessCheck) and check.event_id == "event-id"
        decision = dict(schema="awareness_v1", summary="面试通过", evidence=["e1"],
                        relation=dict(kind="new", prior=None), changes=[], contact=None, suggestion=None)
    llm = AsyncMock()
    llm.complete.return_value = RunMessage("final", 1, RunMessageKind.LLM_RESPONSE,
                                           MessageRole.ASSISTANT, json.dumps(decision))
    # 恢复依赖真实落盘运行和检查点，此处按生产运行端口装配。
    root = tmp_path / "runtime"
    runs = RunRepositoryAdapter(root)
    checkpoints = CheckpointRepositoryAdapter(root)
    approvals = ApprovalService(ApprovalRepositoryAdapter(root))
    engine = RuntimeEngine(
        runs, checkpoints, build_context_provider(ContextDependencies()), llm, NoTool(), _SessionModelPolicy(),
        approvals, CancellationService(), token_counter=ScriptedCounter(0), history_compactor=ScriptedCompactor(),
        tool_recovery=ToolRecoveryService(runs, checkpoints, approvals),
    )
    runtime = RunCoordinator(engine, run_change_notifier=RunChangeNotifier())
    disabled = AsyncMock(spec=FollowupService)
    enabled_service = service if task else disabled
    runner = RuntimeFollowupRunner(runtime, enabled_service, "test-model", review_store=store, clock=lambda: DUE)
    assert check.input is not None and check.run_id is not None
    request = await runner._prepare_and_bind(check.input, check.run_id)
    assert request is not None and request.run_id == check.run_id
    if not task:
        instructions = request.profile.system_instructions
        assert "独立判断新事件对用户的影响" in instructions and "targets=[]" in instructions
        assert "仅有日期或倒计时不足以证明重要" in instructions
        assert "只有 contact.message 会送达用户" in instructions
    assert request.input_snapshot == InputSnapshot((), 0)
    assert request.execution_binding == ExecutionBinding(None, None, (), (), False)
    assert request.projection_session_id is None
    assert request.profile.max_iterations == 1 and not request.profile.allow_model_fallback
    # 分别模拟请求已绑定但尚未开始，以及运行已成功、业务尚未提交。
    result = await runner.run(check.input, check.run_id)
    assert result.status.value == "completed"
    coordinator = FollowupCoordinator(enabled_service, runner, review_store=store, task_enabled=task, clock=lambda: DUE)
    await coordinator.start()
    while coordinator._driver_task is not None:
        await coordinator._driver_task
    await coordinator.stop()
    llm.complete.assert_awaited_once()
    assert llm.complete.await_args.args[0].tools == ()
    saved = await (service if task else store).load_check(check.id)
    assert saved.state.value == "applied" and saved.request == request.to_dict()
    if not task:
        disabled.list_recoverable.assert_not_awaited()
        disabled.discover_observations.assert_not_awaited()
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT count(*) FROM notifications").fetchone()[0] == int(task)
        assert c.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
        if task:
            assert isinstance(check, FollowupCheck) and check.task_id == task_id
            meta = json.loads(c.execute("SELECT contact_meta_json FROM followup_checks WHERE id=?", (check.id,)).fetchone()[0])
            assert meta["purpose"] == "report" and meta["evidence_refs"] == ["event-id"]
            assert meta["promised_at"] == stamp(DUE)
            assert meta["targets"] == [{"attention_id": f"task:{task_id}", "version": check.followup_version + 1}]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["pending", "revoke", "version"])
async def test_changed_evidence_blocks_late_task_report(tmp_path, change):
    path = tmp_path / "assistant.sqlite3"
    store, service, task_id, reader, collector = await _seed(path, task=True)
    assert task_id is not None
    with sqlite3.connect(path) as c:
        c.execute("UPDATE awareness_sources SET last_success=NULL")
    waiting = await service.prepare_check(task_id, DUE)
    assert isinstance(waiting, FollowupSkip) and waiting.reason == "awaiting_evidence"
    collector.ensure_coverage.assert_awaited_once_with(("s",), DUE)
    with sqlite3.connect(path) as c:
        c.execute("UPDATE awareness_sources SET last_success=?", (stamp(DUE),))
    check = await service.prepare_check(task_id, DUE)
    assert isinstance(check, FollowupCheck) and isinstance(check.input, FollowupCheckContextV3)
    assert check.run_id is not None and check.task_id == task_id
    runner = RuntimeFollowupRunner(AsyncMock(), service, "model", review_store=store, clock=lambda: DUE)
    assert await runner._prepare_and_bind(check.input, check.run_id) is not None
    await service.mark_run_completed(check.id, check.attempt, DUE)
    decision = parse_followup_decision(json.dumps(_report(check)), check.input)
    with sqlite3.connect(path) as c:
        if change == "pending":
            c.execute("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,observed_at,
                selected_fields,status) VALUES('new','s','batch','1','2',?,'{}','pending')""", (stamp(DUE),))
        elif change == "version":
            c.execute("UPDATE awareness_sources SET version=version+1")
        else:
            reader.describe.side_effect = SourceReadError("grant_unavailable")
    later = DUE + timedelta(minutes=1)
    applied = await service.apply_check(check.id, decision, later)
    assert applied.check.state.value == "stale" and applied.notification_id is None
    new = await service.prepare_check(task_id, later)
    if change == "pending":
        assert isinstance(new, FollowupSkip) and new.reason == "awaiting_evidence"
    else:
        assert isinstance(new, FollowupCheck) and isinstance(new.input, FollowupCheckContextV3)
        assert new.input.due_checkpoints[0].at == DUE
        assert new.input.due_checkpoints[0].id != check.input.due_checkpoints[0].id
        if change == "revoke":
            assert "面试通过" not in _snapshot_json(new.input) and "event-id" not in _snapshot_json(new.input)
            with pytest.raises(ValueError):
                parse_followup_decision(json.dumps(_report(new)), new.input)
            parse_followup_decision(json.dumps(_report(new) | dict(message="目前未核实。", evidence_refs=[])), new.input)


@pytest.mark.asyncio
async def test_corrupt_frozen_request_blocks_retry_before_runtime(tmp_path):
    path = tmp_path / "assistant.sqlite3"
    store, service, task_id, _, _ = await _seed(path, task=True)
    assert task_id is not None
    check = await service.prepare_check(task_id, DUE)
    assert isinstance(check, FollowupCheck) and isinstance(check.input, FollowupCheckContextV3)
    assert check.run_id is not None and check.task_id == task_id
    runtime = AsyncMock()
    runtime.get_run.return_value = None
    runner = RuntimeFollowupRunner(runtime, service, "model", review_store=store, clock=lambda: DUE)
    assert await runner._prepare_and_bind(check.input, check.run_id) is not None
    with sqlite3.connect(path) as c:
        c.execute("UPDATE followup_checks SET request_json=json_set(request_json,'$.lease_id','wrong')")
    coordinator = FollowupCoordinator(service, runner, review_store=store, clock=lambda: DUE)
    await coordinator._process(await service.load_check(check.id))
    saved = await service.load_check(check.id)
    assert saved.error_code == "binding_mismatch" and saved.retry_at is None
    assert not await service.list_due(now=DUE + timedelta(hours=1))
    runtime.prepare_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_backlogs_alternate_and_blocked_task_yields_to_evidence():
    service = AsyncMock(spec=FollowupService)
    service.list_recoverable.return_value = ()
    service.list_due.return_value = ("task",)
    service.prepare_check.return_value = "task"
    reviews = AsyncMock(spec=ReviewStore)
    reviews.list_recoverable.return_value = ()
    reviews.prepare_next.return_value = "event"
    coordinator = FollowupCoordinator(service, AsyncMock(), review_store=reviews, clock=lambda: DUE)
    coordinator._process = AsyncMock()
    for _ in range(5):
        await coordinator._run_cycle()
    assert [args.args[0] for args in coordinator._process.await_args_list] == [
        "event", "task", "event", "task", "event",
    ]
    # 事务优先时如发现相关待判证据，不得抢先询问或空转。
    service.prepare_check.return_value = FollowupSkip("awaiting_evidence", DUE)
    await coordinator._run_cycle()
    coordinator._process.assert_awaited_with("event")
    assert service.prepare_check.await_count == 3
    service.prepare_check.return_value = "task"
    reviews.prepare_next.return_value = None
    for _ in range(2):
        await coordinator._run_cycle()
    assert [args.args[0] for args in coordinator._process.await_args_list[-2:]] == ["task", "task"]


@pytest.mark.asyncio
async def test_recovery_precedes_alternation_and_new_task():
    service = AsyncMock(spec=FollowupService)
    service.list_recoverable.return_value = ()
    service.list_due.return_value = ("task",)
    service.prepare_check.return_value = "task"
    reviews = AsyncMock(spec=ReviewStore)
    bound = SimpleNamespace(state=FollowupCheckState.RUNNING)
    reviews.list_recoverable.side_effect = [(bound,), (bound,), ()]
    reviews.prepare_next.side_effect = ["fresh", bound]
    coordinator = FollowupCoordinator(service, AsyncMock(), review_store=reviews, clock=lambda: DUE)
    coordinator._process = AsyncMock()
    await coordinator.start()
    while coordinator._driver_task is not None:
        await coordinator._driver_task
    assert [args.args[0] for args in coordinator._process.await_args_list] == [bound, "fresh"]
    await coordinator._run_cycle()
    coordinator._process.assert_awaited_with(bound)
    service.prepare_check.assert_not_awaited()
    await coordinator._run_cycle()
    coordinator._process.assert_awaited_with("task")
    await coordinator.stop()
