"""普通工作台与独立助理共用的运行活动事实投影。"""

from __future__ import annotations

from ...runtime.application.run_watch_service import RunObservation
from ...runtime.application.tool_permissions import checked_approval_preview, supports_result_reference, writes_reference
from ...runtime.domain.facts import AgentRun, RunMessage, RunMessageKind
from ...runtime.domain.events import RunEvent, RunEventType
from ...runtime.domain.scope import RunScopeKind
from ...runtime.domain.state import RunOutcome, Suspended
from ...runtime.domain.cancellation import CancellationPhase
from ...trace.tool_redaction import clean_tool_output, display_tool_arguments
from .schemas import RunActivityResponse, ToolExecutionResponse, RunStepResponse, CancellationActivityResponse, WebRunStatus


def _run_activity(
    run: AgentRun,
    events: tuple[RunEvent, ...],
    messages: tuple[RunMessage, ...],
    executing: bool,
    *, observation: RunObservation | None = None,
) -> RunActivityResponse:
    """把运行事实整理为前端可增量刷新的工具执行视图。"""
    # 后台拟写内容仅在专用详情中展示，通用快照保留步骤状态。
    background = run.scope.kind is RunScopeKind.BACKGROUND
    calls = {
        call.call_id: call
        for message in messages
        for call in message.tool_calls
    }
    results = {
        message.tool_call_id: message.content
        for message in messages
        if message.kind is RunMessageKind.TOOL_RESULT and message.tool_call_id
    }
    steps: dict[str, ToolExecutionResponse] = {}
    for event in sorted(events, key=lambda item: item.sequence):
        if event.event_type not in {
            RunEventType.TOOL_STARTED,
            RunEventType.TOOL_COMPLETED,
            RunEventType.TOOL_RECOVERY_BLOCKED,
            RunEventType.WAITING_APPROVAL,
            RunEventType.APPROVAL_RESOLVED,
        }:
            continue
        call_id = str(event.data.get("call_id", ""))
        if not call_id:
            continue
        call = calls.get(call_id)
        current = steps.get(call_id)
        if current is None:
            current = ToolExecutionResponse(
                call_id=call_id,
                name=str(event.data.get("tool_name") or (call.name if call is not None else "工具")),
                status="running",
                started_at=event.occurred_at if event.event_type is RunEventType.TOOL_STARTED else "",
                arguments={} if background or call is None else display_tool_arguments(call.name, call.arguments),
            )
            steps[call_id] = current
        if event.event_type is RunEventType.TOOL_STARTED:
            current.name = str(event.data.get("tool_name") or current.name)
            current.started_at = current.started_at or event.occurred_at
            current.status = "running"
            current.completed_at = ""
            current.result = ""
            current.error = ""
        elif event.event_type is RunEventType.WAITING_APPROVAL:
            current.status = "approval_required"
            current.completed_at = ""
            current.result = ""
            current.error = ""
        elif event.event_type is RunEventType.APPROVAL_RESOLVED:
            continue
        elif event.event_type is RunEventType.TOOL_RECOVERY_BLOCKED:
            current.completed_at = event.occurred_at
            current.status = "uncertain"
            current.error = "工具结果待确认：外部操作可能已生效，请先核对。"
        elif event.data.get("status") == "approval_required":
            current.status = "approval_required"
            current.completed_at = ""
            current.result = ""
            current.error = ""
        else:
            current.completed_at = event.occurred_at
            current.status = str(event.data.get("status", "completed"))
            if not background and call_id in results:
                text, _ = clean_tool_output(results[call_id])
                current.result = text[:16_384]
                current.result_truncated = len(text) > len(current.result)
                if supports_result_reference(current.name):
                    current.result_ref = f"{run.run_id}:{call_id}"
            current.error = clean_tool_output(str(event.data.get("error_summary", "")))[0][:4000]

    approval_id: str | None = None
    approval_call_id: str | None = None
    child_run_id: str | None = None
    committing = observation.committing if observation else False
    cancellation = observation.cancellation if observation else None
    if run.state.is_ended() and not committing:
        outcome = run.state.outcome()
        status_value = outcome.value if outcome is not None else WebRunStatus.FAILED.value
    elif cancellation is not None:
        status_value = WebRunStatus.CANCELLING.value
    elif committing:
        status_value = WebRunStatus.RUNNING.value
    elif run.state.is_waiting_approval() and isinstance(run.state.mode, Suspended):
        status_value = WebRunStatus.WAITING_APPROVAL.value
        approval_id = run.state.mode.control_id
        for event in sorted(events, key=lambda item: item.sequence):
            if event.event_type is RunEventType.WAITING_APPROVAL and event.data.get("approval_id") == approval_id:
                value = event.data.get("call_id")
                approval_call_id = value if isinstance(value, str) and value else None
                if not background and approval_call_id in steps and (call := calls.get(approval_call_id)):
                    if writes_reference(call):
                        steps[approval_call_id].approval_preview = observation.approval_preview if observation else ""
                    else:
                        steps[approval_call_id].approval_preview = checked_approval_preview(event.data)
    elif run.state.is_waiting_delegation() and isinstance(run.state.mode, Suspended):
        status_value = WebRunStatus.WAITING_DELEGATION.value
        child_run_id = run.state.mode.control_id
    elif run.state.is_ended():
        outcome = run.state.outcome()
        status_value = outcome.value if outcome is not None else WebRunStatus.FAILED.value
    else:
        status_value = (
            WebRunStatus.RUNNING.value if executing else WebRunStatus.RECOVERABLE.value
        )
    return RunActivityResponse(
        run_id=run.run_id,
        status=status_value,
        approval_id=approval_id,
        approval_call_id=approval_call_id,
        child_run_id=child_run_id,
        child_run_ids=list(dict.fromkeys(
            value for event in events
            if event.event_type is RunEventType.DELEGATION_SUBMITTED
            and isinstance(value := event.data.get("child_run_id"), str) and value
        )),
        tools=list(steps.values()),
        error=None if committing else run.error,
        steps=_run_steps(run, events, terminal_committed=not committing),
        event_sequence=max((event.sequence for event in events), default=0),
        control_revision=observation.cursor.control_revision if observation else 0,
        generation=observation.generation if observation else "",
        committing=committing,
        cancellation=CancellationActivityResponse(request_id=cancellation.request.request_id,
            requested_at=cancellation.request.requested_at, phase=cancellation.phase,
            pending_operation_count=len(cancellation.pending_operation_ids), pending_child_count=len(cancellation.pending_child_run_ids),
            effect=cancellation.effect, diagnostic="停止尚未完成，请确认相关操作是否已经停止" if cancellation.phase is CancellationPhase.BLOCKED else None) if cancellation else None,
    )


