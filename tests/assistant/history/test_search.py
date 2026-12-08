"""中文召回、来源分页及嵌入版本契约；未运行。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.assistant.history.fragments import count_tokens
from dotclaw.assistant.history.models import HistoryReadQuery, HistorySearchQuery, HistoryTarget
from dotclaw.assistant.history.repository import HistoryConflict
from dotclaw.assistant.history.service import AssistantHistoryService, HistoryBudgetTooSmall
from .recall_support import publish


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["预算", "季度报告", "报告预算"])
async def test_chinese_short_like_and_long_trigram_return_directly_readable_refs(history, batch_case, query):
    topic_id = await publish(history, batch_case)
    service = AssistantHistoryService(history)
    result = await service.search(HistorySearchQuery(query=query))
    assert any(item.id == topic_id for item in result.items)
    raw = next(item for item in result.items if item.kind == "raw")
    page = await service.read(HistoryReadQuery(target=raw.read_target, cursor=raw.read_cursor))
    assert "季度报告预算五千元" in "".join(record.text for record in page.records)
    assert result.retrieval_status.embedding == "not_configured"
    assert not hasattr(result, "next_cursor")


@pytest.mark.asyncio
async def test_unindexed_and_failed_raw_remain_searchable(history, ended):
    with history.connection_scope(write=True) as connection:
        connection.execute("DELETE FROM assistant_fragment_fts")
        connection.execute("UPDATE assistant_turns SET fragment_state='failed'")
    result = await AssistantHistoryService(history).search(HistorySearchQuery(query="五千元", kind="raw"))
    assert result.items[0].id == ended.id and not result.items[0].organized
    assert result.items[0].source_refs[0].fragment_id is None


@pytest.mark.asyncio
async def test_empty_query_time_filter_is_half_open_and_does_not_embed(history, batch_case):
    await publish(history, batch_case)
    llm = SimpleNamespace(models_for_purpose=lambda purpose: ("embedding-a",), embed=AsyncMock())
    service = AssistantHistoryService(history, llm=llm)
    before = await service.search(HistorySearchQuery(query="", before="2026-12-08T01:00:00Z"))
    after = await service.search(HistorySearchQuery(query="", after="2026-12-08T01:00:00Z", before="2026-12-08T01:00:01Z"))
    assert not before.items and after.items
    llm.embed.assert_not_awaited()
    assert after.retrieval_status.embedding == "not_used"


@pytest.mark.asyncio
async def test_fts_punctuation_is_literal_not_expression(history, ended):
    result = await AssistantHistoryService(history).search(HistorySearchQuery(query='" OR NOT *'))
    assert not result.items


@pytest.mark.asyncio
async def test_embedding_failure_is_explicit_and_keyword_still_works(history, batch_case):
    await publish(history, batch_case)
    llm = SimpleNamespace(models_for_purpose=lambda purpose: ("embedding-a",), embed=AsyncMock(side_effect=RuntimeError("外部嵌入失败")))
    result = await AssistantHistoryService(history, llm=llm).search(HistorySearchQuery(query="预算"))
    assert result.items and result.retrieval_status.embedding == "failed"
    assert result.retrieval_status.error_code == "embedding_failed"
    assert llm.embed.await_args.kwargs["model"] == "embedding-a"


@pytest.mark.asyncio
async def test_raw_pagination_reconstructs_unicode_without_loss(history, make_turn):
    content = "中文🙂和组合字符é，完整保存。\n" * 1500
    turn, episode = make_turn(content=content)
    await history.accept_turn(turn, episode)
    await history.project_result("personal", turn.run_id, assistant_text="最后的回答。", outcome="completed", finished_at="2026-12-08T01:01:00Z", work_refs=[])
    service = AssistantHistoryService(history)
    target = HistoryTarget(kind="turn", id=turn.id)
    cursor = None
    restored = []
    for _ in range(100):
        page = await service.read(HistoryReadQuery(target=target, cursor=cursor, max_tokens=1024))
        assert count_tokens(page.model_dump_json(), "cl100k_base") <= 1024
        restored.extend(record.text for record in page.records)
        cursor = page.next_cursor
        if cursor is None:
            break
    assert cursor is None and "".join(restored) == content + "最后的回答。"


@pytest.mark.asyncio
async def test_cursor_target_and_version_changes_are_conflicts(history, make_turn):
    turn, episode = make_turn(content="长素材" * 3000)
    await history.accept_turn(turn, episode)
    service = AssistantHistoryService(history)
    target = HistoryTarget(kind="turn", id=turn.id)
    page = await service.read(HistoryReadQuery(target=target, max_tokens=512))
    assert page.next_cursor
    with pytest.raises(HistoryConflict):
        await service.read(HistoryReadQuery(target=HistoryTarget(kind="episode", id=episode.id), cursor=page.next_cursor))
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="failed", finished_at="2026-12-08T01:01:00Z", work_refs=[])
    with pytest.raises(HistoryConflict):
        await service.read(HistoryReadQuery(target=target, cursor=page.next_cursor))


@pytest.mark.asyncio
async def test_read_does_not_cut_summary_to_fit_budget(history, batch_case):
    topic = await publish(history, batch_case)
    service = AssistantHistoryService(history)
    with history.connection_scope(write=True) as connection:
        from dotclaw.assistant.history.models import SummaryItem, TopicSummary
        summary = TopicSummary(goal=None, confirmed=[SummaryItem(text="有来源结论" * 60, source_ids=[batch_case[0].frozen_input.sources[0].id])], proposals=[], open_questions=[], related_work=[])
        connection.execute("UPDATE assistant_topic_summaries SET content_json=?", (summary.model_dump_json(),))
    with pytest.raises(HistoryBudgetTooSmall) as error:
        await service.read(HistoryReadQuery(target=HistoryTarget(kind="topic", id=topic), max_tokens=256))
    assert 256 < error.value.min_tokens <= 4096


@pytest.mark.asyncio
async def test_summary_index_uses_current_versions_and_semantic_search_is_bounded(history, batch_case):
    await publish(history, batch_case)
    llm = SimpleNamespace(models_for_purpose=lambda purpose: ("embedding-a",), embed=AsyncMock(return_value=[[1.0, 0.0]]))
    service = AssistantHistoryService(history, llm=llm, embedding_dimensions=2)
    assert (await service.index_pending())["ready"] == 1
    result = await service.search(HistorySearchQuery(query="报表范围", kind="topic"))
    assert result.items and result.retrieval_status.mode == "hybrid"
    assert llm.embed.await_args.kwargs == {"model": "embedding-a", "purpose": "embedding", "dimensions": 2}


@pytest.mark.asyncio
async def test_rrf_ties_are_stable_and_candidate_cut_is_explicit(history, batch_case):
    await publish(history, batch_case)
    service = AssistantHistoryService(history)
    query = HistorySearchQuery(query="预算", limit=1)
    first = await service.search(query)
    second = await service.search(query)
    assert first == second and first.truncated and len(first.items) == 1


@pytest.mark.asyncio
async def test_topic_cursor_rejects_changed_link_revision(history, make_turn):
    turn, episode = make_turn(content="来源素材保留全部内容。" * 2000)
    await history.accept_turn(turn, episode)
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:01:00Z", work_refs=[])
    await history.index_turn("personal", turn.id)
    fragments = await history.list_fragments("personal", turn_id=turn.id)
    with history.connection_scope(write=True) as connection:
        connection.execute("INSERT INTO assistant_topics(id,assistant_id,title,scope_text,revision,summary_state,created_at,updated_at) VALUES('topic','personal','素材','来源讨论',1,'missing','2026-12-08T01:02:00Z','2026-12-08T01:02:00Z')")
        for fragment in fragments:
            connection.execute("INSERT INTO assistant_topic_sources(topic_id,fragment_id,revision) VALUES('topic',?,1)", (fragment.id,))
    service = AssistantHistoryService(history)
    target = HistoryTarget(kind="topic", id="topic")
    page = await service.read(HistoryReadQuery(target=target, max_tokens=1024))
    assert page.next_cursor and page.records
    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_topics SET revision=2 WHERE id='topic'")
    with pytest.raises(HistoryConflict):
        await service.read(HistoryReadQuery(target=target, cursor=page.next_cursor, max_tokens=1024))


@pytest.mark.asyncio
async def test_episode_cursor_excludes_turns_accepted_after_first_page(history, make_turn):
    turn, episode = make_turn(content="分页素材。" * 1500)
    await history.accept_turn(turn, episode)
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:01:00Z", work_refs=[])
    service = AssistantHistoryService(history)
    target = HistoryTarget(kind="episode", id=episode.id)
    first = await service.read(HistoryReadQuery(target=target, max_tokens=1024))
    newer, _ = make_turn(episode_id=episode.id, content="后来的输入不可混入旧分页", accepted_at="2026-12-08T01:02:00Z")
    await history.accept_turn(newer, episode)
    records = list(first.records)
    cursor = first.next_cursor
    for _ in range(100):
        if cursor is None:
            break
        page = await service.read(HistoryReadQuery(target=target, cursor=cursor, max_tokens=1024))
        records.extend(page.records)
        cursor = page.next_cursor
    assert cursor is None and {record.ref.turn_id for record in records} == {turn.id}


@pytest.mark.asyncio
async def test_failed_embedding_is_not_automatically_retried(history, batch_case):
    await publish(history, batch_case)
    llm = SimpleNamespace(models_for_purpose=lambda purpose: ("embedding-a",), embed=AsyncMock(side_effect=RuntimeError("失败")))
    service = AssistantHistoryService(history, llm=llm, embedding_dimensions=2)
    assert (await service.index_pending())["failed"] == 1
    await service.index_pending()
    assert llm.embed.await_count == 1
