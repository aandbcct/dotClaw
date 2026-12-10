import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from dotclaw.channel.web.app import create_app
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.notification_service import NotificationService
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
    FollowupNextContact,
)
from dotclaw.personal_tasks.models import PersonalTaskStatus, TaskDeadline
from dotclaw.personal_tasks.reminder_service import ReminderService
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.assistant.context import AssistantContextReader
from dotclaw.assistant.schemas import FollowupFeedbackToolInput, FollowupGetInput
from dotclaw.runtime.domain.facts import MessageRole, RunMessage, RunMessageKind
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.channel.web.followup_schemas import FollowupFeedbackRequest
from tests.assistant.test_service import make_service
from tests.runtime_v2.pa5_test_support import assistant_chat_scope


@pytest.mark.asyncio
async def test_followup_web_writes_are_strict_idempotent_and_persisted(tmp_path):
    now = datetime(2032, 4, 5, 12, tzinfo=UTC)
    path = tmp_path / "followup-web.sqlite3"
    assistant_service, repository, _ = await make_service(path)
    zone = ZoneInfo("UTC")
    host = SimpleNamespace(
        assistant_service=assistant_service,
        personal_task_service=PersonalTaskService(repository, timezone=zone, clock=lambda: now),
        reminder_service=ReminderService(repository, timezone=zone, clock=lambda: now),
        followup_service=FollowupService(SqliteFollowupRepository(path), timezone=zone, clock=lambda: now),
        notification_service=NotificationService(repository, clock=lambda: now),
        scheduler_enabled=False,
        _config=SimpleNamespace(personal_tasks=SimpleNamespace(timezone="UTC")),
        project_root=None,
        shutdown=AsyncMock(),
    )

    async def host_factory():
        return host

    app = create_app(host_factory=host_factory)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            created = await client.post(
                "/api/v1/personal-tasks",
                json={"title": "准备验收", "deadline": {"kind": "date", "value": "2032-04-10"}},
            )
            assert created.status_code == 201, created.text
            task_id = created.json()["id"]
            url = f"/api/v1/personal-tasks/{task_id}/followup"
            set_body = {
                "request_id": "set-1",
                "task_id": task_id,
                "expected_task_version": 1,
                "expected_followup_version": None,
                "agreement": "完成后确认",
                "first_checkpoint": {
                    "kind": "user_time",
                    "at": (now + timedelta(hours=3)).isoformat(),
                    "purpose": "确认原约定事项",
                    "explicit_time": True,
                },
                "remove_checkpoint_ids": [],
                "source_quote": "请跟进",
            }
            saved = await client.put(url, json=set_body)
            assert saved.status_code == 200, saved.text
            shown = await client.get(url)
            assert shown.status_code == 200
            arrangement = shown.json()["followup"]["arrangement"]
            assert arrangement["mode"] == "explicit"
            assert {"discovery_basis", "next_action_reason", "review_basis", "review_count", "next_contact"} <= arrangement.keys()
            assert arrangement["next_contact"] is None
            repeated = await client.put(url, json=set_body)
            assert repeated.status_code == 200
            assert repeated.json() == saved.json()
            conflicting = await client.put(url, json={**set_body, "agreement": "不同的请求"})
            assert conflicting.status_code == 409
            assert conflicting.json()["error"]["code"] == "key_conflict"

            detail = await host.followup_service.get(task_id)
            feedback = await client.post(
                url + "/feedback",
                json={
                    "request_id": "feedback-1",
                    "task_id": task_id,
                    "expected_task_version": detail.task.version,
                    "expected_followup_version": detail.arrangement.version,
                    "report": "not_done",
                    "source_quote": "尚未完成",
                    "summary": "已完成一半",
                    "blocker": "等待外部材料",
                    "contact_after": (now + timedelta(hours=1)).isoformat(),
                    "next_contact": {
                        "at": (now + timedelta(hours=2)).isoformat(),
                        "purpose": "确认结果是否公布",
                    },
                },
            )
            assert feedback.status_code == 200, feedback.text
            updated = await host.followup_service.get(task_id)
            assert updated.progress.summary == "已完成一半"
            assert updated.progress.blocker == "等待外部材料"
            shown = await client.get(url)
            arrangement = shown.json()["followup"]["arrangement"]
            assert arrangement["next_contact"]["purpose"] == "确认结果是否公布"
            assert arrangement["next_contact"]["at"] == (now + timedelta(hours=2)).isoformat()
            assert any(node["kind"] == "user_time" and node["basis_ref"].startswith(f"task:{task_id}:user:") for node in arrangement["checkpoints"])

            conflict = await client.post(url + "/feedback", json={
                "request_id": "feedback-conflict",
                "task_id": task_id,
                "expected_task_version": updated.task.version,
                "expected_followup_version": updated.arrangement.version,
                "report": "updated",
                "source_quote": "调整联系安排",
                "summary": updated.progress.summary,
                "contact_after": (now + timedelta(hours=4)).isoformat(),
                "next_contact": {"at": (now + timedelta(hours=3)).isoformat(), "purpose": "确认结果"},
            })
            assert conflict.status_code == 422
            assert "早于已有联系下限" in conflict.json()["error"]["message"]
            unchanged = await host.followup_service.get(task_id)
            assert unchanged.progress.sequence == updated.progress.sequence
            assert unchanged.arrangement.version == updated.arrangement.version

            adjusted = await client.post(url + "/feedback", json={
                "request_id": "feedback-adjust-time",
                "task_id": task_id,
                "expected_task_version": unchanged.task.version,
                "expected_followup_version": unchanged.arrangement.version,
                "report": "updated",
                "source_quote": "一起调整联系时段",
                "summary": unchanged.progress.summary,
                "contact_after": (now + timedelta(hours=3)).isoformat(),
                "next_contact": {"at": (now + timedelta(hours=4)).isoformat(), "purpose": "确认结果"},
            })
            assert adjusted.status_code == 200, adjusted.text
            adjusted_detail = await host.followup_service.get(task_id)
            cancelled_contact = await client.post(url + "/feedback", json={
                "request_id": "feedback-cancel-contact",
                "task_id": task_id,
                "expected_task_version": adjusted_detail.task.version,
                "expected_followup_version": adjusted_detail.arrangement.version,
                "report": "updated",
                "source_quote": "取消这次明确联系并确认阻碍已解除",
                "summary": adjusted_detail.progress.summary,
                "blocker": None,
                "next_contact": None,
            })
            assert cancelled_contact.status_code == 200, cancelled_contact.text
            cancelled_detail = await host.followup_service.get(task_id)
            assert cancelled_detail.progress.blocker is None
            assert cancelled_detail.arrangement.contact_after == now + timedelta(hours=3)
            final_arrangement = (await client.get(url)).json()["followup"]["arrangement"]
            assert final_arrangement["next_contact"] is None
            assert any(node["kind"] == "user_time" and node["basis_ref"].startswith(f"task:{task_id}:user:") for node in final_arrangement["checkpoints"])
            stopped = await client.post(
                url + "/stop",
                json={
                    "request_id": "stop-1",
                    "task_id": task_id,
                    "expected_task_version": cancelled_detail.task.version,
                    "expected_followup_version": cancelled_detail.arrangement.version,
                    "source_quote": "停止跟进",
                },
            )
            assert stopped.status_code == 200, stopped.text

            preferences = await client.put(
                "/api/v1/assistant/contact-preferences",
                json={
                    "request_id": "preferences-1",
                    "expected_version": 1,
                    "window_start": "08:00",
                    "window_end": "19:00",
                },
            )
            assert preferences.status_code == 200, preferences.text
            saved_preferences = await client.get("/api/v1/assistant/contact-preferences")
            assert saved_preferences.status_code == 200
            assert saved_preferences.json()["preferences"]["window_start"] == "08:00"

            malformed = await client.put(url, json={**set_body, "expected_task_version": True})
            assert malformed.status_code == 422


