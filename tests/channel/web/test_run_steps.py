from tests.runtime_v2.pa5_test_support import runtime_scope

"""消息内执行步骤只投影已有审计事实，不调用外部模型。"""

from dataclasses import replace

import pytest

from dotclaw.channel.web.app import _run_activity, _run_steps
from dotclaw.runtime.domain.events import RunEvent, RunEventType
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, AgentRun, MessageRole, RunMessage, RunMessageKind, ToolCall
from dotclaw.runtime.domain.state import AgentRunState, Ended, RunOutcome, Suspended, SuspendReason, RunStage


def _run(outcome=RunOutcome.COMPLETED):
    return AgentRun('r', runtime_scope('s'), 'default', AgentRunState(mode=Ended(outcome)), 't', AgentPolicySnapshot('default', 'v1', 'fake', 10), 'input')


def _event(sequence, kind, call_id=None, status=None):
    data = {"call_id": call_id} if call_id else {}
    if status:
        data["status"] = status
    return RunEvent("r", runtime_scope("s"), sequence, RunEventType(kind), f"t{sequence}", data=data)


def test_multiround_parallel_steps_stay_ordered_and_deduplicated():
    events = (
        _event(1, "llm_started"), _event(2, "llm_completed"),
        _event(3, "tool_started", "a"), _event(4, "tool_started", "b"),
        _event(5, "tool_completed", "b", "failed"), _event(6, "tool_completed", "a", "completed"),
        _event(7, "llm_started"), _event(8, "llm_completed"),
    )
    result = _run_activity(_run(), tuple(reversed(events)) + (events[0],), (), False)
    assert result.event_sequence == 8
    assert [(step.id, step.kind, step.status, step.completed_at) for step in result.steps] == [
        ("r:1", "model", "completed", "t2"), ("r:3", "tool", "completed", "t6"),
        ("r:4", "tool", "failed", "t5"), ("r:7", "model", "completed", "t8"),
    ]


@pytest.mark.parametrize("outcome,status", [(RunOutcome.FAILED, "failed"), (RunOutcome.CANCELLED, "cancelled"), (RunOutcome.COMPLETED, "interrupted")])
def test_terminal_only_closes_unfinished_steps(outcome, status):
    events = (_event(1, "tool_started", "a"), _event(2, "tool_completed", "a", "completed"), _event(3, "llm_started"), _event(4, "tool_started", "b"))
    result = _run_activity(_run(outcome), events, (), False)
    assert [step.status for step in result.steps] == ["completed", status, status]


def test_missing_start_and_approval_keep_available_facts():
    events = (_event(2, "llm_completed"), _event(4, "tool_completed", "a", "approval_required"))
    result = _run_activity(_run(), events, (), False)
    assert [(step.id, step.started_at, step.status) for step in result.steps] == [("r:2", "", "completed"), ("r:4", "", "approval_required")]
    assert result.tools[0].call_id == "a"
    assert _run_activity(_run(), (), (), False).steps == []


@pytest.mark.parametrize("approval,call_id", [("B", "call-b"), ("missing", None)])
def test_approval_projection_only_uses_current_approval_event(approval, call_id):
    run = replace(_run(), state=AgentRunState(mode=Suspended(SuspendReason.APPROVAL, approval, RunStage.EXECUTING_TOOLS)))
    events = tuple(RunEvent("r", runtime_scope("s"), sequence, RunEventType.WAITING_APPROVAL, "t", data={"approval_id": key, "call_id": call}) for sequence, key, call in [(1, "A", "call-a"), (2, "B", "call-b"), (3, "A", "wrong-latest")])
    result = _run_activity(run, events, (), False)
    assert result.approval_call_id == call_id
    assert _run_activity(_run(), events, (), False).approval_call_id is None


def test_approval_resume_updates_one_tool_step_until_real_completion():
    events = (
        RunEvent("r", runtime_scope("s"), 3, RunEventType.TOOL_STARTED, "t3", data={"call_id": "call-a", "tool_name": "danger"}),
        RunEvent("r", runtime_scope("s"), 4, RunEventType.WAITING_APPROVAL, "t4", data={"call_id": "call-a", "approval_id": "approval-a"}),
        RunEvent("r", runtime_scope("s"), 5, RunEventType.APPROVAL_RESOLVED, "t5", data={"approval_id": "approval-a", "approved": True}),
        RunEvent("r", runtime_scope("s"), 6, RunEventType.TOOL_STARTED, "t6", data={"call_id": "call-a", "tool_name": "danger"}),
        RunEvent("r", runtime_scope("s"), 7, RunEventType.TOOL_COMPLETED, "t7", data={"call_id": "call-a", "status": "completed", "result_message_id": "result-a"}),
    )

    steps = _run_steps(_run(), events)
    activity = _run_activity(_run(), events, (), False)

    assert len(steps) == 1
    assert (steps[0].id, steps[0].status, steps[0].started_at, steps[0].completed_at) == ("r:3", "completed", "t3", "t7")
    assert len(activity.tools) == 1
    assert (activity.tools[0].call_id, activity.tools[0].status, activity.tools[0].completed_at) == ("call-a", "completed", "t7")


def test_preflight_approval_without_start_uses_source_tool_call():
    source = RunMessage(
        "source", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "",
        tool_calls=(ToolCall("call-a", "danger", {"path": "demo.txt"}),),
    )
    waiting = RunEvent("r", runtime_scope("s"), 1, RunEventType.WAITING_APPROVAL, "t1", message_ids=("source",), data={"call_id": "call-a", "approval_id": "approval-a"})

    activity = _run_activity(_run(), (waiting,), (source,), False)

    assert len(activity.tools) == 1
    assert (activity.tools[0].name, activity.tools[0].status, activity.tools[0].arguments, activity.tools[0].completed_at) == (
        "danger", "approval_required", {"path": "demo.txt"}, "",
    )
    scope = RunScope(RunScopeKind.BACKGROUND, "job", "execution")
    background = _run_activity(replace(_run(), scope=scope), (replace(waiting, scope=scope),), (source,), False)
    assert background.tools[0].arguments == {}
    assert "demo.txt" not in background.model_dump_json()


def test_recovery_blocked_is_displayed_as_uncertain_with_external_effect_warning():
    event = RunEvent(
        "r", runtime_scope("s"), 1, RunEventType.TOOL_RECOVERY_BLOCKED, "t1", data={
            "call_id": "call-a", "tool_name": "write", "reason": "legacy_execution_unproven", "attempt": 1,
        },
    )

    activity = _run_activity(_run(RunOutcome.FAILED), (event,), (), False)

    assert activity.status == "failed"
    assert activity.steps[0].status == "uncertain"
    assert "外部操作可能已生效" in activity.tools[0].error
