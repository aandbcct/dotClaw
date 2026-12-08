"""独立历史工具、运行恢复metadata与显式嵌入模型；未运行。"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.assistant.history.service import AssistantHistoryService
from dotclaw.common.tool_replay import ToolReplayPolicy, ToolSideEffect
from dotclaw.llm.proxy import LLMProxy
from dotclaw.tools.assistant_history_tools import ASSISTANT_HISTORY_TOOL_NAMES, register_assistant_history_tools
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.registry import ToolRegistry


def test_history_registration_has_own_replay_contract_and_executor_metadata(history):
    registry = ToolRegistry()
    register_assistant_history_tools(registry, AssistantHistoryService(history))
    assert set(registry.all_names()) == ASSISTANT_HISTORY_TOOL_NAMES
    executor = ToolExecutor(registry)
    for name in registry.all_names():
        definition = registry.get(name).definition()
        assert definition.metadata["assistant_database_path"] == str(Path(history.db_path).resolve())
        assert definition.metadata["assistant_id"] == "personal"
        contract = executor.describe_recovery(name, ToolExecutionContext(agent_id="other-authorized-agent"))
        assert contract.version == "assistant-history-v1"
        if name.endswith(("focus", "correct")):
            assert definition.replay_policy is ToolReplayPolicy.KEYED_IDEMPOTENT
            assert definition.side_effect is ToolSideEffect.PRESENT and definition.recovery_max_retries == 1
        else:
            assert definition.replay_policy is ToolReplayPolicy.SAFE_RETRY and definition.side_effect is ToolSideEffect.NONE


@pytest.mark.asyncio
async def test_history_tools_reject_unknown_arguments_before_service(history):
    registry = ToolRegistry()
    service = AssistantHistoryService(history)
    service.search = AsyncMock(side_effect=AssertionError("参数无效时不调用服务"))
    register_assistant_history_tools(registry, service)
    result = await registry.get("builtin.assistant.history_search").execute({"query": "预算", "assistant_id": "other"}, ToolExecutionContext())
    assert result.is_error and result.error_code == "INVALID_ARGUMENTS"


@pytest.mark.asyncio
async def test_explicit_embedding_model_cannot_silently_fall_back():
    client = SimpleNamespace(embed=AsyncMock(return_value=[[1.0]]))
    router = SimpleNamespace(select=lambda purpose, forced: ["other"], get_client=lambda model: client)
    proxy = LLMProxy(router)
    with pytest.raises(RuntimeError, match="指定 embedding 模型不可用"):
        await proxy.embed(["内容"], model="wanted", dimensions=1)
    client.embed.assert_not_awaited()
    assert await proxy.embed(["内容"], dimensions=1) == [[1.0]]


@pytest.mark.asyncio
async def test_explicit_embedding_model_uses_that_client_even_when_not_first():
    selected = []
    client = SimpleNamespace(embed=AsyncMock(return_value=[[1.0]]))
    def get_client(model):
        selected.append(model)
        return client
    proxy = LLMProxy(SimpleNamespace(select=lambda purpose, forced: ["other", "wanted"], get_client=get_client))
    await proxy.embed(["内容"], model="wanted", dimensions=1)
    assert selected == ["wanted"]
