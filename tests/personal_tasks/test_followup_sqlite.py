from datetime import UTC, date, datetime, timedelta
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
    FollowupSkip,
)
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.models import PersonalTaskKind, PersonalTaskStatus, TaskDeadline, TaskPlanning
from dotclaw.personal_tasks.repository import PersonalTaskNotFound, PersonalTaskVersionConflict
from dotclaw.personal_tasks.service import InvalidPersonalTaskInput, PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository


def _source(now: datetime) -> FollowupSource:
    return FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id="input-1")


@pytest.mark.asyncio
async def test_followup_sqlite_setup_feedback_and_version_conflict(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "followup.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize()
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
async def test_followup_check_freezes_binds_applies_and_deduplicates_contacts(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "check.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize()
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
    await repository.initialize()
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

    active_again = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=stopped.arrangement.version,
        agreement="重新启用", source_quote="继续跟进"), _source(now), "set-again")
    assert active_again.arrangement.status == FollowupStatus.ACTIVE

    ended = await followups.record_feedback(FollowupFeedbackInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=active_again.arrangement.version,
        report=FollowupReportKind.COMPLETED, source_quote="已经提交"), _source(now), "done-1")
    assert ended.task.status == PersonalTaskStatus.COMPLETED.value
    assert ended.arrangement.status == FollowupStatus.STOPPED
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
    await tasks.delete(task.task.id, expected_version=cancelled.task.version)
    with pytest.raises(PersonalTaskNotFound):
        await followups.get(task.task.id)


@pytest.mark.asyncio
async def test_followup_event_feedback_rejection_rolls_back(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "event.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize()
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
    await repository.initialize()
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
    assert retry.id != failed.id
    assert retry.run_id.startswith(f"followup-{retry.id}-")
    assert (await followups.load_check(failed.id)).state.value == "stale"


@pytest.mark.asyncio
async def test_followup_stale_snapshot_v2_wait_and_preferences(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "stale.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize()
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
    node = next_check.input.due_checkpoints[0]
    decision = FollowupDecisionV2(action=FollowupAction.WAIT, reason="稍后再看", evidence_refs=(),
        node_results=(FollowupNodeDecisionV2(node_id=node.id, outcome=FollowupNodeOutcomeV2.WAIT, reason="等待材料"),),
        next_plan=None, waiting_reason="等待用户提供材料")
    bound = await followups.bind_request(next_check.id, next_check.attempt,
        {"run_id": next_check.run_id, "prompt": "defer"}, now)
    await followups.mark_run_completed(bound.id, bound.attempt, now)
    applied = await followups.apply_check(next_check.id, decision, now)
    assert applied.notification_id is None
    assert applied.check.state.value == "applied"
    assert all(checkpoint.kind != FollowupNodeKind.PROGRESS
        for checkpoint in (await followups.get(task.task.id)).arrangement.checkpoints)
