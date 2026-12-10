"""历史变更的独立回执、当前资料和来源限制；未运行。"""

from dataclasses import replace

import pytest

from dotclaw.assistant.history.models import CorrectionCommand, HistoryFocusInput, HistoryReadQuery, HistoryTarget
from dotclaw.assistant.history.repository import HistoryConflict
from .recall_support import active_service, publish


@pytest.mark.asyncio
async def test_authorized_other_agent_can_correct_and_dirty_read_hides_old_summary(history, batch_case, make_turn):
    topic_id = await publish(history, batch_case)
    topic = await history.get_topic("personal", topic_id)
    service, turn, context = await active_service(history, make_turn, batch_case[0].frozen_input.sources[0].episode_id)
    result = await service.correct(CorrectionCommand(topic_id=topic_id, expected_revision=topic.revision, source_quote="更正预算为八千元", note="五千元作废"), context)
    assert result["receipt"]["kind"] == "correct"
    page = await service.read(HistoryReadQuery(target=HistoryTarget(kind="topic", id=topic_id)))
    assert page.summary is None and page.summary_state == "dirty" and page.coverage.covered_fragments == 0
    assert page.corrections[0].source_ref.turn_id == turn.id


@pytest.mark.asyncio
async def test_focus_replay_does_not_reverse_later_focus(history, batch_case, make_turn):
    topic_id = await publish(history, batch_case)
    service, _, context = await active_service(history, make_turn, batch_case[0].frozen_input.sources[0].episode_id)
    first = await service.focus(HistoryFocusInput(topic_id=topic_id), context)
    await service.focus(HistoryFocusInput(topic_id=None), replace(context, idempotency_key="clear", tool_call_id="clear-call"))
    replay = await service.focus(HistoryFocusInput(topic_id=topic_id), context)
    assert replay["receipt"] == first["receipt"]
    assert (await history.get_state()).focus_topic_id is None
    with pytest.raises(HistoryConflict):
        await service.focus(HistoryFocusInput(topic_id=None), context)


@pytest.mark.asyncio
async def test_error_receipt_is_replayed_without_revalidating_stale_revision(history, batch_case, make_turn):
    topic_id = await publish(history, batch_case)
    service, _, context = await active_service(history, make_turn, batch_case[0].frozen_input.sources[0].episode_id)
    bad = CorrectionCommand(topic_id=topic_id, expected_revision=99, source_quote="更正预算为八千元", note="说明")
    first = await service.correct(bad, context)
    assert first["receipt"]["kind"] == "error"
    service._runs.find_run.side_effect = AssertionError("旧回执重放不应再查询运行")
    assert await service.correct(bad, context) == first


@pytest.mark.asyncio
async def test_read_revision_drives_correction_when_summary_version_differs(history, batch_case, make_turn):
    topic_id = await publish(history, batch_case)
    # 构造关联修订已推进、概要版本仍为1的状态，二者不能混用。
    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_topics SET revision=7 WHERE id=?", (topic_id,))
    service, _, context = await active_service(history, make_turn, batch_case[0].frozen_input.sources[0].episode_id)
    query = HistoryReadQuery(target=HistoryTarget(kind="topic", id=topic_id))
    page = await service.read(query)
    assert page.topic_revision == 7 and page.summary_version == 1
    wrong = await service.correct(CorrectionCommand(topic_id=topic_id, expected_revision=page.summary_version, source_quote="更正预算为八千元", note="五千元作废"), replace(context, idempotency_key="summary-version", tool_call_id="wrong-version"))
    assert wrong["receipt"]["code"] == "version_conflict"
    command = CorrectionCommand(topic_id=topic_id, expected_revision=page.topic_revision, source_quote="更正预算为八千元", note="五千元作废")
    corrected = await service.correct(command, context)
    assert corrected["receipt"]["kind"] == "correct" and corrected["receipt"]["new_revision"] == 8
    dirty = await service.read(query)
    assert dirty.topic_revision == 8 and dirty.summary_state == "dirty" and dirty.summary is None
    stale = await service.correct(command, replace(context, idempotency_key="stale", tool_call_id="stale-call"))
    assert stale["receipt"]["code"] == "version_conflict"
    latest = await service.correct(command.model_copy(update={"expected_revision": dirty.topic_revision}), replace(context, idempotency_key="latest", tool_call_id="latest-call"))
    assert latest["receipt"]["kind"] == "correct" and latest["receipt"]["new_revision"] == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["turn", "episode"])
async def test_raw_read_has_no_topic_revision(history, ended, kind):
    from dotclaw.assistant.history.service import AssistantHistoryService

    page = await AssistantHistoryService(history).read(HistoryReadQuery(target=HistoryTarget(kind=kind, id=ended.id if kind == "turn" else ended.episode_id)))
    assert page.topic_revision is None