def test_followup_feedback_schema_preserves_next_contact_null_and_datetime():
    base = {
        "request_id": "feedback-1",
        "task_id": "task-1",
        "expected_task_version": 1,
        "expected_followup_version": 1,
        "report": "updated",
        "source_quote": "明确下次联系时间",
    }
    scheduled = FollowupFeedbackRequest.model_validate({
        **base,
        "next_contact": {"at": "2030-01-03T14:00:00+08:00", "purpose": "确认结果"},
    })
    cancelled = FollowupFeedbackRequest.model_validate({**base, "next_contact": None})
    omitted = FollowupFeedbackRequest.model_validate(base)
    assert scheduled.model_dump(mode="json", exclude_unset=True)["next_contact"] == {
        "at": "2030-01-03T14:00:00+08:00",
        "purpose": "确认结果",
    }
    assert cancelled.model_dump(mode="json", exclude_unset=True)["next_contact"] is None
    assert "next_contact" not in omitted.model_dump(mode="json", exclude_unset=True)


@pytest.mark.asyncio
async def test_isolated_business_closure_survives_restart_and_matches_tool_and_page(tmp_path):
    now = datetime(2032, 4, 5, 12, tzinfo=UTC)
    clock = [now]
    path = tmp_path / "business-closure.sqlite3"
    assistant, repository, run_repository = await make_service(path)
    zone = ZoneInfo("UTC")
    tasks = PersonalTaskService(repository, timezone=zone, clock=lambda: clock[0])
    reminders = ReminderService(repository, timezone=zone, clock=lambda: clock[0])
    followups = FollowupService(SqliteFollowupRepository(path), timezone=zone, clock=lambda: clock[0])
    notifications = NotificationService(repository, clock=lambda: clock[0])

    created = await tasks.create(
        title="提交验收材料",
        deadline=TaskDeadline("datetime", now + timedelta(days=5)),
    )
    reminder = await reminders.create(
        created.task.id,
        rule={"kind": "before_deadline", "offset_minutes": 60},
        expected_task_version=created.task.version,
    )
    await followups.set(
        FollowupSetInput(
            task_id=created.task.id,
            expected_task_version=created.task.version,
            expected_followup_version=None,
            agreement="确认材料是否提交",
            first_checkpoint=FollowupCheckpointInput(
                kind=FollowupNodeKind.PROGRESS,
                at=now + timedelta(days=6),
                purpose="确认提交进度",
                explicit_time=False,
            ),
            source_quote="提交后确认",
        ),
        FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id="setup-input"),
        "setup-followup",
    )

    moved_deadline = TaskDeadline("datetime", now + timedelta(days=7))
    moved = await tasks.update(
        created.task.id,
        title=created.task.title,
        description=created.task.description,
        deadline=moved_deadline,
        expected_version=created.task.version,
    )
    moved_reminder = (await reminders.list(created.task.id))[0]
    assert moved.task.version == created.task.version + 1
    assert moved_reminder.id == reminder.id
    assert moved_reminder.next_fire_at == reminder.next_fire_at + timedelta(days=2)

    await reminders.scan()
    clock[0] = moved_reminder.next_fire_at - timedelta(seconds=10)
    await reminders.scan()
    clock[0] = moved_reminder.next_fire_at + timedelta(seconds=1)
    await reminders.scan()
    await reminders.scan()
    reminder_notifications = await notifications.list()
    assert len(reminder_notifications.items) == 1
    assert reminder_notifications.items[0].kind == "reminder"

    check = await followups.prepare_check(created.task.id, clock[0])
    assert check.id
    await followups.bind_request(
        check.id, check.attempt,
        {"run_id": check.run_id, "prompt": "完整冻结请求"}, clock[0],
    )
    await followups.mark_run_completed(check.id, check.attempt, clock[0])
    decision = FollowupDecisionV2(
        action=FollowupAction.CONTACT,
        reason="预定复核节点已到",
        evidence_refs=(created.task.id,),
        message="材料提交进展如何？",
        node_results=tuple(
            FollowupNodeDecisionV2(
                node_id=node.id,
                outcome=FollowupNodeOutcomeV2.CONTACT,
                reason="联系用户确认",
            )
            for node in check.input.due_checkpoints
        ),
        next_plan=None,
        waiting_reason="等待用户回复",
    )
    applied = await followups.apply_check(check.id, decision, clock[0])
    repeated = await followups.apply_check(check.id, decision, clock[0])
    assert repeated.notification_id == applied.notification_id
    assert applied.notification_id is not None
    followup_message = await notifications.get_followup_message(applied.notification_id)
    assert followup_message.members[0].task_id == created.task.id
    delivery = await notifications.claim_delivery(applied.notification_id, channel="browser")
    assert delivery is not None and delivery.status == "attempted"
    await notifications.report_delivery(applied.notification_id, claim_id=delivery.claim_id, status="accepted")

    # 以重新打开的仓储读取通知、跟进检查和已持久化投递回执。
    reopened = SqlitePersonalTaskRepository(path, zone)
    await reopened.initialize()
    reopened_tasks = PersonalTaskService(reopened, timezone=zone, clock=lambda: clock[0])
    reopened_followups = FollowupService(SqliteFollowupRepository(path), timezone=zone, clock=lambda: clock[0])
    reopened_notifications = NotificationService(reopened, clock=lambda: clock[0])
    persisted = await reopened_notifications.get(applied.notification_id)
    assert persisted.deliveries[0].status == "accepted"
    assert (await reopened_followups.load_check(check.id)).state.value == "applied"

    feedback_message_id = "feedback-input"
    feedback_run_id = "feedback-run"
    feedback_text = "已整理一半，今天下午三点后继续联系"
    run_repository.runs[feedback_run_id] = SimpleNamespace(
        run_id=feedback_run_id,
        scope=assistant_chat_scope("personal-assistant"),
        projection_session_id="personal-assistant",
        agent_id="personal-assistant",
        input_message_id=feedback_message_id,
        state=SimpleNamespace(is_ended=lambda: False),
    )
    run_repository.messages[feedback_run_id] = (
        RunMessage(
            feedback_message_id,
            1,
            RunMessageKind.USER_INPUT,
            MessageRole.USER,
            feedback_text,
            metadata={"created_at": clock[0].isoformat()},
        ),
    )
    await reopened_notifications.bind_input_link(
        feedback_message_id, "personal", applied.notification_id
    )
    input_context = json.loads(await AssistantContextReader(
        assistant._repository, zone, False, notification_service=reopened_notifications
    ).read(
        "personal",
        feedback_run_id, feedback_message_id, clock[0],
        reply_notification=await reopened_notifications.get(applied.notification_id),
    ))
    assert input_context["input_notification"]["id"] == applied.notification_id

    saved = await reopened_followups.get(created.task.id)
    context = ToolExecutionContext(
        agentrun_id=feedback_run_id,
        tool_call_id="feedback-call",
        idempotency_key="feedback-operation",
        agent_id="personal-assistant",
        session_id="personal-assistant",
        input_message_id=feedback_message_id,
        input_created_at=clock[0].isoformat(),
    )
    feedback = await assistant.record_followup_feedback(
        FollowupFeedbackToolInput(
            task_id=created.task.id,
            expected_task_version=saved.task.version,
            expected_followup_version=saved.arrangement.version,
            report=FollowupReportKind.UPDATED,
            source_quote="已整理一半",
            summary="已整理一半",
            contact_after=clock[0] + timedelta(hours=3),
            next_contact=FollowupNextContact(
                at=clock[0] + timedelta(hours=4), purpose="确认材料是否提交"
            ),
            update_fields=["summary", "contact_after", "next_contact"],
        ),
        context,
    )
    assert feedback.outcome == "succeeded"
    stale_feedback = await assistant.record_followup_feedback(
        FollowupFeedbackToolInput(
            task_id=created.task.id,
            expected_task_version=saved.task.version,
            expected_followup_version=saved.arrangement.version,
            report=FollowupReportKind.UPDATED,
            source_quote="已整理一半",
            summary="重复旧版本反馈",
            update_fields=["summary"],
        ),
        ToolExecutionContext(
            agentrun_id=feedback_run_id,
            tool_call_id="stale-call",
            idempotency_key="stale-feedback",
            agent_id="personal-assistant",
            session_id="personal-assistant",
            input_message_id=feedback_message_id,
            input_created_at=clock[0].isoformat(),
        ),
    )
    assert stale_feedback.outcome == "failed"
    assert stale_feedback.error.code == "version_conflict"

    tool_detail = await assistant.get_followup(FollowupGetInput(task_id=created.task.id), context)
    assert tool_detail.outcome == "succeeded"
    tool_saved = tool_detail.data.detail
    assert tool_saved.progress.summary == "已整理一半"
    next_contact = next(
        node for node in tool_saved.arrangement.checkpoints
        if node.basis_ref.startswith(f"next-contact:{created.task.id}:")
    )
    assert next_contact.at == clock[0] + timedelta(hours=4)

    host = SimpleNamespace(
        assistant_service=assistant,
        personal_task_service=reopened_tasks,
        reminder_service=ReminderService(reopened, timezone=zone, clock=lambda: clock[0]),
        followup_service=reopened_followups,
        notification_service=reopened_notifications,
        scheduler_enabled=False,
        _config=SimpleNamespace(personal_tasks=SimpleNamespace(timezone="UTC")),
        project_root=None,
        shutdown=AsyncMock(),
    )

    async def host_factory():
        return host

    app = create_app(host_factory=host_factory)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            page_detail = await client.get(f"/api/v1/personal-tasks/{created.task.id}/followup")
            assert page_detail.status_code == 200
            page_saved = page_detail.json()["followup"]
            assert page_saved["progress"]["summary"] == tool_saved.progress.summary
            assert page_saved["arrangement"]["version"] == tool_saved.arrangement.version
            assert page_saved["arrangement"]["next_contact"]["purpose"] == next_contact.purpose

            future_reminder = await ReminderService(
                reopened, timezone=zone, clock=lambda: clock[0]
            ).create(
                created.task.id,
                rule={"kind": "at", "at": (clock[0] + timedelta(days=1)).isoformat()},
                expected_task_version=tool_saved.task.version,
            )
            completed = await reopened_tasks.change_status(
                created.task.id,
                status=PersonalTaskStatus.COMPLETED,
                expected_version=tool_saved.task.version,
            )
            assert completed.task.status is PersonalTaskStatus.COMPLETED
            stopped = await reopened_followups.get(created.task.id)
            assert stopped.arrangement.status.value == "stopped"
            assert stopped.arrangement.stop_reason.value == "task_ended"
            assert not any(node.basis_ref.startswith(f"next-contact:{created.task.id}:") for node in stopped.arrangement.checkpoints)
            final_reminders = await ReminderService(reopened, timezone=zone, clock=lambda: clock[0]).list(created.task.id)
            assert {item.id: item.status.value for item in final_reminders} == {
                reminder.id: "fired",
                future_reminder.id: "cancelled",
            }

            clock[0] += timedelta(days=2)
            await ReminderService(reopened, timezone=zone, clock=lambda: clock[0]).scan()
            assert await reopened_followups.list_due(now=clock[0]) == ()
            assert len((await reopened_notifications.query_followup_messages()).items) == 1
