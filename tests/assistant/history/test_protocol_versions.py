"""模型版本责任边界与旧冻结请求兼容。"""

from dataclasses import replace
from datetime import UTC, datetime
import asyncio
import json

import pytest

from dotclaw.assistant.history.models import BatchTopic, parse_batch_output
from dotclaw.runtime.domain.facts import MessageRole
from .organizer_support import organizer_case, unassigned
from .process_recovery_support import boot, ControlledOrganizerModel


@pytest.mark.asyncio
async def test_v2_injects_only_frozen_versions_and_rejects_unsafe_output(batch_case):
    batch, canonical = batch_case
    frozen = batch.frozen_input.model_copy(update={"topics": [BatchTopic(id="old", revision=7, summary_version=None, summary_state="missing", title="旧题", scope_text="旧范围", summary=None)]})
    output = canonical.model_dump()
    output["topics"][0]["ref"] = {"kind": "existing", "id": "old"}
    del output["episode_titles"][0]["expected_revision"]
    parsed = parse_batch_output(json.dumps(output), frozen)
    assert parsed.topics[0].ref.expected_revision == 7
    assert parsed.episode_titles[0].expected_revision == frozen.episodes[0].revision
    for location, key, value in [
        ("ref", "expected_revision", 7), ("title", "expected_revision", frozen.episodes[0].revision),
        ("ref", "id", "unknown"), ("title", "episode_id", "unknown"),
        ("ref", "revision", 7), ("title", "revision", 7),
    ]:
        bad = json.loads(json.dumps(output))
        target = bad["topics"][0]["ref"] if location == "ref" else bad["episode_titles"][0]
        target[key] = value
        with pytest.raises(ValueError):
            parse_batch_output(json.dumps(bad), frozen)
    for key in ("topics", "episode_titles"):
        bad = json.loads(json.dumps(output))
        bad[key] *= 2
        with pytest.raises(ValueError):
            parse_batch_output(json.dumps(bad), frozen)
    legacy = frozen.model_copy(update={"schema_version": 1})
    assert parse_batch_output(parsed.model_dump_json(), legacy) == parsed
    with pytest.raises(ValueError):
        parse_batch_output(json.dumps(output), legacy)
    bad = parsed.model_dump()
    bad["topics"][0]["ref"]["expected_revision"] += 1
    with pytest.raises(ValueError):
        parse_batch_output(json.dumps(bad), legacy)


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", [1, 2, 3])
async def test_saved_final_output_recovers_without_new_call(history, ended, schema):
    case = organizer_case(history)
    batch, error = await case.organizer._freeze(case.clock.now)
    assert error is None
    frozen = batch.frozen_input.model_copy(update={"schema_version": schema})
    request = case.organizer._request(batch.id, batch.run_id, frozen, case.clock.now)
    batch = batch.model_copy(update={"frozen_input": frozen, "frozen_request_json": json.dumps(request.to_dict())})
    await history.claim_batch(batch)
    await case.organizer._advance(batch, allow_start=True, now=case.clock.now)
    case.runtime.finish(batch.run_id, unassigned(batch))
    await case.organizer.recover()
    saved = await history.get_batch("personal", batch.id)
    assert saved.state == "committed" and saved.result.episode_titles[0].expected_revision == frozen.episodes[0].revision
    assert case.runtime.scheduled == [batch.run_id]


