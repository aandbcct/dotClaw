"""助理控制的run_id结算及响应未迭代断连；仅编写，未运行。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.channel.web.app import _run_stream
from dotclaw.runtime.application.dto import LLMOutputEvent, LLMOutputKind, RunResult
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.runtime.domain.state import AgentRunState, Ended, RunOutcome


@pytest.mark.asyncio
async def test_response_send_failure_before_body_releases_registered_producer():
    owner = RunScope(RunScopeKind.ASSISTANT, "personal", "foreground")
    entry = SimpleNamespace(reconcile=AsyncMock())
    host = SimpleNamespace(assistant_entry_service=entry, session_interaction=SimpleNamespace(get_run_by_id=AsyncMock(return_value=None)))
    app = SimpleNamespace(state=SimpleNamespace(host=host, submission_tasks=set()))
    request = SimpleNamespace(app=app)
    finished = asyncio.Event()

    async def operation(adapter):
        for index in range(128):
            await adapter.emit(LLMOutputEvent(owner, "run", LLMOutputKind.RESPONSE_DELTA, str(index)))
        finished.set()
        return RunResult("run", owner, AgentRunState(Ended(RunOutcome.COMPLETED)))

    response = _run_stream(request, "", operation)
    # 不迭代body：生产者已经登记在应用提交集合。
    tasks = tuple(app.state.submission_tasks)
    assert len(tasks) == 1
    await asyncio.sleep(0)

    async def send(message):
        raise OSError("客户端在响应头发送前断连")

    async def receive():
        return {"type": "http.disconnect"}

    with pytest.raises(Exception):
        await response({"type": "http", "method": "GET", "asgi": {"spec_version": "2.4"}}, receive, send)
    await asyncio.wait_for(asyncio.gather(*tasks), 1)
    assert finished.is_set()
    entry.reconcile.assert_awaited_once_with("run")
