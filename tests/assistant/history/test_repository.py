"""输入、投影、关联、更正和幂等契约；未运行。"""

from uuid import UUID, uuid5

import pytest

from dotclaw.assistant.history.models import CorrectionCommand, TopicEmbedding
from dotclaw.assistant.history.repository import HistoryConflict, HistoryValidationError


@pytest.mark.asyncio
async def test_accept_deduplicates_before_busy_and_notification_validation(history, make_turn):
    turn, episode = make_turn()
    calls = []
    saved, duplicate = await history.accept_turn(turn, episode, bind_notification=lambda c: calls.append(c))
    assert not duplicate and saved.seq > 0
    replay, duplicate = await history.accept_turn(turn, episode, bind_notification=lambda c: pytest.fail("重放不应再次检查通知"))
    assert duplicate and replay.id == turn.id and len(calls) == 1
    with pytest.raises(HistoryConflict):
        await history.accept_turn(turn.model_copy(update={"request_hash": "changed"}), episode)
    other, _ = make_turn(episode_id=episode.id)
    with pytest.raises(HistoryConflict):
        await history.accept_turn(other, episode)


@pytest.mark.asyncio
async def test_projection_is_immutable_and_repeat_does_not_increment(history, ended):
    replay = await history.project_result("personal", ended.run_id, assistant_text=ended.assistant_text, outcome=ended.outcome, finished_at=ended.finished_at, work_refs=[])
    assert replay.raw_revision == ended.raw_revision == 2
    with pytest.raises(HistoryConflict):
        await history.project_result("personal", ended.run_id, assistant_text="改写原文", outcome=ended.outcome, finished_at=ended.finished_at, work_refs=[])


@pytest.mark.asyncio
async def test_batch_commit_deterministic_topic_and_replay(history, batch_case):
    batch, proposal = batch_case
    await history.claim_batch(batch)
    result = await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T02:00:00Z")
    assert result.state == "committed"
    topic_id = str(uuid5(UUID(batch.id), "n1"))
    topic = await history.get_topic("personal", topic_id)
    assert topic.summary_version == 1
    await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T03:00:00Z")
    assert (await history.get_topic("personal", topic_id)).summary_version == 1
    assert (await history.get_turn("personal", batch.frozen_input.sources[0].ref.turn_id)).user_text == "季度报告预算五千元"
    assert all(f.process_state == "processed" for f in await history.list_fragments("personal"))


@pytest.mark.asyncio
async def test_batch_rejects_missing_source_without_advancing(history, batch_case):
    batch, proposal = batch_case
    await history.claim_batch(batch)
    bad = proposal.model_copy(update={"topics": [], "unassigned_source_ids": []})
    with pytest.raises(HistoryValidationError):
        await history.commit_batch("personal", batch.id, bad, now="2026-12-08T02:00:00Z")
    assert all(f.process_state == "claimed" for f in await history.list_fragments("personal"))


@pytest.mark.asyncio
async def test_correction_invalidates_summary_and_replay_does_not_repeat(history, batch_case, make_turn):
    batch, proposal = batch_case
    await history.claim_batch(batch)
    await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T01:02:00Z")
    topic_id = str(uuid5(UUID(batch.id), "n1"))
    original = await history.get_topic("personal", topic_id)
    turn, episode = make_turn(episode_id=batch.frozen_input.sources[0].episode_id, content="更正预算，改为八千元。", accepted_at="2026-12-08T01:03:00Z")
    await history.accept_turn(turn, episode)
    await history.mark_prepared("personal", turn.run_id)
    command = CorrectionCommand(topic_id=topic_id, expected_revision=original.revision, source_quote="预算，改为八千元", note="原预算作废")
    arguments = dict(run_id=turn.run_id, call_id="call", operation_key="correct-key", arguments_hash="hash", now="2026-12-08T01:04:00Z")
    operation = await history.apply_correction("personal", command, **arguments)
    assert await history.get_summary("personal", topic_id) is None
    assert (await history.get_topic("personal", topic_id)).summary_state == "dirty"
    assert (await history.list_rebuilds("personal"))[0].pending_turn_id == turn.id
    replay = await history.apply_correction("personal", command, **arguments)
    assert replay == operation
    await history.project_result("personal", turn.run_id, assistant_text="已记录更正。", outcome="completed", finished_at="2026-12-08T01:05:00Z", work_refs=[])
    await history.index_turn("personal", turn.id)
    rebuild = (await history.list_rebuilds("personal"))[0]
    assert rebuild.pending_turn_id is None and rebuild.target_revision == original.revision + 2


