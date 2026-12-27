"""隔离宿主使用真实助理接入和临时 SQLite，模型驱动以计数替身代替。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from dotclaw.assistant.history.repository import SqliteAssistantHistoryRepository
from dotclaw.assistant.history.service import AssistantHistoryService
from dotclaw.channel.mobile.api import create_mobile_app
from dotclaw.channel.mobile.devices import Devices
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.runtime.application.run_watch_service import RunObservation, RunWatchCursor
from tests.assistant.history.entry_support import entry_case


@pytest.fixture
async def mobile(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    database = SqlitePersonalTaskRepository(path)
    await database.initialize(new_standalone=True)
    history = SqliteAssistantHistoryRepository(path)
    case = entry_case(history)
    service = AssistantHistoryService(history, clock=lambda: case.clock.now)

    async def snapshot(run_id):
        run = case.runtime.runs.get(run_id)
        if not run:
            raise FileNotFoundError(run_id)
        return RunObservation(run, (), (), None, RunWatchCursor(5, 2), False, "isolated")

    async def watch(run_id, cursor=None):
        yield await snapshot(run_id)
        await asyncio.Event().wait()

    host = SimpleNamespace(assistant_entry_service=case.entry, assistant_history_service=service,
        assistant_history_organizer=SimpleNamespace(status=AsyncMock(return_value={})),
        session_interaction=SimpleNamespace(snapshot_run_by_id=snapshot, watch_run_by_id=watch),
        shutdown=AsyncMock(), scheduler_enabled=False, preferred_chat_model="test", project_root=tmp_path)
    devices = Devices(tmp_path)
    credential = "dc" * 32
    devices.configure("a" * 64, "127.0.0.1")
    invitation = devices.invite("https://127.0.0.1:8766")
    applicant = devices.apply(json.loads(invitation["payload"])["invite"], "手机", credential)
    devices.confirm(invitation["id"], applicant["device_id"])
    tasks = set()
    app = create_mobile_app(host, devices, tasks)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://127.0.0.1/mobile/v1/",
                                 headers={"Authorization": "Bearer " + credential}) as phone:
        yield SimpleNamespace(phone=phone, tasks=tasks, devices=devices, host=host, entry=case.entry, app=app,
                              case=case, history=history, db=database)
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
    devices.close()
