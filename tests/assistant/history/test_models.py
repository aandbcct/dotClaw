"""严格模型契约测试；未运行。"""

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
