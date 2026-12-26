"""继续工具只能申请安全续跑，幂等键由宿主提供。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.background.models import BackgroundConflict, ControlReceipt
from dotclaw.personal_tasks.repository import PersonalTaskStorageError
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.tools.background_tools import register_background_tools
from dotclaw.tools.base import ToolErrorCode, ToolExecutionContext
from dotclaw.tools.registry import ToolRegistry


@pytest.mark.asyncio
async def test_resume_uses_stable_key_and_never_accepts_approval_arguments():
    service = SimpleNamespace(request_resume=AsyncMock(return_value=ControlReceipt("run:call", "e", "pending")))
    registry = ToolRegistry()
    names = register_background_tools(registry, service)
    assert not any("approv" in name for name in names)
    tool = registry.get("builtin.background.executions.resume")
    args = {"execution_id": "e", "target_version": "v"}
    assert set(tool.definition().parameters["properties"]) == set(args)
    context = ToolExecutionContext(agentrun_id="run", tool_call_id="call",
                                   scope=RunScope(RunScopeKind.ASSISTANT, "personal", "foreground"))
    for extra in ({"request_id": "fake"}, {"approved": True}, {"approval_id": "a"}):
        assert (await tool.execute({**args, **extra}, context)).error_code == ToolErrorCode.INVALID_ARGUMENTS.value
    background = ToolExecutionContext(agentrun_id="run", tool_call_id="call",
                                      scope=RunScope(RunScopeKind.BACKGROUND, "job", "e"))
    assert (await tool.execute(args, background)).error_code == ToolErrorCode.POLICY_DENIED.value
    service.request_resume.assert_not_awaited()
    result = await tool.execute(args, context)
    assert json.loads(result.output)["status"] == "pending"
    service.request_resume.assert_awaited_once_with("e", "run:call", "v")
    service.request_resume.side_effect = BackgroundConflict("已过期")
    assert (await tool.execute(args, context)).is_error
    service.request_resume.assert_awaited_with("e", "run:call", "v")


@pytest.mark.asyncio
async def test_get_never_requests_preview():
    service = SimpleNamespace(get_execution=AsyncMock(return_value={"id": "e", "controls": []}))
    registry = ToolRegistry()
    register_background_tools(registry, service)
    tool = registry.get("builtin.background.executions.get")
    context = ToolExecutionContext(agentrun_id="run", tool_call_id="call",
                                   scope=RunScope(RunScopeKind.ASSISTANT, "personal", "foreground"))
    assert (await tool.execute({"execution_id": "e", "include_preview": True}, context)).is_error
    await tool.execute({"execution_id": "e"}, context)
    service.get_execution.assert_awaited_once_with("e")


@pytest.mark.parametrize("status", ["failed", "stale"])
async def test_resume_evidence_tracks_validation_service_and_failed_replay(status):
    service = SimpleNamespace(request_resume=AsyncMock(return_value=ControlReceipt("run:call", "e", status)))
    registry = ToolRegistry()
    register_background_tools(registry, service)
    tool = registry.get("builtin.background.executions.resume")
    context = ToolExecutionContext(agentrun_id="run", tool_call_id="call",
                                   scope=RunScope(RunScopeKind.ASSISTANT, "personal", "foreground"))
    args = {"execution_id": "e", "target_version": "v"}
    assert (await tool.execute(args)).execution_evidence == "not_started"
    assert (await tool.execute({}, context)).execution_evidence == "not_started"
    service.request_resume.assert_not_awaited()
    result = await tool.execute(args, context)
    assert result.is_error and result.execution_evidence == "returned"
    assert json.loads(result.output)["status"] == status
    service.request_resume.side_effect = BackgroundConflict("版本已变")
    assert (await tool.execute(args, context)).execution_evidence == "not_started"
    service.request_resume.side_effect = PersonalTaskStorageError("服务调用后无法确认结果")
    result = await tool.execute(args, context)
    assert result.is_error and result.execution_evidence == "unknown"
