"""冻结输入、严格输出、标题与无工具执行契约；未运行。"""

import pytest

from dotclaw.assistant.history.fragments import count_tokens
from dotclaw.assistant.history.prompts import ORGANIZER_PROMPT
from dotclaw.runtime.domain.facts import MessageRole, RunOriginKind
from .organizer_support import organizer_case, unassigned


@pytest.mark.asyncio
async def test_runtime_request_is_system_no_tools_and_separate_scope(history, ended):
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal"))[0]
    request = case.runtime.requests[batch.run_id]
    assert request.scope.context_id == "history-organizer" and request.scope.owner_id == "personal"
    assert request.user_message.role is MessageRole.SYSTEM
    assert request.projection_session_id is None
    assert request.origin.kind is RunOriginKind.ASSISTANT_HISTORY and request.origin.reference_id == batch.id
    assert request.execution_binding.allowed_tool_names == ()
    assert request.profile.context_slots == ("identity", "conversation", "run_messages")
    assert request.profile.max_iterations == 1 and not request.profile.allow_model_fallback
    assert count_tokens(ORGANIZER_PROMPT, "cl100k_base") + count_tokens(request.user_message.content, "cl100k_base") <= 12000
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
