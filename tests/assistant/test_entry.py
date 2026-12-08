"""独立助理入口不再创建固定会话；仅编写，未运行。"""

import pytest

from dotclaw.assistant.entry_service import AssistantSessionInvalidError
from dotclaw.assistant.history.repository import SqliteAssistantHistoryRepository
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from tests.assistant.history.entry_support import entry_case


@pytest.mark.asyncio
async def test_assistant_entry_needs_no_session_files(tmp_path):
    path = tmp_path / "isolated.sqlite3"
    await SqlitePersonalTaskRepository(path).initialize()
    case = entry_case(SqliteAssistantHistoryRepository(path))
    accepted = await case.entry.accept("直接开始讨论", "request")
    result = await case.entry.drive(accepted.run_id)
    assert result.state.is_ended()
    assert not (tmp_path / "sessions").exists()
    with pytest.raises(AssistantSessionInvalidError, match="独立入口"):
        await case.entry.ensure_session()
