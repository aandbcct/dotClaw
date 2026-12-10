"""固定时钟与协调登记门槛；未运行，不用sleep猜测进度。"""

import asyncio
from datetime import UTC, datetime

import pytest

from .organizer_support import organizer_case, unassigned


@pytest.mark.asyncio
async def test_empty_backlog_and_failed_sources_make_no_model_call(history, ended):
    case = organizer_case(history)
    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_history_fragments SET process_state='failed'")
    await case.organizer.tick()
    assert not case.runtime.prepared and not case.runtime.scheduled
    assert not await history.list_batches("personal")


@pytest.mark.asyncio
async def test_idle_trigger_has_exact_sixty_second_boundary(history, ended):
    case = organizer_case(history)
    case.clock.now = datetime(2026, 12, 8, 1, 1, 59, tzinfo=UTC)
    await case.organizer.tick()
    assert not case.runtime.scheduled
    case.clock.now = datetime(2026, 12, 8, 1, 2, tzinfo=UTC)
    await case.organizer.tick()
    assert len(case.runtime.scheduled) == 1


@pytest.mark.asyncio
async def test_two_concurrent_ticks_register_one_batch_and_one_runtime_driver(history, ended):
    case = organizer_case(history)
    await asyncio.gather(case.organizer.tick(), case.organizer.tick())
    assert len(case.runtime.scheduled) == 1
    assert len(await history.list_batches("personal")) == 1


@pytest.mark.asyncio
async def test_front_busy_prevents_new_batch_but_existing_result_can_commit(history, ended, make_turn):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    current, episode = make_turn(episode_id=ended.episode_id, accepted_at="2026-12-08T01:03:00Z")
    await history.accept_turn(current, episode)
    case.runtime.finish(batch.run_id, unassigned(batch))
    await case.organizer.tick()
    assert (await history.get_batch("personal", batch.id)).state == "committed"
    assert len(case.runtime.scheduled) == 1


@pytest.mark.asyncio
async def test_shared_admission_lock_rechecks_front_before_registering_model(history, ended, make_turn):
    case = organizer_case(history)
    guard = asyncio.Lock()
    case.organizer._admission_lock = guard
    prepared = asyncio.Event()
    original = case.runtime.prepare_run
    async def prepare(request):
        result = await original(request)
        prepared.set()
        return result
    case.runtime.prepare_run = prepare
    async with guard:
        task = asyncio.create_task(case.organizer.tick())
        await prepared.wait()
        current, episode = make_turn(episode_id=ended.episode_id, accepted_at="2026-12-08T01:03:00Z")
        await history.accept_turn(current, episode)
        assert not case.runtime.scheduled
    await task
    batch = (await history.list_batches("personal"))[0]
    assert batch.state == "prepared" and batch.attempt_started_at is None
    assert not case.runtime.scheduled


@pytest.mark.asyncio
async def test_backfill_finds_older_unassigned_source_beyond_two_turn_overlap(history, make_turn):
    early, episode = make_turn(content="阳台种菜薄荷光照")
    await history.accept_turn(early, episode)
    await history.project_result("personal", early.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:01:00Z", work_refs=[])
    await history.index_turn("personal", early.id)
    for minute in range(2, 5):
        turn, _ = make_turn(episode_id=episode.id, content="季度报告的其他讨论", accepted_at=f"2026-12-08T01:0{minute}:00Z")
        await history.accept_turn(turn, episode)
        await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at=f"2026-12-08T01:0{minute}:01Z", work_refs=[])
        await history.index_turn("personal", turn.id)
    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_history_fragments SET process_state='processed'")
    current, _ = make_turn(episode_id=episode.id, content="现在规划阳台种菜薄荷光照，先讨论两盆薄荷。", accepted_at="2026-12-08T01:05:00Z")
    await history.accept_turn(current, episode)
    await history.project_result("personal", current.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:05:01Z", work_refs=[])
    await history.index_turn("personal", current.id)
    case = organizer_case(history)
    case.clock.now = datetime(2026, 12, 8, 1, 7, tzinfo=UTC)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    assert early.id in {s.ref.turn_id for s in batch.frozen_input.backfill_sources}
    assert early.id not in {s.ref.turn_id for s in batch.frozen_input.overlap_sources}
    case.runtime.finish(batch.run_id, unassigned(batch))
    await case.organizer.tick()
    assert {f.process_state for f in await history.list_fragments("personal", turn_id=early.id)} == {"processed"}


@pytest.mark.asyncio
async def test_obsolete_batch_does_not_allow_a_second_live_model_driver(history, ended):
    case = organizer_case(history)
    await case.organizer.tick()
    old = (await history.list_batches("personal"))[0]
    with history.connection_scope(write=True) as connection:
        case.organizer._repository._obsolete(connection, old, "2026-12-08T01:03:01Z")
    await case.organizer.tick()
    assert case.runtime.scheduled == [old.run_id]
    case.runtime.finish(old.run_id, unassigned(old))
    await case.organizer.tick()
    assert len(case.runtime.scheduled) == 2


@pytest.mark.asyncio
async def test_batch_obsoleted_during_prepare_is_not_registered(history, ended):
    case = organizer_case(history)
    prepare = case.runtime.prepare_run
    async def invalidate(request):
        result = await prepare(request)
        batch = (await history.list_batches("personal", states=("prepared",)))[0]
        with history.connection_scope(write=True) as connection:
            history._obsolete(connection, batch, "2026-12-08T01:03:00Z")
        return result
    case.runtime.prepare_run = invalidate
    await case.organizer.tick()
    assert not case.runtime.scheduled
    assert (await history.list_batches("personal"))[0].state == "obsolete"
