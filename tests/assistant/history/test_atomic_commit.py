"""事务各写点故障注入；本文件未执行。"""

import sqlite3

import pytest


class FailingConnection(sqlite3.Connection):
    """只对指定写语句注入一次存储故障的测试连接。"""
    fail_prefix = ""

    def execute(self, sql, parameters=()):
        if self.fail_prefix and sql.startswith(self.fail_prefix):
            raise sqlite3.OperationalError("injected write failure")
        return super().execute(sql, parameters)


def failing_factory(history, monkeypatch, prefix):
    def connect():
        connection = sqlite3.connect(history.db_path, isolation_level=None, factory=FailingConnection)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.fail_prefix = prefix
        return connection
    monkeypatch.setattr(history._database, "_connect", connect)


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["INSERT INTO assistant_episodes", "INSERT INTO assistant_turns", "UPDATE assistant_history_state"])
async def test_accept_rolls_back_each_write(history, make_turn, monkeypatch, prefix):
    turn, episode = make_turn()
    failing_factory(history, monkeypatch, prefix)
    with pytest.raises(sqlite3.OperationalError):
        await history.accept_turn(turn, episode)
    with history.connection_scope() as connection:
        assert connection.execute("SELECT count(*) FROM assistant_episodes").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM assistant_turns").fetchone()[0] == 0
        assert connection.execute("SELECT current_episode_id FROM assistant_history_state").fetchone()[0] is None


@pytest.mark.asyncio
async def test_notification_binding_failure_rolls_back_input(history, make_turn):
    turn, episode = make_turn()
    def fail(connection):
        connection.execute("INSERT INTO assistant_input_links(input_message_id,assistant_id,notification_id,created_at) VALUES(?,? ,NULL,?)", (turn.user_message_id, "personal", turn.accepted_at))
        raise sqlite3.OperationalError("通知绑定故障")
    with pytest.raises(sqlite3.OperationalError):
        await history.accept_turn(turn, episode, bind_notification=fail)
    with history.connection_scope() as connection:
        assert connection.execute("SELECT count(*) FROM assistant_turns").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM assistant_input_links").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [
    "INSERT INTO assistant_topics", "INSERT OR IGNORE INTO assistant_topic_sources",
    "INSERT INTO assistant_topic_summaries", "UPDATE assistant_topics SET summary_version",
    "INSERT INTO assistant_topic_fts", "INSERT INTO assistant_topic_embeddings",
    "UPDATE assistant_episodes SET title", "UPDATE assistant_history_fragments SET process_state",
    "UPDATE assistant_history_batches SET state='committed'",
])
async def test_commit_rolls_back_every_publication_write(history, batch_case, monkeypatch, prefix):
    batch, proposal = batch_case
    await history.claim_batch(batch)
    failing_factory(history, monkeypatch, prefix)
    with pytest.raises(sqlite3.OperationalError):
        await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T02:00:00Z")
    with history.connection_scope() as connection:
        for table in ("topics", "topic_sources", "topic_summaries", "topic_fts", "topic_embeddings"):
            assert connection.execute(f"SELECT count(*) FROM assistant_{table}").fetchone()[0] == 0
        assert connection.execute("SELECT state FROM assistant_history_batches").fetchone()[0] == "prepared"
        assert {r[0] for r in connection.execute("SELECT process_state FROM assistant_history_fragments")} == {"claimed"}


@pytest.mark.asyncio
async def test_prepared_but_not_started_attempt_archives_null(history, batch_case):
    from uuid import uuid4
    batch, _ = batch_case
    await history.claim_batch(batch)
    await history.fail_batch("personal", batch.id, stage="validation", code="fixture", message="未启动输出校验失败", now="2026-12-08T02:00:00Z")
    retried = await history.retry_batch("personal", batch.id, now="2026-12-08T02:01:00Z", previous_run_stopped=True, new_run_id=str(uuid4()), frozen_request_json='{"retry":true}')
    assert retried.attempt == 2 and retried.attempt_started_at is None
    assert retried.attempts[0].started_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["INSERT INTO assistant_history_batches", "UPDATE assistant_history_fragments SET process_state='claimed'"])
async def test_claim_failure_leaves_no_batch_or_partial_claim(history, batch_case, monkeypatch, prefix):
    batch, _ = batch_case
    failing_factory(history, monkeypatch, prefix)
    with pytest.raises(sqlite3.OperationalError):
        await history.claim_batch(batch)
    with history.connection_scope() as connection:
        assert connection.execute("SELECT count(*) FROM assistant_history_batches").fetchone()[0] == 0
        assert {r[0] for r in connection.execute("SELECT process_state FROM assistant_history_fragments")} == {"pending"}


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["INSERT INTO assistant_history_corrections", "UPDATE assistant_topics SET revision=", "DELETE FROM assistant_topic_fts", "INSERT INTO assistant_topic_rebuilds", "INSERT INTO assistant_history_operations"])
async def test_correction_and_receipt_roll_back_together(history, batch_case, make_turn, monkeypatch, prefix):
    from uuid import UUID, uuid5
    from dotclaw.assistant.history.models import CorrectionCommand
    batch, proposal = batch_case
    await history.claim_batch(batch)
    await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T01:02:00Z")
    topic_id = str(uuid5(UUID(batch.id), "n1"))
    before = await history.get_topic("personal", topic_id)
    turn, episode = make_turn(episode_id=batch.frozen_input.sources[0].episode_id, content="更正为八千元", accepted_at="2026-12-08T01:03:00Z")
    await history.accept_turn(turn, episode)
    await history.mark_prepared("personal", turn.run_id)
    failing_factory(history, monkeypatch, prefix)
    command = CorrectionCommand(topic_id=topic_id, expected_revision=before.revision, source_quote="更正为八千元", note="旧预算作废")
    with pytest.raises(sqlite3.OperationalError):
        await history.apply_correction("personal", command, run_id=turn.run_id, call_id="call", operation_key="correct", arguments_hash="hash", now="2026-12-08T01:04:00Z")
    assert await history.get_topic("personal", topic_id) == before
    with history.connection_scope() as connection:
        assert connection.execute("SELECT count(*) FROM assistant_history_operations").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM assistant_history_corrections").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM assistant_topic_rebuilds").fetchone()[0] == 0
