"""空闲时间按真实结束事实分段；仅编写，未运行。"""

from datetime import datetime, timedelta
import pytest

from .entry_support import entry_case


@pytest.mark.asyncio
@pytest.mark.parametrize(("seconds", "same_episode"), [(1799, True), (1800, False)])
async def test_idle_boundary_uses_actual_finish(history, seconds, same_episode):
    case = entry_case(history)
    first = await case.entry.accept("第一轮", "one")
    await case.entry.drive(first.run_id)
    case.clock.now = datetime.fromisoformat(case.runtime.runs[first.run_id].ended_at.replace("Z", "+00:00")) + timedelta(seconds=seconds)
    second = await case.entry.accept("第二轮", "two")
    assert (first.episode_id == second.episode_id) is same_episode


@pytest.mark.asyncio
async def test_refresh_and_tick_do_not_renew_idle_time(history):
    case = entry_case(history)
    first = await case.entry.accept("第一轮", "one")
    await case.entry.drive(first.run_id)
    old = await history.get_episode("personal", first.episode_id)
    case.clock.now += timedelta(days=1)
    await case.entry.tick()
    current = await history.get_episode("personal", first.episode_id)
    assert current.last_finished_at == old.last_finished_at
