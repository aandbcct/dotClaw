"""固定来源多页重建、公开指针与最终退出；未运行。"""

import json

import pytest

from .organizer_support import organizer_case


@pytest.mark.asyncio
async def test_multi_page_rebuild_does_not_publish_drafts_or_advance_incremental_progress(history, make_turn):
    turn, episode = make_turn(content="季度报告预算和范围需要逐项讨论。\n" * 1800)
    await history.accept_turn(turn, episode)
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:01:00Z", work_refs=[])
    await history.index_turn("personal", turn.id)
    fragments = await history.list_fragments("personal", turn_id=turn.id, limit=1000)
    assert sum(f.tokens for f in fragments) > 4096
    with history.connection_scope(write=True) as connection:
        connection.execute("INSERT INTO assistant_topics(id,assistant_id,title,scope_text,revision,summary_state,created_at,updated_at) VALUES('topic','personal','报告','讨论预算和范围',1,'dirty','2026-12-08T01:00:00Z','2026-12-08T01:00:00Z')")
        for fragment in fragments:
            connection.execute("INSERT INTO assistant_topic_sources(topic_id,fragment_id,revision) VALUES('topic',?,1)", (fragment.id,))
        connection.execute("INSERT INTO assistant_topic_rebuilds VALUES('topic',1,?,0,NULL,NULL,'[]','pending',NULL)", (json.dumps([f.id for f in fragments]),))
        connection.execute("UPDATE assistant_history_fragments SET process_state='deferred',deferred_topic_ids_json='[\"topic\"]' WHERE id=?", (fragments[0].id,))
    case = organizer_case(history)
    pages = 0
    for _ in range(100):
        await case.organizer.tick()
        active = await history.list_batches("personal", states=("prepared", "running"))
        if active:
            batch = active[0]
            assert batch.kind == "rebuild"
            if pages:
                assert batch.frozen_input.rebuild.prior_draft is not None
            assert sum(f.tokens for f in fragments if f.id in {s.id for s in batch.frozen_input.sources}) <= 4096
            output = {"topics": [{"ref": {"kind": "existing", "id": "topic", "expected_revision": 1}, "title": "报告", "scope_text": "讨论预算和范围", "add_source_ids": [],
                "summary": {"goal": None, "confirmed": [{"text": "逐项讨论预算与范围", "source_ids": [batch.frozen_input.sources[0].id]}], "proposals": [], "open_questions": [], "related_work": []}}], "unassigned_source_ids": [], "deferred_sources": [], "episode_titles": []}
            case.runtime.finish(batch.run_id, json.dumps(output, ensure_ascii=False))
            await case.organizer.tick()
            pages += 1
        rebuilds = await history.list_rebuilds("personal")
        if not rebuilds:
            break
        assert (await history.get_topic("personal", "topic")).summary_state == "dirty"
        assert await history.get_summary("personal", "topic") is None
        assert rebuilds[0].cursor > 0 and rebuilds[0].draft_summary is not None
    assert pages > 1 and not await history.list_rebuilds("personal")
    assert (await history.get_topic("personal", "topic")).summary_version == 1
    assert {f.process_state for f in await history.list_fragments("personal", turn_id=turn.id, limit=1000)} == {"pending"}
    count = len(await history.list_batches("personal", limit=1000))
    await case.organizer.recover()
    assert len(await history.list_batches("personal", limit=1000)) == count


@pytest.mark.asyncio
async def test_rebuild_input_preserves_correction_explanations(history, batch_case, make_turn):
    from .recall_support import active_service, publish
    from dotclaw.assistant.history.models import CorrectionCommand
    topic = await publish(history, batch_case)
    original = await history.get_topic("personal", topic)
    service, turn, context = await active_service(history, make_turn, batch_case[0].frozen_input.sources[0].episode_id)
    await service.correct(CorrectionCommand(topic_id=topic, expected_revision=original.revision, source_quote="更正预算为八千元", note="以八千元取代五千元"), context)
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:04:00Z", work_refs=[])
    await history.index_turn("personal", turn.id)
    case = organizer_case(history)
    await case.organizer.tick()
    batch = (await history.list_batches("personal", states=("prepared", "running")))[0]
    correction = next(s for s in batch.frozen_input.sources if s.ref.turn_id == turn.id)
    assert correction.correction_notes[0].note == "以八千元取代五千元"
    assert correction.correction_notes[0].source_quote == "更正预算为八千元"
