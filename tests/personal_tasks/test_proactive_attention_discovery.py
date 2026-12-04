import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from dotclaw.personal_tasks.followup_models import (
    FollowupCheckpointInput,
    FollowupMode,
    FollowupNodeKind,
    FollowupSetInput,
    FollowupSource,
    FollowupSourceKind,
    FollowupStatus,
    FollowupStopInput,
    FollowupWaiting,
)
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_rules import event_basis_ref, normalize_event_contact_key
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.models import PersonalTaskKind, PersonalTaskStatus, TaskDeadline, TaskPlanning
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


def _source(now: datetime, task_version: int = 1) -> FollowupSource:
    return FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id="explicit-input", task_version=task_version)


async def _setup(tmp_path, now: datetime, timezone: ZoneInfo):
    path = tmp_path / "attention.sqlite3"
    task_repository = SqlitePersonalTaskRepository(path, timezone)
    await task_repository.initialize()
    tasks = PersonalTaskService(task_repository, timezone=timezone, clock=lambda: now)
    followup_repository = SqliteFollowupRepository(path)
    followups = FollowupService(followup_repository, timezone=timezone, clock=lambda: now)
    return path, tasks, followup_repository, followups


async def _event(tasks, title: str, event_time: TaskDeadline | None):
    return await tasks.create(
        title=title,
        planning=TaskPlanning(PersonalTaskKind.EVENT, event_time=event_time),
    )


@pytest.mark.asyncio
async def test_discovery_uses_local_seven_day_range_sorted_limit_and_progresses(tmp_path):
    timezone = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 11, 29, 12, tzinfo=timezone)
    _, tasks, _, followups = await _setup(tmp_path, now, timezone)
    recent = []
    for index in range(23):
        event_day = date(2026, 11, 22 + index % 7)
        view = await _event(tasks, f"近期事件-{index}", TaskDeadline("date", event_day))
        recent.append((event_day, view.task.id))
    cross_timezone = await _event(
        tasks, "跨时区事件", TaskDeadline("datetime", datetime(2026, 11, 22, 18, tzinfo=UTC))
    )
    recent.append((date(2026, 11, 23), cross_timezone.task.id))

    today_date = await _event(tasks, "今天日期事件", TaskDeadline("date", date(2026, 11, 29)))
    today_datetime = await _event(
        tasks, "今天已开始的事件", TaskDeadline("datetime", datetime(2026, 11, 29, 3, tzinfo=UTC))
    )
    old = await _event(tasks, "八天前事件", TaskDeadline("date", date(2026, 11, 21)))
    future = await _event(tasks, "未来事件", TaskDeadline("date", date(2026, 11, 30)))
    no_time = await _event(tasks, "没有时间的事件", None)
    non_event = await tasks.create(title="普通任务")
    explicit_event = await _event(tasks, "已有明确跟进", TaskDeadline("date", date(2026, 11, 28)))
    explicit = await followups.set(
        FollowupSetInput(
            task_id=explicit_event.task.id,
            expected_task_version=explicit_event.task.version,
            expected_followup_version=None,
            agreement="用户明确委托",
            first_checkpoint=FollowupCheckpointInput(
                kind=FollowupNodeKind.USER_TIME, at=now + timedelta(days=1), purpose="询问结果", explicit_time=True
            ),
            source_quote="持续跟进",
        ),
        _source(now), "set-existing-explicit",
    )
    completed = await _event(tasks, "终态事件", TaskDeadline("date", date(2026, 11, 28)))
    await tasks.change_status(completed.task.id, status=PersonalTaskStatus.COMPLETED, expected_version=completed.task.version)

    sorted_recent = [task_id for event_day, task_id in sorted(recent, key=lambda item: (item[0], item[1]))]
    first = await followups.discover_observations(now)
    assert first == tuple(sorted_recent[:20])
    assert await followups.discover_observations(now) == tuple(sorted_recent[20:])
    assert await followups.discover_observations(now) == ()
    assert all(task_id not in first for task_id in (
        today_date.task.id, today_datetime.task.id, old.task.id, future.task.id, no_time.task.id,
        non_event.task.id, explicit_event.task.id, completed.task.id,
    ))
    assert explicit.arrangement.mode == FollowupMode.EXPLICIT

    detail = await followups.get(first[0])
    assert detail.arrangement.mode == FollowupMode.OBSERVED
    assert detail.arrangement.waiting == FollowupWaiting.CHECKPOINT
    assert len(detail.arrangement.checkpoints) == 1
    assert detail.arrangement.checkpoints[0].kind == FollowupNodeKind.REVIEW
    assert detail.arrangement.checkpoints[0].at == now.astimezone(UTC)


