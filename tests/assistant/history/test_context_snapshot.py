"""近期原文连续性、当前输入和冻结字段；仅编写，未运行。"""

import json
import pytest

from dotclaw.assistant.history.context import AssistantHistoryContext
from dotclaw.runtime.application.dto import run_request_from_dict
from .entry_support import entry_case


@pytest.mark.asyncio
async def test_snapshot_keeps_roles_and_business_until_runtime(history, ended):
    context = await AssistantHistoryContext(history).build("personal", ended.episode_id, user_text="接着讨论", business_context='{"known":"接受前的状态"}',
        tokenizer_encoding="cl100k_base", context_window=32000, system_instructions="规则")
    assert [message.content for message in context.snapshot.messages] == [ended.user_text, ended.assistant_text]
    assert [message.role.value for message in context.snapshot.messages] == ["user", "assistant"]
    assert context.manifest.turns[0].raw_revision == 2
    assert json.loads(context.snapshot.assistant_context_text)["business"]["known"] == "接受前的状态"


@pytest.mark.asyncio
async def test_too_long_recent_turn_is_omitted_as_whole_with_read_target(history, ended):
    context = await AssistantHistoryContext(history).build("personal", ended.episode_id, user_text="接着讨论", business_context='{}',
        tokenizer_encoding="cl100k_base", context_window=200, system_instructions="规则")
    assert context.snapshot.messages == ()
    assert context.manifest.omitted_turns == 1
    assert json.loads(context.snapshot.assistant_context_text)["omitted_recent"]["read_target"] == {"kind": "turn", "id": ended.id}


@pytest.mark.asyncio
async def test_large_current_input_is_saved_intact_for_runtime_budget_rejection(history):
    case = entry_case(history)
    case.entry._model_settings = lambda model: ("cl100k_base", 128)
    content = "这条超长输入必须完整保留。" * 1000
    accepted = await case.entry.accept(content, "long")
    turn = await history.find_turn("personal", run_id=accepted.run_id)
    assert turn.user_text == content
    request = case.runtime.requests[accepted.run_id]
    assert run_request_from_dict(request.to_dict()).user_message.content == content
    assert request.input_snapshot.assistant_context_text
