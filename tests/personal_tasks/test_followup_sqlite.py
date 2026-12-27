from datetime import UTC, date, datetime, timedelta
import json
import sqlite3
from zoneinfo import ZoneInfo

import pytest

from dotclaw.personal_tasks.followup_models import (
    FollowupAction,
    FollowupCheckpointInput,
    FollowupDecisionV2,
    FollowupFeedbackInput,
    FollowupNodeDecisionV2,
    FollowupNodeKind,
    FollowupNodeOutcomeV2,
    FollowupReportKind,
    FollowupSetInput,
    FollowupSource,
    FollowupSourceKind,
    FollowupStatus,
    FollowupStopInput,
    FollowupContactPreferenceSnapshot,
    FollowupNextContact,
    FollowupNextPlan,
    InvalidFollowupDecision,
    FollowupSkip,
)
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.models import PersonalTaskKind, PersonalTaskStatus, TaskDeadline, TaskPlanning
from dotclaw.personal_tasks.repository import PersonalTaskNotFound, PersonalTaskVersionConflict
from dotclaw.personal_tasks.service import InvalidPersonalTaskInput, PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository


def _source(now: datetime, input_message_id: str = "input-1") -> FollowupSource:
    return FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id=input_message_id)


@pytest.mark.asyncio
async def test_followup_sqlite_setup_feedback_and_version_conflict(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "followup.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)

    task = await tasks.create(title="整理报告")
    with pytest.raises(InvalidPersonalTaskInput, match="缺少截止"):
        await followups.set(FollowupSetInput(task_id=task.task.id, expected_task_version=1,
            expected_followup_version=None, agreement="适时确认", source_quote="请跟进"), _source(now), "set-1")

    task = await tasks.update(task.task.id, title="整理报告", description="", deadline=
        TaskDeadline("date", date(2030, 1, 10)), expected_version=task.task.version)
    arrangement = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=None,
        agreement="适时确认", source_quote="请跟进"), _source(now), "set-2")
    assert arrangement.arrangement.status == FollowupStatus.ACTIVE
    assert arrangement.arrangement.checkpoints

    feedback = FollowupFeedbackInput(task_id=task.task.id, expected_task_version=task.task.version,
        expected_followup_version=arrangement.arrangement.version, report=FollowupReportKind.NOT_DONE,
        source_quote="尚未完成", summary="已整理一半", blocker="等材料",
        contact_after=now + timedelta(days=2), deadline=TaskDeadline("date", date(2030, 1, 12)))
    updated = await followups.record_feedback(feedback, _source(now), "feedback-1")
    assert updated.progress.sequence == 1
    assert updated.progress.summary == "已整理一半"
    assert updated.progress.blocker == "等材料"
    assert updated.task.deadline == "2030-01-12"
    assert updated.arrangement.contact_after == now + timedelta(days=2)
    assert updated.arrangement.version == arrangement.arrangement.version + 1
    repeated = await followups.record_feedback(feedback, _source(now), "feedback-1")
    assert repeated.progress.sequence == 1

    cleared = await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
        expected_task_version=updated.task.version, expected_followup_version=updated.arrangement.version,
        report=FollowupReportKind.UPDATED, source_quote="时间调整", summary="继续整理",
        deadline=None, scheduled_time=None, contact_after=None), _source(now), "feedback-clear")
    assert cleared.task.deadline is None
    assert cleared.task.scheduled_time is None
    assert cleared.arrangement.contact_after is None
    assert cleared.progress.sequence == 2

    with pytest.raises(PersonalTaskVersionConflict):
        await followups.record_feedback(feedback, _source(now), "feedback-stale")
    assert (await followups.get(task.task.id)).progress.sequence == 2


