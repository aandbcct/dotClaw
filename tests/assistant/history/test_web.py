"""PA6工作区HTTP、只读分页和SSE契约。"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from dotclaw.assistant.history.repository import HistoryConflict, HistoryNotFound
from dotclaw.assistant.history.service import AssistantHistoryService, HistoryBudgetTooSmall
from dotclaw.assistant.history.views import AssistantHistoryViews
from dotclaw.assistant.history.work_refs import AssistantHistoryWorkRefs
from dotclaw.channel.web.app import create_app
from dotclaw.channel.web.sse import SSEOutputAdapter
from dotclaw.runtime.application.dto import LLMOutputEvent, LLMOutputKind
from dotclaw.runtime.application.run_watch_service import RunObservation, RunWatchCursor
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.runtime.domain.tool_recovery import ToolOutcomeStatus
from .entry_support import entry_case
from .recall_support import publish


@asynccontextmanager
async def web_case(history):
    """真实隔离历史库配受控运行，无旧助理会话目录。"""
    case = entry_case(history)
    history_service = AssistantHistoryService(history, clock=lambda: case.clock.now)
    organizer = SimpleNamespace(
        status=AsyncMock(return_value={"pending": 0, "failed": 0, "running_batch_id": None, "index_failed_turn_ids": [], "index_failed_count": 0, "blocked_batch_id": None, "blocked_reason": None}),
        retry=AsyncMock(return_value={"id": "batch", "state": "failed"}),
        get_status=AsyncMock(return_value={"id": "batch", "state": "failed"}),
        retry_turn_index=AsyncMock(return_value={"id": "turn", "fragment_state": "ready", "fragment_error": None}),
        retry_topic_index=AsyncMock(return_value={"topic_id": "topic", "pending": True}),
    )
    async def snapshot(run_id):
        run = case.runtime.runs.get(run_id)
        if run is None:
            raise FileNotFoundError(run_id)
        return RunObservation(run, (), (), None, RunWatchCursor(), False, "test")
    async def watch(run_id):
        yield await snapshot(run_id)
    host = SimpleNamespace(assistant_entry_service=case.entry, assistant_history_service=history_service,
        assistant_history_organizer=organizer, preferred_chat_model="test", shutdown=AsyncMock(),
        session_interaction=SimpleNamespace(snapshot_run_by_id=snapshot, watch_run_by_id=watch))
    async def factory():
        return host
    app = create_app(host_factory=factory)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield case, host, client


def events(body):
    return [(next(line for line in block.splitlines() if line.startswith("event: ")), json.loads(next(line[6:] for line in block.splitlines() if line.startswith("data: ")))) for block in body.strip().split("\n\n")]


@pytest.mark.asyncio
@pytest.mark.parametrize("targets, expected", [((), None), (("e",), "e"), (("e", "e"), "e"), (("e", "other"), None)])
async def test_dialog_and_history_use_unique_completed_receipts(history, targets, expected, monkeypatch):
    async with web_case(history) as (case, host, client):
        records = [
            SimpleNamespace(
                call=SimpleNamespace(name="builtin.background.executions.resume", call_id=str(index)),
                result=SimpleNamespace(status=ToolOutcomeStatus.COMPLETED,
                    output=json.dumps({"execution_id": target, "request_id": str(index), "status": "pending"})),
            ) for index, target in enumerate(targets)
        ]
        records.append(SimpleNamespace(call=SimpleNamespace(name="builtin.background.executions.resume", call_id="bad"),
                                       result=SimpleNamespace(status=ToolOutcomeStatus.FAILED, output="forged")))
        refs = AssistantHistoryWorkRefs(
            SimpleNamespace(list_run_results=AsyncMock(return_value=(None, []))),
            SimpleNamespace(load_tool_ledger=AsyncMock(return_value=SimpleNamespace(calls=records))), None,
        )
        monkeypatch.setattr(refs, "_created_jobs", lambda run_id: [])
        monkeypatch.setattr(case.entry, "_work_refs", refs)
        body = {"client_request_id": "locate", "content": "请看 execution_id=forged"}
        first = events((await client.post("/api/v1/assistant/messages", json=body)).text)
        assert first[-1][0] == "event: run.completed"
        episode = first[0][1]["episode_id"]
        repeated = events((await client.post("/api/v1/assistant/messages", json=body)).text)
        turn = (await client.get(f"/api/v1/assistant/episodes/{episode}/turns")).json()["items"][0]
        for item in (first[-1][1], repeated[-1][1], turn):
            assert item.get("background_execution_id") == expected
            assert ("background_execution_id" in item) == (expected is not None)


def test_multiple_jobs_with_only_one_execution_still_require_clarification():
    assert AssistantHistoryViews._unique_execution([
        {"kind": "background_job", "entity_id": "a"}, {"kind": "background_job", "entity_id": "b"},
        {"kind": "background_execution", "entity_id": "e"},
    ]) is None


@pytest.mark.asyncio
async def test_messages_accepts_before_tokens_with_real_turn_and_no_session(history):
    async with web_case(history) as (case, host, client):
        response = await client.post("/api/v1/assistant/messages", json={"client_request_id": "one", "content": "报告只讨论"})
        assert response.status_code == 200
        stream = events(response.text)
        assert stream[0][0] == "event: run.accepted"
        accepted = stream[0][1]
        assert {"episode_id", "turn_id", "user_message_id", "run_id", "duplicate", "phase"} <= accepted.keys()
        assert "session_id" not in accepted and accepted["duplicate"] is False
        turn = await history.find_turn("personal", run_id=accepted["run_id"])
        assert turn.id == accepted["turn_id"] and turn.phase == "ended"
        assert stream[-1][0] == "event: run.completed"
        assert len(case.runtime.starts) == 1


@pytest.mark.asyncio
async def test_duplicate_message_only_observes_old_run(history):
    async with web_case(history) as (case, host, client):
        body = {"client_request_id": "same", "content": "原请求"}
        first = await client.post("/api/v1/assistant/messages", json=body)
        second = await client.post("/api/v1/assistant/messages", json=body)
        first_events, second_events = events(first.text), events(second.text)
        assert first_events[0][1]["run_id"] == second_events[0][1]["run_id"]
        assert second_events[0][1]["duplicate"] is True
        assert [event for event, _ in second_events] == ["event: run.accepted", "event: run.snapshot"]
        assert "event: run.snapshot" in second.text and "event: message.delta" not in second.text
        assert len(case.runtime.starts) == 1 and len(case.runtime.prepares) == 1


@pytest.mark.asyncio
async def test_prepare_503_has_no_accepted_and_same_request_retries(history):
    async with web_case(history) as (case, host, client):
        case.runtime.prepare_error = True
        body = {"client_request_id": "retry", "content": "必须保留"}
        failed = await client.post("/api/v1/assistant/messages", json=body)
        assert failed.status_code == 503 and "run.accepted" not in failed.text
        turn = await history.find_turn("personal", client_request_id="retry")
        assert turn.phase == "preparing" and turn.frozen_request_json is not None
        state = (await client.get("/api/v1/assistant/state")).json()
        assert state["active_turn"]["error_code"] == "prepare_failed"
        case.runtime.prepare_error = False
        # 只核对accept复用相同ID；首次驱动由既有扫描/恢复控制接续。
        accepted = await case.entry.accept(body["content"], body["client_request_id"])
        assert accepted.run_id == turn.run_id and accepted.duplicate


@pytest.mark.asyncio
async def test_input_format_and_busy_conflict_are_http_before_stream(history):
    async with web_case(history) as (case, host, client):
        invalid = await client.post("/api/v1/assistant/messages", json={"client_request_id": "one", "content": " ", "unexpected": True})
        assert invalid.status_code == 400
        await case.entry.accept("未完成", "occupied")
        busy = await client.post("/api/v1/assistant/messages", json={"client_request_id": "two", "content": "新请求"})
        conflict = await client.post("/api/v1/assistant/messages", json={"client_request_id": "occupied", "content": "改变正文"})
        assert busy.status_code == conflict.status_code == 409
        assert "run.accepted" not in busy.text


@pytest.mark.asyncio
async def test_idle_state_hides_old_episode_without_creating_or_closing_history(history):
    async with web_case(history) as (case, host, client):
        first = await case.entry.accept("旧消息", "one")
        await case.entry.drive(first.run_id)
        finished = datetime.fromisoformat(case.runtime.runs[first.run_id].ended_at)
        case.clock.now = finished + timedelta(minutes=30, milliseconds=-1)
        visible = (await client.get("/api/v1/assistant/state")).json()
        assert visible["current_episode"]["id"] == first.episode_id
        assert visible["episode_idle_remaining_ms"] == 1

        case.clock.now += timedelta(milliseconds=1)
        empty = (await client.get("/api/v1/assistant/state")).json()
        assert empty["current_episode"] is None and empty["episode_idle_remaining_ms"] is None
        episodes = (await client.get("/api/v1/assistant/episodes")).json()["items"]
        assert len(episodes) == 1 and episodes[0]["closed_at"] is None
        page = (await client.get(f"/api/v1/assistant/episodes/{first.episode_id}/turns")).json()
        assert page["items"][0]["user_text"] == "旧消息"
        second = await case.entry.accept("新消息", "two")
        assert second.episode_id != first.episode_id


@pytest.mark.asyncio
async def test_unfinished_turn_keeps_episode_visible_past_previous_idle_deadline(history):
    async with web_case(history) as (case, host, client):
        first = await case.entry.accept("第一轮", "one")
        await case.entry.drive(first.run_id)
        case.clock.now = datetime.fromisoformat(case.runtime.runs[first.run_id].ended_at) + timedelta(minutes=29)
        second = await case.entry.accept("还在处理", "two")
        case.clock.now += timedelta(hours=1)
        visible = (await client.get("/api/v1/assistant/state")).json()
        assert visible["active_turn"]["id"] == second.turn_id
        assert visible["current_episode"]["id"] == first.episode_id
        assert visible["episode_idle_remaining_ms"] is None


@pytest.mark.asyncio
async def test_state_turns_and_activity_only_expose_public_fields(history):
    async with web_case(history) as (case, host, client):
        accepted = await case.entry.accept("原文", "one")
        await case.entry.drive(accepted.run_id)
        state = (await client.get("/api/v1/assistant/state")).json()
        assert state["current_episode"]["turn_count"] == 1 and state["active_turn"] is None
        assert state["organizing"]["failed_batch_ids"] == []
        page = (await client.get(f"/api/v1/assistant/episodes/{accepted.episode_id}/turns")).json()
        item = page["items"][0]
        assert item["user_text"] == "原文" and item["reply_to_notification"] is None
        assert not {"frozen_request_json", "context_manifest", "assistant_id", "request_hash", "tokenizer_encoding"} & item.keys()
        activity = await client.get(f"/api/v1/runs/{accepted.run_id}/activity")
        assert activity.status_code == 200 and activity.json()["status"] == "completed"


@pytest.mark.asyncio
async def test_topic_lists_details_sources_and_read_do_not_change_focus(history, batch_case):
    topic_id = await publish(history, batch_case)
    async with web_case(history) as (case, host, client):
        before = await history.get_state()
        listing = (await client.get("/api/v1/assistant/topics")).json()
        detail = (await client.get(f"/api/v1/assistant/topics/{topic_id}")).json()
        source = (await client.get(f"/api/v1/assistant/topics/{topic_id}/sources", params={"limit": 1})).json()
        read = await client.post("/api/v1/assistant/history/read", json={"target": {"kind": "topic", "id": topic_id}, "max_tokens": 4096})
        assert listing["items"][0]["id"] == detail["id"] == topic_id
        assert detail["summary"] is not None and detail["coverage"]["scope"] == "topic"
        assert len(source["items"]) == 1 and source["next_cursor"]
        assert read.status_code == 200
        after = await history.get_state()
        assert (before.current_episode_id, before.focus_topic_id, before.focus_version) == (after.current_episode_id, after.focus_topic_id, after.focus_version)


@pytest.mark.asyncio
async def test_topics_source_cursor_rejects_changed_revision(history, batch_case):
    topic_id = await publish(history, batch_case)
    service = AssistantHistoryService(history)
    views = AssistantHistoryViews(service)
    page = await views.sources(topic_id, None, 1)
    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_topics SET revision=revision+1 WHERE id=?", (topic_id,))
    with pytest.raises(HistoryConflict):
        await views.sources(topic_id, page["next_cursor"], 1)


@pytest.mark.asyncio
async def test_retry_routes_do_not_drive_user_run(history):
    async with web_case(history) as (case, host, client):
        for path in ("history/batches/batch/retry", "history/turns/turn/retry-index", "history/topics/topic/retry-index"):
            assert (await client.post(f"/api/v1/assistant/{path}")).status_code == 200
        assert case.runtime.starts == [] and case.runtime.prepares == []
        host.assistant_history_organizer.retry.assert_awaited_once_with("batch")
        host.assistant_history_organizer.retry_turn_index.assert_awaited_once_with("turn")
        host.assistant_history_organizer.retry_topic_index.assert_awaited_once_with("topic")


@pytest.mark.asyncio
async def test_read_error_mapping_has_minimum_budget_and_missing_target(history):
    async with web_case(history) as (case, host, client):
        host.assistant_history_service.read = AsyncMock(side_effect=HistoryBudgetTooSmall(3000))
        body = {"target": {"kind": "turn", "id": "missing"}}
        budget = await client.post("/api/v1/assistant/history/read", json=body)
        assert budget.status_code == 400 and budget.json()["error"]["min_tokens"] == 3000
        host.assistant_history_service.read.side_effect = HistoryNotFound("missing")
        assert (await client.post("/api/v1/assistant/history/read", json=body)).status_code == 404


@pytest.mark.asyncio
async def test_settings_do_not_change_episode_or_bypass_active_run(history):
    async with web_case(history) as (case, host, client):
        assert (await client.patch("/api/v1/assistant/settings", json={"model_id": "missing"})).status_code == 400
        changed = await client.patch("/api/v1/assistant/settings", json={"model_id": "other"})
        assert changed.status_code == 200 and changed.json() == {"model_id": "other"}
        assert (await history.get_state()).current_episode_id is None
        await case.entry.accept("正在工作", "busy")
        assert (await client.patch("/api/v1/assistant/settings", json={"model_id": "test"})).status_code == 409


@pytest.mark.asyncio
async def test_episode_and_turn_pages_use_stable_positions_and_local_chronology(history, ended, make_turn):
    turn, episode = make_turn(accepted_at="2026-12-08T02:00:00.000000Z", content="新段第一轮")
    await history.accept_turn(turn, episode)
    await history.project_result("personal", turn.run_id, assistant_text="回答一", outcome="completed", finished_at="2026-12-08T02:01:00.000000Z", work_refs=[])
    second, same_episode = make_turn(episode_id=episode.id, accepted_at="2026-12-08T02:02:00.000000Z", content="新段第二轮")
    await history.accept_turn(second, same_episode)
    await history.project_result("personal", second.run_id, assistant_text="回答二", outcome="completed", finished_at="2026-12-08T02:03:00.000000Z", work_refs=[])
    views = AssistantHistoryViews(AssistantHistoryService(history))
    first_page = await views.episodes(None, 1)
    older = await views.episodes(first_page["next_cursor"], 1)
    assert first_page["items"][0]["id"] == episode.id and older["items"][0]["id"] == ended.episode_id
    newest = await views.turns(episode.id, None, 1)
    previous = await views.turns(episode.id, newest["next_cursor"], 1)
    assert newest["items"][0]["id"] == second.id and previous["items"][0]["id"] == turn.id
    whole = await views.turns(episode.id, None, 100)
    assert [item["id"] for item in whole["items"]] == [turn.id, second.id]


@pytest.mark.asyncio
async def test_failed_batch_ids_survive_state_refresh(history, batch_case):
    batch, _ = batch_case
    await history.claim_batch(batch)
    await history.fail_batch("personal", batch.id, stage="prepare", code="test", message="准备失败", now="2026-12-08T01:05:00Z")
    async with web_case(history) as (case, host, client):
        host.assistant_history_organizer.status.return_value["failed"] = 1
        state = (await client.get("/api/v1/assistant/state")).json()
        assert state["organizing"]["failed"] == 1
        assert state["organizing"]["failed_batch_ids"] == [batch.id]


@pytest.mark.asyncio
async def test_notification_is_projected_from_accepted_input_not_session(history):
    async with web_case(history) as (case, host, client):
        with history.connection_scope(write=True) as connection:
            connection.execute("INSERT INTO notifications(id,kind,created_at,title,body) VALUES(7,'recovery_summary',?,?,?)", ("2026-12-08T01:00:00Z", "原通知", "通知正文"))
        def bind(connection, input_id, owner, notification_id, *, now):
            connection.execute("INSERT INTO assistant_input_links(input_message_id,assistant_id,notification_id,created_at) VALUES(?,?,?,?)", (input_id, owner, notification_id, now.isoformat()))
        case.notifications.bind_input_link_in_connection = bind
        accepted = await case.entry.accept("通知回复", "notification", 7)
        page = await AssistantHistoryViews(host.assistant_history_service).turns(accepted.episode_id, None, 30)
        assert page["items"][0]["reply_to_notification"] == {"notification_id": 7, "title": "原通知", "body": "通知正文"}


@pytest.mark.asyncio
async def test_single_capacity_queue_disconnect_releases_already_blocked_put():
    adapter = SSEOutputAdapter(queue_capacity=1)
    scope = RunScope(RunScopeKind.ASSISTANT, "personal", "foreground")
    await adapter.emit(LLMOutputEvent(scope, "run", LLMOutputKind.RESPONSE_DELTA, "第一段"))
    blocked = asyncio.create_task(adapter.emit(LLMOutputEvent(scope, "run", LLMOutputKind.RESPONSE_DELTA, "第二段")))
    await asyncio.sleep(0)
    adapter.disconnect()
    await asyncio.wait_for(blocked, 1)


@pytest.mark.asyncio
async def test_accepted_assistant_keeps_registered_driver_when_response_cancelled_before_body(history):
    """真实接入路由在响应体启动前登记驱动，ASGI取消只关闭订阅。"""
    from dotclaw.channel.web.assistant_routes import post_message
    from dotclaw.channel.web.schemas import AssistantMessageRequest

    case = entry_case(history)
    tasks = set()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        host=SimpleNamespace(assistant_entry_service=case.entry), submission_tasks=tasks)))
    response = await post_message(AssistantMessageRequest(content="响应前断连也执行", client_request_id="pre-body"), request)
    producer = response._task
    assert producer in tasks
    async def receive():
        return {"type": "http.disconnect"}
    async def send(message):
        assert message["type"] == "http.response.start"
        raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    await asyncio.wait_for(producer, 2)
    turn = await history.find_turn("personal", client_request_id="pre-body")
    assert turn.phase == "ended" and len(case.runtime.starts) == 1
    assert response._adapter._disconnected
