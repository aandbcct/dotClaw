"""空闲时间按真实结束事实分段。"""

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


@pytest.mark.asyncio
async def test_midnight_and_notification_read_do_not_split_active_episode(history):
    """本地日期越界与读取通知都不代替真实空闲三十分钟边界。"""
    case = entry_case(history)
    case.clock.now = datetime.fromisoformat("2026-12-08T15:59:00+00:00")
    first = await case.entry.accept("零点前讨论", "before-midnight")
    case.runtime.finish(first.run_id, ended_at="2026-12-08T15:59:30+00:00")
    await case.entry.reconcile(first.run_id)
    case.clock.now = datetime.fromisoformat("2026-12-08T16:01:00+00:00")
    await case.notifications.get(7)
    await case.entry.tick()
    second = await case.entry.accept("零点后继续", "after-midnight")
    assert second.episode_id == first.episode_id
    assert (await history.get_state()).current_episode_id == first.episode_id
