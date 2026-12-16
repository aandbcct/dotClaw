"""主动关注协调器运行时行为回归。"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from dotclaw.assistant.followup_coordinator import FollowupCoordinator
from dotclaw.assistant.followup_ports import FollowupRunResult, FollowupRunStatus
from dotclaw.assistant.service import ASSISTANT_AGENT_ID, ASSISTANT_ID
from dotclaw.personal_tasks.followup_models import FollowupCheckState, InvalidFollowupDecision


@pytest.mark.asyncio
async def test_discovery_follows_startup_recovery_and_is_monotonic_throttled():
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    events = []
    recovery_reads = 0
    check = SimpleNamespace(
        id="check-1",
        task_id="task-1",
        state=FollowupCheckState.PENDING,
        retry_at=None,
        attempt=1,
        input=SimpleNamespace(),
        run_id="followup-check-1-1",
    )

    class Service:
        async def list_recoverable(self):
            nonlocal recovery_reads
            recovery_reads += 1
            return (check,) if recovery_reads == 1 else ()

        async def discover_observations(self, *, now, limit):
            events.append(("discover", limit))
            return ()

        async def list_due(self, *, now, limit):
            return ()

    class Runner:
        async def run(self, context, run_id):
            events.append(("recover", run_id))
            return FollowupRunResult(
                FollowupRunStatus.BUSY,
                "check-1",
                ASSISTANT_ID,
                ASSISTANT_AGENT_ID,
            )

    ticks = iter((0.0, 0.0, 59.0, 60.0, 61.0))
    coordinator = FollowupCoordinator(
        Service(), Runner(), clock=lambda: now, monotonic_clock=lambda: next(ticks)
    )
    await coordinator.start()
    while coordinator._driver_task is not None:
        await coordinator._driver_task
    assert events == [("recover", "followup-check-1-1"), ("discover", 20)]

    await coordinator.wake()
    while coordinator._driver_task is not None:
        await coordinator._driver_task
    assert [event[0] for event in events].count("discover") == 1

    await coordinator.wake()
    while coordinator._driver_task is not None:
        await coordinator._driver_task
    assert [event[0] for event in events].count("discover") == 2

    await coordinator.wake()
    while coordinator._driver_task is not None:
        await coordinator._driver_task
    assert [event[0] for event in events].count("discover") == 2
    await coordinator.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_code"),
    ((InvalidFollowupDecision("拒绝决定"), "invalid_decision"), (RuntimeError("数据库故障"), "apply_failed")),
)
async def test_apply_failure_classifies_only_invalid_business_decisions(
    monkeypatch, error, expected_code
):
    import dotclaw.assistant.followup_coordinator as coordinator_module

    monkeypatch.setattr(
        coordinator_module, "parse_followup_decision", lambda text, context: object()
    )
    check = SimpleNamespace(
        id="check-1",
        input=SimpleNamespace(),
        run_id="followup-check-1-1",
        attempt=1,
        attempts=(),
    )
    failures = []

    class Service:
        async def load_check(self, check_id):
            return SimpleNamespace(attempts=(), state=FollowupCheckState.RUNNING, attempt=1)

        async def apply_check(self, check_id, decision, now):
            raise error

        async def fail_check(self, check_id, code, message, now):
            failures.append(code)

    class Runner:
        async def run(self, context, run_id):
            return FollowupRunResult(
                FollowupRunStatus.COMPLETED,
                "check-1",
                ASSISTANT_ID,
                ASSISTANT_AGENT_ID,
                run_id,
                "{}",
            )

    coordinator = FollowupCoordinator(Service(), Runner())
    await coordinator._process(check)
    assert failures == [expected_code]
