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
from tests.assistant.test_service import make_service


@pytest.mark.asyncio
async def test_followup_web_writes_are_strict_idempotent_and_persisted(tmp_path):
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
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
                json={"title": "准备验收", "deadline": {"kind": "date", "value": "2030-01-10"}},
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
                    "kind": "progress",
                    "at": (now + timedelta(minutes=30)).isoformat(),
                    "purpose": "检查进度",
                    "explicit_time": False,
                },
                "remove_checkpoint_ids": [],
                "source_quote": "请跟进",
            }
            saved = await client.put(url, json=set_body)
            assert saved.status_code == 200, saved.text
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
                },
            )
            assert feedback.status_code == 200, feedback.text
            updated = await host.followup_service.get(task_id)
            assert updated.progress.summary == "已完成一半"
            stopped = await client.post(
                url + "/stop",
                json={
                    "request_id": "stop-1",
                    "task_id": task_id,
                    "expected_task_version": updated.task.version,
                    "expected_followup_version": updated.arrangement.version,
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