@pytest.mark.asyncio
async def test_late_embedding_is_rejected(history, batch_case):
    batch, proposal = batch_case
    await history.claim_batch(batch)
    await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T01:02:00Z")
    topic_id = str(uuid5(UUID(batch.id), "n1"))
    await history.configure_embeddings("personal", model_key="model-a", dimensions=2, now="2026-12-08T01:03:00Z")
    stale = TopicEmbedding(topic_id=topic_id, summary_version=1, model_key="model-a", dimensions=2, vector_blob=b"fixture", state="ready", error=None, updated_at="2026-12-08T01:04:00Z")
    await history.configure_embeddings("personal", model_key="model-b", dimensions=2, now="2026-12-08T01:03:30Z")
    assert not await history.save_embedding("personal", stale)


@pytest.mark.asyncio
async def test_two_topics_share_raw_source_without_copying(history, batch_case):
    from dotclaw.assistant.history.models import NewTopicRef
    batch, proposal = batch_case
    second = proposal.topics[0].model_copy(update={"ref": NewTopicRef(kind="new", key="n2"), "title": "另一个话题"})
    proposal = proposal.model_copy(update={"topics": proposal.topics + [second]})
    await history.claim_batch(batch)
    await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T02:00:00Z")
    with history.connection_scope() as connection:
        assert connection.execute("SELECT count(*) FROM assistant_turns").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM assistant_topic_sources").fetchone()[0] == len(batch.frozen_input.sources) * 2


@pytest.mark.asyncio
async def test_commit_failure_retry_preserves_attempt_run_and_output(history, batch_case):
    batch, proposal = batch_case
    await history.claim_batch(batch)
    await history.mark_batch_running("personal", batch.id, now="2026-12-08T01:02:00Z")
    await history.fail_batch("personal", batch.id, stage="commit", code="sqlite", message="存储失败", now="2026-12-08T01:03:00Z", result=proposal)
    retried = await history.retry_batch("personal", batch.id, now="2026-12-08T01:04:00Z", previous_run_stopped=True)
    assert (retried.attempt, retried.run_id, retried.result) == (1, batch.run_id, proposal)
    assert retried.attempt_started_at == "2026-12-08T01:02:00Z"
    committed = await history.commit_batch("personal", batch.id, retried.result, now="2026-12-08T01:05:00Z")
    assert committed.state == "committed"


@pytest.mark.asyncio
async def test_stale_source_version_obsoletes_whole_batch(history, batch_case):
    batch, proposal = batch_case
    await history.claim_batch(batch)
    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_turns SET raw_revision=3")
    result = await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T02:00:00Z")
    assert result.state == "obsolete"
    with history.connection_scope() as connection:
        assert connection.execute("SELECT count(*) FROM assistant_topic_summaries").fetchone()[0] == 0
        assert {r[0] for r in connection.execute("SELECT process_state FROM assistant_history_fragments")} == {"pending"}


@pytest.mark.asyncio
async def test_unknown_work_reference_rejects_entire_result(history, batch_case):
    from dotclaw.assistant.history.models import HistoryWorkRef
    batch, proposal = batch_case
    bad_summary = proposal.topics[0].summary.model_copy(update={"related_work": [HistoryWorkRef(kind="background_job", entity_id="forged")]})
    bad = proposal.model_copy(update={"topics": [proposal.topics[0].model_copy(update={"summary": bad_summary})]})
    await history.claim_batch(batch)
    with pytest.raises(HistoryValidationError, match="未知工作"):
        await history.commit_batch("personal", batch.id, bad, now="2026-12-08T02:00:00Z")


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted_at,new_episode", [("2026-12-08T01:30:59Z", False), ("2026-12-08T01:31:00Z", True)])
async def test_idle_boundary_is_based_on_finished_at(history, ended, make_turn, accepted_at, new_episode):
    turn, episode = make_turn(episode_id=None if new_episode else ended.episode_id, accepted_at=accepted_at)
    await history.accept_turn(turn, episode)
    assert (turn.episode_id != ended.episode_id) == new_episode
    previous = await history.get_episode("personal", ended.episode_id)
    assert (previous.closed_at is not None) == new_episode


