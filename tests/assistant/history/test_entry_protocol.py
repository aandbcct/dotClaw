"""阶段二接入幂等与事务契约。"""

import asyncio
import pytest

from dotclaw.assistant.entry_service import AssistantPrepareError
from dotclaw.assistant.history.repository import HistoryConflict
from .entry_support import entry_case


@pytest.mark.asyncio
async def test_duplicate_client_request_reuses_frozen_request(history):
    case = entry_case(history)
    first = await case.entry.accept("先讨论报告", "client-one")
    duplicate = await case.entry.accept("先讨论报告", "client-one")
    assert duplicate.duplicate and duplicate.run_id == first.run_id
    assert len(case.runtime.prepares) == 1
    assert case.reader.read.await_count == 1
    assert case.runtime.requests[first.run_id].projection_session_id is None
    with pytest.raises(HistoryConflict):
        await case.entry.accept("不同正文", "client-one")


@pytest.mark.asyncio
async def test_two_clients_only_one_input_accepted(history):
    case = entry_case(history)
    results = await asyncio.gather(case.entry.accept("一", "one"), case.entry.accept("二", "two"), return_exceptions=True)
    assert sum(isinstance(result, HistoryConflict) for result in results) == 1
    assert len(await history.list_turns("personal")) == 1


@pytest.mark.asyncio
async def test_prepare_error_needs_explicit_same_id_retry(history):
    case = entry_case(history)
    case.runtime.prepare_error = True
    with pytest.raises(AssistantPrepareError):
        await case.entry.accept("持久输入", "retry")
    turn = await history.find_turn("personal", client_request_id="retry")
    frozen = turn.frozen_request_json
    assert turn.phase == "preparing" and turn.error_code == "prepare_failed"
    await case.entry.recover()
    assert len(case.runtime.prepares) == 1
    case.runtime.prepare_error = False
    accepted = await case.entry.accept("持久输入", "retry")
    assert accepted.duplicate and accepted.run_id == turn.run_id
    assert case.runtime.prepares[0].to_dict() == case.runtime.prepares[1].to_dict()
    assert frozen is not None


@pytest.mark.asyncio
async def test_notification_snapshot_precedes_atomic_binding_and_duplicate(history):
    case = entry_case(history)
    calls = []
    def bind(connection, input_id, owner, notification_id, *, now):
        assert connection.in_transaction
        assert connection.execute("SELECT user_message_id FROM assistant_turns").fetchone()[0] == input_id
        calls.append((owner, notification_id))
    case.notifications.bind_input_link_in_connection = bind
    accepted = await case.entry.accept("通知回复", "notice", 7)
    assert case.reader.read.await_args.kwargs["reply_notification"] is case.notifications.get.return_value
    case.notifications.get.side_effect = AssertionError("重复请求不得重新校验通知")
    duplicate = await case.entry.accept("通知回复", "notice", 7)
    assert duplicate.run_id == accepted.run_id and calls == [("personal", 7)]


@pytest.mark.asyncio
async def test_binding_failure_rolls_back_episode_and_input(history):
    case = entry_case(history)
    def bind(*args, **kwargs):
        raise ValueError("通知已失效")
    case.notifications.bind_input_link_in_connection = bind
    with pytest.raises(ValueError, match="通知已失效"):
        await case.entry.accept("通知回复", "rollback", 7)
    assert await history.list_turns("personal") == []
    assert (await history.get_state()).current_episode_id is None


@pytest.mark.asyncio
async def test_recovery_retry_and_request_driver_share_one_real_runtime_execution(history, tmp_path):
    """真实文件运行仓储与协调器竞争补驱动时，只执行一次已接受用户输入。"""
    from dotclaw.runtime.application.run_change_notifier import RunChangeNotifier
    from dotclaw.runtime.application.run_coordinator import RunCoordinator
    from dotclaw.runtime.domain.events import RunEventType
    from tests.runtime_v2.test_runtime_engine import _engine, BlockedLLM

    case = entry_case(history)
    notifier = RunChangeNotifier()
    engine = _engine(tmp_path / "isolated-runs", run_change_notifier=notifier)
    model = BlockedLLM()
    engine._llm_port = model
    coordinator = RunCoordinator(engine, run_change_notifier=notifier)
    case.entry._coordinator = coordinator
    case.entry._runs = engine._run_repository
    accepted = await case.entry.accept("恢复与重试竞争", "race")
    jobs = [asyncio.create_task(case.entry.recover()),
            asyncio.create_task(case.entry.accept("恢复与重试竞争", "race")),
            asyncio.create_task(case.entry.drive(accepted.run_id))]
    try:
        await asyncio.wait_for(model.started.wait(), 3)
        events = await engine._run_repository.load_events(case.entry.foreground_scope, accepted.run_id)
        assert sum(event.event_type is RunEventType.LLM_STARTED for event in events) == 1
        model.release.set()
        results = await asyncio.wait_for(asyncio.gather(*jobs), 3)
        assert results[1].duplicate and results[1].run_id == accepted.run_id
        await asyncio.wait_for(coordinator.wait_terminal(accepted.run_id), 3)
        await case.entry.reconcile(accepted.run_id)
        assert len(await history.list_turns("personal")) == 1
        assert (await history.find_turn("personal", run_id=accepted.run_id)).phase == "ended"
        events = await engine._run_repository.load_events(case.entry.foreground_scope, accepted.run_id)
        assert sum(event.event_type is RunEventType.LLM_STARTED for event in events) == 1
        assert len(await engine._run_repository.list_runs()) == 1
    finally:
        model.release.set()
        await asyncio.gather(*jobs, return_exceptions=True)
        await coordinator.shutdown()
