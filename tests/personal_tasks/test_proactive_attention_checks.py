from datetime import UTC, date, datetime, timedelta
import sqlite3
import json
from dataclasses import replace
from zoneinfo import ZoneInfo
from uuid import uuid4

import pytest

from dotclaw.personal_tasks.followup_models import (
    FollowupAction, FollowupCheckpointInput, FollowupDecisionV2, FollowupNodeDecisionV2,
    FollowupNodeKind, FollowupNodeOutcomeV2, FollowupSetInput, FollowupSource,
    FollowupSourceKind, FollowupNextPlan, InvalidFollowupDecision, FollowupCheckpoint,
)
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.models import TaskDeadline
from dotclaw.personal_tasks.models import PersonalTaskKind, TaskPlanning
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.personal_tasks.reminder_service import ReminderService


@pytest.mark.asyncio
async def test_v2_rejects_plan_that_falls_inside_commit_minimum_without_writes(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "attention.sqlite3"
    tasks_repo = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await tasks_repo.initialize(new_standalone=True)
    tasks = PersonalTaskService(tasks_repo, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    task = await tasks.create(title="准备面试", deadline=TaskDeadline("date", date(2030, 1, 2)))
    source = FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id="input-1")
    configured = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=None, agreement="按需确认",
        first_checkpoint=FollowupCheckpointInput(kind=FollowupNodeKind.PROGRESS,
            at=now-timedelta(minutes=1), purpose="复核", explicit_time=False), source_quote="继续关注"),
        source, "attention-set")
    check = await followups.prepare_check(task.task.id, now)
    basis = next(node.basis_ref for node in check.input.due_checkpoints if node.kind != FollowupNodeKind.PROGRESS)
    bound = await followups.bind_request(check.id, check.attempt, {"run_id":check.run_id,"prompt":"review"}, now)
    await followups.mark_run_completed(bound.id, bound.attempt, now)
    decision = FollowupDecisionV2(action=FollowupAction.WAIT, reason="暂无新情况", evidence_refs=(),
        node_results=tuple(FollowupNodeDecisionV2(node_id=node.id, outcome=FollowupNodeOutcomeV2.WAIT, reason="等待") for node in check.input.due_checkpoints),
        next_plan=FollowupNextPlan(at=now+timedelta(seconds=30), purpose="再次复核", basis_ref=basis),
        waiting_reason="等待新情况")

    with pytest.raises(InvalidFollowupDecision, match="60 秒"):
        await followups.apply_check(check.id, decision, now)

    after = await followups.get(task.task.id)
    assert after.arrangement.version == configured.arrangement.version
    assert not after.recent_contacts


async def _observed_review(tmp_path, initial_now):
    path = tmp_path / "review.sqlite3"
    zone = ZoneInfo("UTC")
    task_repo = SqlitePersonalTaskRepository(path, zone)
    await task_repo.initialize(new_standalone=True)
    now = {"value": initial_now}
    tasks = PersonalTaskService(task_repo, timezone=zone, clock=lambda: now["value"])
    repo = SqliteFollowupRepository(path)
    followups = FollowupService(repo, timezone=zone, clock=lambda: now["value"])
    task = await tasks.create(title="笔试结果", planning=TaskPlanning(
        PersonalTaskKind.EVENT, event_time=TaskDeadline("date", (initial_now - timedelta(days=1)).date())))
    await followups.discover_observations(initial_now)
    return path, task_repo, tasks, repo, followups, now, task


async def _run_check(followups, check, now, *, contact=False, plan=None):
    bound = await followups.bind_request(check.id, check.attempt,
        {"run_id": check.run_id, "prompt": "冻结提示"}, now)
    completed = await followups.mark_run_completed(check.id, bound.attempt, now)
    recoverable = await followups.list_recoverable()
    assert any(item.id == check.id and item.attempts[-1].outcome == "completed" for item in recoverable)
    nodes = check.input.due_checkpoints
    decision = FollowupDecisionV2(
        action=FollowupAction.CONTACT if contact else FollowupAction.WAIT,
        reason="核对结果", evidence_refs=(), message="结果怎么样？" if contact else None,
        node_results=tuple(FollowupNodeDecisionV2(node_id=node.id,
            outcome=FollowupNodeOutcomeV2.CONTACT if contact else FollowupNodeOutcomeV2.WAIT,
            reason="核对") for node in nodes),
        next_plan=plan, waiting_reason="等待新事实")
    applied = await followups.apply_check(completed.id, decision, now)
    replay = await followups.apply_check(completed.id, decision, now)
    assert replay.notification_id == applied.notification_id
    assert replay.check.state == applied.check.state
    return applied