@pytest.mark.asyncio
async def test_feedback_next_contact_review_priority_and_window_independence(tmp_path):
    timezone = ZoneInfo("Asia/Shanghai")
    now = datetime(2030, 1, 2, 10, tzinfo=timezone)
    path = tmp_path / "next-contact.sqlite3"
    repository = SqlitePersonalTaskRepository(path, timezone)
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=timezone, clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=timezone, clock=lambda: now)
    task = await tasks.create(title="准备笔试", deadline=TaskDeadline("date", date(2030, 1, 10)))
    configured = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=None, agreement="关注结果",
        first_checkpoint=FollowupCheckpointInput(kind=FollowupNodeKind.PROGRESS,
            at=now-timedelta(minutes=1), purpose="核对结果", explicit_time=False), source_quote="请跟进"),
        _source(now), "next-contact-set")
    contact_at = datetime(2030, 1, 3, 14, tzinfo=timezone)
    lower_bound = datetime(2030, 1, 3, 9, tzinfo=timezone)
    feedback = FollowupFeedbackInput(task_id=task.task.id, expected_task_version=task.task.version,
        expected_followup_version=configured.arrangement.version, report=FollowupReportKind.UPDATED,
        source_quote="今天笔试已考完", summary="等待结果", contact_after=lower_bound,
        next_contact=FollowupNextContact(at=contact_at, purpose="询问成绩"))
    updated = await followups.record_feedback(feedback, _source(now, "next-contact-source"), "next-contact-feedback")
    assert updated.progress.sequence == 1
    assert updated.task.deadline == "2030-01-10"
    assert updated.arrangement.contact_after == lower_bound.astimezone(UTC)
    assert updated.arrangement.next_check_at == now.astimezone(UTC)
    assert updated.arrangement.waiting.value == "checkpoint"
    assert updated.arrangement.next_action_reason == "已记录，正在安排下一步"
    assert all(node.kind != FollowupNodeKind.PROGRESS for node in updated.arrangement.checkpoints)
    review = next(node for node in updated.arrangement.checkpoints if node.kind == FollowupNodeKind.REVIEW)
    slot = next(node for node in updated.arrangement.checkpoints if node.basis_ref.startswith(f"next-contact:{task.task.id}:"))
    assert review.at == now.astimezone(UTC) and review.basis_ref == f"progress:{updated.progress.id}"
    assert slot.at == contact_at.astimezone(UTC) and slot.purpose == "询问成绩" and slot.explicit_time
    assert await followups.list_due(now=now.astimezone(UTC)) == (task.task.id,)
    replay = await followups.record_feedback(feedback, _source(now, "next-contact-source"), "next-contact-feedback")
    assert replay.progress.sequence == 1
    assert replay.arrangement.version == updated.arrangement.version
    assert sum(node.basis_ref.startswith(f"next-contact:{task.task.id}:") for node in replay.arrangement.checkpoints) == 1
    check = await followups.prepare_check(task.task.id, now.astimezone(UTC))
    assert not isinstance(check, FollowupSkip)
    assert check.input.contact_allowed_at == lower_bound.astimezone(UTC)