@pytest.mark.asyncio
async def test_rebuild_final_publish_clears_control_without_stealing_incremental_progress(history, batch_case, make_turn):
    from uuid import uuid4
    from dotclaw.assistant.history.models import BatchSource, BatchTopic, ExistingTopicRef, FrozenBatchInput, HistoryBatch, HistoryBatchProposal, HistorySourceRef, RebuildInput, SummaryItem, TopicProposal, TopicSummary
    batch, proposal = batch_case
    await history.claim_batch(batch)
    await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T01:02:00Z")
    topic_id = str(uuid5(UUID(batch.id), "n1"))
    topic = await history.get_topic("personal", topic_id)
    turn, episode = make_turn(episode_id=batch.frozen_input.sources[0].episode_id, content="更正为八千元", accepted_at="2026-12-08T01:03:00Z")
    await history.accept_turn(turn, episode)
    await history.mark_prepared("personal", turn.run_id)
    await history.apply_correction("personal", CorrectionCommand(topic_id=topic_id, expected_revision=topic.revision, source_quote="更正为八千元", note="覆盖旧预算"), run_id=turn.run_id, call_id="call", operation_key="correct", arguments_hash="hash", now="2026-12-08T01:04:00Z")
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:05:00Z", work_refs=[])
    await history.index_turn("personal", turn.id)
    rebuild = (await history.list_rebuilds("personal"))[0]
    fragments = {f.id: f for f in await history.list_fragments("personal")}
    sources = []
    for id in rebuild.source_ids:
        fragment = fragments[id]
        owner = await history.get_turn("personal", fragment.turn_id)
        ref = HistorySourceRef(turn_id=fragment.turn_id, raw_revision=fragment.raw_revision, role=fragment.role, start_char=fragment.start_char, end_char=fragment.end_char, fragment_id=id)
        sources.append(BatchSource(id=id, ref=ref, content=await history.read_source("personal", ref), turn_seq=owner.seq, episode_id=owner.episode_id, turn_outcome=owner.outcome, correction_notes=[]))
    topic = await history.get_topic("personal", topic_id)
    frozen = FrozenBatchInput(kind="rebuild", sources=sources, overlap_sources=[], backfill_sources=[], topics=[BatchTopic(id=topic.id, revision=topic.revision, summary_version=None, summary_state="dirty", title=topic.title, scope_text=topic.scope_text, summary=None)], work_refs=[], episodes=[], cutoff_seq=max(s.turn_seq for s in sources), model_id="fixture", tokenizer_encoding="cl100k_base", prompt_version="v1", rebuild=RebuildInput(topic_id=topic.id, target_revision=topic.revision, cursor=0, next_cursor=len(sources), total_sources=len(sources), prior_draft=None))
    rebuilding = HistoryBatch(id=str(uuid4()), assistant_id="personal", kind="rebuild", run_id=str(uuid4()), frozen_input=frozen, frozen_request_json='{"fixture":true}', created_at="2026-12-08T01:06:00Z")
    correction_fragment = next(s.id for s in sources if s.ref.turn_id == turn.id)
    summary = TopicSummary(goal=None, confirmed=[SummaryItem(text="预算改为八千元", source_ids=[correction_fragment])], proposals=[], open_questions=[], related_work=[])
    output = HistoryBatchProposal(topics=[TopicProposal(ref=ExistingTopicRef(kind="existing", id=topic.id, expected_revision=topic.revision), title=topic.title, scope_text=topic.scope_text, add_source_ids=[], summary=summary)], unassigned_source_ids=[], deferred_sources=[], episode_titles=[])
    await history.claim_batch(rebuilding)
    await history.commit_batch("personal", rebuilding.id, output, now="2026-12-08T01:07:00Z")
    assert not await history.list_rebuilds("personal")
    assert (await history.get_topic("personal", topic.id)).summary_state == "ready"
    correction_sources = await history.list_fragments("personal", turn_id=turn.id)
    assert {f.process_state for f in correction_sources} == {"pending"}
