"""运行归属、执行策略和新冻结请求的严格模型契约。"""

from __future__ import annotations

import pytest

from dotclaw.runtime.application.dto import ConversationMessage, InputSnapshot, RunRequest, run_request_from_dict
from dotclaw.runtime.domain.facts import MessageRole, RunOrigin
from dotclaw.runtime.domain.scope import ExecutionBinding, RunProfile, RunScope, RunScopeKind


def test_scope_key_is_unambiguous_and_scope_is_strict() -> None:
    first = RunScope(RunScopeKind.SESSION, "a:b", "c")
    second = RunScope(RunScopeKind.SESSION, "a", "b:c")
    assert first.key != second.key
    assert RunScope.from_dict(first.to_dict()) == first
    with pytest.raises(ValueError, match="字段不匹配"):
        RunScope.from_dict({**first.to_dict(), "session_id": "not-a-scope-field"})


def test_run_profile_and_execution_binding_roundtrip_preserve_empty_tool_allowlist() -> None:
    profile = RunProfile(("identity", "tools"), "仅执行冻结输入", 3, False)
    binding = ExecutionBinding(None, None, (), (), False)
    assert RunProfile.from_dict(profile.to_dict()) == profile
    assert ExecutionBinding.from_dict(binding.to_dict()).allowed_tool_names == ()
    with pytest.raises(ValueError, match="字段不匹配"):
        RunProfile.from_dict({**profile.to_dict(), "future": True})


def test_frozen_request_roundtrip_contains_scope_without_session_locator() -> None:
    scope = RunScope(RunScopeKind.ASSISTANT, "personal", "followup:check-1")
    message = ConversationMessage("input-1", MessageRole.USER, "冻结问题", "2026-11-12T00:00:00+00:00")
    request = RunRequest(
        scope, "lease-1", "assistant-agent", message, InputSnapshot((message,), 2),
        RunProfile(("identity",), "系统约束", 1, False), None,
        ExecutionBinding(None, None, (), (), False), run_id="run-1", model_id="model-1",
        origin=RunOrigin(),
    )
    serialized = request.to_dict()
    assert "session_id" not in serialized
    assert run_request_from_dict(serialized) == request
    with pytest.raises(ValueError, match="字段不匹配"):
        run_request_from_dict({**serialized, "session_id": "fake-session"})
