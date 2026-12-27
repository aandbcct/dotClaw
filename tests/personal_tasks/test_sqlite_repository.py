import asyncio
import sqlite3
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from dotclaw.personal_tasks.models import PersonalTask, PersonalTaskStatus, TaskPlanning, TaskDeadline, PersonalTaskKind
from dotclaw.personal_tasks.repository import PersonalTaskStorageError, PersonalTaskVersionConflict
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.personal_tasks.reminder_models import Reminder, ReminderStatus
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.reminder_service import ReminderService


def task(version=1):
    now = datetime(2026, 11, 18, tzinfo=UTC)
    return PersonalTask("t1", "事务", "", PersonalTaskStatus.PENDING, None, now, now, None, version)


@pytest.mark.asyncio
async def test_reopen_persists_and_compare_and_swap_allows_one_writer(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    first = SqlitePersonalTaskRepository(path)
    second = SqlitePersonalTaskRepository(path)
    await first.initialize(new_standalone=True)
    await first.create(task())
    reopened = SqlitePersonalTaskRepository(path)
    await reopened.initialize()
    assert await reopened.get("t1") == task()
    left = task(2)
    right = PersonalTask("t1", "另一个标题", "", PersonalTaskStatus.PENDING, None,
        left.created_at, left.updated_at, None, 2)
    outcomes = await asyncio.gather(first.replace(left, expected_version=1), second.replace(right, expected_version=1), return_exceptions=True)
    assert sum(not isinstance(result, Exception) for result in outcomes) == 1
    assert sum(isinstance(result, PersonalTaskVersionConflict) for result in outcomes) == 1
    assert (await reopened.get("t1")).version == 2


@pytest.mark.asyncio
async def test_planning_json_survives_reopen_and_old_style_update(tmp_path):
    path = tmp_path / "planning.sqlite3"
    repository = SqlitePersonalTaskRepository(path)
    await repository.initialize(new_standalone=True)
    now = datetime(2030, 1, 1, tzinfo=UTC)
    event = PersonalTask("event", "事件", "", PersonalTaskStatus.PENDING, None, now, now, None, 1,
        TaskPlanning(PersonalTaskKind.EVENT, event_time=TaskDeadline("datetime", now.replace(day=3, hour=14)), time_text="下午两点"))
    await repository.create(event)
    prep = PersonalTask("prep", "准备", "", PersonalTaskStatus.PENDING, None, now, now, None, 1,
        TaskPlanning(scheduled_time=TaskDeadline("date", date(2030, 1, 2)), related_task_id="event"))
    await repository.create(prep)
    changed = PersonalTask("prep", "准备材料", "", prep.status, None, now, now, None, 2, prep.planning)
    await repository.replace(changed, expected_version=1)
    reopened = SqlitePersonalTaskRepository(path)
    await reopened.initialize()
    assert (await reopened.get("event")).planning == event.planning
    assert (await reopened.get("prep")).planning == prep.planning


@pytest.mark.asyncio
async def test_reply_notification_projection_reads_only_live_linked_notifications(tmp_path):
    path = tmp_path / "reply-links.sqlite3"
    repository = SqlitePersonalTaskRepository(path)
    await repository.initialize(new_standalone=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO notifications(kind,occurrence_id,followup_check_id,contact_keys_json,superseded_at,created_at,title,body) "
            "VALUES('followup',NULL,NULL,'[]',NULL,?,?,?)",
            ("2030-01-01T00:00:00Z", "跟进事务", "当前进度如何？"),
        )
        connection.execute(
            "INSERT INTO assistant_input_links(input_message_id,assistant_id,notification_id,created_at) VALUES(?,?,1,?)",
            ("input-1", "personal", "2030-01-01T00:00:01Z"),
        )
    assert await repository.list_reply_notifications("personal") == {
        "input-1": (1, "跟进事务", "当前进度如何？"),
    }
    with sqlite3.connect(path) as connection:
        connection.execute("DELETE FROM notifications WHERE id=1")
    assert await repository.list_reply_notifications("personal") == {}


@pytest.mark.asyncio
async def test_before_event_reminder_reschedules_pauses_and_cancels(tmp_path):
    path = tmp_path / "event-reminder.sqlite3"
    repository = SqlitePersonalTaskRepository(path)
    await repository.initialize(new_standalone=True)
    zone = ZoneInfo("UTC")
    now = datetime(2030, 1, 1, 12, tzinfo=UTC)
    tasks = PersonalTaskService(repository, timezone=zone, clock=lambda: now)
    reminders = ReminderService(repository, timezone=zone, clock=lambda: now)
    created = await tasks.create(title="面试", planning=TaskPlanning(PersonalTaskKind.EVENT,
        event_time=TaskDeadline("datetime", now.replace(hour=14))))
    reminder = await reminders.create(created.task.id, rule={"kind": "before_event", "offset_minutes": 30},
        expected_task_version=created.task.version)
    assert reminder.next_fire_at == now.replace(hour=13, minute=30)
    moved = await tasks.update(created.task.id, title="面试", description="", deadline=None,
        expected_version=created.task.version, planning=TaskPlanning(PersonalTaskKind.EVENT,
            event_time=TaskDeadline("datetime", now.replace(hour=16))))
    reminder = (await reminders.list(created.task.id))[0]
    assert moved.reminder_changes[0].action == "rescheduled"
    assert reminder.next_fire_at == now.replace(hour=15, minute=30)
    past = await tasks.update(created.task.id, title="面试", description="", deadline=None,
        expected_version=moved.task.version, planning=TaskPlanning(PersonalTaskKind.EVENT,
            event_time=TaskDeadline("datetime", now.replace(hour=12, minute=15))))
    assert past.reminder_changes[0].action == "paused"
    assert (await reminders.list(created.task.id))[0].status == ReminderStatus.PAUSED
    removed = await tasks.update(created.task.id, title="面试", description="", deadline=None,
        expected_version=past.task.version, planning=TaskPlanning(PersonalTaskKind.EVENT))
    assert removed.reminder_changes[0].action == "cancelled"
    assert (await reminders.list(created.task.id))[0].status == ReminderStatus.CANCELLED


def test_connect_maps_pragma_failure_and_closes_connection(tmp_path, monkeypatch):
    class Connection:
        closed = False
        row_factory = None

        def execute(self, statement):
            raise sqlite3.OperationalError("readonly")

        def close(self):
            self.closed = True

    connection = Connection()
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: connection)
    repository = SqlitePersonalTaskRepository(tmp_path / "tasks.sqlite3")
    with pytest.raises(PersonalTaskStorageError) as captured:
        repository._connect()
    assert isinstance(captured.value.__cause__, sqlite3.OperationalError)
    assert connection.closed


