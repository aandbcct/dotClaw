"""SYSTEM输入与普通USER输入在压缩前后均只计入一次。"""

from dataclasses import replace

import pytest

from dotclaw.context import ContextDependencies, build_context_provider
from dotclaw.runtime.adapters.tiktoken_token_counter import _countable_contents
from dotclaw.runtime.application.dto import ContextBundle, ContextMetadata, ConversationMessage
from dotclaw.runtime.application.engine import _request_with_compressed_history, _token_request
from dotclaw.runtime.application.history_compaction import ConversationBatch
from dotclaw.runtime.domain.facts import MessageRole, RunMessage, RunMessageKind
from tests.runtime_v2.test_assistant_context_regression import _execution


@pytest.mark.parametrize("role", [MessageRole.SYSTEM, MessageRole.USER])
@pytest.mark.parametrize("compressed", [False, True])
async def test_real_provider_counts_each_input_once_before_and_after_compression(role, compressed):
    """真实Provider重编号不影响来源分组，相同正文的身份与输入仍分别保留。"""
    execution = _execution()
    request = replace(
        execution.request,
        user_message=replace(execution.request.user_message, role=role, content="本轮输入"),
        profile=replace(execution.request.profile, context_slots=("identity", "conversation", "history_compressions", "run_messages")),
        input_snapshot=replace(execution.request.input_snapshot, messages=(
            ConversationMessage("history-user", MessageRole.USER, "旧问题", "2026-12-08T00:00:00Z"),
            ConversationMessage("history-answer", MessageRole.ASSISTANT, "旧回答", "2026-12-08T00:00:00Z"),
        )),
    )
    if compressed:
        request = _request_with_compressed_history(request, (
            ConversationBatch("history-user", request.input_snapshot.messages, 1),
        ), "历史摘要", 1)
    execution.request = request
    execution.policy = replace(execution.policy, policy_data={"system_prompt": "本轮输入", "tools": []})
    kind = RunMessageKind.SYSTEM_INPUT if role is MessageRole.SYSTEM else RunMessageKind.USER_INPUT
    execution.run_messages = (
        RunMessage(request.user_message.message_id, 1, kind, role, request.user_message.content,
                   metadata={"created_at": request.user_message.created_at}),
        RunMessage("system-evidence", 2, RunMessageKind.DELEGATION_RESULT, MessageRole.SYSTEM, "后续运行事实"),
    )
    bundle = await build_context_provider(ContextDependencies()).build(request, execution.view())
    budget_request = _token_request(bundle, request, execution.run_messages, "cl100k_base")
    counted = _countable_contents(budget_request)

    assert budget_request.system_contents == ("本轮输入",)
    assert counted.count("本轮输入") == 2
    assert counted.count("后续运行事实") == 1
    assert budget_request.current_user_message.role is role
    assert [message.message_id for message in budget_request.run_messages] == ["system-evidence"]
    assert budget_request.history_summary == ("历史摘要" if compressed else "")
    assert [message.content for message in budget_request.history_messages] == ([] if compressed else ["旧问题", "旧回答"])


@pytest.mark.parametrize("role", [MessageRole.SYSTEM, MessageRole.USER])
def test_legacy_port_excludes_current_input_by_message_id(role):
    """旧Port保持原消息标识时，只排除当前输入，不按正文删掉相同身份资料。"""
    request = _execution().request
    request = replace(request, user_message=replace(request.user_message, role=role, content="相同正文"))
    kind = RunMessageKind.SYSTEM_INPUT if role is MessageRole.SYSTEM else RunMessageKind.USER_INPUT
    current = RunMessage(request.user_message.message_id, 1, kind, role, "相同正文")
    identity = RunMessage("identity", 2, RunMessageKind.LLM_REQUEST, MessageRole.SYSTEM, "相同正文")
    bundle = ContextBundle((identity, current), (), ContextMetadata(0))
    budget_request = _token_request(bundle, request, (current,), "cl100k_base")
    assert budget_request.system_contents == ("相同正文",)
    assert _countable_contents(budget_request).count("相同正文") == 2