@pytest.mark.asyncio
async def test_future_next_contact_blocks_early_review_contact_but_allows_wait(tmp_path):
    timezone = ZoneInfo("Asia/Shanghai")
    now = datetime(2030, 1, 2, 10, tzinfo=timezone)
    path = tmp_path / "next-contact-review-guard.sqlite3"
    repository = SqlitePersonalTaskRepository(path, timezone)
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=timezone, clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=timezone, clock=lambda: now)
    task = await tasks.create(title="等待考试结果", deadline=TaskDeadline("date", date(2030, 1, 10)))
    configured = await followups.set(FollowupSetInput(
        task_id=task.task.id, expected_task_version=task.task.version,
        expected_followup_version=None, agreement="按约定时间询问结果",
        first_checkpoint=FollowupCheckpointInput(kind=FollowupNodeKind.PROGRESS,
            at=now-timedelta(minutes=1), purpose="内部确认是否有新结果", explicit_time=False),
        source_quote="请跟进"), _source(now), "review-guard-set")
    future_contact = now + timedelta(days=1, hours=4)
    await followups.record_feedback(FollowupFeedbackInput(
        task_id=task.task.id, expected_task_version=task.task.version,
        expected_followup_version=configured.arrangement.version,
        report=FollowupReportKind.UPDATED, source_quote="今天刚考完", summary="等待结果",
        next_contact=FollowupNextContact(at=future_contact, purpose="明天下午询问结果")),
        _source(now, "review-guard-feedback"), "review-guard-feedback")
    check = await followups.prepare_check(task.task.id, now.astimezone(UTC))
    assert check.input.due_checkpoints[0].kind == FollowupNodeKind.REVIEW
    bound = await followups.bind_request(check.id, check.attempt,
        {"run_id": check.run_id, "prompt": "strict v2 test"}, now.astimezone(UTC))
    await followups.mark_run_completed(bound.id, bound.attempt, now.astimezone(UTC))
    early_contact = FollowupDecisionV2(
        action=FollowupAction.CONTACT, reason="询问进展", evidence_refs=(), message="有结果了吗？",
        node_results=(FollowupNodeDecisionV2(node_id=check.input.due_checkpoints[0].id,
            outcome=FollowupNodeOutcomeV2.CONTACT, reason="直接询问"),),
        next_plan=None, waiting_reason="等待明确联系时间",
    )
    with pytest.raises(InvalidFollowupDecision, match="明确联系时间前"):
        await followups.apply_check(check.id, early_contact, now.astimezone(UTC))
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM notifications WHERE kind='followup'").fetchone()[0] == 0
    assert (await followups.load_check(check.id)).state.value == "running"

    wait = FollowupDecisionV2(
        action=FollowupAction.WAIT, reason="内部审视后继续等", evidence_refs=(), message=None,
        node_results=(FollowupNodeDecisionV2(node_id=check.input.due_checkpoints[0].id,
            outcome=FollowupNodeOutcomeV2.WAIT, reason="尚未到约定询问时间"),),
        next_plan=None, waiting_reason="等待明天下午约定时间",
    )
    applied = await followups.apply_check(check.id, wait, now.astimezone(UTC))
    assert applied.check.state.value == "applied"
    assert applied.notification_id is None
    final = await followups.get(task.task.id)
    slot = next(node for node in final.arrangement.checkpoints if node.basis_ref.startswith("next-contact:"))
    assert slot.at == future_contact.astimezone(UTC)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM notifications WHERE kind='followup'").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_next_contact_omitted_retains_slot_null_cancels_only_its_slot(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "next-contact-slots.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    task = await tasks.create(title="交付材料", deadline=TaskDeadline("date", date(2030, 1, 10)))
    configured = await followups.set(FollowupSetInput(task_id=task.task.id, expected_task_version=task.task.version,
        expected_followup_version=None, agreement="确认交付", first_checkpoint=FollowupCheckpointInput(
            kind=FollowupNodeKind.USER_TIME, at=now+timedelta(hours=4), purpose="确认同事安排", explicit_time=True),
        source_quote="提醒我"), _source(now), "slots-set-1")
    configured = await followups.set(FollowupSetInput(task_id=task.task.id, expected_task_version=task.task.version,
        expected_followup_version=configured.arrangement.version, agreement="确认交付",
        first_checkpoint=FollowupCheckpointInput(kind=FollowupNodeKind.USER_TIME,
            at=now+timedelta(hours=5), purpose="确认供应商安排", explicit_time=True), source_quote="也要确认供应商"),
        _source(now), "slots-set-2")
    scheduled = await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=configured.arrangement.version,
        report=FollowupReportKind.UPDATED, source_quote="已发出材料", summary="等待回执",
        next_contact=FollowupNextContact(at=now+timedelta(days=1), purpose="确认回执")),
        _source(now), "slots-schedule")
    slot_basis = f"next-contact:{task.task.id}:"
    assert sum(node.basis_ref.startswith(slot_basis) for node in scheduled.arrangement.checkpoints) == 1
    omitted = await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
        expected_task_version=scheduled.task.version, expected_followup_version=scheduled.arrangement.version,
        report=FollowupReportKind.NOT_DONE, source_quote="尚未收到回执", summary="等待同事处理"),
        _source(now), "slots-omitted")
    assert sum(node.basis_ref.startswith(slot_basis) for node in omitted.arrangement.checkpoints) == 1
    assert omitted.arrangement.consecutive_not_done == 1
    assert sum(node.kind == FollowupNodeKind.USER_TIME and not node.basis_ref.startswith(slot_basis)
        for node in omitted.arrangement.checkpoints) == 2
    cancelled = await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
        expected_task_version=omitted.task.version, expected_followup_version=omitted.arrangement.version,
        report=FollowupReportKind.UPDATED, source_quote="已收到回执", summary="完成核对", next_contact=None),
        _source(now), "slots-cancel")
    assert not any(node.basis_ref.startswith(slot_basis) for node in cancelled.arrangement.checkpoints)
    assert sum(node.kind == FollowupNodeKind.USER_TIME for node in cancelled.arrangement.checkpoints) == 2
    assert cancelled.arrangement.next_check_at == now


