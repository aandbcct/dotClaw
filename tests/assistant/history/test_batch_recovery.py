"""原尝试补准备/补提交与新模型尝试边界；未运行。"""

from dataclasses import replace
import sqlite3
from unittest.mock import AsyncMock

import pytest

from dotclaw.runtime.domain.state import RunOutcome
from .organizer_support import organizer_case, unassigned


@pytest.mark.asyncio
async def test_failed_run_with_utc_offset_can_recover_without_retry(history, ended):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    case.runtime.finish(batch.run_id, None, outcome=RunOutcome.FAILED)
    case.runtime.runs[batch.run_id] = replace(
        case.runtime.runs[batch.run_id], ended_at="2026-12-08T01:04:00.180390+00:00"
    )
    await case.organizer.recover()
    failed = await history.get_batch("personal", batch.id)
    assert failed.error_code == "model_failed"
    assert failed.finished_at == "2026-12-08T01:04:00.180390Z"
    assert case.runtime.scheduled == [batch.run_id]


@pytest.mark.asyncio
async def test_commit_failure_retry_reuses_successful_model_run(history, ended, monkeypatch):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    case.runtime.finish(batch.run_id, unassigned(batch))
    original = history.commit_batch
    monkeypatch.setattr(history, "commit_batch", AsyncMock(side_effect=sqlite3.OperationalError("提交故障")))
    await case.organizer.tick()
    failed = await history.get_batch("personal", batch.id)
    assert failed.failure_stage == "commit" and failed.result is not None
    monkeypatch.setattr(history, "commit_batch", original)
    await case.organizer.retry(batch.id)
    saved = await history.get_batch("personal", batch.id)
    assert saved.state == "committed" and saved.run_id == batch.run_id and saved.attempt == 1
    assert len(case.runtime.scheduled) == 1


@pytest.mark.asyncio
async def test_partial_prepare_failure_blocks_only_organizer_and_retries_same_id(history, ended):
    case = organizer_case(history)
    case.runtime.partial_prepare_error = True
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    assert batch.failure_stage == "prepare"
    await case.organizer.tick()
    status = await case.organizer.status()
    assert status["blocked_batch_id"] == batch.id and not case.runtime.abandoned
    assert not case.runtime.scheduled
    case.runtime.partial_prepare_error = False
    await case.organizer.retry(batch.id)
    saved = await history.get_batch("personal", batch.id)
    assert saved.run_id == batch.run_id and saved.attempt == 1
    assert case.runtime.scheduled == [batch.run_id]


@pytest.mark.asyncio
async def test_started_interruption_is_abandoned_before_new_attempt(history, ended):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    case.runtime.driving.clear()
    await case.organizer.recover()
    failed = await history.get_batch("personal", batch.id)
    assert failed.error_code == "interrupted" and case.runtime.abandoned == [batch.run_id]
    assert "原文已保留" in failed.error_message and batch.run_id in failed.error_message
    await case.organizer.retry(batch.id)
    retried = await history.get_batch("personal", batch.id)
    assert retried.attempt == 2 and retried.run_id != batch.run_id
    assert retried.attempts[0].run_id == batch.run_id and retried.attempts[0].started_at is not None


@pytest.mark.asyncio
async def test_persisted_success_commit_is_recovered_without_model_restart(history, ended):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    case.runtime.finish(batch.run_id, unassigned(batch))
    case.runtime.pending_success.add(batch.run_id)
    await case.organizer.recover()
    assert case.runtime.recovered == [batch.run_id]
    assert (await history.get_batch("personal", batch.id)).state == "committed"
    assert len(case.runtime.scheduled) == 1


@pytest.mark.asyncio
async def test_validation_failure_explicit_retry_creates_new_attempt(history, ended):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    case.runtime.finish(batch.run_id, "invalid json")
    await case.organizer.tick()
    await case.organizer.retry(batch.id)
    retried = await history.get_batch("personal", batch.id)
    assert retried.attempt == 2 and retried.run_id != batch.run_id
    assert len(case.runtime.scheduled) == 2 and retried.attempts[0].failure_stage == "validation"


@pytest.mark.asyncio
async def test_prepare_failure_without_run_does_not_block_other_new_records(history, ended, make_turn):
    from datetime import UTC, datetime
    case = organizer_case(history)
    case.runtime.prepare_error = True
    await case.organizer.tick()
    failed = (await history.list_batches("personal"))[0]
    assert failed.state == "failed" and not case.runtime.runs
    case.runtime.prepare_error = False
    turn, episode = make_turn(episode_id=ended.episode_id, content="另一个独立的新话题", accepted_at="2026-12-08T01:04:00Z")
    await history.accept_turn(turn, episode)
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:04:01Z", work_refs=[])
    case.clock.now = datetime(2026, 12, 8, 1, 6, tzinfo=UTC)
    await case.organizer.tick()
    assert len(case.runtime.scheduled) == 1
    assert (await history.get_batch("personal", failed.id)).state == "failed"


@pytest.mark.asyncio
async def test_obsolete_partial_prepare_retry_only_repairs_and_abandons_without_model(history, ended):
    case = organizer_case(history)
    case.runtime.partial_prepare_error = True
    await case.organizer.tick()
    failed = (await history.list_batches("personal"))[0]
    with history.connection_scope(write=True) as connection:
        history._obsolete(connection, failed, "2026-12-08T01:03:01Z")
    status = await case.organizer.status()
    assert status["blocked_batch_id"] == failed.id
    await case.organizer.tick()
    assert not case.runtime.abandoned and not case.runtime.scheduled
    case.runtime.partial_prepare_error = False
    await case.organizer.retry(failed.id)
    saved = await history.get_batch("personal", failed.id)
    assert saved.state == "obsolete" and saved.run_id == failed.run_id and saved.attempt == 1
    assert "Created落盘后故障" in saved.error_message
    assert case.runtime.abandoned == [failed.run_id] and not case.runtime.scheduled
