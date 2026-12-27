"""G16、G17：延长安排、跨夜观察及引用保留。"""

import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from dotclaw.personal_tasks.followup_models import (
    FollowupAction, FollowupCheckpointInput, FollowupDecisionV2, FollowupNodeDecisionV2,
    FollowupNodeKind, FollowupNodeOutcomeV2, FollowupSetInput,
)
from dotclaw.personal_tasks.models import PersonalTaskKind, PersonalTaskStatus, TaskDeadline, TaskPlanning
from dotclaw.personal_tasks.service import InvalidPersonalTaskInput
from tests.personal_tasks.test_proactive_attention_discovery import _past_contact, _setup, _source


ZONE = ZoneInfo("UTC")
NOW = datetime(2030, 1, 1, 9, tzinfo=UTC)


def instant(hour, day=1):
    return TaskDeadline("datetime", NOW.replace(day=day, hour=hour))


async def test_extension_invalidates_in_flight_check_without_touching_reminder_or_contact_time(tmp_path):
    _, tasks, repo, followups = await _setup(tmp_path, NOW, ZONE)
    plan = TaskPlanning(PersonalTaskKind.EVENT, event_time=instant(14), end_time=instant(17))
    task = (await tasks.create(title="面试", planning=plan, deadline=instant(19, 3),
                               reminders=({"kind": "before_event", "offset_minutes": 10},))).task
    first = FollowupCheckpointInput(kind=FollowupNodeKind.USER_TIME, at=instant(16).value,
                                    purpose="确认材料", explicit_time=True)
    detail = await followups.set(FollowupSetInput(task_id=task.id, expected_task_version=1,
        expected_followup_version=None, agreement="面试后跟进", source_quote="请持续跟进", first_checkpoint=first),
        _source(NOW), "follow")
    old_nodes = {node.kind: node.at for node in detail.arrangement.checkpoints}
    assert old_nodes[FollowupNodeKind.PLANNED_RESULT] == instant(17).value
    check = await repo.prepare_check(task.id, instant(17).value, ZONE.key)
    assert check.input.task.end_time == instant(17).value.isoformat()
    updated = await tasks.update(task.id, title="面试", description="", deadline=task.deadline,
                                 planning=replace(plan, end_time=instant(18)), expected_version=1)
    assert not updated.reminder_changes
    assert (await tasks.get_detail(task.id))[1][0].version == 1
    assert (await repo.load_check(check.id)).state.value == "stale"
    detail = await followups.get(task.id)
    assert {node.kind: node.at for node in detail.arrangement.checkpoints} == {
        **old_nodes, FollowupNodeKind.PLANNED_RESULT: instant(18).value}
    await tasks.change_status(task.id, status=PersonalTaskStatus.COMPLETED, expected_version=2)
    await tasks.change_status(task.id, status=PersonalTaskStatus.PENDING, expected_version=3)
    assert (await followups.get(task.id)).arrangement.status.value == "stopped"


@pytest.mark.parametrize("end,day", [
    (instant(0, 2), 2), (instant(1, 2), 3),
    (TaskDeadline("date", date(2030, 1, 4)), 4),
])
async def test_observe_on_day_after_last_occupied_day_at_contact_window(tmp_path, end, day):
    _, tasks, _, followups = await _setup(tmp_path, NOW, ZONE)
    start = instant(23) if end.kind == "datetime" else TaskDeadline("date", NOW.date())
    task = (await tasks.create(title="跨日值班", planning=TaskPlanning(PersonalTaskKind.EVENT,
        event_time=start, end_time=end))).task
    next_day = NOW.replace(day=day)
    assert not await followups.discover_observations(next_day - timedelta(hours=10))
    assert await followups.discover_observations(next_day - timedelta(hours=1)) == (task.id,)
    assert (await followups.get(task.id)).arrangement.next_check_at == next_day
    if end.kind == "datetime":
        await tasks.update(task.id, title="跨日值班", description="", deadline=None, expected_version=1,
                           planning=replace(task.planning, end_time=instant(0, 5)))
        assert (await followups.get(task.id)).arrangement.next_check_at == NOW.replace(day=5)


