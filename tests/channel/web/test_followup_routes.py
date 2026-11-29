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
from dotclaw.personal_tasks.reminder_service import ReminderService
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.channel.web.followup_schemas import FollowupFeedbackRequest
from tests.assistant.test_service import make_service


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