@pytest.mark.asyncio
async def test_next_contact_lower_bound_conflict_rolls_back_all_feedback_writes(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "next-contact-conflict.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    task = await tasks.create(title="提交申请", deadline=TaskDeadline("date", date(2030, 1, 10)))
    configured = await followups.set(FollowupSetInput(task_id=task.task.id, expected_task_version=task.task.version,
        expected_followup_version=None, agreement="跟进提交", first_checkpoint=FollowupCheckpointInput(
            kind=FollowupNodeKind.PROGRESS, at=now-timedelta(minutes=1), purpose="检查材料", explicit_time=False),
        source_quote="请跟进"), _source(now), "conflict-set")
    check = await followups.prepare_check(task.task.id, now)
    contact_at = now + timedelta(days=1, hours=4)
    lower_bound = now + timedelta(days=1, hours=5)
    with pytest.raises(InvalidPersonalTaskInput, match="联系下限"):
        await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
            expected_task_version=task.task.version, expected_followup_version=configured.arrangement.version,
            report=FollowupReportKind.UPDATED, source_quote="有进展", summary="有进展", contact_after=lower_bound,
            deadline=TaskDeadline("date", date(2030, 1, 11)),
            next_contact=FollowupNextContact(at=contact_at, purpose="明天下午询问")), _source(now), "conflict-feedback")
    unchanged = await followups.get(task.task.id)
    assert unchanged.progress is None
    assert unchanged.arrangement.version == configured.arrangement.version
    assert unchanged.arrangement.contact_after is None
    assert unchanged.task.deadline == "2030-01-10"
    assert (await followups.load_check(check.id)).state.value == "pending"
    with pytest.raises(InvalidPersonalTaskInput, match="真实用户输入"):
        await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
            expected_task_version=task.task.version, expected_followup_version=configured.arrangement.version,
            report=FollowupReportKind.UPDATED, source_quote="不是用户输入", summary="进展",
            next_contact=FollowupNextContact(at=now+timedelta(days=2), purpose="询问")),
            FollowupSource(FollowupSourceKind.TASK_CHANGE, now, task_version=task.task.version), "fake-source")


@pytest.mark.asyncio
async def test_progress_basis_aliases_share_review_budget(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "progress-basis-budget.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    task = await tasks.create(title="准备面试", deadline=TaskDeadline("date", date(2030, 1, 10)))
    configured = await followups.set(FollowupSetInput(task_id=task.task.id, expected_task_version=task.task.version,
        expected_followup_version=None, agreement="关注结果", first_checkpoint=FollowupCheckpointInput(
            kind=FollowupNodeKind.PROGRESS, at=now-timedelta(minutes=1), purpose="核对", explicit_time=False),
        source_quote="跟进"), _source(now), "progress-basis-set")
    detail = await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=configured.arrangement.version,
        report=FollowupReportKind.UPDATED, source_quote="参加了面试", summary="等待结果"),
        _source(now, "progress-feedback-source"), "progress-basis-feedback")
    raw_basis = detail.progress.id
    canonical_basis = f"progress:{raw_basis}"
    current_now = now
    for count, basis in ((1, raw_basis), (2, canonical_basis), (3, raw_basis)):
        check = await followups.prepare_check(task.task.id, current_now)
        assert not isinstance(check, FollowupSkip)
        assert check.input.arrangement.review_basis == canonical_basis
        assert all(node.basis_ref == canonical_basis for node in check.input.due_checkpoints
            if node.kind == FollowupNodeKind.REVIEW)
        bound = await followups.bind_request(check.id, check.attempt,
            {"run_id":check.run_id,"prompt":"审视同一进展"}, current_now)
        await followups.mark_run_completed(bound.id, bound.attempt, current_now)
        decision = FollowupDecisionV2(action=FollowupAction.WAIT, reason="等待更多事实", evidence_refs=(),
            node_results=tuple(FollowupNodeDecisionV2(node_id=node.id,
                outcome=FollowupNodeOutcomeV2.WAIT, reason="没有新信息") for node in check.input.due_checkpoints),
            next_plan=FollowupNextPlan(at=current_now+timedelta(seconds=61), purpose="继续确认", basis_ref=basis),
            waiting_reason="等待新事实")
        await followups.apply_check(check.id, decision, current_now)
        arrangement = (await followups.get(task.task.id)).arrangement
        assert arrangement.review_count == count
        assert arrangement.review_basis == canonical_basis
        if count < 3:
            current_now = current_now + timedelta(seconds=62)
        else:
            assert not any(node.kind == FollowupNodeKind.REVIEW for node in arrangement.checkpoints)
            assert arrangement.next_action_reason == "暂未形成新的联系依据，等待新信息"