@pytest.mark.asyncio
async def test_review_budget_retry_replay_and_new_event_reset(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path, task_repo, tasks, repo, followups, clock, task = await _observed_review(tmp_path, now)
    for count in range(1, 4):
        check = await followups.prepare_check(task.task.id, clock["value"])
        node = check.input.due_checkpoints[0]
        if count == 1:
            bound = await followups.bind_request(check.id, check.attempt,
                {"run_id": check.run_id, "prompt": "技术失败后恢复"}, clock["value"])
            await followups.fail_check(bound.id, "transient", "模型暂时失败", clock["value"])
            clock["value"] += timedelta(seconds=61)
            check = await followups.prepare_check(task.task.id, clock["value"])
            assert check.id == bound.id and check.attempt == 2
            node = check.input.due_checkpoints[0]
        plan = FollowupNextPlan(at=clock["value"] + timedelta(seconds=61),
            purpose="再次核对", basis_ref=node.basis_ref)
        applied = await _run_check(followups, check, clock["value"], plan=plan)
        arrangement = (await followups.get(task.task.id)).arrangement
        assert arrangement.review_count == count
        if count < 3:
            assert any(item.kind.value == "review" for item in arrangement.checkpoints)
            clock["value"] = plan.at + timedelta(seconds=1)
        else:
            assert not any(item.kind.value == "review" for item in arrangement.checkpoints)
            assert arrangement.next_action_reason == "暂未形成新的联系依据，等待新信息"
    current = await tasks.get(task.task.id)
    changed = await tasks.update(task.task.id, title=current.task.title, description=current.task.description,
        deadline=None, expected_version=current.task.version, planning=TaskPlanning(
            PersonalTaskKind.EVENT, event_time=TaskDeadline("date", (clock["value"] - timedelta(days=2)).date())))
    assert (await followups.get(task.task.id)).arrangement.review_count == 0
    assert (await followups.get(task.task.id)).arrangement.discovery_basis != arrangement.discovery_basis


@pytest.mark.asyncio
async def test_night_review_is_prepared_but_contact_is_staled_and_rescheduled(tmp_path):
    now = datetime(2030, 1, 2, 21, tzinfo=UTC)
    _, _, _, _, followups, _, task = await _observed_review(tmp_path, now)
    check = await followups.prepare_check(task.task.id, now)
    assert check.input.due_checkpoints[0].kind == FollowupNodeKind.REVIEW
    assert check.input.contact_allowed_at == datetime(2030, 1, 3, 9, tzinfo=UTC)
    applied = await _run_check(followups, check, now, contact=True)
    assert applied.check.state.value == "stale"
    detail = await followups.get(task.task.id)
    assert detail.recent_contacts == ()
    assert detail.arrangement.checkpoints[0].at == check.input.contact_allowed_at
    assert detail.arrangement.checkpoints[0].id != check.node_id


@pytest.mark.asyncio
async def test_contact_window_is_rechecked_at_submission_time(tmp_path):
    prepare_at = datetime(2030, 1, 2, 19, 59, tzinfo=UTC)
    path = tmp_path / "window-race.sqlite3"
    zone = ZoneInfo("UTC")
    task_repo = SqlitePersonalTaskRepository(path, zone)
    await task_repo.initialize(new_standalone=True)
    tasks = PersonalTaskService(task_repo, timezone=zone, clock=lambda: prepare_at)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=zone, clock=lambda: prepare_at)
    task = await tasks.create(title="检查材料", deadline=TaskDeadline("date", date(2030, 1, 10)))
    await followups.set(FollowupSetInput(task_id=task.task.id, expected_task_version=task.task.version,
        expected_followup_version=None, agreement="适时确认", first_checkpoint=FollowupCheckpointInput(
            kind=FollowupNodeKind.PROGRESS, at=prepare_at-timedelta(minutes=1), purpose="核对进展", explicit_time=False),
        source_quote="确认进度"), FollowupSource(FollowupSourceKind.WEB_INPUT, prepare_at,
        input_message_id="window"), "window-set")
    check = await followups.prepare_check(task.task.id, prepare_at)
    decision_result = await _run_check(followups, check, prepare_at + timedelta(minutes=2), contact=True)
    assert decision_result.check.state.value == "stale"
    detail = await followups.get(task.task.id)
    assert not detail.recent_contacts
    assert detail.arrangement.checkpoints[0].id != check.node_id
    assert detail.arrangement.checkpoints[0].at == datetime(2030, 1, 3, 9, tzinfo=UTC)


