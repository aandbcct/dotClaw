"""J17 离线对账跟随同一份首启索引规则，不向任何真实模型发送内容。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.assistant.history.repository import SqliteAssistantHistoryRepository
from dotclaw.assistant.history.organizer import AssistantHistoryOrganizer
from dotclaw.assistant.history.service import AssistantHistoryService
from dotclaw.bootstrap.application_host import ApplicationHost
from dotclaw.bootstrap.storage_lock import acquire_storage
from dotclaw.operations import restore
from dotclaw.operations.admission import admit
from dotclaw.operations.inventory import Installation, MaintenanceError
from dotclaw.operations.service import open_usage
from tests.assistant.history.conftest import batch_case as batch_case, ended as ended, make_turn as make_turn
from tests.assistant.history.recall_support import publish
from tests.operations.test_backup import _stage
from tests.operations.test_host import isolated as isolated


@pytest.fixture
def history(current, installation):
    return SqliteAssistantHistoryRepository(installation.database)


def _routing(install):
    with install.config_path.open("a", encoding="utf-8") as output:
        output.write("knowledge: {embedding_dimensions: 2}\n")
    (install.root / "model_router_config.yaml").write_text(
        "providers: {demo: {driver: openai_chat_completions}}\n"
        "models: {chat: {provider: demo, tokenizer_encoding: cl100k_base, context_window: 64000}, "
        "B: {provider: demo, capabilities: [embedding]}}\n"
        "purposes: {chat: {priority: [{model: chat}]}, embedding: {priority: [{model: B}]}}\n", encoding="utf-8")
    return Installation.read(install.config_path)


@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("interruption", ["paid", "lost", "unverified"])
async def test_preclaim_history_search_is_not_paid_twice(
        history, ended, installation, tmp_path, monkeypatch, rollback, interruption):
    import sqlite3
    from contextlib import closing, nullcontext
    from tests.operations.test_usage_driver import _proxy

    install = _routing(installation)
    ledger = open_usage(install)
    ledger.close()
    # 让原始片段处于可证明的计量期内。两端的片段和版本从头到尾一致。
    now = datetime.now(UTC)
    with history.connection_scope(write=True) as db:
        db.execute("UPDATE assistant_turns SET finished_at=? WHERE id=?", (now.isoformat(), ended.id))
    direction = {"staged": _stage(install, tmp_path)}
    with acquire_storage(install.database) as owner:
        initial = restore.review(install, owner, **direction)
        assert initial["status"] == "ready"
        if rollback:
            change = restore.switch(install, owner, initial["confirm"], **direction)
            admit(install.database, owner, install)
            direction = {"rollback": change}

    ledger = open_usage(install)
    embed = AsyncMock(return_value=SimpleNamespace(data=[SimpleNamespace(embedding=[1.0, 0.0])],
                                                  usage=SimpleNamespace(prompt_tokens=4)))
    llm, router = _proxy(ledger, AsyncMock(), embed)
    router.select.return_value = ["B"]
    router.models_for_purpose.return_value = ("B",)
    service = AssistantHistoryService(history, llm=llm, embedding_dimensions=2)
    organizer = AssistantHistoryOrganizer(history, service, coordinator=AsyncMock(), run_repository=AsyncMock(),
                                          agent_id="personal-assistant", preferred_model="chat",
                                          model_settings=lambda _: ("cl100k_base", 64000))

    def stop(*args):
        raise InterruptedError("检索返回后、领取前退出")

    monkeypatch.setattr(organizer, "_input", stop)
    busy = interruption != "paid"
    with closing(sqlite3.connect(ledger.path)) if busy else nullcontext() as writer:
        if busy:
            writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(InterruptedError):
            await organizer._freeze(now + timedelta(seconds=61))
    embed.assert_awaited_once()
    assert not await history.list_batches("personal", states=("prepared", "running"), limit=1)
    if busy:
        assert not ledger.attempts()
    else:
        attempt, = ledger.attempts()
        assert attempt["embedding_kind"] == "history_search" and attempt["input_tokens"] == 4
    if interruption != "unverified":
        ledger.close()
    with acquire_storage(install.database) as owner:
        blocked = restore.review(install, owner, **direction)
        assert blocked["status"] == "blocked" and "confirm" not in blocked
        assert any(a["kind"] == "history_search" for a in blocked["diff"]["actions"])
        with pytest.raises(MaintenanceError, match="review_required"):
            restore.switch(install, owner, initial["confirm"], **direction)
    embed.assert_awaited_once()


@pytest.mark.parametrize("condition", ["model", "dimensions", "missing", "version", "pending", "unknown"])
async def test_first_embedding_would_repeat_or_cannot_be_proved(history, batch_case, installation, tmp_path, condition):
    topic = await publish(history, batch_case)
    install = _routing(installation)
    llm = SimpleNamespace(models_for_purpose=lambda _: ("B",), embed=AsyncMock(return_value=[[0.0, 1.0]]))
    service = AssistantHistoryService(history, llm=llm, embedding_dimensions=2)
    assert (await service.index_pending())["ready"] == 1
    llm.embed.reset_mock()
    mutation = {
        "model": "UPDATE assistant_topic_embeddings SET model_key='A'",
        "dimensions": "UPDATE assistant_topic_embeddings SET dimensions=3",
        "missing": "DELETE FROM assistant_topic_embeddings",
        "version": "UPDATE assistant_topic_embeddings SET summary_version=summary_version+1",
        "pending": "UPDATE assistant_topic_embeddings SET state='pending',vector_blob=NULL",
        "unknown": "DELETE FROM assistant_topic_embeddings",
    }[condition]
    with history.connection_scope(write=True) as db:
        db.execute(mutation)
    staged = _stage(install, tmp_path)
    if condition != "unknown":
        assert (await service.index_pending())["ready"] == 1
        llm.embed.assert_awaited_once()
        llm.embed.reset_mock()
    with acquire_storage(install.database) as owner:
        review = restore.review(install, owner, staged=staged)
        assert review["status"] == "blocked" and "confirm" not in review
        outcome = "unknown" if condition == "unknown" else "completed"
        assert {"kind": "index", "id": topic, "outcome": outcome} in review["diff"]["actions"]
    llm.embed.assert_not_awaited()


async def test_activated_index_is_protected_until_host_recovers(
        history, batch_case, installation, tmp_path, isolated):
    config, selection = isolated
    config.knowledge.embedding_dimensions = 2
    await publish(history, batch_case)
    install = _routing(installation)
    llm = SimpleNamespace(models_for_purpose=lambda _: ("B",), embed=AsyncMock(return_value=[[1.0, 0.0]]))
    await AssistantHistoryService(history, llm=llm, embedding_dimensions=2).index_pending()
    staged = _stage(install, tmp_path)
    with acquire_storage(install.database) as owner:
        review = restore.review(install, owner, staged=staged)
        restore.switch(install, owner, review["confirm"], staged=staged)
    # 即使第一次校验成功前有其他写入口接触过库，也须由真实宿主验证实际路由。
    with acquire_storage(install.database) as owner:
        admit(install.database, owner, install)
    config.knowledge.embedding_dimensions = 3
    with pytest.raises(MaintenanceError, match="index_route_changed"):
        await ApplicationHost.build()
    assert not selection and (install.state / restore.PENDING_INDEX).is_file()
    config.knowledge.embedding_dimensions = 2
    host = await ApplicationHost.build()
    try:
        assert not (install.state / restore.PENDING_INDEX).exists()
        await host.assistant_history_organizer.tick()
        assert not selection
        assert not host.operations.usage.attempts()
    finally:
        await host.shutdown()


async def test_current_index_safe_at_first_start_and_old_model_blocked_on_rollback(
        history, batch_case, installation, tmp_path):
    topic = await publish(history, batch_case)
    install = _routing(installation)
    llm = SimpleNamespace(models_for_purpose=lambda _: ("B",), embed=AsyncMock(return_value=[[1.0, 0.0]]))
    service = AssistantHistoryService(history, llm=llm, embedding_dimensions=2)
    assert (await service.index_pending())["ready"] == 1
    staged = _stage(install, tmp_path)
    with history.connection_scope(write=True) as db:
        db.execute("UPDATE assistant_topic_embeddings SET model_key='A'")
    llm.embed.reset_mock()
    with acquire_storage(install.database) as owner:
        review = restore.review(install, owner, staged=staged)
        change = restore.switch(install, owner, review["confirm"], staged=staged)
        admit(install.database, owner, install)
        with pytest.raises(MaintenanceError, match="index_route_changed"):
            restore.verify_index_route(install, owner, lambda _: ("other",))
        proof = restore.verify_index_route(install, owner, llm.models_for_purpose)
        assert proof.is_file()
        assert (await service.index_pending())["ready"] == 0
        proof.unlink()
        assert (await service.index_pending())["ready"] == 0
        rollback = restore.review(install, owner, rollback=change)
        assert "confirm" not in rollback and rollback["status"] == "blocked"
        assert {"kind": "index", "id": topic, "outcome": "completed"} in rollback["diff"]["actions"]
    llm.embed.assert_not_awaited()