@pytest.mark.asyncio
async def test_progress_contact_aliases_cannot_create_second_contact(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "progress-basis-contact.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    task = await tasks.create(title="等待面试结果", deadline=TaskDeadline("date", date(2030, 1, 10)))
    configured = await followups.set(FollowupSetInput(task_id=task.task.id, expected_task_version=task.task.version,
        expected_followup_version=None, agreement="关注结果", first_checkpoint=FollowupCheckpointInput(
            kind=FollowupNodeKind.PROGRESS, at=now-timedelta(minutes=1), purpose="核对", explicit_time=False),
        source_quote="跟进"), _source(now), "progress-contact-set")
    detail = await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=configured.arrangement.version,
        report=FollowupReportKind.UPDATED, source_quote="已参加面试", summary="等通知"),
        _source(now, "progress-contact-source"), "progress-contact-feedback")
    progress_id = detail.progress.id
    check = await followups.prepare_check(task.task.id, now)
    bound = await followups.bind_request(check.id, check.attempt, {"run_id":check.run_id,"prompt":"第一次询问"}, now)
    await followups.mark_run_completed(bound.id, bound.attempt, now)
    review = next(node for node in check.input.due_checkpoints if node.kind == FollowupNodeKind.REVIEW)
    first_decision = FollowupDecisionV2(action=FollowupAction.CONTACT, reason="礼貌询问", evidence_refs=(), message="面试结果如何？",
        node_results=tuple(FollowupNodeDecisionV2(node_id=node.id, outcome=FollowupNodeOutcomeV2.CONTACT, reason="基于进展")
            if node.kind == FollowupNodeKind.REVIEW else FollowupNodeDecisionV2(node_id=node.id, outcome=FollowupNodeOutcomeV2.WAIT, reason="等待")
            for node in check.input.due_checkpoints), next_plan=None, waiting_reason="等待回复")
    first = await followups.apply_check(check.id, first_decision, now)
    assert first.notification_id is not None
    legacy_basis = progress_id
    legacy_node = {"id":"legacy-progress-review", "kind":"review", "at":SqliteFollowupRepository._stamp(now+timedelta(minutes=1)),
        "purpose":"旧版依据格式", "basis_ref":legacy_basis, "explicit_time":False}
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE attentions SET checkpoints_json=?,next_check_at=?,waiting='checkpoint',version=version+1 WHERE kind='task_progress' AND task_id=?",
            (json.dumps([legacy_node]), SqliteFollowupRepository._stamp(now+timedelta(minutes=1)), task.task.id))
    next_now = now + timedelta(minutes=1)
    second_check = await followups.prepare_check(task.task.id, next_now)
    assert second_check.input.already_contacted == ((FollowupNodeKind.REVIEW, f"progress:{progress_id}"),)
    bound = await followups.bind_request(second_check.id, second_check.attempt,
        {"run_id":second_check.run_id,"prompt":"不得改写依据重复询问"}, next_now)
    await followups.mark_run_completed(bound.id, bound.attempt, next_now)
    repeated = FollowupDecisionV2(action=FollowupAction.CONTACT, reason="同一事实", evidence_refs=(), message="有结果了吗？",
        node_results=(FollowupNodeDecisionV2(node_id=second_check.input.due_checkpoints[0].id,
            outcome=FollowupNodeOutcomeV2.CONTACT, reason="同一事实"),), next_plan=None, waiting_reason="等待")
    with pytest.raises(InvalidFollowupDecision, match="已联系"):
        await followups.apply_check(second_check.id, repeated, next_now)
    after = await followups.get(task.task.id)
    assert len(after.recent_contacts) == 1


