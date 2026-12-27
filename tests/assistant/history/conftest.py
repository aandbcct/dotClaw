"""PA6 存储测试夹具；本阶段仅编写，未执行动态验证。"""

from uuid import uuid4

import pytest
import pytest_asyncio

from dotclaw.assistant.history.models import (
    BatchEpisode, BatchSource, ContextManifest, EpisodeTitle, FrozenBatchInput,
    HistoryBatch, HistoryBatchProposal, HistoryEpisode, HistorySourceRef,
    HistoryTurn, NewTopicRef, SummaryItem, TopicProposal, TopicSummary,
)
from dotclaw.assistant.history.repository import SqliteAssistantHistoryRepository
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


NOW = "2026-12-08T01:00:00.000000Z"
END = "2026-12-08T01:01:00.000000Z"


@pytest_asyncio.fixture
async def history(tmp_path):
    path = tmp_path / "isolated.sqlite3"
    await SqlitePersonalTaskRepository(path).initialize(new_standalone=True)
    return SqliteAssistantHistoryRepository(path)


@pytest.fixture
def make_turn():
    def make(*, episode_id=None, content="季度报告预算五千元", accepted_at=NOW):
        id = episode_id or str(uuid4())
        episode = HistoryEpisode(id=id, assistant_id="personal", title="2026-12-08 季度报告", started_at=accepted_at)
        turn = HistoryTurn(id=str(uuid4()), assistant_id="personal", episode_id=id,
            client_request_id=str(uuid4()), request_hash=str(uuid4()), user_message_id=str(uuid4()), run_id=str(uuid4()),
            user_text=content, accepted_at=accepted_at, tokenizer_encoding="cl100k_base", frozen_request_json='{"frozen":"fixture"}', context_manifest=ContextManifest(episode_id=id))
        return turn, episode
    return make


@pytest_asyncio.fixture
async def ended(history, make_turn):
    turn, episode = make_turn()
    await history.accept_turn(turn, episode)
    await history.mark_prepared("personal", turn.run_id)
    turn = await history.project_result("personal", turn.run_id, assistant_text="收到，先讨论。", outcome="completed", finished_at=END, work_refs=[])
    await history.index_turn("personal", turn.id)
    return await history.get_turn("personal", turn.id)


@pytest_asyncio.fixture
async def batch_case(history, ended):
    fragments = await history.list_fragments("personal", turn_id=ended.id)
    sources = []
    for f in fragments:
        ref = HistorySourceRef(turn_id=f.turn_id, raw_revision=f.raw_revision, role=f.role, start_char=f.start_char, end_char=f.end_char, fragment_id=f.id)
        sources.append(BatchSource(id=f.id, ref=ref, content=await history.read_source("personal", ref), turn_seq=ended.seq, episode_id=ended.episode_id, turn_outcome=ended.outcome, correction_notes=[]))
    episode = await history.get_episode("personal", ended.episode_id)
    frozen = FrozenBatchInput(kind="incremental", sources=sources, overlap_sources=[], backfill_sources=[], topics=[], work_refs=[], episodes=[BatchEpisode(id=episode.id, revision=episode.revision, title=episode.title)], cutoff_seq=ended.seq, model_id="fixture", tokenizer_encoding="cl100k_base", prompt_version="v1", rebuild=None)
    batch = HistoryBatch(id=str(uuid4()), assistant_id="personal", kind="incremental", run_id=str(uuid4()), frozen_input=frozen, frozen_request_json='{"fixture":true}', created_at=END)
    summary = TopicSummary(goal=None, confirmed=[SummaryItem(text="预算五千元", source_ids=[sources[0].id])], proposals=[], open_questions=[], related_work=[])
    proposal = HistoryBatchProposal(topics=[TopicProposal(ref=NewTopicRef(kind="new", key="n1"), title="季度报告", scope_text="报告预算讨论", add_source_ids=[s.id for s in sources], summary=summary)], unassigned_source_ids=[], deferred_sources=[], episode_titles=[EpisodeTitle(episode_id=episode.id, expected_revision=episode.revision, title="讨论季度报告预算")])
    return batch, proposal
