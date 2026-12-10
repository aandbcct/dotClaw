"""真实SQLite持久索引队列在组件重建后的接续；仅embedding端口受控。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.assistant.history.organizer import AssistantHistoryOrganizer
from dotclaw.assistant.history.repository import SqliteAssistantHistoryRepository
from dotclaw.assistant.history.service import AssistantHistoryService
from .organizer_support import OrganizerRuntime
from .recall_support import publish


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_before_restart", [False, True])
async def test_persisted_index_restart_preserves_batch_and_never_schedules_organizer(
    history, batch_case, tmp_path, failed_before_restart,
):
    topic_id = await publish(history, batch_case)
    batch_id = batch_case[0].id
    before = (await history.get_batch("personal", batch_id)).model_dump()
    summary_before = (await history.get_summary("personal", topic_id)).model_dump()
    await history.configure_embeddings("personal", model_key="embedding-a", dimensions=2, now="2026-12-08T01:03:00Z")
    assert len(await history.list_embeddings("personal")) == 1

    if failed_before_restart:
        failed_llm = SimpleNamespace(models_for_purpose=lambda purpose: ("embedding-a",), embed=AsyncMock(side_effect=RuntimeError("受控embedding故障")))
        old_service = AssistantHistoryService(history, llm=failed_llm, embedding_dimensions=2)
        assert (await old_service.index_pending())["failed"] == 1
        assert failed_llm.embed.await_count == 1
        del old_service

    # 原仓储逐操作开关连接；丢弃对象后，从同一磁盘数据库重建全部索引组件。
    del history
    reopened = SqliteAssistantHistoryRepository(tmp_path / "isolated.sqlite3")
    llm = SimpleNamespace(models_for_purpose=lambda purpose: ("embedding-a",), embed=AsyncMock(return_value=[[1.0, 0.0]]))
    service = AssistantHistoryService(reopened, llm=llm, embedding_dimensions=2)
    runtime = OrganizerRuntime()
    organizer = AssistantHistoryOrganizer(reopened, service, coordinator=runtime, run_repository=runtime,
        agent_id="personal-assistant", preferred_model="test", model_settings=lambda model: ("cl100k_base", 32000),
        clock=lambda: datetime(2026, 12, 8, 1, 3, tzinfo=UTC))

    if failed_before_restart:
        await organizer.recover()
        await organizer.recover()
        llm.embed.assert_not_awaited()
        assert len(await reopened.list_embeddings("personal", states=("failed",))) == 1
        assert (await organizer.retry_topic_index(topic_id))["pending"] is True
        # 显式重试的pending也需持久化，而不是只留在旧组件内存。
        del organizer, service, reopened
        reopened = SqliteAssistantHistoryRepository(tmp_path / "isolated.sqlite3")
        service = AssistantHistoryService(reopened, llm=llm, embedding_dimensions=2)
        organizer = AssistantHistoryOrganizer(reopened, service, coordinator=runtime, run_repository=runtime,
            agent_id="personal-assistant", preferred_model="test", model_settings=lambda model: ("cl100k_base", 32000),
            clock=lambda: datetime(2026, 12, 8, 1, 3, tzinfo=UTC))

    await organizer.recover()
    await organizer.recover()
    ready = await reopened.list_embeddings("personal", states=("ready",))
    assert len(ready) == 1 and ready[0].topic_id == topic_id
    assert ready[0].vector_blob is not None
    assert llm.embed.await_count == 1
    assert runtime.prepared == [] and runtime.scheduled == []
    assert (await reopened.get_batch("personal", batch_id)).model_dump() == before
    assert (await reopened.get_summary("personal", topic_id)).model_dump() == summary_before
