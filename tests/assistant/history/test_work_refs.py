"""精确工作筛选先于文本/语义候选；未运行。"""

import pytest

from dotclaw.assistant.history.models import AssistantReceiptRef, HistoryReadQuery, HistorySearchQuery, HistoryTarget, HistoryWorkRef, TurnWorkRef
from dotclaw.assistant.history.service import AssistantHistoryService
from .recall_support import publish


@pytest.mark.asyncio
async def test_exact_work_ref_filters_raw_and_topic_routes(history, batch_case, ended):
    topic_id = await publish(history, batch_case)
    ref = TurnWorkRef(kind="personal_task", entity_id="real-task", turn_id=ended.id, run_id=ended.run_id, call_id="call", relation="created", source_receipt_ref=AssistantReceiptRef(kind="assistant_operation", operation_key="operation"))
    await history.project_result("personal", ended.run_id, assistant_text=ended.assistant_text, outcome=ended.outcome, finished_at=ended.finished_at, work_refs=[ref])
    service = AssistantHistoryService(history)
    result = await service.search(HistorySearchQuery(query="", work_ref=HistoryWorkRef(kind="personal_task", entity_id="real-task")))
    assert {(item.kind, item.id) for item in result.items} == {("raw", ended.id), ("topic", topic_id)}
    missing = await service.search(HistorySearchQuery(query="预算", work_ref=HistoryWorkRef(kind="personal_task", entity_id="other-task")))
    assert missing.items == []
    page = await service.read(HistoryReadQuery(target=HistoryTarget(kind="topic", id=topic_id)))
    assert HistoryWorkRef(kind="personal_task", entity_id="real-task") in page.work_refs


@pytest.mark.asyncio
async def test_topic_coverage_does_not_claim_global_backlog(history, batch_case, make_turn):
    topic_id = await publish(history, batch_case)
    turn, episode = make_turn(episode_id=batch_case[0].frozen_input.sources[0].episode_id, content="完全无关的新讨论", accepted_at="2026-12-08T01:03:00Z")
    await history.accept_turn(turn, episode)
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:04:00Z", work_refs=[])
    page = await AssistantHistoryService(history).read(HistoryReadQuery(target=HistoryTarget(kind="topic", id=topic_id)))
    assert page.coverage.linked_fragments == len(batch_case[0].frozen_input.sources)
    assert page.coverage.covered_fragments == page.coverage.linked_fragments
    assert page.coverage.global_unorganized_turns == 1 and page.coverage.pending_fragments == 0
