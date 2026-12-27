"""隔离真实宿主的失败重建隔离与跨进程成功输出恢复。"""

import asyncio
import json
from pathlib import Path
import sys

import pytest

from dotclaw.assistant.history.repository import SqliteAssistantHistoryRepository
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from .process_recovery_support import boot, ControlledOrganizerModel


@pytest.mark.asyncio
async def test_failed_dirty_rebuild_does_not_block_other_topic_or_reprocess_deferred(tmp_path, make_turn):
    host = await boot(tmp_path / "failed-rebuild-host")
    history = host.assistant_history_service.repository
    services = host._runtime_services
    ledger = tmp_path / "model-calls.jsonl"
    services.engine._llm_port = ControlledOrganizerModel(services.run_repository, ledger, fail_rebuild=True)
    try:
        turn, episode = make_turn(content="报告范围需要重建")
        await history.accept_turn(turn, episode)
        await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:01:00Z", work_refs=[])
        await history.index_turn("personal", turn.id)
        fragments = await history.list_fragments("personal", turn_id=turn.id)
        with history.connection_scope(write=True) as connection:
            connection.execute("INSERT INTO assistant_topics(id,assistant_id,title,scope_text,revision,summary_state,created_at,updated_at) VALUES('dirty-a','personal','报告','报告讨论',1,'dirty','2026-12-08T01:00:00Z','2026-12-08T01:00:00Z')")
            for fragment in fragments:
                connection.execute("INSERT INTO assistant_topic_sources(topic_id,fragment_id,revision) VALUES('dirty-a',?,1)", (fragment.id,))
                connection.execute("UPDATE assistant_history_fragments SET process_state='deferred',deferred_topic_ids_json='[\"dirty-a\"]' WHERE id=?", (fragment.id,))
            connection.execute("INSERT INTO assistant_topic_rebuilds VALUES('dirty-a',1,?,0,NULL,NULL,'[]','pending',NULL)", (json.dumps([fragment.id for fragment in fragments]),))
        await host.assistant_history_organizer.tick()
        failed = (await history.list_batches("personal"))[0]
        assert failed.kind == "rebuild"
        await asyncio.wait_for(services.coordinator.wait_terminal(failed.run_id), 10)
        await host.assistant_history_organizer.tick()
        failed = await history.get_batch("personal", failed.id)
        assert failed.state == "failed" and failed.failure_stage == "validation"
        assert (await history.list_rebuilds("personal"))[0].state == "failed"

        other, other_episode = make_turn(episode_id=episode.id, content="旅行预算三千元", accepted_at="2026-12-08T01:04:00Z")
        await history.accept_turn(other, other_episode)
        await history.project_result("personal", other.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:04:01Z", work_refs=[])
        await history.index_turn("personal", other.id)
        await host.assistant_history_organizer.tick()
        incremental = (await history.list_batches("personal", states=("running",)))[0]
        assert incremental.kind == "incremental"
        await asyncio.wait_for(services.coordinator.wait_terminal(incremental.run_id), 10)
        await host.assistant_history_organizer.tick()
        for _ in range(3):
            await host.assistant_history_organizer.tick()
            await host.assistant_history_organizer.recover()
        calls = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        assert [call["kind"] for call in calls] == ["rebuild", "incremental"]
        assert (await history.get_batch("personal", incremental.id)).state == "committed"
        assert (await history.get_topic("personal", "dirty-a")).summary_state == "dirty"
        assert await history.get_summary("personal", "dirty-a") is None
        assert {fragment.process_state for fragment in await history.list_fragments("personal", turn_id=turn.id)} == {"deferred"}
        assert {fragment.process_state for fragment in await history.list_fragments("personal", turn_id=other.id)} == {"processed"}
        with history.connection_scope() as connection:
            topics = [tuple(row) for row in connection.execute("SELECT title,summary_state FROM assistant_topics WHERE id!='dirty-a'")]
        assert topics == [("独立旅行", "ready")]
        print(json.dumps({"scenario": "A11", "calls": calls, "failed_batch": failed.id, "committed_batch": incremental.id, "dirty_source": "deferred", "independent_topic": topics}, ensure_ascii=False))
    finally:
        await host.shutdown()


@pytest.mark.asyncio
async def test_process_exit_after_model_success_rebuilds_host_and_only_commits_saved_output(tmp_path, make_turn):
    root = tmp_path / "process-host"
    root.mkdir()
    await SqlitePersonalTaskRepository(root / "assistant.sqlite3").initialize(new_standalone=True)
    history = SqliteAssistantHistoryRepository(root / "assistant.sqlite3")
    turn, episode = make_turn(content="旅行预算三千元")
    await history.accept_turn(turn, episode)
    await history.project_result("personal", turn.run_id, assistant_text=None, outcome="completed", finished_at="2026-12-08T01:01:00Z", work_refs=[])
    await history.index_turn("personal", turn.id)
    children = []
    for phase in ("produce", "recover"):
        process = await asyncio.create_subprocess_exec(sys.executable, "-m", "tests.assistant.history.process_recovery_support", str(root), phase,
            cwd=Path(__file__).resolve().parents[3], stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        stdout, _ = await asyncio.wait_for(process.communicate(), 40)
        children.append({"phase": phase, "pid": process.pid, "returncode": process.returncode})
        assert process.returncode == 0, stdout.decode(errors="replace")
        assert str(Path(sys.executable)).casefold() in stdout.decode(errors="replace").casefold()
    before = json.loads((root / "before-exit.json").read_text(encoding="utf-8"))
    after = json.loads((root / "after-restart.json").read_text(encoding="utf-8"))
    calls = [json.loads(line) for line in (root / "model-calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert before["batch_state"] == "running" and after["state"] == "committed"
    assert (after["id"], after["run_id"], after["attempt"]) == (before["batch_id"], before["run_id"], before["attempt"])
    assert calls == [{"run_id": before["run_id"], "kind": "incremental"}]
    from dotclaw.assistant.history.models import parse_batch_output
    batch = await history.get_batch("personal", before["batch_id"])
    assert after["result"] == parse_batch_output(before["final_output"], batch.frozen_input).model_dump()
    with history.connection_scope() as connection:
        assert connection.execute("SELECT COUNT(*) FROM assistant_topics").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM assistant_topic_summaries").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM assistant_history_batches").fetchone()[0] == 1
    print(json.dumps({"scenario": "A05/A10", "isolated_root": str(root), "interpreter": sys.executable, "processes": children, "before": before, "after": {key: after[key] for key in ("id", "run_id", "attempt", "state")}, "model_calls": calls, "topic_count": 1, "summary_count": 1}, ensure_ascii=False))
