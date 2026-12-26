"""冻结输入、严格输出、标题与无工具执行契约。"""

import pytest

from dotclaw.assistant.history.fragments import count_tokens
from dotclaw.assistant.history.prompts import organizer_prompt
from dotclaw.runtime.domain.facts import MessageRole, RunOriginKind
from .organizer_support import organizer_case, unassigned


@pytest.mark.asyncio
async def test_runtime_request_separates_system_prompt_and_user_data_without_tools(history, ended):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    request = case.runtime.requests[batch.run_id]
    assert request.scope.context_id == "history-organizer" and request.scope.owner_id == "personal"
    assert request.user_message.role is MessageRole.USER
    assert request.user_message.content == case.organizer._model_input(batch.frozen_input)
    assert request.projection_session_id is None
    assert request.origin.kind is RunOriginKind.ASSISTANT_HISTORY and request.origin.reference_id == batch.id
    assert request.execution_binding.allowed_tool_names == ()
    assert request.profile.context_slots == ("identity", "conversation", "run_messages")
    assert request.profile.max_iterations == 1 and not request.profile.allow_model_fallback
    assert request.profile.system_instructions == organizer_prompt(batch.frozen_input)
    actual_tokens = count_tokens(request.profile.system_instructions, "cl100k_base") + count_tokens(request.user_message.content, "cl100k_base")
    assert actual_tokens <= 12000
    assert case.organizer._input_budget(batch.frozen_input, "cl100k_base", 32000) == (True, actual_tokens)
    assert batch.frozen_input.episodes[0].id == ended.episode_id


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["not-json", '{"topics":[],"unassigned_source_ids":[],"deferred_sources":[],"episode_titles":[]}', '{"topics":[],"unassigned_source_ids":["forged"],"deferred_sources":[],"episode_titles":[],"extra":1}'])
async def test_invalid_model_output_fails_whole_batch_without_advancing_sources(history, ended, invalid):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    case.runtime.finish(batch.run_id, invalid)
    await case.organizer.tick()
    saved = await history.get_batch("personal", batch.id)
    assert saved.state == "failed" and saved.failure_stage == "validation"
    assert {f.process_state for f in await history.list_fragments("personal")} == {"failed"}
    assert len(case.runtime.scheduled) == 1
    await case.organizer.tick()
    assert len(case.runtime.scheduled) == 1


@pytest.mark.asyncio
async def test_expired_episode_title_skips_only_title_but_commits_progress(history, ended):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_episodes SET revision=revision+1 WHERE id=?", (ended.episode_id,))
    case.runtime.finish(batch.run_id, unassigned(batch))
    await case.organizer.tick()
    assert (await history.get_batch("personal", batch.id)).state == "committed"
    assert (await history.get_episode("personal", ended.episode_id)).title_kind == "fallback"
    assert all(f.process_state == "processed" for f in await history.list_fragments("personal"))


@pytest.mark.asyncio
async def test_small_window_persists_single_failure_without_model_call(history, ended):
    case = organizer_case(history, window=128)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    assert batch.state == "failed" and batch.error_code == "input_budget_exceeded"
    assert not case.runtime.scheduled
    assert {fragment.process_state for fragment in await history.list_fragments("personal")} == {"failed"}
    await case.organizer.tick()
    assert len(await history.list_batches("personal")) == 1


@pytest.mark.asyncio
async def test_long_single_turn_continues_from_pending_fragments_without_seq_watermark(history, make_turn):
    turn, episode = make_turn(content="长报告讨论逐字保留。" * 2500)
    await history.accept_turn(turn, episode)
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:01:00Z", work_refs=[])
    await history.index_turn("personal", turn.id)
    case = organizer_case(history)
    await case.organizer.tick()
    first = (await history.list_batches("personal", states=("running",)))[0]
    case.runtime.finish(first.run_id, unassigned(first))
    await case.organizer.tick()
    await case.organizer.tick()
    second = (await history.list_batches("personal", states=("running",)))[0]
    assert {s.turn_seq for s in first.frozen_input.sources + second.frozen_input.sources} == {1}
    assert not {s.id for s in first.frozen_input.sources} & {s.id for s in second.frozen_input.sources}


@pytest.mark.asyncio
async def test_overlap_ids_cannot_be_classified_as_unassigned_or_change_old_progress(history, ended, make_turn):
    """真实M12的只读overlap误填分类必须整批拒绝，不能放宽为成功。"""
    import json
    from datetime import UTC, datetime

    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_history_fragments SET process_state='processed'")
    current, episode = make_turn(episode_id=ended.episode_id, content="另一个新报告讨论", accepted_at="2026-12-08T01:04:00Z")
    await history.accept_turn(current, episode)
    await history.project_result("personal", current.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:04:01Z", work_refs=[])
    await history.index_turn("personal", current.id)
    case = organizer_case(history)
    case.clock.now = datetime(2026, 12, 8, 1, 7, tzinfo=UTC)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    overlap_ids = {source.id for source in batch.frozen_input.overlap_sources}
    assert overlap_ids
    constraints = json.loads(case.runtime.requests[batch.run_id].profile.system_instructions.splitlines()[-1])
    assert overlap_ids == set(constraints["source_classification"]["read_only_overlap_source_ids"])
    assert not overlap_ids.intersection(constraints["source_classification"]["unassigned_or_deferred_source_ids"])
    output = json.loads(unassigned(batch))
    output["unassigned_source_ids"].extend(overlap_ids)
    case.runtime.finish(batch.run_id, json.dumps(output, ensure_ascii=False))
    await case.organizer.tick()
    failed = await history.get_batch("personal", batch.id)
    assert failed.state == "failed" and failed.error_code == "invalid_output"
    assert {fragment.process_state for fragment in await history.list_fragments("personal", turn_id=ended.id)} == {"processed"}
    assert {fragment.process_state for fragment in await history.list_fragments("personal", turn_id=current.id)} == {"failed"}
