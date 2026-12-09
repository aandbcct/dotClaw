"""严格模型契约测试。"""

import pytest
from pydantic import ValidationError

from dotclaw.assistant.history.models import (
    CorrectionCommand, HistoryBatchProposal, HistorySearchQuery,
    HistorySourceRef, SummaryItem, TopicSummary,
)


def test_ref_rejects_unknown_fields_and_empty_range():
    data = dict(turn_id="turn", raw_revision=1, role="user", start_char=0, end_char=1)
    with pytest.raises(ValidationError):
        HistorySourceRef(**data, text="不得复制正文")
    with pytest.raises(ValidationError):
        HistorySourceRef(**{**data, "end_char": 0})
    with pytest.raises(ValidationError):
        HistorySourceRef(**{**data, "raw_revision": "1"})


def test_summary_bounds_and_unique_sources():
    with pytest.raises(ValidationError):
        SummaryItem(text="结论", source_ids=["x", "x"])
    item = SummaryItem(text="结论", source_ids=["x"])
    with pytest.raises(ValidationError):
        TopicSummary(goal=item, confirmed=[item] * 20, proposals=[], open_questions=[], related_work=[])


def test_empty_search_requires_filter():
    with pytest.raises(ValidationError):
        HistorySearchQuery(query="")
    assert HistorySearchQuery(query="", after="2026-12-08T00:00:00Z").limit == 8


def test_correction_does_not_accept_replacement_summary():
    with pytest.raises(ValidationError):
        CorrectionCommand(topic_id="t", expected_revision=1, source_quote="更正", note="说明", summary={})
    with pytest.raises(ValidationError):
        CorrectionCommand(topic_id="t", expected_revision=1, source_quote="更正", note="说明", add_fragment_ids=["a"], remove_fragment_ids=["a"])


def test_batch_rejects_unknown_top_level_output():
    with pytest.raises(ValidationError):
        HistoryBatchProposal(topics=[], unassigned_source_ids=[], deferred_sources=[], episode_titles=[], arbitrary="bad")


@pytest.mark.parametrize("field", ["confirmed", "proposals", "open_questions"])
def test_prompt_example_matches_strict_schema_and_rejects_object_instead_of_array(field):
    """提示词完整示例必须符合当前严格格式，模型单项对象不能被悄悄转换。"""
    import json
    from dotclaw.assistant.history.prompts import ORGANIZER_PROMPT

    example = next(line for line in ORGANIZER_PROMPT.splitlines() if line.startswith('{"topics":'))
    proposal = HistoryBatchProposal.model_validate_json(example)
    assert len(proposal.topics) == 1
    data = json.loads(example)
    data["topics"][0]["summary"][field] = {"text": "不得接收对象", "source_ids": ["真实用户片段ID"]}
    with pytest.raises(ValidationError):
        HistoryBatchProposal.model_validate(data)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["incremental", "rebuild"])
async def test_organizer_prompt_copies_real_ids_versions_and_read_only_source_boundaries(batch_case, kind):
    """动态约束逐字保留真实ID/版本，重建与只读来源不混入状态分类。"""
    import json
    from dotclaw.assistant.history.models import BatchEpisode, RebuildInput
    from dotclaw.assistant.history.prompts import organizer_prompt

    frozen = batch_case[0].frozen_input
    original = frozen.sources[0]
    overlap = original.model_copy(update={"id": "overlap-only", "ref": original.ref.model_copy(update={"fragment_id": "overlap-only"})})
    backfill = original.model_copy(update={"id": "backfill-only", "ref": original.ref.model_copy(update={"fragment_id": "backfill-only"})})
    data = frozen.model_dump()
    data.update(kind=kind, overlap_sources=[overlap.model_dump()], backfill_sources=[backfill.model_dump()],
        episodes=[BatchEpisode(id="episode-a", revision=2, title="报告").model_dump(), BatchEpisode(id="episode-b", revision=7, title="旅行").model_dump()] if kind == "incremental" else [],
        rebuild=RebuildInput(topic_id="topic-a", target_revision=1, cursor=0, next_cursor=1, total_sources=1, prior_draft=None).model_dump() if kind == "rebuild" else None)
    frozen = type(frozen).model_validate(data)
    constraints = json.loads(organizer_prompt(frozen).splitlines()[-1])
    assert constraints["required_episode_titles"] == ([{"episode_id": "episode-a", "expected_revision": 2}, {"episode_id": "episode-b", "expected_revision": 7}] if kind == "incremental" else [])
    assert constraints["source_classification"] == {
        "unassigned_or_deferred_source_ids": [source.id for source in frozen.sources] if kind == "incremental" else [],
        "read_only_overlap_source_ids": ["overlap-only"], "read_only_backfill_source_ids": ["backfill-only"],
    }
