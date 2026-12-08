"""工作引用区分真实修改与附带读取；仅编写，未运行。"""

from datetime import UTC, datetime

from dotclaw.assistant.history.work_refs import AssistantHistoryWorkRefs
from dotclaw.assistant.models import AssistantOperation, AssistantOperationResult, AssistantTaskRef, AssistantReminderRef, AssistantBatchItemResult


def operation(result, *, call_id="call"):
    return AssistantOperation(operation_key=f"op:{call_id}", assistant_id="personal", run_id="run", call_id=call_id,
                              tool_name="builtin.assistant.reminders.create", arguments_hash="hash", request_id=None,
                              result=result, created_at=datetime(2026, 12, 8, tzinfo=UTC))


def test_reminder_create_does_not_mark_returned_task_created(make_turn):
    turn, _ = make_turn()
    task = AssistantTaskRef(id="task", title="事务", status="pending", version=1)
    reminder = AssistantReminderRef(id="reminder", task_id="task", status="active", version=1, next_fire_at=None)
    refs = {}
    AssistantHistoryWorkRefs._operation_refs(turn, operation(AssistantOperationResult(operation="reminders.create", outcome="succeeded", task_refs=[task], reminder_refs=[reminder])), refs)
    assert refs[("personal_task", "task", "call")].relation == "read"
    assert refs[("reminder", "reminder", "call")].relation == "created"


def test_partial_batch_keeps_successful_child_and_deduplicates_summary(make_turn):
    turn, _ = make_turn()
    first = AssistantTaskRef(id="first", title="成功项", status="pending", version=1)
    second = AssistantTaskRef(id="second", title="失败项", status="pending", version=1)
    refs = {}
    AssistantHistoryWorkRefs._operation_refs(turn, operation(AssistantOperationResult(operation="tasks.update", outcome="succeeded", task_refs=[first]), call_id="batch:0"), refs)
    AssistantHistoryWorkRefs._operation_refs(turn, operation(AssistantOperationResult(operation="batch.apply", outcome="partial", items=[
        AssistantBatchItemResult(index=0, outcome="succeeded", task_refs=[first]),
        AssistantBatchItemResult(index=1, outcome="failed", task_refs=[second]),
    ]), call_id="batch"), refs)
    assert list(refs) == [("personal_task", "first", "batch:0")]
    assert refs[("personal_task", "first", "batch:0")].relation == "updated"


def test_failed_operation_never_creates_work_ref(make_turn):
    turn, _ = make_turn()
    refs = {}
    task = AssistantTaskRef(id="failed", title="失败项", status="pending", version=1)
    AssistantHistoryWorkRefs._operation_refs(turn, operation(AssistantOperationResult(operation="tasks.create", outcome="failed", task_refs=[task])), refs)
    assert refs == {}