@pytest.mark.asyncio
async def test_v2_stale_topic_obsoletes_whole_batch(history, ended):
    with history.connection_scope(write=True) as connection:
        connection.execute("INSERT INTO assistant_topics(id,assistant_id,title,scope_text,revision,summary_state,created_at,updated_at) VALUES('old','personal','季度报告','报告预算',7,'missing','2026-12-08T01:00:00Z','2026-12-08T01:00:00Z')")
    case = organizer_case(history)
    batch, error = await case.organizer._freeze(case.clock.now)
    assert error is None
    topic = await history.get_topic("personal", "old")
    frozen = batch.frozen_input.model_copy(update={"topics": [BatchTopic(id=topic.id, revision=topic.revision, summary_version=None, summary_state="missing", title=topic.title, scope_text=topic.scope_text, summary=None)]})
    request = case.organizer._request(batch.id, batch.run_id, frozen, case.clock.now)
    batch = batch.model_copy(update={"frozen_input": frozen, "frozen_request_json": json.dumps(request.to_dict())})
    await history.claim_batch(batch)
    await case.organizer._advance(batch, allow_start=True, now=case.clock.now)
    output = json.loads(unassigned(batch))
    output["topics"] = [{"ref": {"kind": "existing", "id": "old"}, "title": topic.title, "scope_text": topic.scope_text, "add_source_ids": output.pop("unassigned_source_ids"), "summary": {"goal": None, "confirmed": [], "proposals": [], "open_questions": [], "related_work": []}}]
    output["unassigned_source_ids"] = []
    with history.connection_scope(write=True) as connection:
        connection.execute("UPDATE assistant_topics SET revision=8 WHERE id='old'")
    case.runtime.finish(batch.run_id, json.dumps(output))
    await case.organizer.recover()
    assert (await history.get_batch("personal", batch.id)).state == "obsolete"
    assert (await history.get_topic("personal", "old")).summary_version is None
    assert all(fragment.process_state == "pending" for fragment in await history.list_fragments("personal"))


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", [1, 2])
async def test_legacy_retry_real_coordinator_preserves_model_request_and_uses_new_identity(tmp_path, make_turn, schema):
    host = await boot(tmp_path / "legacy-retry")
    history = host.assistant_history_service.repository
    services = host._runtime_services
    organizer = host.assistant_history_organizer
    ledger = tmp_path / "legacy-calls.jsonl"
    services.engine._llm_port = ControlledOrganizerModel(services.run_repository, ledger)
    try:
        turn, episode = make_turn(content="旅行预算三千元")
        await history.accept_turn(turn, episode)
        await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:01:00Z", work_refs=[])
        await history.index_turn("personal", turn.id)
        now = datetime(2026, 12, 8, 1, 5, tzinfo=UTC)
        batch, error = await organizer._freeze(now)
        assert error is None
        frozen = batch.frozen_input.model_copy(update={"schema_version": schema, "prompt_version": "old-version"})
        original = organizer._request(batch.id, batch.run_id, frozen, now)
        original = replace(original, profile=replace(original.profile, system_instructions="旧批次冻结提示词，不得替换"),
                           user_message=replace(original.user_message, role=MessageRole.SYSTEM))
        batch = batch.model_copy(update={"frozen_input": frozen, "frozen_request_json": json.dumps(original.to_dict())})
        await history.claim_batch(batch)
        await organizer._advance(batch, allow_start=True, now=now)
        await asyncio.wait_for(services.coordinator.wait_terminal(batch.run_id), 10)
        await history.fail_batch("personal", batch.id, stage="validation", code="controlled", message="受控重试", now="2026-12-08T01:06:00Z")
        await organizer.retry(batch.id)
        retried = await history.get_batch("personal", batch.id)
        request = json.loads(retried.frozen_request_json)
        assert request["profile"] == original.to_dict()["profile"]
        assert request["user_message"]["role"] == "user"
        assert request["user_message"]["content"] == original.user_message.content
        assert request["lease_id"] != original.lease_id and request["user_message"]["id"] != original.user_message.message_id
        await asyncio.wait_for(services.coordinator.wait_terminal(retried.run_id), 10)
        await organizer.recover()
        saved = await history.get_batch("personal", batch.id)
        assert saved.state == "committed" and saved.attempt == 2 and saved.frozen_input.schema_version == schema
        assert len(ledger.read_text(encoding="utf-8").splitlines()) == 2
    finally:
        await host.shutdown()