@pytest.mark.asyncio
async def test_discovery_keeps_source_and_event_basis_when_only_title_changes(tmp_path):
    timezone = ZoneInfo("UTC")
    now = datetime(2026, 11, 29, 12, tzinfo=UTC)
    _, tasks, _, followups = await _setup(tmp_path, now, timezone)
    created = await _event(tasks, "原标题", TaskDeadline("datetime", now - timedelta(days=1)))
    assert await followups.discover_observations(now) == (created.task.id,)
    before = await followups.get(created.task.id)
    node = before.arrangement.checkpoints[0]
    assert before.arrangement.discovery_basis == event_basis_ref(created.task.id, "datetime", now - timedelta(days=1))
    assert before.arrangement.source.kind == FollowupSourceKind.TASK_CHANGE
    assert before.arrangement.source.task_version == created.task.version
    assert before.arrangement.source.recorded_at == created.task.updated_at
    assert before.arrangement.source.input_message_id is None
    assert before.arrangement.agreement == "事件后结果核对（系统主动关注）"

    renamed = await tasks.update(
        created.task.id, title="新标题", description="", deadline=None,
        expected_version=created.task.version,
    )
    after = await followups.get(created.task.id)
    assert after.arrangement.discovery_basis == before.arrangement.discovery_basis
    assert after.arrangement.checkpoints[0].id == node.id
    assert after.arrangement.source.task_version == renamed.task.version
    assert after.arrangement.source.recorded_at == renamed.task.updated_at
    assert await followups.discover_observations(now) == ()


@pytest.mark.asyncio
async def test_observed_reschedule_replaces_review_stales_check_and_supersedes_unsent_message(tmp_path):
    timezone = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 11, 29, 12, tzinfo=timezone)
    path, tasks, repository, followups = await _setup(tmp_path, now, timezone)
    created = await _event(tasks, "改期事件", TaskDeadline("date", date(2026, 11, 28)))
    await followups.discover_observations(now)
    before = await followups.get(created.task.id)
    old_node = before.arrangement.checkpoints[0]
    old_basis = before.arrangement.discovery_basis
    check = await repository.prepare_check(created.task.id, now.astimezone(UTC), timezone.key)
    assert check.input.due_checkpoints[0].kind == FollowupNodeKind.REVIEW

    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO notifications(kind,occurrence_id,followup_check_id,contact_keys_json,superseded_at,created_at,read_at,title,body) VALUES('followup',NULL,NULL,?,NULL,?,NULL,?,?)",
            (json.dumps([{"kind": "review", "basis_ref": old_basis}]), now.astimezone(UTC).isoformat(), "旧事件", "等待发送的关心"),
        )
        notification_id = connection.execute("SELECT max(id) FROM notifications").fetchone()[0]
        connection.execute("INSERT INTO notification_members(notification_id,task_id,title_snapshot,missed,overdue) VALUES(?,?,?,0,0)", (notification_id, created.task.id, "改期事件"))
        connection.execute(
            "INSERT INTO notifications(kind,occurrence_id,followup_check_id,contact_keys_json,superseded_at,created_at,read_at,title,body) VALUES('followup',NULL,NULL,?,NULL,?,NULL,?,?)",
            (json.dumps([{"kind": "planned_result", "basis_ref": f"task:{created.task.id}:event:2026-11-28"}]), now.astimezone(UTC).isoformat(), "已发送旧事件", "已经到达用户"),
        )
        delivered_id = connection.execute("SELECT max(id) FROM notifications").fetchone()[0]
        connection.execute("INSERT INTO notification_members(notification_id,task_id,title_snapshot,missed,overdue) VALUES(?,?,?,0,0)", (delivered_id, created.task.id, "改期事件"))
        connection.execute("INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at,error) VALUES(?,'browser','delivered-old','accepted',?,?,NULL)", (delivered_id, now.astimezone(UTC).isoformat(), now.astimezone(UTC).isoformat()))

    moved = await tasks.update(
        created.task.id, title="改期事件", description="", deadline=None,
        expected_version=created.task.version,
        planning=TaskPlanning(PersonalTaskKind.EVENT, event_time=TaskDeadline("date", date(2026, 12, 1))),
    )
    after = await followups.get(created.task.id)
    assert after.arrangement.mode == FollowupMode.OBSERVED
    assert len([node for node in after.arrangement.checkpoints if node.kind == FollowupNodeKind.REVIEW]) == 1
    review = after.arrangement.checkpoints[0]
    assert review.id != old_node.id
    assert review.basis_ref == event_basis_ref(created.task.id, "date", date(2026, 12, 1))
    assert review.at == datetime(2026, 12, 2, 9, tzinfo=timezone).astimezone(UTC)
    assert after.arrangement.discovery_basis == review.basis_ref
    assert after.arrangement.review_basis == review.basis_ref
    assert after.arrangement.review_count == 0
    assert after.arrangement.source.kind == FollowupSourceKind.TASK_CHANGE
    assert after.arrangement.source.task_version == moved.task.version
    assert (await repository.load_check(check.id)).state.value == "stale"
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT superseded_at FROM notifications WHERE id=?", (notification_id,)).fetchone()[0] is not None
        assert connection.execute("SELECT superseded_at FROM notifications WHERE id=?", (delivered_id,)).fetchone()[0] is None


