"""G14、G15、G17：真实提醒、发生记录与事务同库联动。"""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from dotclaw.personal_tasks.models import PersonalTaskKind, PersonalTaskStatus, TaskDeadline, TaskPlanning
from dotclaw.personal_tasks.notification_service import NotificationService
from dotclaw.personal_tasks.repository import InvalidReminderInput
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


NOW = datetime(2030, 1, 1, 9, tzinfo=UTC)
ZONE = ZoneInfo("UTC")


def instant(hour, minute=0):
    return TaskDeadline("datetime", NOW.replace(hour=hour, minute=minute))


def planning(kind, start):
    if kind == "event":
        return TaskPlanning(PersonalTaskKind.EVENT, event_time=start)
    return TaskPlanning(scheduled_time=start)


@pytest.fixture
async def calendar(tmp_path):
    repository = SqlitePersonalTaskRepository(tmp_path / "calendar.sqlite3", ZONE)
    await repository.initialize(new_standalone=True)
    return repository, PersonalTaskService(repository, timezone=ZONE, clock=lambda: NOW)


@pytest.mark.parametrize("kind,rule", [("event", "before_event"), ("task", "before_scheduled")])
@pytest.mark.parametrize("recovery", [True, False])
async def test_once_even_if_restarted_or_moved_after_scan(calendar, kind, rule, recovery):
    repo, service = calendar
    view = await service.create(title="电话", planning=planning(kind, instant(14)),
                                reminders=({"kind": rule, "offset_minutes": 30},))
    at = instant(13, 30).value
    await repo.process_due(now=at - timedelta(seconds=10), timezone=ZONE, startup=False)
    await repo.process_due(now=at, timezone=ZONE, startup=recovery)
    await repo.process_due(now=at, timezone=ZONE, startup=True)
    await service.update(view.task.id, title="电话", description="", deadline=None, expected_version=1,
                         planning=planning(kind, instant(16)))
    await repo.initialize()
    _, (reminder,) = await service.get_detail(view.task.id)
    assert reminder.status.value == ("missed" if recovery else "fired")
    assert reminder.next_fire_at is None
    with closing(repo._connect()) as db:
        assert [row[0] for row in db.execute("SELECT outcome FROM reminder_occurrences")] == [reminder.status.value]
        assert [row[0] for row in db.execute("SELECT kind FROM notifications")] == ["recovery_summary" if recovery else "reminder"]


@pytest.mark.parametrize("kind,rule,prefix", [("event", "before_event", "event"), ("task", "before_scheduled", "scheduled")])
async def test_relative_only_tracks_matching_start(calendar, kind, rule, prefix):
    repo, service = calendar
    view = await service.create(title="电话", planning=planning(kind, instant(14)), deadline=instant(21),
                                reminders=({"kind": rule, "offset_minutes": 30},
                                           {"kind": "before_deadline", "offset_minutes": 10},
                                           {"kind": "at", "at": instant(18).value.isoformat()}))
    task_id = view.task.id
    for start, action, reason, fire in [
        (instant(16), "rescheduled", None, instant(15, 30).value),
        (instant(9, 15), "paused", f"{prefix}_moved_past", None),
        (instant(17), "rescheduled", None, instant(16, 30).value),
        (None, "cancelled", f"{prefix}_time_removed_or_changed_kind", None),
    ]:
        view = await service.update(task_id, title="电话", description="", deadline=instant(21),
                                    expected_version=view.task.version, planning=planning(kind, start))
        (change,) = view.reminder_changes
        assert (change.action, change.reason, change.next_fire_at, change.version) == (
            action, reason, fire, view.task.version)
        if start == instant(16):
            await repo.process_due(now=instant(13, 30).value, timezone=ZONE, startup=False)
            with closing(repo._connect()) as db:
                assert db.execute("SELECT count(*) FROM reminder_occurrences").fetchone()[0] == 0
    assert [r.version for r in await repo.list_reminders(task_id) if r.rule["kind"] != rule] == [1, 1]
    await service.change_status(task_id, expected_version=5, status=PersonalTaskStatus.CANCELLED)
    await service.change_status(task_id, expected_version=6, status=PersonalTaskStatus.PENDING)
    assert all(r.status.value == "cancelled" for r in await repo.list_reminders(task_id))


async def test_preparation_requires_exact_start(calendar):
    _, service = calendar
    with pytest.raises(InvalidReminderInput):
        await service.create(title="备课", planning=planning("task", TaskDeadline("date", NOW.date())),
                             reminders=({"kind": "before_scheduled", "offset_minutes": 1},))


@pytest.mark.parametrize("kind,rule", [("event", "before_event"), ("task", "before_scheduled")])
async def test_g15_g21_move_before_scan_and_failed_delivery_leave_one_real_occurrence(calendar, kind, rule):
    repo, service = calendar
    before = await service.create(title="电话", planning=planning(kind, instant(14)),
                                  reminders=({"kind": rule, "offset_minutes": 30},))
    await repo.process_due(now=instant(13, 29).value, timezone=ZONE, startup=False)
    task_id = before.task.id
    await service.update(task_id, title="电话", description="", deadline=None, expected_version=1,
                         planning=planning(kind, instant(16)))
    await repo.process_due(now=instant(13, 30).value, timezone=ZONE, startup=False)
    with closing(repo._connect()) as db:
        assert db.execute("SELECT count(*) FROM reminder_occurrences").fetchone()[0] == 0
    now = instant(15, 30).value
    await repo.process_due(now=now - timedelta(seconds=10), timezone=ZONE, startup=False)
    await repo.process_due(now=now, timezone=ZONE, startup=False)
    notifications = NotificationService(repo, clock=lambda: now)
    notification, = (await notifications.list()).items
    claim = await notifications.claim_delivery(notification.id, channel="browser")
    failed = await notifications.report_delivery(notification.id, claim_id=claim.claim_id,
                                                  status="failed", error="隔离渠道拒收")
    assert failed.status == "failed" and failed.error == "隔离渠道拒收"
    await repo.initialize()
    await repo.process_due(now=now, timezone=ZONE, startup=True)
    assert (await notifications.get(notification.id)).deliveries == (failed,)
    task, (reminder,) = await repo.get_detail(task_id)
    assert task.version == 2 and task.planning.start == instant(16)
    assert reminder.status.value == "fired" and reminder.next_fire_at is None
    with closing(repo._connect()) as db:
        assert db.execute("SELECT count(*) FROM reminder_occurrences").fetchone()[0] == 1
