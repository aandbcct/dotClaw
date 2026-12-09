import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from dotclaw.assistant.context import AssistantContextReader
from dotclaw.assistant.models import AssistantInputRef
from dotclaw.personal_tasks.followup_models import (
    FollowupAction,
    FollowupCheckpointInput,
    FollowupDecisionV2,
    FollowupNodeDecisionV2,
    FollowupNodeKind,
    FollowupNodeOutcomeV2,
    FollowupSetInput,
    FollowupSource,
    FollowupSourceKind,
)
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.models import TaskDeadline
from dotclaw.personal_tasks.notification_service import NotificationService
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository

from .test_service import make_service


@pytest.mark.asyncio
async def test_time_context_maps_two_weeks_from_local_input_date(tmp_path):
    service, _, _ = await make_service(tmp_path / "assistant.sqlite3")
    reader = AssistantContextReader(service._repository, ZoneInfo("Asia/Shanghai"), False)
    input_ref = AssistantInputRef(
        run_id="weekday-run",
        message_id="weekday-message",
        created_at=datetime.fromisoformat("2026-12-31T18:00:00+00:00"),
    )

    context = json.loads(await reader.read(
        "personal", input_ref.run_id, input_ref.message_id, input_ref.created_at,
    ))
    time_context = context["time"]
    dates = time_context["date_weekday_reference"]

    assert time_context["business_timezone"] == "Asia/Shanghai"
    assert time_context["input_created_at"] == "2026-12-31T18:00:00.000000Z"
    assert time_context["input_local"] == "2027-01-01T02:00:00+08:00"
    assert len(dates) == 14
    assert dates[0] == {"date": "2027-01-01", "weekday": "周五", "days_from_input": 0}
    assert dates[3] == {"date": "2027-01-04", "weekday": "周一", "days_from_input": 3}
    assert dates[-1] == {"date": "2027-01-14", "weekday": "周四", "days_from_input": 13}


@pytest.mark.asyncio
async def test_current_input_notification_link_adds_only_its_followup_facts(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    path = tmp_path / "linked-followup.sqlite3"
    assistant_service, task_repository, _ = await make_service(path)
    zone = ZoneInfo("UTC")
    tasks = PersonalTaskService(task_repository, timezone=zone, clock=lambda: now)
    followups = FollowupService(SqliteFollowupRepository(path), timezone=zone, clock=lambda: now)
    task = await tasks.create(title="当前通知事务", deadline=TaskDeadline("date", date(2030, 1, 10)))
    await followups.set(
        FollowupSetInput(
            task_id=task.task.id,
            expected_task_version=task.task.version,
            expected_followup_version=None,
            agreement="完成后确认",
            first_checkpoint=FollowupCheckpointInput(
                kind=FollowupNodeKind.PROGRESS,
                at=now - timedelta(minutes=1),
                purpose="检查进度",
                explicit_time=False,
            ),
            source_quote="请跟进",
        ),
        FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id="source-input"),
        "set-linked",
    )
    check = await followups.prepare_check(task.task.id, now)
    await followups.bind_request(check.id, check.attempt, {"run_id": check.run_id}, now)
    await followups.mark_run_completed(check.id, check.attempt, now)
    node = check.input.due_checkpoints[0]
    applied = await followups.apply_check(
        check.id,
        FollowupDecisionV2(
            action=FollowupAction.CONTACT,
            reason="节点到期",
            evidence_refs=(task.task.id,),
            message="请更新进展",
            node_results=(FollowupNodeDecisionV2(
                node_id=node.id,
                outcome=FollowupNodeOutcomeV2.CONTACT,
                reason="节点到期",
            ),),
            next_plan=None,
            waiting_reason="等待用户反馈",
        ),
        now,
    )
    notifications = NotificationService(task_repository, clock=lambda: now)
    await notifications.bind_input_link("current-notification-reply", "personal", applied.notification_id)
    # 通知绑定复用接受事务；回滚后不得留下关联，也不得提前提交。
    connection = task_repository._connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        notifications.bind_input_link_in_connection(
            connection, "rolled-back-reply", "personal", applied.notification_id, now=now,
        )
        assert connection.in_transaction
        connection.rollback()
    finally:
        connection.close()
    assert await notifications.get_input_link("rolled-back-reply", "personal") is None
    reader = AssistantContextReader(
        assistant_service._repository,
        zone,
        False,
        notification_service=notifications,
    )

    current = json.loads(await reader.read(
        "personal",
        "reply-run", "current-notification-reply", now,
        reply_notification=await notifications.get_followup_message(applied.notification_id),
    ))
    previous = json.loads(await reader.read(
        "personal",
        "other-run", "unlinked-input", now,
    ))

    assert current["input_notification"]["id"] == applied.notification_id
    assert current["input_notification"]["task_ids"] == [task.task.id]
    assert [item["task_id"] for item in current["followups"]["items"]] == [task.task.id]
    assert current["pending_contacts"] == []
    assert previous["input_notification"] is None
    assert [item["task_id"] for item in previous["followups"]["items"]] == [task.task.id]
    assert previous["pending_contacts"][0]["notification_id"] == applied.notification_id
    assert previous["pending_contacts"][0]["members"][0]["task_version"] == task.task.version
    assert previous["pending_contacts"][0]["members"][0]["progress_sequence"] == 0


@pytest.mark.asyncio
async def test_notification_member_without_followup_arrangement_keeps_task_context(tmp_path):
    """旧通知关联的事务仍存在但没有跟进安排时，回复上下文仍可接受。"""
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    service, repository, _ = await make_service(tmp_path / "old-notification.sqlite3")
    tasks = PersonalTaskService(repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    created = await tasks.create(title="保留事务")
    with repository._connection_scope() as connection:
        cursor = connection.execute("INSERT INTO notifications(kind,created_at,title,body) VALUES('recovery_summary',?,'旧通知','只确认收到')", (now.isoformat(),))
        notification_id = cursor.lastrowid
        connection.execute("INSERT INTO notification_members VALUES(?,?,?,0,0)", (notification_id, created.task.id, created.task.title))
        connection.commit()
    notifications = NotificationService(repository, clock=lambda: now)
    reader = AssistantContextReader(service._repository, ZoneInfo("UTC"), False, notification_service=notifications)
    context = json.loads(await reader.read("personal", "reply-run", "reply-input", now,
        reply_notification=await notifications.get(notification_id)))
    assert context["input_notification"]["task_ids"] == [created.task.id]
    item = context["followups"]["items"][0]
    assert item["task_id"] == created.task.id and item["followup_mode"] is None
    assert item["followup_status"] is None and item["agreement"] is None
    assert (await tasks.get(created.task.id)).task.version == created.task.version
