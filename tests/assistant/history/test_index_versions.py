"""整理提交后的向量接续与关闭边界；未运行。"""

import pytest

from .organizer_support import organizer_case, unassigned


@pytest.mark.asyncio
async def test_ticks_recover_indexes_without_running_another_organizer_model(history, ended):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    case.runtime.finish(batch.run_id, unassigned(batch))
    await case.organizer.tick()
    await case.organizer.tick()
    assert len(case.runtime.scheduled) == 1
    assert case.service.index_pending.await_count == 3


@pytest.mark.asyncio
async def test_shutdown_retains_or_reconciles_registered_batch_and_stops_selection(history, ended):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    case.organizer.stop_accepting()
    case.runtime.finish(batch.run_id, unassigned(batch))
    await case.organizer.shutdown()
    assert (await history.get_batch("personal", batch.id)).state == "committed"
    await case.organizer.tick()
    assert len(case.runtime.scheduled) == 1
