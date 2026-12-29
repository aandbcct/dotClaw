"""从严格业务回执和持久后台来源提取工作引用，不从自然语言猜ID。"""

import asyncio
import json
from typing import Literal

from pydantic import TypeAdapter

from ...background.models import BackgroundJob, CancelExecutionReceipt, ControlReceipt, ExecutionDetail, ExecutionPage, JobDetail, JobPage, JobReceipt
from ...background.schemas import LinkExecutionReceipt
from ...background.sqlite_repository import SqliteBackgroundRepository
from ...personal_tasks.calendar_models import CalendarRange, CalendarSlots
from ...runtime.application.ports import RunRepository
from ...runtime.domain.facts import AgentRun
from ...runtime.domain.tool_recovery import ToolOutcomeStatus
from ..models import AssistantOperation, FollowupDetailData, ResultSetData, TaskDetailData, TaskPageData
from ..sqlite_repository import SqliteAssistantRepository
from .models import AssistantReceiptRef, BackgroundReceiptRef, HistoryTurn, RuntimeReceiptRef, TurnWorkRef, WorkKind


class AssistantHistoryWorkRefs:
    """只读既有权威证据；失败运行也保留已成功完成的子操作。"""

    def __init__(self, assistant_repository: SqliteAssistantRepository, run_repository: RunRepository, background_repository: SqliteBackgroundRepository) -> None:
        self._assistant = assistant_repository
        self._runs = run_repository
        self._background = background_repository

    async def extract(self, turn: HistoryTurn, run: AgentRun) -> list[TurnWorkRef]:
        """按实体和实际调用去重，附带读取不冒充创建或修改。"""
        if (turn.run_id, turn.user_message_id) != (run.run_id, run.input_message_id):
            raise ValueError("工作引用与真实运行输入不一致")
        _, operations = await self._assistant.list_run_results(turn.assistant_id, turn.run_id)
        refs: dict[tuple[str, str, str], TurnWorkRef] = {}
        for operation in operations:
            self._operation_refs(turn, operation, refs)
        ledger = await self._runs.load_tool_ledger(run.scope, run.run_id)
        if ledger is not None:
            for record in ledger.calls:
                if record.result is None or record.result.status is not ToolOutcomeStatus.COMPLETED:
                    continue
                name = record.call.name
                if not name.startswith("builtin.background."):
                    continue
                evidence = RuntimeReceiptRef(kind="runtime_tool", run_id=run.run_id, call_id=record.call.call_id)
                def add(kind: WorkKind, entity_id: str, relation: Literal["created", "updated", "read"] = "read") -> None:
                    key = (kind, entity_id, record.call.call_id)
                    refs[key] = TurnWorkRef(kind=kind, entity_id=entity_id, turn_id=turn.id, run_id=run.run_id,
                                            call_id=record.call.call_id, relation=relation, source_receipt_ref=evidence)
                if name in {"builtin.background.jobs.create", "builtin.background.jobs.update", "builtin.background.jobs.stop_schedule", "builtin.background.jobs.archive"}:
                    result = TypeAdapter(JobReceipt).validate_json(record.result.output)
                    add("background_job", result.id, "created" if name.endswith(".create") else "updated")
                elif name == "builtin.background.jobs.get":
                    result = TypeAdapter(JobDetail).validate_json(record.result.output)
                    add("background_job", result.job.id)
                    if result.job.task_id:
                        add("personal_task", result.job.task_id)
                    if result.latest_execution:
                        add("background_execution", result.latest_execution.id)
                elif name == "builtin.background.jobs.list":
                    result = TypeAdapter(JobPage).validate_json(record.result.output)
                    for job in result.items:
                        add("background_job", job.id)
                        if job.latest_execution:
                            add("background_execution", job.latest_execution.id)
                elif name in {"builtin.background.executions.get", "builtin.background.executions.list"}:
                    result = TypeAdapter(ExecutionDetail if name.endswith(".get") else ExecutionPage).validate_json(record.result.output)
                    executions = (result,) if isinstance(result, ExecutionDetail) else result.items
                    for execution in executions:
                        add("background_execution", execution.id)
                        add("background_job", execution.job_id)
                        if execution.result:
                            for artifact_id in execution.result.artifact_ids:
                                add("artifact", artifact_id)
                elif name in ("builtin.background.work.get", "builtin.background.work.control"):
                    data = json.loads(record.result.output)
                    work = data.get("current", data)
                    if work["kind"] == "job":
                        add("background_job", work["target"], "updated" if "current" in data else "read")
                elif name == "builtin.background.executions.link":
                    receipt = LinkExecutionReceipt.model_validate_json(record.result.output)
                    add("background_execution", receipt.execution_id, "updated")
                elif name in {"builtin.background.jobs.cancel_execution", "builtin.background.executions.resume"}:
                    result = TypeAdapter(ControlReceipt if name.endswith(".resume") else CancelExecutionReceipt).validate_json(record.result.output)
                    add("background_execution", result.execution_id, "updated")
        # 工具输出丢失前已提交的job.source仍是创建证据；只读当前运行的持久来源。
        for job in await asyncio.to_thread(self._created_jobs, run.run_id):
            call_id = job.source.call_id
            key = ("background_job", job.id, call_id)
            refs[key] = TurnWorkRef(kind="background_job", entity_id=job.id, turn_id=turn.id, run_id=run.run_id,
                                    call_id=call_id, relation="created", source_receipt_ref=BackgroundReceiptRef(kind="background_source", job_id=job.id))
        return list(refs.values())

    def _created_jobs(self, run_id: str) -> list[BackgroundJob]:
        with self._background._tasks._connection_scope(snapshot=True) as connection:
            rows = connection.execute(
                "SELECT * FROM background_jobs WHERE json_extract(source_json,'$.value.run_id')=? ORDER BY id", (run_id,),
            ).fetchall()
            return [self._background._decode_job(row) for row in rows]

    @staticmethod
    def _operation_refs(turn: HistoryTurn, operation: AssistantOperation, refs: dict[tuple[str, str, str], TurnWorkRef]) -> None:
        result = operation.result
        if result.outcome == "failed":
            return
        call_id = operation.call_id
        if call_id is None:
            raise ValueError("运行回执缺少实际调用ID")
        evidence = AssistantReceiptRef(kind="assistant_operation", operation_key=operation.operation_key)
        def add(kind: WorkKind, entity_id: str, relation: Literal["created", "updated", "read"] = "read", actual_call_id: str = call_id) -> None:
            key = (kind, entity_id, actual_call_id)
            # 批量汇总不覆盖实际子回执的精确动作。
            previous = refs.get(key)
            if previous is not None and previous.relation != "read" and relation == "read":
                return
            refs[key] = TurnWorkRef(kind=kind, entity_id=entity_id, turn_id=turn.id, run_id=turn.run_id,
                                    call_id=actual_call_id, relation=relation, source_receipt_ref=evidence)
        operation_name = (result.calendar_receipt and result.calendar_receipt.operation) or result.operation
        task_relation: Literal["created", "updated", "read"] = "read"
        reminder_relation: Literal["created", "updated", "read"] = "read"
        if operation_name in {"tasks.create", "plans.apply"}:
            task_relation = "created"
            reminder_relation = "created"
        elif operation_name == "batch.apply" and result.calendar_receipt:
            task_relation = "updated"
        elif operation_name in {"tasks.update", "tasks.status", "followups.set", "followups.feedback", "followups.stop"}:
            task_relation = "updated"
        if operation_name == "reminders.create":
            reminder_relation = "created"
        elif operation_name in {"reminders.update", "reminders.status"}:
            reminder_relation = "updated"
        if result.outcome == "succeeded":
            for task in result.task_refs:
                add("personal_task", task.id, task_relation)
            for reminder in result.reminder_refs:
                add("reminder", reminder.id, reminder_relation)
            for change in result.changes:
                add("reminder", change.id, "updated")
        for item in result.items:
            if item.outcome == "succeeded":
                for task in item.task_refs:
                    add("personal_task", task.id, actual_call_id=f"{call_id}:{item.index}")
                for reminder in item.reminder_refs:
                    add("reminder", reminder.id, actual_call_id=f"{call_id}:{item.index}")
        data = result.data
        if isinstance(data, (CalendarRange, CalendarSlots)):
            visible = [*data.uncertain]
            if isinstance(data, CalendarRange):
                visible.extend((*data.items, *data.deadlines))
            for entry in visible:
                add("personal_task", entry.task_id)
        elif isinstance(data, TaskDetailData):
            add("personal_task", data.task.id)
            for reminder in data.reminders:
                add("reminder", reminder.id)
        elif isinstance(data, TaskPageData):
            for task in data.items:
                add("personal_task", task.id)
        elif isinstance(data, ResultSetData):
            for task in data.result_set.items:
                add("personal_task", task.id)
        elif isinstance(data, FollowupDetailData):
            add("personal_task", data.detail.task.id)
