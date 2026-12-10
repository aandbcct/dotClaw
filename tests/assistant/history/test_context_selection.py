"""本段焦点、清空水位、继续引用与遗漏入口；未运行。"""

import json

import pytest

from dotclaw.assistant.history.context import AssistantHistoryContext
from dotclaw.assistant.history.models import HistoryReadQuery, HistoryTarget
from dotclaw.assistant.history.service import AssistantHistoryService
from .recall_support import publish


async def build(history, episode, **kwargs):
    return await AssistantHistoryContext(history).build("personal", episode, user_text="继续聊", business_context='{}', tokenizer_encoding="cl100k_base", context_window=kwargs.pop("context_window", 32000), system_instructions="规则", **kwargs)


@pytest.mark.asyncio
async def test_old_episode_focus_stays_hint_on_first_and_second_new_turn(history, batch_case, make_turn):
    topic_id = await publish(history, batch_case)
    old_source = batch_case[0].frozen_input.sources[0]
    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_history_state SET focus_topic_id=?,focus_turn_seq=?", (topic_id, old_source.turn_seq))
    turn, episode = make_turn(accepted_at="2026-12-08T02:00:00Z")
    await history.accept_turn(turn, episode)
    first = json.loads((await build(history, episode.id)).snapshot.assistant_context_text)
    assert "topic" not in first and first["topic_hints"][0]["id"] == topic_id
    await history.project_result("personal", turn.run_id, assistant_text="聊新的内容", outcome="completed", finished_at="2026-12-08T02:01:00Z", work_refs=[])
    second = json.loads((await build(history, episode.id)).snapshot.assistant_context_text)
    assert "topic" not in second


@pytest.mark.asyncio
async def test_explicit_clear_does_not_immediately_infer_same_topic(history, batch_case):
    topic_id = await publish(history, batch_case)
    source = batch_case[0].frozen_input.sources[0]
    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_history_state SET focus_topic_id=NULL,focus_turn_seq=?", (source.turn_seq,))
    context = await build(history, source.episode_id)
    assert "topic" not in json.loads(context.snapshot.assistant_context_text)
    assert context.snapshot.messages
    assert topic_id in context.snapshot.assistant_context_text


@pytest.mark.asyncio
async def test_continue_topic_loads_summary_but_continue_raw_only_loads_excerpt(history, batch_case):
    topic_id = await publish(history, batch_case)
    source = batch_case[0].frozen_input.sources[0]
    topic = await build(history, source.episode_id, continue_ref=HistoryTarget(kind="topic", id=topic_id))
    assert json.loads(topic.snapshot.assistant_context_text)["topic"]["summary"]
    assert topic.manifest.topics[0].summary_version == 1
    raw = await build(history, source.episode_id, continue_ref=HistoryTarget(kind="turn", id=source.ref.turn_id))
    data = json.loads(raw.snapshot.assistant_context_text)
    assert "continue_excerpt" in data and "topic" not in data


@pytest.mark.asyncio
async def test_long_recent_omission_contains_working_read_cursor(history, ended):
    context = await build(history, ended.episode_id, context_window=200)
    omitted = json.loads(context.snapshot.assistant_context_text)["omitted_recent"]
    assert context.snapshot.messages == () and omitted["read_cursor"]
    page = await AssistantHistoryService(history).read(HistoryReadQuery(target=HistoryTarget.model_validate(omitted["read_target"]), cursor=omitted["read_cursor"]))
    assert page.records[0].text == ended.user_text