@pytest.mark.asyncio
async def test_followup_check_freezes_binds_applies_and_deduplicates_contacts(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "check.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    task = await tasks.create(title="写总结", deadline=TaskDeadline("date", date(2030, 1, 10)))
    set_result = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=None,
        agreement="完成后确认", first_checkpoint=FollowupCheckpointInput(
            kind=FollowupNodeKind.PROGRESS, at=now - timedelta(minutes=1), purpose="检查进展",
            explicit_time=False), source_quote="请跟进"), _source(now), "set-check")

    check = await followups.prepare_check(task.task.id, now)
    assert check.run_id.startswith(f"followup-{check.id}-")
    assert check.input.task.version == task.task.version
    assert check.input.arrangement.version == set_result.arrangement.version
    frozen_request = {"run_id": check.run_id, "prompt": "完整冻结请求"}
    bound = await followups.bind_request(check.id, check.attempt, frozen_request, now)
    assert bound.request == frozen_request
    validated = await followups.validate_check(check.id, check.attempt, now)
    assert validated == bound
    with pytest.raises(ValueError, match="可绑定完整请求"):
        await followups.bind_request(check.id, check.attempt,
            {"run_id": "different", "prompt": "覆盖请求"}, now)
    assert (await followups.load_check(check.id)).request == frozen_request
    completed = await followups.mark_run_completed(check.id, check.attempt, now)
    assert completed.attempts[-1].outcome == "completed"
    node = check.input.due_checkpoints[0]
    decision = FollowupDecisionV2(action=FollowupAction.CONTACT, reason="需要确认",
        evidence_refs=(task.task.id,), message="进展如何？", node_results=(FollowupNodeDecisionV2(
            node_id=node.id, outcome=FollowupNodeOutcomeV2.CONTACT, reason="节点到期"),), next_plan=None, waiting_reason="等待用户回应")
    applied = await followups.apply_check(check.id, decision, now)
    assert applied.notification_id is not None
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT attention_id,before_version,after_version FROM check_attentions WHERE check_id=?", (check.id,)
        ).fetchall() == [(f"task:{task.task.id}", check.followup_version, check.followup_version + 1)]
    assert applied.check.state.value == "applied"
    detail = await followups.get(task.task.id)
    assert detail.recent_contacts[0].notification_id == applied.notification_id
    assert detail.recent_contacts[0].body == "进展如何？"
    assert (await followups.prepare_check(task.task.id, now)).reason == "not_due"


@pytest.mark.asyncio
async def test_followup_stop_reopen_and_feedback_terminal_state(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "states.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    task = await tasks.create(title="提交申请", deadline=TaskDeadline("date", date(2030, 1, 10)))
    active = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=None,
        agreement="提交后停止", source_quote="请跟进"), _source(now), "set-state")
    stopped = await followups.stop(FollowupStopInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=active.arrangement.version,
        source_quote="先暂停"), _source(now), "stop-1")
    assert stopped.arrangement.status == FollowupStatus.STOPPED
    stopped_feedback = await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=stopped.arrangement.version,
        report=FollowupReportKind.UPDATED, source_quote="目前有进展", summary="反馈已记录"),
        _source(now), "stopped-feedback")
    assert stopped_feedback.arrangement.status == FollowupStatus.STOPPED
    assert stopped_feedback.arrangement.waiting.value == "none"
    assert stopped_feedback.arrangement.checkpoints == ()

    active_again = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=stopped_feedback.arrangement.version,
        agreement="重新启用", source_quote="继续跟进"), _source(now), "set-again")
    assert active_again.arrangement.status == FollowupStatus.ACTIVE

    ended = await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=active_again.arrangement.version,
        report=FollowupReportKind.COMPLETED, source_quote="已经提交"), _source(now), "done-1")
    assert ended.task.status == PersonalTaskStatus.COMPLETED.value
    assert ended.arrangement.status == FollowupStatus.STOPPED
    assert ended.arrangement.checkpoints == ()
    reopened = await tasks.change_status(task.task.id, status=PersonalTaskStatus.PENDING,
        expected_version=ended.task.version)
    assert reopened.task.status == PersonalTaskStatus.PENDING
    stopped_again = await followups.get(task.task.id)
    assert stopped_again.arrangement.status == FollowupStatus.STOPPED
    active_again = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=reopened.task.version,
        expected_followup_version=stopped_again.arrangement.version,
        agreement="重新跟进", source_quote="继续"), _source(now), "reactivate")
    cancelled = await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
        expected_task_version=active_again.task.version,
        expected_followup_version=active_again.arrangement.version,
        report=FollowupReportKind.CANCELLED, source_quote="取消"), _source(now), "cancel-1")
    assert cancelled.task.status == PersonalTaskStatus.CANCELLED.value
    assert cancelled.arrangement.status == FollowupStatus.STOPPED
    assert cancelled.arrangement.checkpoints == ()
    await tasks.delete(task.task.id, expected_version=cancelled.task.version)
    with pytest.raises(PersonalTaskNotFound):
        await followups.get(task.task.id)