def _observation_activity(observation: RunObservation) -> RunActivityResponse:
    """统一普通GET和SSE的事实投影，屏蔽未完成提交的终态事件。"""
    terminal_types = {RunEventType.RUN_COMPLETED, RunEventType.RUN_CANCELLED, RunEventType.RUN_FAILED, RunEventType.RUN_ABANDONED}
    events = tuple(event for event in observation.events if not observation.committing or event.event_type not in terminal_types)
    return _run_activity(observation.run, events, observation.messages, observation.executing, observation=observation)


def _run_steps(run: AgentRun, events: tuple[RunEvent, ...], *, terminal_committed: bool = True) -> list[RunStepResponse]:
    """只投影允许展示的步骤事实，保留并行工具及不完整历史的真实状态。"""
    steps: list[RunStepResponse] = []
    models: list[RunStepResponse] = []
    tools: dict[str, RunStepResponse] = {}
    seen: set[int] = set()
    for event in sorted(events, key=lambda item: item.sequence):
        if event.sequence in seen:
            continue
        seen.add(event.sequence)
        if event.event_type not in {
            RunEventType.LLM_STARTED, RunEventType.LLM_COMPLETED,
            RunEventType.TOOL_STARTED, RunEventType.TOOL_COMPLETED,
            RunEventType.TOOL_RECOVERY_BLOCKED,
            RunEventType.WAITING_APPROVAL, RunEventType.APPROVAL_RESOLVED,
        }:
            continue
        is_model = event.event_type in {RunEventType.LLM_STARTED, RunEventType.LLM_COMPLETED}
        started = event.event_type in {RunEventType.LLM_STARTED, RunEventType.TOOL_STARTED}
        call_id = None if is_model else str(event.data.get("call_id", ""))
        if not is_model and not call_id:
            continue
        if is_model:
            current = models.pop(0) if not started and models else None
        else:
            current = tools.get(call_id or "")
        if event.event_type is RunEventType.APPROVAL_RESOLVED:
            continue
        if current is None:
            current = RunStepResponse(id=f"{run.run_id}:{event.sequence}", sequence=event.sequence, kind="model" if is_model else "tool", status="running", started_at=event.occurred_at if started else "", call_id=call_id)
            steps.append(current)
        if started:
            if is_model:
                models.append(current)
            else:
                tools[call_id or ""] = current
                current.status = "running"
                current.completed_at = ""
        elif event.event_type is RunEventType.WAITING_APPROVAL or event.data.get("status") == "approval_required":
            tools[call_id or ""] = current
            current.status = "approval_required"
            current.completed_at = ""
        elif event.event_type is RunEventType.TOOL_RECOVERY_BLOCKED:
            current.completed_at = event.occurred_at
            current.status = "uncertain"
        else:
            current.completed_at = event.occurred_at
            value = str(event.data.get("status", "completed"))
            current.status = value if value in {"completed", "failed", "cancelled", "approval_required", "uncertain"} else "interrupted"
            if not is_model:
                tools.pop(call_id or "", None)
    if run.state.is_ended() and terminal_committed:
        outcome = run.state.outcome()
        for step in steps:
            if step.status == "running":
                step.status = "failed" if outcome is RunOutcome.FAILED else "cancelled" if outcome is RunOutcome.CANCELLED else "interrupted"
    return steps
