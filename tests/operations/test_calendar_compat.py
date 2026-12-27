"""以日历真实业务入口写入 v12，核对跨版本升级和重开的引用与回执。"""

from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx

from dotclaw.assistant.service import AssistantService
from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository
from dotclaw.bootstrap.storage_lock import acquire_storage
from dotclaw.channel.web.app import create_app
from dotclaw.operations import backup
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.reminder_service import ReminderService
from dotclaw.personal_tasks.service import PersonalTaskService
from tests.channel.web.test_calendar_routes import CAL, TASKS, ZONE, create, clock, present


def _state(repo):
    tables = ("personal_tasks", "task_reminders", "reminder_occurrences", "notifications",
              "calendar_preferences", "assistant_requests", "assistant_operations")
    with closing(repo._connect()) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in tables}


async def test_v12_calendar_conflict_receipts_and_due_reminders_are_retained(v12, installation, tmp_path):
    path = installation.database
    app = create_app()
    app.state.host = SimpleNamespace(
        personal_task_service=PersonalTaskService(v12, timezone=ZONE, clock=clock),
        assistant_service=AssistantService(path, timezone=ZONE, repository=SqliteAssistantRepository(path), clock=clock),
        followup_service=FollowupService(SqliteFollowupRepository(path), timezone=ZONE, clock=clock),
        reminder_service=ReminderService(v12, timezone=ZONE, clock=clock), scheduler_enabled=True,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        body = create("key", "验证讨论", "14:30", "15:30",
                      reminders=[{"kind": "before_scheduled", "offset_minutes": 30}])
        added = await client.post(TASKS, json=body)
        assert added.status_code == 201 and added.json()["receipt_id"]
        overlap = await client.post(TASKS, json=create("review", "重叠", "15:00", "16:00"))
        assert overlap.status_code == 409
        review = overlap.json()["error"]["details"]
        await present(client, review)
        await v12.process_due(now=datetime(2026, 12, 29, 14, tzinfo=ZoneInfo("Asia/Shanghai")),
                              timezone=ZONE, startup=False)
        before = _state(v12)
        assert all(before.values())
        with acquire_storage(path) as owner:
            snapshot = backup.create(installation, tmp_path / "old", owner)
            assert snapshot["validation"]["schema"] == 12
        await v12.initialize()
        await v12.initialize()
        assert _state(v12) == before
        assert (await client.get(CAL + "/reviews")).json()["items"] == [review]
        assert (await client.post(TASKS, json=body)).json() == added.json()
        with acquire_storage(path) as owner:
            copy = backup.create(installation, tmp_path / "current", owner)
            assert copy["validation"]["schema"] == 13
        assert backup.verify(tmp_path / "current") == copy
