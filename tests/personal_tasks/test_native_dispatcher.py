import asyncio
import threading
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from dotclaw.personal_tasks.followup_models import (
    FollowupAction,
    FollowupCheckpointInput,
    FollowupDecisionV2,
    FollowupNodeDecisionV2,
    FollowupNodeKind,
    FollowupNodeOutcomeV2,
    FollowupReportKind,
    FollowupSetInput,
    FollowupSource,
    FollowupSourceKind,
)
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.models import PersonalTaskStatus, TaskDeadline
from dotclaw.personal_tasks.native_notification_dispatcher import NativeNotificationDispatcher
from dotclaw.personal_tasks.notification_service import NotificationService
from dotclaw.personal_tasks.repository import NotificationDeliveryConflict
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


class RecordingNativePort:
    def __init__(self, failures: int = 0) -> None:
        self.calls: list[tuple[int, str, str, str]] = []
        self.failures = failures
        self.closed = False
        self._condition = threading.Condition()

    def deliver(self, notification_id: int, title: str, body: str, url: str) -> None:
        with self._condition:
            self.calls.append((notification_id, title, body, url))
            self._condition.notify_all()
        if self.failures:
            self.failures -= 1
            raise RuntimeError("native display failed")

    def close(self) -> None:
        self.closed = True

    def wait_for_calls(self, count: int) -> bool:
        with self._condition:
            return self._condition.wait_for(lambda: len(self.calls) >= count, timeout=5)

    def clear_calls(self) -> None:
        with self._condition:
            self.calls.clear()


async def _create_followup_notification(path, now: datetime) -> tuple[
    SqlitePersonalTaskRepository, PersonalTaskService, int
]:
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("UTC"))
    await repository.initialize(new_standalone=True)
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZoneInfo("UTC"), clock=lambda: now)
    task = await tasks.create(title="整理材料", deadline=TaskDeadline("date", date(2030, 1, 10)))
    source = FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id="native-test-input")
    configured = await followups.set(FollowupSetInput(task_id=task.task.id,
        expected_task_version=task.task.version, expected_followup_version=None,
        agreement="确认进展", first_checkpoint=FollowupCheckpointInput(
            kind=FollowupNodeKind.PROGRESS, at=now - timedelta(minutes=1), purpose="检查进展",
            explicit_time=False), source_quote="请跟进"), source, "native-test-set")
    check = await followups.prepare_check(task.task.id, now)
    await followups.bind_request(check.id, check.attempt, {"run_id": check.run_id, "prompt": "follow up"}, now)
    await followups.mark_run_completed(check.id, check.attempt, now)
    node = check.input.due_checkpoints[0]
    applied = await followups.apply_check(check.id, FollowupDecisionV2(
        action=FollowupAction.CONTACT, reason="到期检查", evidence_refs=(task.task.id,),
        message="材料准备得如何？", node_results=(FollowupNodeDecisionV2(
            node_id=node.id, outcome=FollowupNodeOutcomeV2.CONTACT, reason="进展节点到期"),),
        next_plan=None, waiting_reason="等待用户回应"), now)
    assert applied.notification_id is not None
    assert configured.arrangement.status.value == "active"
    return repository, tasks, applied.notification_id


async def _wait_for_call(port: RecordingNativePort, count: int) -> None:
    assert await asyncio.wait_for(asyncio.to_thread(port.wait_for_calls, count), timeout=6)


@pytest.mark.asyncio
async def test_native_dispatcher_delivers_once_and_persists_accepted(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    repository, _, notification_id = await _create_followup_notification(tmp_path / "native-once.sqlite3", now)
    service = NotificationService(repository, clock=lambda: now, native_enabled=True)
    port = RecordingNativePort()
    dispatcher = NativeNotificationDispatcher(service, port, "http://127.0.0.1:8765/")

    await dispatcher.start()
    await _wait_for_call(port, 1)
    await dispatcher.stop()
    notification = await service.get(notification_id)
    windows = next(delivery for delivery in notification.deliveries if delivery.channel == "windows")
    assert windows.status == "accepted"
    assert port.calls == [(notification_id, notification.title, "材料准备得如何？",
        f"http://127.0.0.1:8765/?workspace=assistant&notification={notification_id}")]

    await dispatcher.start()
    await dispatcher.stop()
    assert len(port.calls) == 1
    dispatcher.close()
    assert port.closed


@pytest.mark.asyncio
async def test_native_dispatcher_failure_retry_claim_conflict_and_stop(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    repository, tasks, notification_id = await _create_followup_notification(tmp_path / "native-retry.sqlite3", now)
    service = NotificationService(repository, clock=lambda: now, native_enabled=True)
    port = RecordingNativePort(failures=1)
    dispatcher = NativeNotificationDispatcher(service, port, "http://localhost:8765")

    await dispatcher.start()
    await _wait_for_call(port, 1)
    await dispatcher.stop()
    failed = await service.get(notification_id)
    old_claim = next(delivery for delivery in failed.deliveries if delivery.channel == "windows")
    assert old_claim.status == "failed"
    assert old_claim.attempt_count == 1

    port.clear_calls()
    await dispatcher.start()
    retried = await service.retry_native(notification_id)
    assert retried.status == "attempted"
    assert retried.claim_id != old_claim.claim_id
    assert retried.attempt_count == old_claim.attempt_count + 1
    await _wait_for_call(port, 1)
    await dispatcher.stop()

    delivered = await service.get(notification_id)
    current = next(delivery for delivery in delivered.deliveries if delivery.channel == "windows")
    assert current.status == "accepted"
    assert current.claim_id == retried.claim_id
    assert current.attempt_count == 2
    with pytest.raises(NotificationDeliveryConflict):
        await repository.report_notification_delivery(notification_id, claim_id=old_claim.claim_id,
            status="accepted", error=None, now=now, expected_channel="windows")

    ended = await tasks.change_status(task_id=delivered.members[0].task_id,
        status=PersonalTaskStatus.COMPLETED, expected_version=1)
    assert ended.task.status == PersonalTaskStatus.COMPLETED
    dispatcher.close()
