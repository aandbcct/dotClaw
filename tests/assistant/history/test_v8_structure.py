"""有界用户原文导航和第三版已确认来源边界。"""

import json
from datetime import UTC, datetime

import pytest

from dotclaw.assistant.history.fragments import count_tokens
from dotclaw.assistant.history.models import BatchTopic, HistoryReadQuery, HistoryTarget, SummaryItem, TopicRebuild, parse_batch_output
from dotclaw.assistant.history.repository import HistoryValidationError
from dotclaw.assistant.history.service import AssistantHistoryService
from .organizer_support import organizer_case
from .recall_support import publish


@pytest.mark.asyncio
@pytest.mark.parametrize("roles", ["assistant", "mixed"])
async def test_v3_confirmed_rejects_non_user_sources_atomically(history, batch_case, roles):
    batch, proposal = batch_case
    user, assistant = batch.frozen_input.sources
    ids = [assistant.id] if roles == "assistant" else [user.id, assistant.id]
    proposal.topics[0].summary.confirmed = [SummaryItem(text="不得把助理复述升级事实", source_ids=ids)]
    await history.claim_batch(batch)
    with pytest.raises(HistoryValidationError, match="直接用户来源"):
        await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T01:04:00Z")
    with history.connection_scope() as connection:
        assert connection.execute("SELECT COUNT(*) FROM assistant_topics").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM assistant_topic_summaries").fetchone()[0] == 0
        assert {row[0] for row in connection.execute("SELECT process_state FROM assistant_history_fragments")} == {"claimed"}


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", [1, 2, 3])
async def test_versioned_confirmed_rule_preserves_old_batches(history, batch_case, schema):
    batch, proposal = batch_case
    batch = batch.model_copy(update={"frozen_input": batch.frozen_input.model_copy(update={"schema_version": schema})})
    source = next(s for s in batch.frozen_input.sources if s.ref.role == ("user" if schema == 3 else "assistant"))
    proposal.topics[0].summary.confirmed = [SummaryItem(text="版本兼容事实", source_ids=[source.id])]
    await history.claim_batch(batch)
    assert (await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T01:04:00Z")).state == "committed"


@pytest.mark.asyncio
async def test_input_filters_old_confirmed_and_draft_without_mutating_storage(history, batch_case):
    batch, proposal = batch_case
    user, assistant = batch.frozen_input.sources
    proposal.topics[0].summary.confirmed = [SummaryItem(text="用户事实", source_ids=[user.id]), SummaryItem(text="助理事实", source_ids=[assistant.id]), SummaryItem(text="混合事实", source_ids=[user.id, assistant.id])]
    old = batch.model_copy(update={"frozen_input": batch.frozen_input.model_copy(update={"schema_version": 2})})
    topic_id = await publish(history, (old, proposal))
    before = await history.get_summary("personal", topic_id)
    case = organizer_case(history)
    frozen = case.organizer._input(batch.frozen_input.sources, [], [], [topic_id], batch.frozen_input.cutoff_seq, "test", "cl100k_base", None)
    assert frozen.schema_version == 3
    assert [item.text for item in frozen.topics[0].summary.confirmed] == ["用户事实"]
    assert await history.get_summary("personal", topic_id) == before
    rebuild = TopicRebuild(topic_id=topic_id, target_revision=1, source_ids=[user.id], cursor=0, pending_turn_id=None, draft_summary=before, applied_batch_ids=[], state="pending", last_error=None)
    rebuilt = case.organizer._input([user], [], [], [topic_id], batch.frozen_input.cutoff_seq, "test", "cl100k_base", rebuild)
    assert [item.text for item in rebuilt.rebuild.prior_draft.confirmed] == ["用户事实"]
    assert len(rebuild.draft_summary.confirmed) == 3
    assert rebuilt.rebuild.prior_draft.related_work == before.related_work
    request = case.organizer._request(batch.id, batch.run_id, frozen, case.clock.now)
    data = json.loads(request.user_message.content)
    assert list(data)[-1] == "sources" and data == frozen.model_dump()
    fits, tokens = case.organizer._input_budget(frozen, "cl100k_base", 32000)
    assert fits and tokens == count_tokens(request.profile.system_instructions, "cl100k_base") + count_tokens(request.user_message.content, "cl100k_base")


@pytest.mark.asyncio
async def test_v3_checks_old_summary_reference_role_outside_current_page(history, batch_case, make_turn):
    batch, proposal = batch_case
    assistant = next(source for source in batch.frozen_input.sources if source.ref.role == "assistant")
    proposal.topics[0].summary.confirmed = [SummaryItem(text="旧概要的助理复述", source_ids=[assistant.id])]
    old = batch.model_copy(update={"frozen_input": batch.frozen_input.model_copy(update={"schema_version": 2})})
    topic_id = await publish(history, (old, proposal))
    topic = await history.get_topic("personal", topic_id)
    old_summary = await history.get_summary("personal", topic_id)
    turn, episode = make_turn(episode_id=batch.frozen_input.sources[0].episode_id, content="报告新增范围", accepted_at="2026-12-08T01:04:00Z")
    await history.accept_turn(turn, episode)
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:05:00Z", work_refs=[])
    await history.index_turn("personal", turn.id)
    case = organizer_case(history)
    case.clock.now = datetime(2026, 12, 8, 1, 7, tzinfo=UTC)
    current, error = await case.organizer._freeze(case.clock.now)
    assert error is None and assistant.id not in {source.id for source in current.frozen_input.sources}
    # 特意构造旧引用仍在冻结概要中的v3结果，仓储必须查库判来源角色。
    frozen_topic = BatchTopic(id=topic_id, revision=topic.revision, summary_version=topic.summary_version, summary_state="ready", title=topic.title, scope_text=topic.scope_text, summary=old_summary)
    frozen = current.frozen_input.model_copy(update={"topics": [frozen_topic]})
    current = current.model_copy(update={"frozen_input": frozen})
    output = {"topics": [{"ref": {"kind": "existing", "id": topic_id}, "title": topic.title, "scope_text": topic.scope_text, "add_source_ids": [source.id for source in frozen.sources], "summary": old_summary.model_dump()}], "unassigned_source_ids": [], "deferred_sources": [], "episode_titles": [{"episode_id": item.id, "title": "报告讨论"} for item in frozen.episodes]}
    result = parse_batch_output(json.dumps(output), frozen)
    await history.claim_batch(current)
    with pytest.raises(HistoryValidationError, match="直接用户来源"):
        await history.commit_batch("personal", current.id, result, now="2026-12-08T01:08:00Z")
    assert (await history.get_topic("personal", topic_id)).revision == topic.revision
    assert await history.get_summary("personal", topic_id) == old_summary


@pytest.mark.asyncio
async def test_v3_rebuild_rejects_assistant_confirmed_without_publishing(history, batch_case):
    batch, proposal = batch_case
    topic_id = await publish(history, batch_case)
    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_topics SET summary_state='dirty' WHERE id=?", (topic_id,))
        connection.execute("INSERT INTO assistant_topic_rebuilds VALUES(?,1,?,0,NULL,NULL,'[]','pending',NULL)", (topic_id, json.dumps([source.id for source in batch.frozen_input.sources])))
    case = organizer_case(history)
    current, error = await case.organizer._freeze(case.clock.now)
    assert error is None and current.kind == "rebuild"
    topic = current.frozen_input.topics[0]
    assistant = next(source for source in current.frozen_input.sources if source.ref.role == "assistant")
    summary = proposal.topics[0].summary.model_copy(update={"confirmed": [SummaryItem(text="助理报告不能作为已确认事实", source_ids=[assistant.id])]})
    output = {"topics": [{"ref": {"kind": "existing", "id": topic_id}, "title": topic.title, "scope_text": topic.scope_text, "add_source_ids": [], "summary": summary.model_dump()}], "unassigned_source_ids": [], "deferred_sources": [], "episode_titles": []}
    await history.claim_batch(current)
    with pytest.raises(HistoryValidationError, match="直接用户来源"):
        await history.commit_batch("personal", current.id, parse_batch_output(json.dumps(output), current.frozen_input), now="2026-12-08T01:04:00Z")
    assert (await history.get_topic("personal", topic_id)).summary_state == "dirty"
    assert (await history.list_rebuilds("personal"))[0].cursor == 0


@pytest.mark.asyncio
async def test_user_tail_navigation_is_exact_bounded_and_does_not_repeat_on_next_page(history, batch_case, make_turn):
    topic_id = await publish(history, batch_case)
    batch, _ = batch_case
    text = "用户开头" + "大量原文。" * 1500 + "用户尾部的新约束"
    turn, episode = make_turn(episode_id=batch.frozen_input.sources[0].episode_id, content=text, accepted_at="2026-12-08T01:04:00Z")
    await history.accept_turn(turn, episode)
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:05:00Z", work_refs=[])
    await history.index_turn("personal", turn.id)
    fragments = await history.list_fragments("personal", turn_id=turn.id, limit=1000)
    # 同一轮的多个真实片段只形成一个导航入口。
    with history.connection_scope(write=True) as connection:
        for fragment in fragments:
            connection.execute("INSERT INTO assistant_topic_sources(topic_id,fragment_id,revision) VALUES(?,?,1)", (topic_id, fragment.id))
    service = AssistantHistoryService(history)
    target = HistoryTarget(kind="topic", id=topic_id)
    first = await service.read(HistoryReadQuery(target=target, max_tokens=2048))
    assert 1 <= len(first.raw_hints) <= 2
    hint = first.raw_hints[0]
    assert hint.read_target.id == turn.id
    assert hint.first == text[:len(hint.first)] and len(hint.first) <= 80
    assert hint.last == text[hint.last_ref.start_char:hint.last_ref.end_char] and len(hint.last) <= 80
    assert hint.last_ref.role == "user" and hint.last_ref.fragment_id is None
    assert hint.last.endswith("用户尾部的新约束")
    tail = await service.read(HistoryReadQuery(target=hint.read_target, cursor=hint.last_read_cursor, max_tokens=4096))
    assert tail.records[0].text == hint.last
    assert not tail.raw_hints
    assert count_tokens(first.model_dump_json(), "cl100k_base") <= 2048
    # 低预算省略导航；并不提高必需概要预算或改变记录游标格式。
    small = await service.read(HistoryReadQuery(target=target, max_tokens=768))
    assert not small.raw_hints and count_tokens(small.model_dump_json(), "cl100k_base") <= 768
    assert first.next_cursor
    records = list(first.records)
    cursor = first.next_cursor
    while cursor:
        page = await service.read(HistoryReadQuery(target=target, cursor=cursor, max_tokens=2048))
        assert not page.raw_hints
        records.extend(page.records)
        cursor = page.next_cursor
    assert "".join(record.text for record in records if record.ref.turn_id == turn.id) == text


@pytest.mark.asyncio
async def test_assistant_only_association_has_no_user_navigation(history, batch_case):
    topic_id = await publish(history, batch_case)
    with history.connection_scope(write=True) as connection:
        connection.execute("DELETE FROM assistant_topic_sources WHERE topic_id=? AND fragment_id IN (SELECT id FROM assistant_history_fragments WHERE role='user')", (topic_id,))
    page = await AssistantHistoryService(history).read(HistoryReadQuery(target=HistoryTarget(kind="topic", id=topic_id)))
    assert page.raw_hints == []