@pytest.mark.asyncio
async def test_deadline_reminder_created_during_model_run_blocks_risk_contact(tmp_path):
    now = datetime(2030, 1, 2, 19, 5, tzinfo=UTC)
    path = tmp_path / "reminder-race.sqlite3"
    zone = ZoneInfo("UTC")
    task_repo = SqlitePersonalTaskRepository(path, zone)
    await task_repo.initialize(new_standalone=True)
    tasks = PersonalTaskService(task_repo, timezone=zone, clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=zone, clock=lambda: now)
    task = await tasks.create(title="交付材料", deadline=TaskDeadline("datetime", datetime(2030, 1, 3, 19, 5, tzinfo=UTC)))
    await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=None, agreement="适时跟进",
        first_checkpoint=FollowupCheckpointInput(kind=FollowupNodeKind.PROGRESS,
            at=now-timedelta(minutes=1), purpose="检查进展", explicit_time=False), source_quote="跟进"),
        FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id="race"), "race-set")
    check = await followups.prepare_check(task.task.id, now)
    risk = next(node for node in check.input.due_checkpoints if node.kind == FollowupNodeKind.DEADLINE_RISK)
    reminder_clock = {"value": now}
    reminder_service = ReminderService(task_repo, timezone=zone, clock=lambda: reminder_clock["value"])
    reminder_clock["value"] += timedelta(seconds=39)
    await reminder_service.scan()
    reminder_clock["value"] += timedelta(seconds=1)
    reminder = await reminder_service.create(task.task.id, rule={"kind":"before_deadline", "offset_minutes":1439}, expected_task_version=task.task.version)
    assert reminder.next_fire_at == now + timedelta(minutes=1)
    assert abs((reminder.next_fire_at - risk.at).total_seconds()) <= 1800
    reminder_clock["value"] += timedelta(seconds=21)
    await reminder_service.scan()
    with sqlite3.connect(path) as connection:
        fired = connection.execute("SELECT count(*) FROM notifications WHERE kind='reminder'").fetchone()[0]
    assert fired == 1
    assert await task_repo.list_reminders(task.task.id)
    bound = await followups.bind_request(check.id, check.attempt, {"run_id":check.run_id,"prompt":"risk"}, now)
    await followups.mark_run_completed(bound.id, bound.attempt, now)
    decision = FollowupDecisionV2(action=FollowupAction.CONTACT, reason="截止风险", evidence_refs=(), message="快到截止了",
        node_results=tuple(FollowupNodeDecisionV2(node_id=node.id, outcome=FollowupNodeOutcomeV2.CONTACT, reason="风险")
            for node in check.input.due_checkpoints), next_plan=None, waiting_reason="等反馈")
    applied = await followups.apply_check(check.id, decision, now + timedelta(seconds=61))
    assert applied.check.state.value == "stale"
    detail = await followups.get(task.task.id)
    assert not detail.recent_contacts


@pytest.mark.asyncio
async def test_duplicate_contact_and_explicit_next_contact_constraints(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path, _, tasks, repo, followups, _, task = await _observed_review(tmp_path, now)
    check = await followups.prepare_check(task.task.id, now)
    first = await _run_check(followups, check, now, contact=True)
    assert first.notification_id is not None
    basis = check.input.due_checkpoints[0].basis_ref
    next_at = now + timedelta(minutes=1)
    node = {"id":str(uuid4()), "kind":"review", "at":repo._stamp(next_at), "purpose":"再次确认",
        "basis_ref":basis, "explicit_time":False}
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE attentions SET checkpoints_json=?,next_check_at=?,waiting='checkpoint',version=version+1 WHERE kind='task_progress' AND task_id=?",
            (json.dumps([node]), repo._stamp(next_at), task.task.id))
    second_check = await followups.prepare_check(task.task.id, next_at)
    bound = await followups.bind_request(second_check.id, second_check.attempt,
        {"run_id":second_check.run_id,"prompt":"重复联系"}, next_at)
    await followups.mark_run_completed(bound.id, bound.attempt, next_at)
    repeated = FollowupDecisionV2(action=FollowupAction.CONTACT, reason="重复", evidence_refs=(), message="结果如何？",
        node_results=(FollowupNodeDecisionV2(node_id=second_check.input.due_checkpoints[0].id, outcome=FollowupNodeOutcomeV2.CONTACT, reason="再次问"),),
        next_plan=None, waiting_reason="等待")
    with pytest.raises(InvalidFollowupDecision, match="已联系"):
        await followups.apply_check(second_check.id, repeated, next_at)
    detail = await followups.get(task.task.id)
    assert len(detail.recent_contacts) == 1

    explicit = FollowupCheckpoint("next-contact", FollowupNodeKind.USER_TIME, now+timedelta(hours=3),
        "约定联系", f"next-contact:{task.task.id}:input-2", True)
    deadline = FollowupCheckpoint("deadline-risk", FollowupNodeKind.DEADLINE_RISK, now,
        "截止风险", f"task:{task.task.id}:deadline:2030-01-04", False)
    review = FollowupCheckpoint("review", FollowupNodeKind.REVIEW, now, "核对", basis, False)
    context = replace(check.input, due_checkpoints=(review,), arrangement=replace(
        check.input.arrangement, checkpoints=(*check.input.arrangement.checkpoints, explicit, deadline)))
    early_progress = FollowupDecisionV2(action=FollowupAction.WAIT, reason="等待", evidence_refs=(),
        node_results=(FollowupNodeDecisionV2(node_id=review.id, outcome=FollowupNodeOutcomeV2.WAIT, reason="等待"),),
        next_plan=FollowupNextPlan(at=now+timedelta(hours=1), purpose="重复进展询问", basis_ref=basis), waiting_reason="继续等")
    with pytest.raises(ValueError, match="明确联系时间"):
        early_progress.validate_for_context(context)
    independent_deadline = early_progress.model_copy(update={"next_plan":FollowupNextPlan(
        at=now+timedelta(hours=1), purpose="判断截止风险", basis_ref=deadline.basis_ref)
    })
    independent_deadline.validate_for_context(context)