async def test_dangling_relation_can_be_renamed_but_not_rescheduled(tmp_path):
    _, tasks, _, _ = await _setup(tmp_path, NOW, ZONE)
    meeting = (await tasks.create(title="面试", planning=TaskPlanning(PersonalTaskKind.EVENT,
        event_time=instant(14), end_time=instant(17)))).task
    preparation = (await tasks.create(title="简历", planning=TaskPlanning(related_task_id=meeting.id))).task
    await tasks.delete(meeting.id, expected_version=1)
    update = dict(title="修改简历", description="", deadline=None)
    saved = await tasks.update(preparation.id, **update, expected_version=1)
    assert saved.task.planning.related_task_id == meeting.id
    with pytest.raises(InvalidPersonalTaskInput, match="关联"):
        await tasks.update(preparation.id, **update, expected_version=2,
                           planning=replace(preparation.planning, scheduled_time=instant(11)))
    await tasks.update(preparation.id, **update, expected_version=2, planning=TaskPlanning())


async def test_g16_extended_event_replaces_observation_inherited_by_explicit_followup(tmp_path):
    path, tasks, _, followups = await _setup(tmp_path, NOW, ZONE)
    plan = TaskPlanning(PersonalTaskKind.EVENT, event_time=instant(14), end_time=instant(17))
    task = (await tasks.create(title="跨夜值班", planning=plan)).task
    assert await followups.discover_observations(instant(8, 2).value) == (task.id,)
    observed = (await followups.get(task.id)).arrangement
    first = FollowupCheckpointInput(kind=FollowupNodeKind.USER_TIME, at=instant(10, 3).value,
                                    purpose="用户指定的回访", explicit_time=True)
    upgraded = await followups.set(FollowupSetInput(task_id=task.id, expected_task_version=1,
        expected_followup_version=observed.version, agreement="请继续跟进", source_quote="请继续跟进",
        first_checkpoint=first), _source(NOW), "upgrade")
    assert upgraded.arrangement.next_check_at == instant(9, 2).value
    with sqlite3.connect(path) as db:
        pending = _past_contact(db, task.id, NOW, "review", observed.discovery_basis, "值班", "值班结束了吗？")
    await tasks.update(task.id, title=task.title, description="", deadline=None, expected_version=1,
                       planning=replace(plan, end_time=instant(18, 2)))
    current = (await followups.get(task.id)).arrangement
    assert current.next_check_at == instant(18, 2).value
    assert {node.kind: node.at for node in current.checkpoints} == {
        FollowupNodeKind.PLANNED_RESULT: instant(18, 2).value, FollowupNodeKind.USER_TIME: first.at}
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT superseded_at FROM notifications WHERE id=?", (pending,)).fetchone()[0]


@pytest.mark.parametrize("prior,minimum", [("pending", None), ("pending", 120), ("read", None), ("delivered", None)])
async def test_g16_new_end_can_contact_once_unless_user_already_received_question(tmp_path, prior, minimum):
    path, tasks, repo, followups = await _setup(tmp_path, NOW, ZONE)
    plan = TaskPlanning(PersonalTaskKind.EVENT, event_time=instant(14), end_time=instant(17))
    task = (await tasks.create(title="面试", planning=plan)).task
    await followups.set(FollowupSetInput(task_id=task.id, expected_task_version=1,
        expected_followup_version=None, agreement="结束后跟进", source_quote="请持续跟进",
        min_contact_interval_minutes=minimum), _source(NOW), "follow")

    async def ask(check, now):
        node, = check.input.due_checkpoints
        assert node.kind == FollowupNodeKind.PLANNED_RESULT and node.at == now
        await repo.bind_request(check.id, check.attempt, {"run_id": check.run_id, "prompt": "跟进面试"}, now)
        await repo.mark_run_completed(check.id, check.attempt, now)
        return await repo.apply_check(check.id, FollowupDecisionV2(
            action=FollowupAction.CONTACT, reason="面试已结束", evidence_refs=(task.id,), message="面试怎么样？",
            node_results=(FollowupNodeDecisionV2(node_id=node.id, outcome=FollowupNodeOutcomeV2.CONTACT,
                                                reason="核对面试结果"),), next_plan=None, waiting_reason="等待答复"), now)

    first_time = instant(17).value
    first = await ask(await repo.prepare_check(task.id, first_time, ZONE.key), first_time)
    assert first.notification_id is not None
    with sqlite3.connect(path) as db:
        if prior == "read":
            db.execute("UPDATE notifications SET read_at=? WHERE id=?", (first_time.isoformat(), first.notification_id))
        if prior == "delivered":
            db.execute("""INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at)
                VALUES(?,'browser','first','accepted',?,?)""",
                (first.notification_id, first_time.isoformat(), first_time.isoformat()))
    tasks._clock = lambda: first_time + timedelta(minutes=1)
    await tasks.update(task.id, title=task.title, description="", deadline=None, expected_version=1,
                       planning=replace(plan, end_time=instant(18)))
    second_time = instant(18).value
    check = await repo.prepare_check(task.id, second_time, ZONE.key)
    if prior == "pending":
        second = await ask(check, second_time)
        assert not check.input.already_contacted and not check.input.recent_contacts
        assert second.notification_id and second.notification_id != first.notification_id
        assert (await repo.prepare_check(task.id, second_time, ZONE.key)).reason == "not_due"
    else:
        assert check.reason == "covered"
    with sqlite3.connect(path) as db:
        history = db.execute("SELECT id, superseded_at FROM notifications WHERE kind='followup' ORDER BY id").fetchall()
        assert len(history) == (2 if prior == "pending" else 1)
        assert [key for key, retired in history if not retired] == [
            second.notification_id if prior == "pending" else first.notification_id]