@pytest.mark.asyncio
async def test_clearing_event_time_removes_review_and_stopped_followup_never_reactivates(tmp_path):
    timezone = ZoneInfo("UTC")
    now = datetime(2026, 11, 29, 12, tzinfo=UTC)
    _, tasks, _, followups = await _setup(tmp_path, now, timezone)
    created = await _event(tasks, "清除时间", TaskDeadline("date", date(2026, 11, 28)))
    await followups.discover_observations(now)
    changed = await tasks.update(
        created.task.id, title="清除时间", description="", deadline=None,
        expected_version=created.task.version,
        planning=TaskPlanning(PersonalTaskKind.EVENT),
    )
    cleared = await followups.get(created.task.id)
    assert cleared.arrangement.checkpoints == ()
    assert cleared.arrangement.waiting == FollowupWaiting.USER
    assert cleared.arrangement.discovery_basis is None
    assert await followups.discover_observations(now) == ()

    stopped_event = await _event(tasks, "停止后改期", TaskDeadline("date", date(2026, 11, 28)))
    await followups.discover_observations(now)
    stopped = await followups.get(stopped_event.task.id)
    await followups.stop(
        FollowupStopInput(
            task_id=stopped_event.task.id,
            expected_task_version=stopped.task.version,
            expected_followup_version=stopped.arrangement.version,
            source_quote="停止关注",
        ),
        _source(now), "stop-observed",
    )
    stopped_before = await followups.get(stopped_event.task.id)
    moved = await tasks.update(
        stopped_event.task.id, title="停止后改期", description="", deadline=None,
        expected_version=stopped_event.task.version,
        planning=TaskPlanning(PersonalTaskKind.EVENT, event_time=TaskDeadline("date", date(2026, 11, 27))),
    )
    assert moved.task.version > stopped_event.task.version
    assert await followups.discover_observations(now) == ()
    stopped_after = await followups.get(stopped_event.task.id)
    assert stopped_after.arrangement.status == FollowupStatus.STOPPED
    assert stopped_after.arrangement.version == stopped_before.arrangement.version
    assert stopped_after.arrangement.checkpoints == ()
    assert stopped_after.arrangement.discovery_basis == stopped_before.arrangement.discovery_basis