@pytest.mark.asyncio
async def test_followup_event_feedback_rejection_rolls_back(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "event.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    task = await tasks.create(title="参加会议", planning=TaskPlanning(PersonalTaskKind.EVENT,
        event_time=TaskDeadline("datetime", now + timedelta(days=2))))
    configured = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=None,
        agreement="会后确认", source_quote="请跟进"), _source(now), "event-set")

    with pytest.raises(InvalidPersonalTaskInput, match="事件不能设置"):
        await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
            expected_task_version=task.task.version,
            expected_followup_version=configured.arrangement.version,
            report=FollowupReportKind.UPDATED, source_quote="更新执行时间",
            scheduled_time=TaskDeadline("date", date(2030, 1, 5))), _source(now), "event-feedback")

    current = await followups.get(task.task.id)
    assert current.progress is None
    assert current.task.version == task.task.version
    assert current.arrangement.version == configured.arrangement.version


@pytest.mark.asyncio
async def test_followup_failure_manual_retry_uses_windows_safe_run_id(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "retry.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    task = await tasks.create(title="核对材料", deadline=TaskDeadline("date", date(2030, 1, 10)))
    configured = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=None,
        agreement="及时确认", first_checkpoint=FollowupCheckpointInput(
            kind=FollowupNodeKind.PROGRESS, at=now - timedelta(minutes=1), purpose="核对",
            explicit_time=False), source_quote="请跟进"), _source(now), "retry-set")
    failed = await followups.prepare_check(task.task.id, now)
    await followups.bind_request(failed.id, failed.attempt, {"run_id": failed.run_id, "prompt": "check"}, now)
    await followups.fail_check(failed.id, "model_error", "临时失败", now)

    retry = await followups.retry_latest(task.task.id, task.task.version,
        configured.arrangement.version, now)
    assert retry.input.check_id == retry.id
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT strategy,trigger_kind,trigger_key,attention_id,previous_check_id FROM followup_checks WHERE id=?",
            (retry.id,),
        ).fetchone() == ("task", "task_due", retry.id, f"task:{task.task.id}", failed.id)
    assert retry.id != failed.id
    assert retry.run_id.startswith(f"followup-{retry.id}-")
    assert (await followups.load_check(failed.id)).state.value == "stale"