@pytest.mark.parametrize("reached", [None, "read", "accepted"])
async def test_g16_extension_requeues_only_unreached_independent_nodes_from_combined_question(tmp_path, reached):
    path, tasks, repo, followups = await _setup(tmp_path, NOW, ZONE)
    plan = TaskPlanning(PersonalTaskKind.EVENT, event_time=instant(14), end_time=instant(17))
    task = (await tasks.create(title="面试", planning=plan)).task
    due = instant(17).value
    first = FollowupCheckpointInput(kind=FollowupNodeKind.USER_TIME, at=due, purpose="核材料", explicit_time=True)
    await followups.set(FollowupSetInput(task_id=task.id, expected_task_version=1,
        expected_followup_version=None, agreement="另约17点核材料", source_quote="请跟进", first_checkpoint=first),
        _source(NOW), "follow")

    async def contact(check, now, message):
        await repo.bind_request(check.id, check.attempt, {"run_id": check.run_id, "prompt": "面试跟进"}, now)
        await repo.mark_run_completed(check.id, check.attempt, now)
        return await repo.apply_check(check.id, FollowupDecisionV2(
            action=FollowupAction.CONTACT, reason="约定到期", evidence_refs=(task.id,), message=message,
            node_results=tuple(FollowupNodeDecisionV2(node_id=n.id, outcome=FollowupNodeOutcomeV2.CONTACT,
                reason=n.purpose) for n in check.input.due_checkpoints),
            next_plan=None, waiting_reason="等待答复"), now)

    combined = await repo.prepare_check(task.id, due, ZONE.key)
    original = {n.kind: n for n in combined.input.due_checkpoints}
    assert set(original) == {FollowupNodeKind.USER_TIME, FollowupNodeKind.PLANNED_RESULT}
    sent = await contact(combined, due, "面试如何，材料核好了吗？")
    with sqlite3.connect(path) as db:
        if reached == "read":
            db.execute("UPDATE notifications SET read_at=? WHERE id=?", (due.isoformat(), sent.notification_id))
        elif reached == "accepted":
            db.execute("""INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at)
                VALUES(?,'browser','combined','accepted',?,?)""", (sent.notification_id, due.isoformat(), due.isoformat()))
    changed = due + timedelta(minutes=1)
    tasks._clock = lambda: changed
    await tasks.update(task.id, title=task.title, description="", deadline=None, expected_version=1,
                       planning=replace(plan, end_time=instant(18)))
    repo = type(repo)(path)
    detail = await repo.get(task.id)
    nodes = {n.kind: n for n in detail.arrangement.checkpoints}
    assert nodes[FollowupNodeKind.PLANNED_RESULT].at == instant(18).value
    if reached:
        assert FollowupNodeKind.USER_TIME not in nodes
    else:
        promised = original[FollowupNodeKind.USER_TIME]
        restored = nodes[FollowupNodeKind.USER_TIME]
        assert restored == replace(promised, id=restored.id) and restored.id != promised.id
        retry = await repo.prepare_check(task.id, changed, ZONE.key)
        assert retry.input.due_checkpoints == (restored,) and not retry.input.recent_contacts
        separate = await contact(retry, changed, "材料核好了吗？")
        assert separate.notification_id != sent.notification_id
    assert (await repo.prepare_check(task.id, changed, ZONE.key)).reason == "not_due"
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT body,superseded_at FROM notifications WHERE kind='followup' ORDER BY id").fetchall()
        assert len(rows) == (1 if reached else 2)
        assert [body for body, retired in rows if not retired] == [
            "面试如何，材料核好了吗？" if reached else "材料核好了吗？"]