@pytest.mark.asyncio
async def test_explicit_set_upgrades_observed_and_preserves_review_and_contact_history(tmp_path):
    timezone = ZoneInfo("UTC")
    now = datetime(2026, 11, 29, 12, tzinfo=UTC)
    path, tasks, _, followups = await _setup(tmp_path, now, timezone)
    created = await _event(tasks, "显式升级", TaskDeadline("date", date(2026, 11, 28)))
    await followups.discover_observations(now)
    observed = await followups.get(created.task.id)
    review = observed.arrangement.checkpoints[0]
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO notifications(kind,occurrence_id,followup_check_id,contact_keys_json,superseded_at,created_at,read_at,title,body) VALUES('followup',NULL,NULL,?,NULL,?,NULL,?,?)",
            (json.dumps([{"kind": "review", "basis_ref": review.basis_ref}]), now.isoformat(), "已问", "结果怎么样？"),
        )
        notification_id = connection.execute("SELECT max(id) FROM notifications").fetchone()[0]
        connection.execute("INSERT INTO notification_members(notification_id,task_id,title_snapshot,missed,overdue) VALUES(?,?,?,0,0)", (notification_id, created.task.id, "显式升级"))

    upgraded = await followups.set(
        FollowupSetInput(
            task_id=created.task.id,
            expected_task_version=observed.task.version,
            expected_followup_version=observed.arrangement.version,
            agreement="用户明确委托后续跟进",
            first_checkpoint=FollowupCheckpointInput(
                kind=FollowupNodeKind.USER_TIME,
                at=now + timedelta(days=1),
                purpose="询问结果",
                explicit_time=True,
            ),
            source_quote="请后续跟进",
        ),
        _source(now), "upgrade-observed",
    )
    assert upgraded.arrangement.mode == FollowupMode.EXPLICIT
    assert upgraded.arrangement.discovery_basis == observed.arrangement.discovery_basis
    assert review.id in {node.id for node in upgraded.arrangement.checkpoints}
    assert any(node.kind == FollowupNodeKind.USER_TIME for node in upgraded.arrangement.checkpoints)
    assert upgraded.recent_contacts[0].notification_id == notification_id
    assert await followups.discover_observations(now) == ()


@pytest.mark.asyncio
async def test_event_review_uses_full_history_and_normalizes_legacy_planned_result_contact(tmp_path):
    timezone = ZoneInfo("UTC")
    now = datetime(2026, 11, 29, 12, tzinfo=UTC)
    path, tasks, repository, followups = await _setup(tmp_path, now, timezone)
    created = await _event(tasks, "历史事件", TaskDeadline("date", date(2026, 11, 28)))
    event_basis = f"task:{created.task.id}:event:2026-11-28"
    with sqlite3.connect(path) as connection:
        for index in range(12):
            kind = "planned_result" if index == 0 else "deadline_result"
            basis_ref = event_basis if index == 0 else f"other-basis-{index}"
            connection.execute(
                "INSERT INTO notifications(kind,occurrence_id,followup_check_id,contact_keys_json,superseded_at,created_at,read_at,title,body) VALUES('followup',NULL,NULL,?,NULL,?,NULL,?,?)",
                (json.dumps([{"kind": kind, "basis_ref": basis_ref}]), now.isoformat(), f"历史-{index}", "已发送"),
            )
            notification_id = connection.execute("SELECT max(id) FROM notifications").fetchone()[0]
            connection.execute("INSERT INTO notification_members(notification_id,task_id,title_snapshot,missed,overdue) VALUES(?,?,?,0,0)", (notification_id, created.task.id, "历史事件"))

    await followups.discover_observations(now)
    observed = await followups.get(created.task.id)
    review_basis = observed.arrangement.checkpoints[0].basis_ref
    check = await repository.prepare_check(created.task.id, now, timezone.key)
    assert check.input.due_checkpoints[0].kind == FollowupNodeKind.REVIEW
    assert check.input.already_contacted == tuple(sorted(
        [("review", review_basis), *(("deadline_result", f"other-basis-{index}") for index in range(1, 12))]
    ))
    assert len(check.input.recent_contacts) == 10
    assert all(contact.notification_id != 1 for contact in check.input.recent_contacts)


def test_event_contact_key_normalizes_legacy_planned_result_and_review_only():
    task_id = "task-123"
    old_date = f"task:{task_id}:event:2030-01-02"
    canonical_date = event_basis_ref(task_id, "date", date(2030, 1, 2))
    assert normalize_event_contact_key("planned_result", old_date, task_id) == ("review", canonical_date)
    assert normalize_event_contact_key("review", canonical_date, task_id) == ("review", canonical_date)

    old_datetime = f"task:{task_id}:event:2030-01-02T12:00:00+02:00"
    canonical_datetime = event_basis_ref(task_id, "datetime", datetime(2030, 1, 2, 10, tzinfo=UTC))
    assert normalize_event_contact_key("planned_result", old_datetime, task_id) == ("review", canonical_datetime)
    assert normalize_event_contact_key("planned_result", f"task:{task_id}:scheduled:2030-01-02", task_id) == (
        "planned_result", f"task:{task_id}:scheduled:2030-01-02"
    )