@pytest.mark.asyncio
async def test_followup_stale_snapshot_v2_wait_and_preferences(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "stale.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    preference = await followups.update_preferences(FollowupContactPreferenceSnapshot("08:00", "19:00", 1), expected_version=1)
    assert preference.version == 2
    assert (await followups.get_preferences()).window_start == "08:00"

    task = await tasks.create(title="准备材料", deadline=TaskDeadline("date", date(2030, 1, 10)))
    configured = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=None,
        agreement="继续确认", first_checkpoint=FollowupCheckpointInput(
            kind=FollowupNodeKind.PROGRESS, at=now - timedelta(minutes=1), purpose="进展",
            explicit_time=False), source_quote="请跟进"), _source(now), "set-stale")
    check = await followups.prepare_check(task.task.id, now)
    stale_feedback = await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=configured.arrangement.version,
        report=FollowupReportKind.UPDATED, source_quote="有进展", summary="整理中"),
        _source(now), "feedback-stale-check")
    assert stale_feedback.progress.sequence == 1
    assert await followups.validate_check(check.id, check.attempt, now) == FollowupSkip("stale")
    stale_decision = FollowupDecisionV2(action=FollowupAction.WAIT, reason="旧检查已失效", evidence_refs=(),
        node_results=tuple(FollowupNodeDecisionV2(node_id=node.id, outcome=FollowupNodeOutcomeV2.WAIT,
            reason="反馈版本更新") for node in check.input.due_checkpoints), next_plan=None, waiting_reason="采用新事实")
    stale_apply = await followups.apply_check(check.id, stale_decision, now)
    assert stale_apply.check.state.value == "stale"
    assert stale_apply.notification_id is None

    refreshed = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=stale_feedback.task.version,
        expected_followup_version=stale_feedback.arrangement.version,
        agreement="继续确认", first_checkpoint=FollowupCheckpointInput(
            kind=FollowupNodeKind.PROGRESS, at=now - timedelta(minutes=1), purpose="再次检查",
            explicit_time=False), source_quote="继续跟进"), _source(now), "set-after-feedback")
    next_check = await followups.prepare_check(task.task.id, now)
    assert not isinstance(next_check, FollowupSkip)
    decision = FollowupDecisionV2(action=FollowupAction.WAIT, reason="稍后再看", evidence_refs=(),
        node_results=tuple(FollowupNodeDecisionV2(node_id=node.id, outcome=FollowupNodeOutcomeV2.WAIT, reason="等待材料")
            for node in next_check.input.due_checkpoints),
        next_plan=None, waiting_reason="等待用户提供材料")
    bound = await followups.bind_request(next_check.id, next_check.attempt,
        {"run_id": next_check.run_id, "prompt": "defer"}, now)
    await followups.mark_run_completed(bound.id, bound.attempt, now)
    applied = await followups.apply_check(next_check.id, decision, now)
    assert applied.notification_id is None
    assert applied.check.state.value == "applied"
    assert all(checkpoint.kind != FollowupNodeKind.PROGRESS
        for checkpoint in (await followups.get(task.task.id)).arrangement.checkpoints)


@pytest.mark.asyncio
async def test_task_followup_leaves_watch_checks_and_reports_alone(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "isolated.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    task_id = (await tasks.create(title="参加面试")).task.id
    stamp = now.isoformat()
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO attentions(id,owner,kind,goal_key,goal,task_id,end_condition,status,version,created_at,updated_at) "
            "VALUES('result','personal','watch','result','等待结果',?,'收到结果','active',1,?,?)",
            (task_id, stamp, stamp),
        )
        connection.executemany(
            "INSERT INTO followup_checks(id,task_id,state,attempt,attempts_json,created_at,updated_at,"
            "strategy,trigger_kind,trigger_key,attention_id) VALUES(?,?,?,1,'[]',?,?,'awareness','watch_due',?,'result')",
            [(key, task_id, state, stamp, stamp, key) for key, state in (("w1", "applied"), ("w2", "pending"))],
        )
        report = connection.execute(
            "INSERT INTO notifications(kind,followup_check_id,contact_keys_json,created_at,title,body) "
            "VALUES('followup','w1','[]',?,'结果','仍在等待')", (stamp,),
        ).lastrowid
        connection.execute("UPDATE followup_checks SET notification_id=? WHERE id='w1'", (report,))
        connection.execute("INSERT INTO notification_members VALUES(?,?,'参加面试',0,0)", (report, task_id))
    assert (await followups.get(task_id)).arrangement is None
    assert await followups.list_recoverable() == ()
    with pytest.raises(PersonalTaskNotFound):
        await followups.load_check("w2")
    active = await followups.set(FollowupSetInput(
        task_id=task_id, expected_task_version=1, expected_followup_version=None,
        agreement="确认参会", source_quote="请跟进", first_checkpoint=FollowupCheckpointInput(
            kind=FollowupNodeKind.PROGRESS, at=now - timedelta(minutes=1), purpose="询问进展", explicit_time=False,
        )), _source(now), "set-isolated")
    assert active.recent_contacts == ()
    assert await followups.list_due(now=now) == (task_id,)
    check = await followups.prepare_check(task_id, now)
    assert check.input.recent_contacts == ()
    await followups.stop(FollowupStopInput(
        task_id=task_id, expected_task_version=1, expected_followup_version=active.arrangement.version,
        source_quote="停止进度跟进"), _source(now), "stop-isolated")
    assert (await followups.load_check(check.id)).state.value == "stale"
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT status,version FROM attentions WHERE id='result'").fetchone() == ("active", 1)
        assert connection.execute("SELECT state FROM followup_checks WHERE id='w2'").fetchone() == ("pending",)
        assert connection.execute("SELECT superseded_at FROM notifications WHERE id=?", (report,)).fetchone() == (None,)