@pytest.mark.asyncio
async def test_create_task_and_reminders_roll_back_as_one_transaction(tmp_path):
    now = datetime(2030, 1, 1, tzinfo=UTC)
    repository = SqlitePersonalTaskRepository(tmp_path / "atomic-create.sqlite3")
    await repository.initialize(new_standalone=True)
    new_task = PersonalTask("task-1", "事务", "", PersonalTaskStatus.PENDING, None, now, now, None, 1)
    reminder = Reminder("reminder-1", new_task.id, {"kind": "daily", "local_time": "09:00"}, "UTC",
                        ReminderStatus.ACTIVE, None, now.replace(hour=9), 1, now, now)

    with pytest.raises(PersonalTaskStorageError):
        await repository.create_with_reminders(new_task, (reminder, reminder))

    assert await repository.get(new_task.id) is None


@pytest.mark.asyncio
async def test_query_snapshot_summaries_and_detail(tmp_path):
    from dotclaw.personal_tasks.models import TaskDeadline

    now = datetime(2030, 1, 1, tzinfo=UTC)
    repository = SqlitePersonalTaskRepository(tmp_path / "query.sqlite3")
    await repository.initialize(new_standalone=True)
    first = PersonalTask("first", "含 % 字符", "说明 _ 字符", PersonalTaskStatus.PENDING,
        TaskDeadline("date", date(2030, 1, 2)), now, now, None, 1)
    second = PersonalTask("second", "另一个", "", PersonalTaskStatus.PENDING,
        TaskDeadline("date", date(2030, 1, 3)), now, now, None, 1)
    await repository.create(first)
    await repository.create(second)
    reminder = Reminder("r1", first.id, {"kind": "daily", "local_time": "09:00"}, "UTC",
        ReminderStatus.ACTIVE, None, now.replace(hour=9), 1, now, now)
    await repository.create_reminder(reminder, expected_task_version=1)

    tasks, summaries = await repository.read_task_snapshot()
    detail_task, reminders = await repository.get_detail(first.id)
    assert {item.id for item in tasks} == {first.id, second.id}
    assert summaries[first.id].active_count == 1
    assert summaries[first.id].next_fire_at == now.replace(hour=9)
    assert summaries[second.id].active_count == 0
    assert detail_task == first
    assert reminders == (reminder,)


@pytest.mark.asyncio
async def test_replace_with_effects_reports_changes_inside_update(tmp_path):
    from dotclaw.personal_tasks.models import TaskDeadline

    now = datetime(2030, 1, 1, 12, tzinfo=UTC)
    repository = SqlitePersonalTaskRepository(tmp_path / "effects.sqlite3", ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    task_value = PersonalTask("effects", "事务", "", PersonalTaskStatus.PENDING,
        TaskDeadline("datetime", datetime(2030, 1, 5, 12, tzinfo=UTC)), now, now, None, 1)
    await repository.create(task_value)
    reminder = Reminder("relative", task_value.id, {"kind": "before_deadline", "offset_minutes": 60}, "UTC",
        ReminderStatus.ACTIVE, None, datetime(2030, 1, 5, 11, tzinfo=UTC), 1, now, now)
    await repository.create_reminder(reminder, expected_task_version=1)
    from dotclaw.personal_tasks.service import PersonalTaskService

    service = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    updated = await service.update(task_value.id, title="事务", description="", deadline=
        TaskDeadline("datetime", datetime(2030, 1, 6, 12, tzinfo=UTC)), expected_version=1)
    assert [(item.action, item.version) for item in updated.reminder_changes] == [("rescheduled", 2)]
    completed = await service.change_status(task_value.id, status=PersonalTaskStatus.COMPLETED, expected_version=2)
    assert [(item.action, item.reason, item.version) for item in completed.reminder_changes] == [("cancelled", "task_ended", 3)]
