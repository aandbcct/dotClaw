"""助理请求、业务操作及幂等结果的应用服务。"""

import asyncio
from datetime import UTC, date, datetime
from enum import Enum
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from typing import Awaitable, Callable, Literal, TypeVar, TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from ..personal_tasks.models import (
    PersonalTaskFilter,
    PersonalTaskQuery,
    PersonalTaskStatus,
    PersonalTask,
    PlanFilter,
    TaskDeadline,
    TaskPlanning,
    PersonalTaskKind,
    PersonalTaskView,
    ReminderChange,
    validate_planning_time,
)
from ..personal_tasks.reminder_models import Reminder, ReminderRule, ReminderStatus
from ..personal_tasks.reminder_service import ReminderService
from ..personal_tasks.followup_models import (
    FollowupContactPreferenceSnapshot,
    FollowupFeedbackInput,
    FollowupSetInput,
    FollowupSource,
    FollowupSourceKind,
    FollowupStopInput,
    JSONValue,
)
from ..personal_tasks.followup_repository import SqliteFollowupRepository
from ..personal_tasks.followup_service import FollowupService
from ..personal_tasks.notification_access import Visibility
from ..personal_tasks.repository import (
    InvalidReminderInput,
    InvalidReminderTransition,
    PersonalTaskNotFound,
    PersonalTaskVersionConflict,
    ReminderNotFound,
    ReminderVersionConflict,
)
from ..personal_tasks.service import (
    InvalidPersonalTaskInput,
    InvalidPersonalTaskTransition,
    PersonalTaskService,
)
from ..runtime.application.ports import RunRepository
from ..runtime.domain.facts import AgentRun, MessageRole, RunMessageKind
from ..runtime.domain.tool_recovery import ToolCallLedger, ToolCallRecord, ToolCallState
from ..tools.base import ToolExecutionContext
from ..tools.function_handler import _await_io_completion
from .models import (
    PlanningDeadline,
    AssistantBatchCommand,
    AssistantBatchItemResult,
    AssistantChange,
    AssistantError,
    FollowupDetailData,
    FollowupCheckData,
    FollowupPreferencesData,
    AssistantInputRef,
    AssistantOperation,
    AssistantOperationData,
    AssistantOperationName,
    AssistantOperationResult,
    AssistantProposal,
    AssistantProposalItem,
    AssistantProposalPreview,
    AssistantProposalValues,
    AssistantReminderRef,
    AssistantRequest,
    AssistantRequestIntent,
    AssistantRequestPayload,
    RequestCreateIntent,
    RequestFollowupIntent,
    AssistantResultItem,
    AssistantResultSet,
    AssistantRunResults,
    AssistantSourceRef,
    AssistantTaskRef,
    ReminderStatusAction,
    ReminderUpdateAction,
    RequestBatchIntent,
    RequestDetailData,
    RequestPageData,
    ResultSetData,
    TaskDetailData,
    TaskPageData,
    TaskPatch as StoredTaskPatch,
    TaskStatusAction,
    TaskUpdateAction,
)
from .schemas import (
    BatchItem,
    BatchPrepareInput,
    BatchApplyInput,
    BatchReminderStatusItem,
    BatchReminderUpdateItem,
    BatchStatusItem,
    BatchUpdateItem,
    ReminderCreateInput,
    ReminderStatusInput,
    ReminderUpdateInput,
    RequestAbandonInput,
    RequestGetInput,
    RequestListInput,
    RequestSaveInput,
    RequestSourceInput,
    ResultSetGetInput,
    TaskCreateInput,
    FollowupFeedbackToolInput,
    FollowupGetInput,
    FollowupPreferencesGetInput,
    FollowupPreferencesUpdateInput,
    FollowupRetryInput,
    FollowupSetToolInput,
    FollowupStopToolInput,
    FollowupWebOperation,
    TaskGetInput,
    TaskQueryInput,
    TaskStatusInput,
    TaskUpdateInput,
    TaskPlanningInput,
    PlanSaveInput,
    PlanApplyInput,
)
from .sqlite_repository import (
    project_operation_result,
    AssistantRequestConflict,
    AssistantStorageError,
    SqliteAssistantRepository,
    SqliteAssistantTransaction,
)
from ..personal_tasks.calendar_store import read_snapshot
from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from .calendar_access import (
    FOREGROUND, foreground_input, preflight, preflight_calls, require_release_batch, tool_caller, verify_feedback_fields,
    verify_feedback_target, verify_initial,
)
from .calendar_approvals import reconcile as reconcile_calendar
from .calendar_groups import apply_group, save_group
from .calendar_reviews import CalendarFailure
from .calendar_service import CalendarCaller, CalendarService
from .calendar_text import verify_single_item, verify_unscheduled
from .calendar_tools import CalendarTools
from .calendar_reviews import require_independent
from .calendar_inputs import CalendarSubmission


ASSISTANT_AGENT_ID = "personal-assistant"
ASSISTANT_ID = "personal"
# 仅用于旧事实解码、升级预检和拒绝保留的旧入口，不作为新运行的身份或归属。
ASSISTANT_SESSION_ID = "personal-assistant"
ASSISTANT_TOOL_OPERATIONS: dict[str, AssistantOperationName] = {
    "builtin.assistant.calendar.query": "calendar.query",
    "builtin.assistant.calendar.freebusy": "calendar.freebusy",
    "builtin.assistant.calendar.check": "calendar.check",
    "builtin.assistant.calendar.preferences.get": "calendar.preferences.get",
    "builtin.assistant.calendar.preferences.set": "calendar.preferences.set",
    "builtin.assistant.calendar.resolve": "calendar.resolve",
    "builtin.assistant.calendar.receipt": "calendar.receipt",
    "builtin.assistant.tasks.query": "tasks.query",
    "builtin.assistant.tasks.get": "tasks.get",
    "builtin.assistant.tasks.create": "tasks.create",
    "builtin.assistant.tasks.update": "tasks.update",
    "builtin.assistant.tasks.status": "tasks.status",
    "builtin.assistant.reminders.create": "reminders.create",
    "builtin.assistant.reminders.update": "reminders.update",
    "builtin.assistant.reminders.status": "reminders.status",
    "builtin.assistant.requests.list": "requests.list",
    "builtin.assistant.requests.get": "requests.get",
    "builtin.assistant.requests.save": "requests.save",
    "builtin.assistant.requests.abandon": "requests.abandon",
    "builtin.assistant.results.get": "results.get",
    "builtin.assistant.batch.prepare": "batch.prepare",
    "builtin.assistant.batch.apply": "batch.apply",
    "builtin.assistant.plans.save": "plans.save",
    "builtin.assistant.plans.apply": "plans.apply",
    "builtin.assistant.followups.get": "followups.get",
    "builtin.assistant.followups.set": "followups.set",
    "builtin.assistant.followups.feedback": "followups.feedback",
    "builtin.assistant.followups.stop": "followups.stop",
    "builtin.assistant.followups.preferences.get": "followups.preferences.get",
    "builtin.assistant.followups.preferences.update": "followups.preferences.update",
}
_T = TypeVar("_T")
_TransactionAction = Callable[
    [sqlite3.Connection, PersonalTaskService, ReminderService, datetime], Awaitable[_T]
]


class AssistantConfigurationError(RuntimeError):
    """助理运行缺少服务端必需的冻结上下文或幂等键。"""


class AssistantRequestSourceError(RuntimeError):
    """草案引用的运行输入不存在或不是用户输入。"""


class AssistantRequestNotFound(RuntimeError):
    """助理只读接口请求的草案不存在。"""


_DOMAIN_ERRORS = (
    CalendarFailure,
    PersonalTaskNotFound,
    PersonalTaskVersionConflict,
    InvalidPersonalTaskInput,
    InvalidPersonalTaskTransition,
    InvalidReminderInput,
    InvalidReminderTransition,
    ReminderNotFound,
    ReminderVersionConflict,
    AssistantRequestConflict,
    AssistantRequestSourceError,
)


if TYPE_CHECKING:
    from ..awareness.review_store import ReviewStore


class AssistantService:
    def __init__(
        self,
        db_path: Path,
        *,
        timezone: ZoneInfo,
        repository: SqliteAssistantRepository,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db_path = db_path
        self._timezone = timezone
        self._repository = repository
        self.calendar = CalendarService(self)
        self.calendar_tools = CalendarTools(self)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._run_repository: RunRepository | None = None
        self._review_store: "ReviewStore | None" = None
        self._visible_for: Callable[[sqlite3.Connection, str, str], bool] | None = None

    def bind_review_store(self, store: "ReviewStore",
                          visible_for: Callable[[sqlite3.Connection, str, str], bool] | None = None) -> None:
        self._review_store = store
        self._visible_for = visible_for

    def _visibility(self, actor: str) -> Visibility | None:
        visible_for = self._visible_for
        if not actor or visible_for is None:
            return None
        return lambda c, key: visible_for(c, actor, key)

    def bind_run_repository(self, repository: RunRepository) -> None:
        if self._run_repository is not None:
            raise AssistantConfigurationError("助理运行仓储只能绑定一次")
        self._run_repository = repository

    def _run_repo(self) -> RunRepository:
        if self._run_repository is None:
            raise AssistantConfigurationError("助理运行仓储尚未绑定")
        return self._run_repository

    @staticmethod
    def _utc(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise AssistantConfigurationError("助理时间上下文必须包含时区")
        return value.astimezone(UTC)

    @staticmethod
    def _timestamp(value: datetime) -> str:
        return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")

    @staticmethod
    def _json_default(value: object) -> str:
        if isinstance(value, datetime):
            return AssistantService._timestamp(value)
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, Enum) and isinstance(value.value, str):
            return value.value
        raise TypeError(f"无法规范化助理参数：{type(value).__name__}")

    @classmethod
    def _arguments_hash(cls, tool_name: str, assistant_id: str, arguments: BaseModel) -> str:
        normalized = {
            "tool_name": tool_name,
            "assistant_id": assistant_id,
            "arguments": arguments.model_dump(mode="python", exclude_unset=True),
        }
        encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=cls._json_default)
        return sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _result(
        operation: AssistantOperationName,
        *,
        outcome: Literal["succeeded", "failed", "partial"] = "succeeded",
        data: AssistantOperationData | None = None,
        task_refs: list[AssistantTaskRef] | None = None,
        reminder_refs: list[AssistantReminderRef] | None = None,
        changes: list[AssistantChange] | None = None,
        result_set_id: str | None = None,
        request_id: str | None = None,
        items: list[AssistantBatchItemResult] | None = None,
        error: AssistantError | None = None,
    ) -> AssistantOperationResult:
        return AssistantOperationResult(
            operation=operation,
            outcome=outcome,
            data=data,
            task_refs=task_refs or [],
            reminder_refs=reminder_refs or [],
            changes=changes or [],
            result_set_id=result_set_id,
            request_id=request_id,
            items=items or [],
            error=error,
        )

    @classmethod
    def _error_result(
        cls,
        tool_name: str,
        code: str,
        message: str,
        *,
        operation: AssistantOperationName | None = None,
    ) -> AssistantOperationResult:
        return cls._result(
            operation or ASSISTANT_TOOL_OPERATIONS[tool_name],
            outcome="failed",
            error=AssistantError(code=code, message=message),
        )

    @classmethod
    def _domain_error_result(
        cls,
        tool_name: str,
        error: Exception,
        *,
        operation: AssistantOperationName | None = None,
    ) -> AssistantOperationResult:
        if isinstance(error, CalendarFailure):
            code = error.code
        elif isinstance(error, (PersonalTaskNotFound, ReminderNotFound)):
            code = "not_found"
        elif isinstance(error, (PersonalTaskVersionConflict, ReminderVersionConflict)):
            code = "version_conflict"
        elif isinstance(error, AssistantRequestConflict):
            code = "request_conflict"
        elif isinstance(error, (InvalidPersonalTaskTransition, InvalidReminderTransition)):
            code = "invalid_transition"
        elif isinstance(error, InvalidReminderInput):
            code = "invalid_time"
        elif isinstance(error, InvalidPersonalTaskInput):
            code = "invalid_arguments"
        elif isinstance(error, AssistantRequestSourceError):
            code = "invalid_arguments"
        else:
            raise TypeError(f"未映射的助理领域错误：{type(error).__name__}")
        return cls._error_result(tool_name, code, str(error), operation=operation)

    def _assert_context(self, context: ToolExecutionContext) -> None:
        if not context.agentrun_id or not context.tool_call_id:
            raise AssistantConfigurationError("助理工具缺少可信运行和调用标识")

    def _operation_key(self, context: ToolExecutionContext) -> str:
        self._assert_context(context)
        if not context.idempotency_key:
            raise AssistantConfigurationError("助理工具缺少运行时稳定幂等键")
        return context.idempotency_key

    def _followup_service(self, connection: sqlite3.Connection, now: datetime, actor: str) -> FollowupService:
        repository = SqliteFollowupRepository(self._db_path, connection=connection, review_store=self._review_store,
                                              visible=self._visibility(actor))
        return FollowupService(repository, timezone=self._timezone, clock=lambda: now)

    async def _followup_source(
        self,
        context: ToolExecutionContext,
        quote: str,
        now: datetime,
        request_id: str | None = None,
    ) -> FollowupSource:
        self._assert_context(context)
        current = self._current_input_ref(context)
        run: AgentRun | None = await self._run_repo().find_run(current.run_id)
        if run is None or run.input_message_id != current.message_id:
            raise AssistantRequestSourceError("跟进来源必须是已保存的用户输入")
        messages = await self._run_repo().load_messages(run.scope, current.run_id)
        message = next((item for item in messages if item.message_id == current.message_id), None)
        if message is None or message.role is not MessageRole.USER or message.kind is not RunMessageKind.USER_INPUT:
            raise AssistantRequestSourceError("跟进来源不是已保存的用户输入")
        if not quote or quote not in message.content:
            raise AssistantRequestSourceError("source_quote 必须是当前用户输入中的原文摘录")
        return FollowupSource(
            FollowupSourceKind.ASSISTANT_INPUT,
            now,
            session_id=context.session_id,
            input_message_id=current.message_id,
            run_id=current.run_id,
            request_id=request_id,
        )

    async def _in_transaction(self, action: _TransactionAction[_T]) -> _T:
        async def operation() -> _T:
            async with SqliteAssistantTransaction(self._db_path) as connection:
                # 等待写锁可能跨过开始或提醒时刻。整个写入以取得锁后的同一时刻为准。
                now = self._utc(self._clock())
                task_repository = SqlitePersonalTaskRepository(self._db_path, self._timezone, connection=connection)
                task_service = PersonalTaskService(task_repository, timezone=self._timezone, clock=lambda: now)
                reminder_service = ReminderService(task_repository, timezone=self._timezone, clock=lambda: now)
                return await action(connection, task_service, reminder_service, now)

        try:
            return await _await_io_completion(operation())
        except sqlite3.Error as error:
            raise AssistantStorageError("助理事务未能完整提交或读取") from error

    async def _execute_once(
        self,
        operation_key: str,
        tool_name: str,
        arguments: BaseModel,
        context: ToolExecutionContext | None,
        action: _TransactionAction[AssistantOperationResult],
        *,
        web_request_id: str | None = None,
        error_operation: AssistantOperationName | None = None,
        bind_caller: bool = False,
    ) -> AssistantOperationResult:
        if context is not None:
            self._assert_context(context)
            assistant_id = ASSISTANT_ID
            origin = "tool"
            run_id = context.agentrun_id
            call_id = context.tool_call_id
        else:
            if web_request_id is None:
                raise AssistantConfigurationError("非 Runtime 回执缺少受信 Web 请求标识")
            assistant_id = ASSISTANT_ID
            origin = "web"
            run_id = None
            call_id = None
        if not operation_key:
            raise AssistantConfigurationError("助理工具缺少运行时稳定幂等键")
        arguments_hash = self._arguments_hash(tool_name, assistant_id, arguments)

        async def execute(connection, task_service, reminder_service, now):
            existing = await self._repository.get_operation(operation_key, connection=connection)
            if existing is not None:
                if existing.arguments_hash != arguments_hash or bind_caller and (
                        existing.origin, existing.run_id, existing.call_id) != (origin, run_id, call_id):
                    return self._error_result(tool_name, "key_conflict", "同一幂等键已用于不同参数或来源", operation=error_operation)
                visible = self._visibility(context.agent_id if context else ASSISTANT_AGENT_ID)
                return await asyncio.to_thread(project_operation_result, connection, existing.result, visible)

            await asyncio.to_thread(connection.execute, "SAVEPOINT effect")
            try:
                result = await action(connection, task_service, reminder_service, now)
            except _DOMAIN_ERRORS as error:
                await asyncio.to_thread(connection.execute, "ROLLBACK TO effect")
                await asyncio.to_thread(connection.execute, "RELEASE effect")
                result = self._domain_error_result(tool_name, error, operation=error_operation)
            else:
                await asyncio.to_thread(connection.execute, "RELEASE effect")
            if isinstance(result.data, FollowupCheckData):
                result = project_operation_result(connection, result, None)
            record = AssistantOperation(
                operation_key=operation_key,
                assistant_id=assistant_id,
                origin=origin,
                run_id=run_id,
                call_id=call_id,
                tool_name=tool_name,
                arguments_hash=arguments_hash,
                request_id=web_request_id if web_request_id is not None else result.request_id,
                result=result,
                created_at=now,
            )
            await self._repository.insert_operation(record, connection=connection)
            return result

        return await self._in_transaction(execute)

    @staticmethod
    def _deadline(value: date | datetime | None) -> TaskDeadline | None:
        if value is None:
            return None
        try:
            return TaskDeadline("datetime", value) if isinstance(value, datetime) else TaskDeadline("date", value)
        except ValueError as error:
            raise InvalidPersonalTaskInput(str(error)) from error

    @staticmethod
    def _rule_dict(rule: ReminderRule) -> dict[str, object]:
        return rule.model_dump(mode="python", exclude_unset=True)

    def _task_ref(self, task_view: PersonalTaskView) -> AssistantTaskRef:
        task = task_view.task
        return AssistantTaskRef(
            id=task.id, title=task.title, status=task.status.value, version=task.version,
            description=task.description, deadline=AssistantService._deadline_json(task.deadline),
            planning=self._planning_json(task.planning),
        )

    @staticmethod
    def _deadline_json(value: TaskDeadline | None) -> dict[str, object] | None:
        if value is None:
            return None
        return {"kind": value.kind, "value": value.value.isoformat()}

    def _planning_json(self, value: TaskPlanning) -> dict[str, object]:
        def deadline(item: TaskDeadline | None):
            if item is None:
                return None
            local_value = item.value.astimezone(self._timezone) if item.kind == "datetime" else item.value
            return {"kind": item.kind, "value": local_value.isoformat()}
        return {
            "kind": value.kind.value,
            "event_time": deadline(value.event_time),
            "scheduled_time": deadline(value.scheduled_time),
            "end_time": deadline(value.end_time),
            "busy": value.busy,
            "estimated": value.estimated,
            "time_text": value.time_text,
            "related_task_id": value.related_task_id,
        }

    @staticmethod
    def _planning_value(value: TaskPlanningInput | None, previous: TaskPlanning | None = None) -> TaskPlanning | None:
        return value.to_domain(previous) if value is not None else None

    @staticmethod
    def _reminder_ref(reminder: Reminder) -> AssistantReminderRef:
        return AssistantReminderRef(
            id=reminder.id,
            task_id=reminder.task_id,
            status=reminder.status.value,
            version=reminder.version,
            next_fire_at=reminder.next_fire_at,
        )

    @staticmethod
    def _changes(changes: tuple[ReminderChange, ...]) -> list[AssistantChange]:
        return [
            AssistantChange(
                id=change.reminder_id,
                action=change.action,
                reason=change.reason,
                next_fire_at=change.next_fire_at,
                version=change.version,
            )
            for change in changes
        ]

    @staticmethod
    def _deadline_text(task: PersonalTask) -> str | None:
        if task.deadline is None:
            return None
        if task.deadline.kind == "date":
            return task.deadline.value.isoformat()
        return AssistantService._timestamp(task.deadline.value)

    @staticmethod
    def _reminder_summary(reminders: tuple[Reminder, ...]) -> str:
        active = [reminder for reminder in reminders if reminder.status is ReminderStatus.ACTIVE]
        if not active:
            return "无启用提醒"
        next_fire = min((reminder.next_fire_at for reminder in active if reminder.next_fire_at is not None), default=None)
        next_text = AssistantService._timestamp(next_fire) if next_fire else ""
        return f"{len(active)} 个启用提醒" + (f"；下一次 {next_text}" if next_text else "")

    def _result_item(self, task_view: PersonalTaskView, reminder_summary: str) -> AssistantResultItem:
        task = task_view.task
        return AssistantResultItem(
            id=task.id,
            title=task.title,
            status=task.status.value,
            version=task.version,
            deadline=self._deadline_text(task),
            description=task.description,
            planning=self._planning_json(task.planning),
            reminder_summary=reminder_summary,
        )

    @staticmethod
    def _result_set_id(run_id: str, call_id: str) -> str:
        return str(uuid5(NAMESPACE_URL, f"dotclaw:assistant-result:{run_id}:{call_id}"))

    async def _result_set(
        self,
        connection: sqlite3.Connection,
        context: ToolExecutionContext,
        now: datetime,
        task_views: tuple[PersonalTaskView, ...],
        summaries: tuple[str, ...],
    ) -> AssistantResultSet:
        result_set = AssistantResultSet(
            id=self._result_set_id(context.agentrun_id, context.tool_call_id),
            assistant_id=ASSISTANT_ID,
            run_id=context.agentrun_id,
            call_id=context.tool_call_id,
            items=[self._result_item(view, summary) for view, summary in zip(task_views, summaries)],
            created_at=now,
        )
        await self._repository.save_result_set(result_set, connection=connection)
        return result_set

    async def _associated_request(
        self,
        connection: sqlite3.Connection,
        assistant_id: str,
        request_id: str | None,
        expected_version: int | None,
    ) -> AssistantRequest | None:
        if request_id is None:
            return None
        if expected_version is None:
            raise AssistantRequestConflict(request_id)
        request = await self._repository.get_request(assistant_id, request_id, connection=connection)
        if request is None:
            raise AssistantRequestConflict(request_id)
        if request.payload.calendar_review is not None:
            raise AssistantRequestConflict("日程待决必须按原入口和版本办理")
        if request.payload.planning_stage is not None:
            raise InvalidPersonalTaskInput(
                "这是计划草案请求，不能关联单项事务操作；请单独更新事件，不要传规划 request_id，"
                "计划变更请使用 plans.save，并从 requests.get 的 data.request.version 读取最新 expected_version。"
            )
        if request.version != expected_version or request.status != "awaiting_input":
            raise AssistantRequestConflict(request_id)
        return request

    async def _resolve_request(
        self,
        connection: sqlite3.Connection,
        request: AssistantRequest | None,
        result_refs: tuple[str, ...],
        now: datetime,
    ) -> str | None:
        if request is None:
            return None
        resolved = request.model_copy(update={
            "status": "resolved",
            "result_refs": list(dict.fromkeys((*request.result_refs, *result_refs))),
            "version": request.version + 1,
            "updated_at": now,
        })
        await self._repository.save_request(resolved, expected_version=request.version, connection=connection)
        return request.id

    async def query_tasks(self, input: TaskQueryInput, context: ToolExecutionContext) -> AssistantOperationResult:
        tool_name = "builtin.assistant.tasks.query"

        async def action(connection, task_service, reminder_service, now):
            result = await task_service.query(PersonalTaskQuery(
                filter=PersonalTaskFilter(input.filter),
                plan_filter=PlanFilter(input.plan_filter),
                keyword=input.keyword,
                deadline_from=input.deadline_from,
                deadline_until=input.deadline_until,
                overdue_only=input.overdue_only,
                offset=input.offset,
                limit=input.limit,
            ))
            summaries = tuple(
                (f"{summary.active_count} 个启用提醒" + (f"；下一次 {self._timestamp(summary.next_fire_at)}" if summary.next_fire_at else ""))
                if summary.active_count else "无启用提醒"
                for summary in result.reminder_summaries
            )
            task_views = result.items
            result_set = await self._result_set(connection, context, now, task_views, summaries)
            return self._result(
                "tasks.query",
                data=TaskPageData(
                    kind="task_page",
                    items=[self._task_ref(view) for view in task_views],
                    total=result.total,
                    offset=result.offset,
                    limit=result.limit,
                    timezone=result.timezone,
                    as_of=result.as_of,
                ),
                result_set_id=result_set.id,
            )

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def get_task(self, input: TaskGetInput, context: ToolExecutionContext) -> AssistantOperationResult:
        tool_name = "builtin.assistant.tasks.get"

        async def action(connection, task_service, reminder_service, now):
            task_view, reminders = await task_service.get_detail(input.task_id)
            result_set = await self._result_set(
                connection,
                context,
                now,
                (task_view,),
                (self._reminder_summary(reminders),),
            )
            return self._result(
                "tasks.get",
                data=TaskDetailData(
                    kind="task_detail",
                    task=self._task_ref(task_view),
                    reminders=[self._reminder_ref(item) for item in reminders],
                ),
                task_refs=[self._task_ref(task_view)],
                reminder_refs=[self._reminder_ref(item) for item in reminders],
                result_set_id=result_set.id,
            )

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def create_task(self, input: TaskCreateInput, context: ToolExecutionContext) -> AssistantOperationResult:
        if input.source_quote or input.constraints or input.review_id or input.planning or input.reminders or input.followup:
            return await self.calendar_tools.single(input, context)
        tool_name = "builtin.assistant.tasks.create"

        async def action(connection, task_service, reminder_service, now):
            request = await self._associated_request(connection, ASSISTANT_ID, input.request_id, input.expected_request_version)
            if request is not None and request.kind != "create_task":
                raise InvalidPersonalTaskInput("只能通过 create_task 类型的未结请求创建事务")
            require_independent(connection, title=input.title.strip())
            if context.scope == FOREGROUND:
                ref, text = await foreground_input(self, context)
                verify_unscheduled(text)
                verify_single_item(text, input.title.strip())
                verify_initial(text, self.calendar_tools._command(input).intent, ref.created_at.astimezone(self.calendar.zone))
            view = await task_service.create(
                title=input.title,
                description=input.description,
                deadline=self._deadline(input.deadline),
            )
            request_id = await self._resolve_request(connection, request, (view.task.id,), now)
            return self._result(
                "tasks.create",
                task_refs=[self._task_ref(view)],
                changes=self._changes(view.reminder_changes),
                request_id=request_id,
            )

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def update_task(self, input: TaskUpdateInput, context: ToolExecutionContext) -> AssistantOperationResult:
        if (input.source_quote or input.constraints or input.review_id or input.mode == "preview"
                or input.change_origin == "reported" or input.undo_of or input.locked_task_ids
                or input.patch.planning):
            return await self.calendar_tools.single(input, context)
        tool_name = "builtin.assistant.tasks.update"

        async def action(connection, task_service, reminder_service, now):
            request = await self._associated_request(connection, ASSISTANT_ID, input.request_id, input.expected_request_version)
            current = await task_service.get(input.task_id)
            patch_fields = input.patch.model_fields_set
            title = current.task.title if "title" not in patch_fields else input.patch.title
            description = current.task.description if "description" not in patch_fields else input.patch.description
            if title is None or description is None:
                raise InvalidPersonalTaskInput("事务标题和描述不能设为 null")
            deadline = current.task.deadline if "deadline" not in patch_fields else self._deadline(input.patch.deadline)
            if current.task.planning.start and deadline != current.task.deadline:
                raise CalendarFailure("forbidden", "修改已排事项的截止时间请引用本轮明确委托的原文")
            view = await task_service.update(
                input.task_id,
                title=title,
                description=description,
                deadline=deadline,
                expected_version=input.expected_version,
                planning=current.task.planning,
            )
            _, reminders = await task_service.get_detail(input.task_id)
            request_id = await self._resolve_request(connection, request, (input.task_id,), now)
            return self._result(
                "tasks.update",
                task_refs=[self._task_ref(view)],
                reminder_refs=[self._reminder_ref(item) for item in reminders],
                changes=self._changes(view.reminder_changes),
                request_id=request_id,
            )

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def change_task_status(self, input: TaskStatusInput, context: ToolExecutionContext) -> AssistantOperationResult:
        if input.undo_of or input.source_quote or context.scope == FOREGROUND:
            return await self.calendar_tools.single(input, context)
        tool_name = "builtin.assistant.tasks.status"

        async def action(connection, task_service, reminder_service, now):
            request = await self._associated_request(connection, ASSISTANT_ID, input.request_id, input.expected_request_version)
            if (await task_service.get(input.task_id)).task.planning.start:
                raise CalendarFailure("forbidden", "结束已排事项需要本人前台的明确指令")
            if input.status == "cancelled":
                require_independent(connection, task_id=input.task_id)
            view = await task_service.change_status(
                input.task_id,
                status=PersonalTaskStatus(input.status),
                expected_version=input.expected_version,
            )
            _, reminders = await task_service.get_detail(input.task_id)
            request_id = await self._resolve_request(connection, request, (input.task_id,), now)
            return self._result(
                "tasks.status",
                task_refs=[self._task_ref(view)],
                reminder_refs=[self._reminder_ref(item) for item in reminders],
                changes=self._changes(view.reminder_changes),
                request_id=request_id,
            )

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def create_reminder(self, input: ReminderCreateInput, context: ToolExecutionContext) -> AssistantOperationResult:
        tool_name = "builtin.assistant.reminders.create"

        async def action(connection, task_service, reminder_service, now):
            request = await self._associated_request(connection, ASSISTANT_ID, input.request_id, input.expected_request_version)
            reminder = await reminder_service.create(
                input.task_id,
                rule=self._rule_dict(input.rule),
                expected_task_version=input.expected_task_version,
            )
            task_view = await task_service.get(input.task_id)
            request_id = await self._resolve_request(connection, request, (input.task_id, reminder.id), now)
            return self._result(
                "reminders.create",
                task_refs=[self._task_ref(task_view)],
                reminder_refs=[self._reminder_ref(reminder)],
                request_id=request_id,
            )

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def update_reminder(self, input: ReminderUpdateInput, context: ToolExecutionContext) -> AssistantOperationResult:
        tool_name = "builtin.assistant.reminders.update"

        async def action(connection, task_service, reminder_service, now):
            request = await self._associated_request(connection, ASSISTANT_ID, input.request_id, input.expected_request_version)
            reminder = await reminder_service.update(
                input.task_id,
                input.reminder_id,
                rule=self._rule_dict(input.rule),
                expected_version=input.expected_version,
                expected_task_version=input.expected_task_version,
            )
            task_view = await task_service.get(input.task_id)
            request_id = await self._resolve_request(connection, request, (input.task_id, reminder.id), now)
            return self._result(
                "reminders.update",
                task_refs=[self._task_ref(task_view)],
                reminder_refs=[self._reminder_ref(reminder)],
                request_id=request_id,
            )

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def change_reminder_status(self, input: ReminderStatusInput, context: ToolExecutionContext) -> AssistantOperationResult:
        tool_name = "builtin.assistant.reminders.status"

        async def action(connection, task_service, reminder_service, now):
            request = await self._associated_request(connection, ASSISTANT_ID, input.request_id, input.expected_request_version)
            reminder = await reminder_service.change_status(
                input.task_id,
                input.reminder_id,
                action=input.action,
                expected_version=input.expected_version,
                expected_task_version=input.expected_task_version,
            )
            task_view = await task_service.get(input.task_id)
            request_id = await self._resolve_request(connection, request, (input.task_id, reminder.id), now)
            return self._result(
                "reminders.status",
                task_refs=[self._task_ref(task_view)],
                reminder_refs=[self._reminder_ref(reminder)],
                request_id=request_id,
            )

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def list_requests(self, input: RequestListInput, context: ToolExecutionContext) -> AssistantOperationResult:
        self._assert_context(context)
        origin = ""
        if context.scope == FOREGROUND:
            try:
                await foreground_input(self, context)
            except CalendarFailure as error:
                return self._domain_error_result("builtin.assistant.requests.list", error)
            origin = "tool"
        requests, total = await self._repository.list_requests(
            ASSISTANT_ID,
            calendar_origin=origin,
            keyword=input.keyword,
            offset=input.offset,
            limit=input.limit,
            statuses=("awaiting_input", "awaiting_confirmation"),
        )
        return self._result(
            "requests.list",
            data=RequestPageData(kind="request_page", items=requests, total=total, offset=input.offset, limit=input.limit),
        )

    async def get_request(self, input: RequestGetInput, context: ToolExecutionContext) -> AssistantOperationResult:
        self._assert_context(context)
        request = await self._repository.get_request(ASSISTANT_ID, input.id)
        if request and request.payload.calendar_review:
            if request.payload.calendar_review.origin != "tool":
                request = None
            else:
                try:
                    await foreground_input(self, context)
                except CalendarFailure as error:
                    return self._domain_error_result("builtin.assistant.requests.get", error)
        if request is None:
            return self._error_result("builtin.assistant.requests.get", "not_found", "助理请求不存在")
        return self._result("requests.get", data=RequestDetailData(kind="request_detail", request=request))

    async def get_result_set(self, input: ResultSetGetInput, context: ToolExecutionContext) -> AssistantOperationResult:
        self._assert_context(context)
        result_set = await self._repository.get_result_set(ASSISTANT_ID, input.result_set_id)
        if result_set is None:
            return self._error_result("builtin.assistant.results.get", "not_found", "结果快照不存在")
        return self._result("results.get", data=ResultSetData(kind="result_set", result_set=result_set), result_set_id=result_set.id)

    async def get_followup(self, input: FollowupGetInput, context: ToolExecutionContext) -> AssistantOperationResult:
        self._assert_context(context)
        detail = await SqliteFollowupRepository(self._db_path, visible=self._visibility(context.agent_id)).get(input.task_id)
        return self._result("followups.get", data=FollowupDetailData(kind="followup_detail", detail=detail))

    async def get_followup_preferences(self, input: FollowupPreferencesGetInput, context: ToolExecutionContext) -> AssistantOperationResult:
        self._assert_context(context)
        preferences = await SqliteFollowupRepository(self._db_path).get_preferences()
        return self._result("followups.preferences.get", data=FollowupPreferencesData(kind="followup_preferences", preferences=preferences))

    async def _save_followup(
        self,
        operation: Literal["set", "feedback", "stop"],
        value: FollowupSetToolInput | FollowupFeedbackToolInput | FollowupStopToolInput,
        context: ToolExecutionContext,
        *, caller: CalendarCaller | None = None,
    ) -> AssistantOperationResult:
        tool_name = f"builtin.assistant.followups.{operation}"

        async def action(connection, task_service, reminder_service, now):
            request = await self._associated_request(connection, ASSISTANT_ID, value.request_id, value.expected_request_version)
            if request is not None and request.kind != "followup":
                raise InvalidPersonalTaskInput("只能关联 followup 类型的未结请求")
            source = await self._followup_source(context, value.source_quote, now, value.request_id)
            service = self._followup_service(connection, now, context.agent_id)
            changes = ()
            if operation == "set":
                payload = value.model_dump(mode="json", exclude_unset=True, exclude={"request_id", "expected_request_version", "update_fields"})
                for field in ("first_checkpoint", "remove_checkpoint_ids", "min_contact_interval_minutes"):
                    if field not in value.update_fields:
                        payload.pop(field, None)
                plain = FollowupSetInput.model_validate_json(json.dumps(payload, ensure_ascii=False))
                detail = await service.set(plain, source, context.idempotency_key)
            elif operation == "feedback":
                payload = value.model_dump(mode="json", exclude_unset=True, exclude={"request_id", "expected_request_version", "update_fields"})
                for field in ("summary", "blocker", "scheduled_time", "deadline", "contact_after", "next_contact"):
                    if field not in value.update_fields:
                        payload.pop(field, None)
                plain = FollowupFeedbackInput.model_validate_json(json.dumps(payload, ensure_ascii=False))
                if caller:
                    snapshot = await asyncio.to_thread(read_snapshot, connection, self.calendar.zone, now)
                    verify_feedback_target(caller, plain, snapshot, request)
                detail, changes = await service.record_feedback_with_changes(plain, source, context.idempotency_key)
            else:
                plain = FollowupStopInput.model_validate_json(value.model_dump_json(exclude_unset=True, exclude={"request_id", "expected_request_version"}))
                detail = await service.stop(plain, source, context.idempotency_key)
            resolved_id = await self._resolve_request(connection, request, (value.task_id,), now)
            await asyncio.to_thread(
                connection.execute,
                "INSERT INTO attention_inputs(attention_id,input_message_id,operation_key) VALUES(?,?,?)",
                (f"task:{value.task_id}", source.input_message_id, context.idempotency_key),
            )
            return self._result(
                ASSISTANT_TOOL_OPERATIONS[tool_name],
                data=FollowupDetailData(kind="followup_detail", detail=detail),
                changes=self._changes(changes), request_id=resolved_id,
            )

        return await self._execute_once(self._operation_key(context), tool_name, value, context, action)

    async def set_followup(self, value: FollowupSetToolInput, context: ToolExecutionContext) -> AssistantOperationResult:
        return await self._save_followup("set", value, context)

    async def record_followup_feedback(self, value: FollowupFeedbackToolInput, context: ToolExecutionContext) -> AssistantOperationResult:
        if value.report.value in ("completed", "cancelled") or "scheduled_time" in value.update_fields:
            return await self.calendar_tools.single(value, context)
        # 未改期的反馈也按本人原话核对，不能因工具漏传联系字段而只写进展。
        caller = None
        if context.scope is not None or self.calendar_tools.executor is not None:
            try:
                caller = await tool_caller(self, context)
                intent = self.calendar_tools._command(value).intent
                verify_feedback_fields(caller.text, intent.feedback, caller.current.created_at.astimezone(self.calendar.zone))
                await preflight(self.calendar_tools.executor, caller, intent, [], include_original=False)
            except CalendarFailure as error:
                return self._domain_error_result("builtin.assistant.followups.feedback", error)
        return await self._save_followup("feedback", value, context, caller=caller)

    async def stop_followup(self, value: FollowupStopToolInput, context: ToolExecutionContext) -> AssistantOperationResult:
        return await self._save_followup("stop", value, context)

    async def update_followup_preferences(self, value: FollowupPreferencesUpdateInput, context: ToolExecutionContext) -> AssistantOperationResult:
        tool_name = "builtin.assistant.followups.preferences.update"

        async def action(connection, task_service, reminder_service, now):
            service = self._followup_service(connection, now, context.agent_id)
            preferences = FollowupContactPreferenceSnapshot(value.window_start, value.window_end, value.expected_version)
            saved = await service.update_preferences(preferences, expected_version=value.expected_version)
            return self._result("followups.preferences.update", data=FollowupPreferencesData(kind="followup_preferences", preferences=saved))

        return await self._execute_once(self._operation_key(context), tool_name, value, context, action)

    async def execute_web_followup(
        self,
        operation: FollowupWebOperation,
        request_id: str,
        payload: dict[str, JSONValue],
    ) -> AssistantOperationResult:
        """执行受信 Web 入口的单个跟进写操作，不构造 Runtime 工具上下文。"""
        if not request_id:
            raise AssistantConfigurationError("Web 跟进操作缺少请求标识")
        input_types = {
            FollowupWebOperation.SET: FollowupSetInput,
            FollowupWebOperation.FEEDBACK: FollowupFeedbackInput,
            FollowupWebOperation.STOP: FollowupStopInput,
            FollowupWebOperation.RETRY: FollowupRetryInput,
            FollowupWebOperation.PREFERENCES_UPDATE: FollowupPreferencesUpdateInput,
        }
        if operation is FollowupWebOperation.FEEDBACK and ("scheduled_time" in payload or "review_id" in payload):
            facts = {k: v for k, v in payload.items() if k not in ("review_id", "review_version")}
            if facts.get("scheduled_time") is not None:
                # 反馈的领域模型会立即转 UTC，须先核对用户提交的当地时刻。
                validate_planning_time(PlanningDeadline.model_validate(facts["scheduled_time"]).value, self._timezone)
            feedback = FollowupFeedbackInput.model_validate_json(json.dumps(facts, ensure_ascii=False))
            command = CalendarSubmission(intent=RequestFollowupIntent(action="followup", task_id=feedback.task_id,
                feedback=feedback), review_id=payload.get("review_id"), review_version=payload.get("review_version"))
            return await self.calendar.submit(command, CalendarCaller.web(request_id, feedback=True))
        value = input_types[operation].model_validate_json(json.dumps(payload, ensure_ascii=False))
        tool_name = {
            FollowupWebOperation.SET: "builtin.assistant.followups.set",
            FollowupWebOperation.FEEDBACK: "builtin.assistant.followups.feedback",
            FollowupWebOperation.STOP: "builtin.assistant.followups.stop",
            FollowupWebOperation.RETRY: "builtin.assistant.followups.retry",
            FollowupWebOperation.PREFERENCES_UPDATE: "builtin.assistant.followups.preferences.update",
        }[operation]
        operations: dict[FollowupWebOperation, AssistantOperationName] = {
            FollowupWebOperation.SET: "followups.set",
            FollowupWebOperation.FEEDBACK: "followups.feedback",
            FollowupWebOperation.STOP: "followups.stop",
            FollowupWebOperation.RETRY: "followups.retry",
            FollowupWebOperation.PREFERENCES_UPDATE: "followups.preferences.update",
        }
        error_operation = operations[operation]

        async def action(connection, task_service, reminder_service, now):
            service = self._followup_service(connection, now, ASSISTANT_AGENT_ID)
            source = FollowupSource(FollowupSourceKind.WEB_INPUT, now, session_id=None, request_id=request_id)
            if operation in (FollowupWebOperation.SET, FollowupWebOperation.FEEDBACK, FollowupWebOperation.STOP):
                changes = ()
                if operation is FollowupWebOperation.SET:
                    plain = value
                    detail = await service.set(plain, source, f"web-followup:{request_id}")
                elif operation is FollowupWebOperation.FEEDBACK:
                    plain = value
                    detail, changes = await service.record_feedback_with_changes(plain, source, f"web-followup:{request_id}")
                else:
                    plain = value
                    detail = await service.stop(plain, source, f"web-followup:{request_id}")
                return self._result(error_operation, data=FollowupDetailData(kind="followup_detail", detail=detail),
                                    changes=self._changes(changes))
            if operation is FollowupWebOperation.RETRY:
                check = await service.retry_latest(value.task_id, value.expected_task_version, value.expected_followup_version, now)
                return self._result("followups.retry", data=FollowupCheckData(kind="followup_check", check=check))
            preferences = FollowupContactPreferenceSnapshot(value.window_start, value.window_end, value.expected_version)
            saved = await service.update_preferences(preferences, expected_version=value.expected_version)
            return self._result("followups.preferences.update", data=FollowupPreferencesData(kind="followup_preferences", preferences=saved))

        return await self._execute_once(
            f"web-followup:{request_id}", tool_name, value, None, action,
            web_request_id=request_id, error_operation=error_operation,
        )

    def _current_input_ref(self, context: ToolExecutionContext) -> AssistantInputRef:
        message_id = context.input_message_id
        created_at = context.input_created_at
        if not message_id or not created_at:
            raise AssistantConfigurationError("助理运行上下文缺少服务端输入消息来源")
        try:
            value = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        except ValueError as error:
            raise AssistantConfigurationError("助理输入消息时间格式无效") from error
        if value.tzinfo is None or value.utcoffset() is None:
            raise AssistantConfigurationError("助理输入消息时间必须包含时区")
        return AssistantInputRef(run_id=context.agentrun_id, message_id=message_id, created_at=value.astimezone(UTC))

    async def _resolve_source_refs(
        self,
        context: ToolExecutionContext,
        source_refs: tuple[AssistantSourceRef | RequestSourceInput, ...],
    ) -> list[AssistantInputRef]:
        repository = self._run_repo()
        current = self._current_input_ref(context)
        requested = list(source_refs)
        if not any(ref.run_id == current.run_id and ref.message_id == current.message_id for ref in requested):
            requested.append(AssistantSourceRef(run_id=current.run_id, message_id=current.message_id))
        unique: dict[tuple[str, str], AssistantInputRef] = {}
        for ref in requested:
            key = (ref.run_id, ref.message_id)
            if key in unique:
                continue
            run: AgentRun | None = await repository.find_run(ref.run_id)
            if run is None or run.input_message_id != ref.message_id:
                raise AssistantRequestSourceError("来源必须是已保存的用户输入消息")
            messages = await repository.load_messages(run.scope, ref.run_id)
            message = next((item for item in messages if item.message_id == ref.message_id), None)
            if message is None or message.role is not MessageRole.USER or message.kind is not RunMessageKind.USER_INPUT:
                raise AssistantRequestSourceError("来源消息不是已保存的用户输入")
            if key == (current.run_id, current.message_id):
                created_at = current.created_at
            else:
                created_value = message.metadata.get("created_at")
                if not isinstance(created_value, str) or not created_value:
                    raise AssistantRequestSourceError("历史来源缺少用户输入消息时间")
                try:
                    created_at = datetime.fromisoformat(created_value.replace("Z", "+00:00"))
                except ValueError as error:
                    raise AssistantRequestSourceError("历史用户输入消息时间格式无效") from error
                if created_at.tzinfo is None or created_at.utcoffset() is None:
                    raise AssistantRequestSourceError("历史用户输入消息时间必须包含时区")
                created_at = created_at.astimezone(UTC)
            unique[key] = AssistantInputRef(run_id=ref.run_id, message_id=ref.message_id, created_at=created_at)
        return list(unique.values())

    @staticmethod
    def _validate_temporal_sources(payload: AssistantRequestPayload, refs: list[AssistantInputRef]) -> None:
        allowed = {(ref.run_id, ref.message_id) for ref in refs}
        for value in payload.temporal_values:
            if (value.source_ref.run_id, value.source_ref.message_id) not in allowed:
                raise AssistantRequestSourceError("时间解释必须关联已验证的用户输入来源")

    @staticmethod
    def _payload(
        intent_args: AssistantRequestIntent,
        *,
        selected_task_ids: list[str] | None = None,
    ) -> AssistantRequestPayload:
        return AssistantRequestPayload(
            intent_args=intent_args,
            missing_fields=[],
            candidate_task_ids=[],
            selected_task_ids=selected_task_ids or [],
            temporal_values=[],
            last_error=None,
        )

    async def save_request(self, input: RequestSaveInput, context: ToolExecutionContext) -> AssistantOperationResult:
        tool_name = "builtin.assistant.requests.save"

        async def action(connection, task_service, reminder_service, now):
            if input.payload.planning_stage is not None:
                raise InvalidPersonalTaskInput(
                    "规划草案不能通过 requests.save 创建或更新；请使用 plans.save，"
                    "并从 data.request.id 与 data.request.version 获取更新参数。"
                )
            self._assert_context(context)
            existing = None
            if input.id is not None:
                existing = await self._repository.get_request(ASSISTANT_ID, input.id, connection=connection)
                if existing is None:
                    raise AssistantRequestConflict(input.id)
                if existing.payload.calendar_review is not None:
                    raise AssistantRequestConflict("不能用普通草案覆盖日程待决，计划请用 plans.save 修订")
                if existing.payload.planning_stage is not None:
                    raise InvalidPersonalTaskInput(
                        "不能通过 requests.save 覆盖计划草案；请使用 plans.save，"
                        "并从 requests.get 的 data.request.id 与 data.request.version 获取更新参数。"
                    )
                if existing.version != input.expected_version or existing.status != "awaiting_input":
                    raise AssistantRequestConflict(input.id)
            source_inputs = tuple(input.source_refs)
            if existing is not None:
                source_inputs = tuple((*existing.source_refs, *source_inputs))
            refs = await self._resolve_source_refs(context, source_inputs)
            self._validate_temporal_sources(input.payload, refs)
            if existing is None:
                request = AssistantRequest(
                    id=str(uuid4()),
                    assistant_id=ASSISTANT_ID,
                    kind=input.kind,
                    summary=input.summary,
                    status="awaiting_input",
                    payload=input.payload,
                    source_refs=refs,
                    proposal=None,
                    proposal_hash=None,
                    proposal_run_id=None,
                    result_refs=[],
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                await self._repository.save_request(request, expected_version=None, connection=connection)
            else:
                request = AssistantRequest(
                    id=existing.id,
                    assistant_id=ASSISTANT_ID,
                    kind=input.kind,
                    summary=input.summary,
                    status="awaiting_input",
                    payload=input.payload,
                    source_refs=refs,
                    proposal=None,
                    proposal_hash=None,
                    proposal_run_id=None,
                    result_refs=existing.result_refs,
                    version=existing.version + 1,
                    created_at=existing.created_at,
                    updated_at=now,
                )
                await self._repository.save_request(request, expected_version=existing.version, connection=connection)
            return self._result("requests.save", data=RequestDetailData(kind="request_detail", request=request), request_id=request.id)

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def save_plan(self, input: PlanSaveInput, context: ToolExecutionContext) -> AssistantOperationResult:
        if input.stage == "proposed":
            return await save_group(self.calendar_tools, input, context)
        tool_name = "builtin.assistant.plans.save"

        async def action(connection, task_service, reminder_service, now):
            existing = None
            if input.request_id is not None:
                existing = await self._repository.get_request(ASSISTANT_ID, input.request_id, connection=connection)
                if existing is None:
                    raise AssistantRequestConflict(input.request_id)
                if existing.payload.calendar_review is not None:
                    raise AssistantRequestConflict("请在原日程草案上修订完整安排或明确放弃")
                if existing.payload.planning_stage is None:
                    raise InvalidPersonalTaskInput(
                        "该请求不是计划草案，不能由 plans.save 更新；请使用 requests.save。"
                    )
                if existing.status != "awaiting_input":
                    raise InvalidPersonalTaskInput(
                        "计划请求已不处于等待输入状态；请先 requests.get 检查最新状态，不要继续使用旧版本。"
                    )
                if existing.version != input.expected_version:
                    raise InvalidPersonalTaskInput(
                        "计划版本已变化；请先 requests.get 读取最新 data.request.id 与 data.request.version，"
                        "再分别填入 request_id 与 expected_version。"
                    )
            sources = tuple(existing.source_refs) if existing is not None else ()
            refs = await self._resolve_source_refs(context, sources)
            for event_id in input.event_ids:
                event = await task_service.get(event_id)
                if event.task.planning.kind is not PersonalTaskKind.EVENT:
                    raise InvalidPersonalTaskInput(f"关联事务不是事件：{event_id}")
            intent = RequestCreateIntent(
                action="create_task",
                plan_items=[item.model_dump(mode="json", exclude_unset=True) for item in input.items],
            )
            payload = AssistantRequestPayload(
                intent_args=intent,
                planning_stage=input.stage,
                missing_fields=input.missing_fields,
                candidate_task_ids=input.event_ids,
                selected_task_ids=input.event_ids,
                temporal_values=[],
                last_error=None,
            )
            request = AssistantRequest(
                id=existing.id if existing else str(uuid4()), assistant_id=ASSISTANT_ID,
                kind="create_task", summary=input.summary, status="awaiting_input", payload=payload,
                source_refs=refs, proposal=None, proposal_hash=None, proposal_run_id=None,
                result_refs=existing.result_refs if existing else [],
                version=existing.version + 1 if existing else 1,
                created_at=existing.created_at if existing else now, updated_at=now,
            )
            await self._repository.save_request(request, expected_version=existing.version if existing else None, connection=connection)
            return self._result("plans.save", data=RequestDetailData(kind="request_detail", request=request), request_id=request.id)

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def apply_plan(self, input: PlanApplyInput, context: ToolExecutionContext) -> AssistantOperationResult:
        return await apply_group(self.calendar_tools, input, context)

    async def abandon_request(self, input: RequestAbandonInput, context: ToolExecutionContext) -> AssistantOperationResult:
        tool_name = "builtin.assistant.requests.abandon"

        async def action(connection, task_service, reminder_service, now):
            request = await self._repository.get_request(ASSISTANT_ID, input.id, connection=connection)
            if request is None or request.version != input.expected_version or request.status not in ("awaiting_input", "awaiting_confirmation"):
                raise AssistantRequestConflict(input.id)
            if request.payload.calendar_review is not None:
                raise AssistantRequestConflict("请通过 calendar.resolve 放弃当前日程版本")
            if request.status == "awaiting_confirmation" and await self._has_active_apply(request):
                raise AssistantRequestConflict("先处理当前批量审批，再放弃请求")
            abandoned = AssistantRequest(
                id=request.id,
                assistant_id=request.assistant_id,
                kind=request.kind,
                summary=request.summary,
                status="abandoned",
                payload=request.payload,
                source_refs=request.source_refs,
                proposal=None,
                proposal_hash=None,
                proposal_run_id=None,
                result_refs=request.result_refs,
                version=request.version + 1,
                created_at=request.created_at,
                updated_at=now,
            )
            await self._repository.save_request(abandoned, expected_version=request.version, connection=connection)
            return self._result("requests.abandon", data=RequestDetailData(kind="request_detail", request=abandoned), request_id=abandoned.id)

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def _has_active_apply(self, request: AssistantRequest) -> bool:
        repository = self._run_repo()
        if request.proposal_run_id is None:
            return False
        run = await repository.find_run(request.proposal_run_id)
        if run is None or request.assistant_id != ASSISTANT_ID:
            raise AssistantRequestSourceError("批量提案来源运行不存在或归属无效")
        ledger: ToolCallLedger | None = await repository.load_tool_ledger(run.scope, request.proposal_run_id)
        if ledger is None:
            return False
        apply_record = next((
            record for record in ledger.calls
            if record.call.name == "builtin.assistant.batch.apply"
            and record.call.arguments.get("request_id") == request.id
            and record.call.arguments.get("expected_version") == request.version
            and record.call.arguments.get("proposal_hash") == request.proposal_hash
        ), None)
        if apply_record is None:
            return False
        if run.state.is_ended() and apply_record.state is ToolCallState.PENDING:
            return False
        return not apply_record.is_settled

    def _batch_command(self, item: BatchItem) -> AssistantBatchCommand:
        if isinstance(item, BatchUpdateItem):
            return TaskUpdateAction(
                action="update_task",
                task_id=item.task_id,
                expected_version=item.expected_version,
                patch=StoredTaskPatch.model_validate(item.patch.model_dump(mode="json", exclude_unset=True)),
            )
        if isinstance(item, BatchStatusItem):
            return TaskStatusAction(
                action="change_status",
                task_id=item.task_id,
                expected_version=item.expected_version,
                status=item.status,
            )
        if isinstance(item, BatchReminderUpdateItem):
            return ReminderUpdateAction(
                action="update_reminder",
                task_id=item.task_id,
                reminder_id=item.reminder_id,
                expected_task_version=item.expected_task_version,
                expected_version=item.expected_version,
                rule=item.rule,
            )
        if isinstance(item, BatchReminderStatusItem):
            return ReminderStatusAction(
                action="change_reminder_status",
                task_id=item.task_id,
                reminder_id=item.reminder_id,
                expected_task_version=item.expected_task_version,
                expected_version=item.expected_version,
                status=item.status,
            )
        raise TypeError(f"未知助理批量输入：{type(item).__name__}")

    @staticmethod
    def _reminder_at(task_id: str, reminders: tuple[Reminder, ...], reminder_id: str) -> Reminder:
        reminder = next((item for item in reminders if item.id == reminder_id and item.task_id == task_id), None)
        if reminder is None:
            raise ReminderNotFound(reminder_id)
        return reminder

    async def _prepare_item(
        self,
        item: BatchItem,
        task_service: PersonalTaskService,
    ) -> tuple[AssistantProposalItem, AssistantBatchCommand]:
        command = self._batch_command(item)
        if isinstance(item, (BatchUpdateItem, BatchStatusItem, BatchReminderUpdateItem, BatchReminderStatusItem)):
            task_view, reminders = await task_service.get_detail(item.task_id)
            task = task_view.task
            expected_task_version = (
                item.expected_task_version
                if isinstance(item, (BatchReminderUpdateItem, BatchReminderStatusItem))
                else item.expected_version
            )
            if task.version != expected_task_version:
                raise PersonalTaskVersionConflict(item.task_id)
            if isinstance(item, BatchUpdateItem):
                before_values = AssistantProposalValues(
                    title=task.title,
                    description=task.description,
                    deadline=self._deadline_text(task),
                    planning=self._planning_json(task.planning),
                    status=task.status.value,
                    version=task.version,
                )
                after = before_values.model_dump(mode="python", exclude_unset=True)
                for field in item.patch.model_fields_set:
                    value = getattr(item.patch, field)
                    if field in ("title", "description") and value is None:
                        raise InvalidPersonalTaskInput(f"{field} 不能设为 null")
                    after[field] = self._timestamp(value) if isinstance(value, datetime) else value.isoformat() if isinstance(value, date) else value
                after["version"] = task.version + 1
                return AssistantProposalItem(
                    target=self._task_ref(task_view),
                    before=before_values,
                    after=AssistantProposalValues.model_validate(after),
                    command=command,
                ), command
            if isinstance(item, BatchStatusItem):
                before = AssistantProposalValues(status=task.status.value, version=task.version)
                after = AssistantProposalValues(status=item.status, version=task.version + 1)
                return AssistantProposalItem(target=self._task_ref(task_view), before=before, after=after, command=command), command
            reminder = self._reminder_at(item.task_id, reminders, item.reminder_id)
            if reminder.version != item.expected_version:
                raise ReminderVersionConflict(item.reminder_id)
            target = self._reminder_ref(reminder)
            if isinstance(item, BatchReminderUpdateItem):
                before = AssistantProposalValues(status=reminder.status.value, version=reminder.version, reminder_rule=reminder.rule)
                after = AssistantProposalValues(status="active", version=reminder.version + 1, reminder_rule=item.rule)
            else:
                target_status = {"pause": "paused", "resume": "active", "cancel": "cancelled"}[item.status]
                before = AssistantProposalValues(status=reminder.status.value, version=reminder.version, reminder_rule=reminder.rule)
                after = AssistantProposalValues(status=target_status, version=reminder.version + 1, reminder_rule=reminder.rule)
            return AssistantProposalItem(target=target, before=before, after=after, command=command), command
        raise TypeError(f"未知助理批量输入：{type(item).__name__}")

    @staticmethod
    def _requires_calendar_batch(item: AssistantProposalItem) -> bool:
        if not isinstance(item.command, TaskUpdateAction):
            return False
        before = item.before.planning.to_domain()
        if not item.command.patch.planning:
            return False
        after = item.command.patch.planning.to_domain(before)
        if before.related_task_id != after.related_task_id:
            return True
        # 只释放时间可沿用普通批量。即使同时改为透明，移动或改变时长仍属于改期。
        return bool(after.start and (after.start != before.start or after.end_time != before.end_time
                                     or after.kind != before.kind or after.busy and after != before))

    async def prepare_batch(self, input: BatchPrepareInput, context: ToolExecutionContext) -> AssistantOperationResult:
        if input.mode == "calendar":
            return await save_group(self.calendar_tools, input, context)
        tool_name = "builtin.assistant.batch.prepare"

        async def action(connection, task_service, reminder_service, now):
            self._assert_context(context)
            task_ids = [item.task_id for item in input.items]
            if len(task_ids) != len(set(task_ids)):
                raise InvalidPersonalTaskInput("同一事务在一个批量提案中只能出现一次")
            request = await self._associated_request(connection, ASSISTANT_ID, input.request_id, input.expected_request_version)
            prepared = [await self._prepare_item(item, task_service) for item in input.items]
            if any(self._requires_calendar_batch(item) for item, _ in prepared):
                raise InvalidPersonalTaskInput("新增、移动占用或更改关联请使用 mode=calendar，整组尚未执行")
            proposal = AssistantProposal(summary=input.summary, items=[item for item, _ in prepared])
            proposal_hash = sha256(proposal.canonical_json().encode("utf-8")).hexdigest()
            commands = [command for _, command in prepared]
            payload = self._payload(
                RequestBatchIntent(action="batch", summary=input.summary, items=commands),
                selected_task_ids=task_ids,
            )
            source_refs = await self._resolve_source_refs(context, ())
            if request is None:
                saved = AssistantRequest(
                    id=str(uuid4()),
                    assistant_id=ASSISTANT_ID,
                    kind="batch",
                    summary=input.summary,
                    status="awaiting_confirmation",
                    payload=payload,
                    source_refs=source_refs,
                    proposal=proposal,
                    proposal_hash=proposal_hash,
                    proposal_run_id=context.agentrun_id,
                    result_refs=[],
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                await self._repository.save_request(saved, expected_version=None, connection=connection)
            else:
                refs = [ref for ref in request.source_refs]
                refs.extend(ref for ref in source_refs if (ref.run_id, ref.message_id) not in {(old.run_id, old.message_id) for old in refs})
                saved = AssistantRequest(
                    id=request.id,
                    assistant_id=ASSISTANT_ID,
                    kind="batch",
                    summary=input.summary,
                    status="awaiting_confirmation",
                    payload=payload,
                    source_refs=refs,
                    proposal=proposal,
                    proposal_hash=proposal_hash,
                    proposal_run_id=context.agentrun_id,
                    result_refs=request.result_refs,
                    version=request.version + 1,
                    created_at=request.created_at,
                    updated_at=now,
                )
                await self._repository.save_request(saved, expected_version=request.version, connection=connection)
            return self._result("batch.prepare", data=RequestDetailData(kind="request_detail", request=saved), request_id=saved.id)

        return await self._execute_once(self._operation_key(context), tool_name, input, context, action)

    async def _execute_batch_command(
        self,
        command: AssistantBatchCommand,
        task_service: PersonalTaskService,
        reminder_service: ReminderService,
    ) -> AssistantOperationResult:
        if isinstance(command, TaskUpdateAction):
            current = await task_service.get(command.task_id)
            fields = command.patch.model_fields_set
            title = current.task.title if "title" not in fields else command.patch.title
            description = current.task.description if "description" not in fields else command.patch.description
            if title is None or description is None:
                raise InvalidPersonalTaskInput("事务标题和描述不能设为 null")
            if "deadline" not in fields:
                deadline = current.task.deadline
            elif command.patch.deadline is None:
                deadline = None
            elif "T" in command.patch.deadline:
                try:
                    parsed_deadline = datetime.fromisoformat(command.patch.deadline.replace("Z", "+00:00"))
                except ValueError as error:
                    raise InvalidPersonalTaskInput("批量提案中的截止时刻格式无效") from error
                if parsed_deadline.tzinfo is None or parsed_deadline.utcoffset() is None:
                    raise InvalidPersonalTaskInput("批量提案中的截止时刻必须包含时区")
                deadline = self._deadline(parsed_deadline)
            else:
                try:
                    deadline = self._deadline(date.fromisoformat(command.patch.deadline))
                except ValueError as error:
                    raise InvalidPersonalTaskInput("批量提案中的截止日期格式无效") from error
            planning = current.task.planning
            if "planning" in fields:
                planning = self._planning_value(TaskPlanningInput.model_validate(command.patch.planning), current.task.planning)
            view = await task_service.update(command.task_id, title=title, description=description, deadline=deadline, expected_version=command.expected_version, planning=planning)
            _, reminders = await task_service.get_detail(command.task_id)
            return self._result("tasks.update", task_refs=[self._task_ref(view)], reminder_refs=[self._reminder_ref(item) for item in reminders], changes=self._changes(view.reminder_changes))
        if isinstance(command, TaskStatusAction):
            view = await task_service.change_status(command.task_id, status=PersonalTaskStatus(command.status), expected_version=command.expected_version)
            _, reminders = await task_service.get_detail(command.task_id)
            return self._result("tasks.status", task_refs=[self._task_ref(view)], reminder_refs=[self._reminder_ref(item) for item in reminders], changes=self._changes(view.reminder_changes))
        if isinstance(command, ReminderUpdateAction):
            reminder = await reminder_service.update(command.task_id, command.reminder_id, rule=command.rule.model_dump(mode="python", exclude_unset=True), expected_version=command.expected_version, expected_task_version=command.expected_task_version)
            task = await task_service.get(command.task_id)
            return self._result("reminders.update", task_refs=[self._task_ref(task)], reminder_refs=[self._reminder_ref(reminder)])
        if isinstance(command, ReminderStatusAction):
            reminder = await reminder_service.change_status(command.task_id, command.reminder_id, action=command.status, expected_version=command.expected_version, expected_task_version=command.expected_task_version)
            task = await task_service.get(command.task_id)
            return self._result("reminders.status", task_refs=[self._task_ref(task)], reminder_refs=[self._reminder_ref(reminder)])
        raise TypeError(f"未知助理批量命令：{type(command).__name__}")

    @staticmethod
    def _batch_item_result(index: int, result: AssistantOperationResult) -> AssistantBatchItemResult:
        return AssistantBatchItemResult(
            index=index,
            outcome="failed" if result.outcome == "failed" else "succeeded",
            task_refs=result.task_refs,
            reminder_refs=result.reminder_refs,
            error=result.error,
        )

    @staticmethod
    def _batch_child_key(request_id: str, proposal_hash: str, index: int) -> str:
        return f"batch:{request_id}:{proposal_hash}:{index}"

    @staticmethod
    def _batch_summary_key(request_id: str, proposal_hash: str) -> str:
        return f"batch-summary:{request_id}:{proposal_hash}"

    async def apply_batch(self, input: BatchApplyInput, context: ToolExecutionContext) -> AssistantOperationResult:
        saved = await self._repository.get_request(ASSISTANT_ID, input.request_id)
        if saved and saved.payload.calendar_review:
            return await apply_group(self.calendar_tools, input, context)
        tool_name = "builtin.assistant.batch.apply"
        operation_key = self._operation_key(context)
        arguments_hash = self._arguments_hash(tool_name, ASSISTANT_ID, input)

        async def check_replay(connection, task_service, reminder_service, now):
            existing = await self._repository.get_operation(operation_key, connection=connection)
            if existing is not None:
                if existing.arguments_hash != arguments_hash:
                    return self._error_result(tool_name, "key_conflict", "同一幂等键已用于不同参数")
                if (
                    existing.assistant_id != ASSISTANT_ID
                    or existing.run_id != context.agentrun_id
                    or existing.call_id != context.tool_call_id
                    or existing.tool_name != tool_name
                    or existing.request_id != input.request_id
                ):
                    return self._error_result(tool_name, "request_conflict", "操作回执不属于当前运行调用")
                return existing.result
            summary = await self._repository.get_operation(self._batch_summary_key(input.request_id, input.proposal_hash), connection=connection)
            if summary is not None:
                if summary.arguments_hash != arguments_hash:
                    return self._error_result(tool_name, "key_conflict", "同一批量提案的汇总参数不匹配")
                if summary.request_id != input.request_id or summary.tool_name != tool_name:
                    return self._error_result(tool_name, "request_conflict", "批量汇总回执不属于当前运行提案")
                await self._repository.insert_operation(
                    AssistantOperation(
                        operation_key=operation_key,
                        assistant_id=ASSISTANT_ID,
                        run_id=context.agentrun_id,
                        call_id=context.tool_call_id,
                        tool_name=tool_name,
                        arguments_hash=arguments_hash,
                        request_id=input.request_id,
                        result=summary.result,
                        created_at=now,
                    ),
                    connection=connection,
                )
                return summary.result
            return None

        replay = await self._in_transaction(check_replay)
        if replay is not None:
            return replay

        async def read_proposal(connection, task_service, reminder_service, now, *, denied: CalendarFailure | None = None):
            existing = await self._repository.get_operation(operation_key, connection=connection)
            if existing is not None:
                if existing.arguments_hash != arguments_hash:
                    return self._error_result(tool_name, "key_conflict", "同一幂等键已用于不同参数")
                if (
                    existing.assistant_id != ASSISTANT_ID
                    or existing.run_id != context.agentrun_id
                    or existing.call_id != context.tool_call_id
                    or existing.tool_name != tool_name
                    or existing.request_id != input.request_id
                ):
                    return self._error_result(tool_name, "request_conflict", "操作回执不属于当前运行调用")
                return existing.result
            summary = await self._repository.get_operation(
                self._batch_summary_key(input.request_id, input.proposal_hash),
                connection=connection,
            )
            if summary is not None:
                if summary.arguments_hash != arguments_hash:
                    return self._error_result(tool_name, "key_conflict", "同一批量提案的汇总参数不匹配")
                if summary.run_id != context.agentrun_id or summary.request_id != input.request_id or summary.tool_name != tool_name:
                    return self._error_result(tool_name, "request_conflict", "批量汇总回执不属于当前运行提案")
                await self._repository.insert_operation(
                    AssistantOperation(
                        operation_key=operation_key,
                        assistant_id=ASSISTANT_ID,
                        run_id=context.agentrun_id,
                        call_id=context.tool_call_id,
                        tool_name=tool_name,
                        arguments_hash=arguments_hash,
                        request_id=input.request_id,
                        result=summary.result,
                        created_at=now,
                    ),
                    connection=connection,
                )
                return summary.result
            request = await self._repository.get_request(ASSISTANT_ID, input.request_id, connection=connection)
            conflict = denied
            if (request is None or request.status != "awaiting_confirmation" or request.version != input.expected_version
                    or request.proposal_hash != input.proposal_hash or request.proposal is None):
                conflict = AssistantRequestConflict(input.request_id)
            elif any(self._requires_calendar_batch(item) for item in request.proposal.items):
                # v11 的普通提案可能含移动占用。首项未执行时整组拦住，已有子回执则按原键续办并逐项复查。
                first = await self._repository.get_operation(self._batch_child_key(request.id, input.proposal_hash, 0),
                                                             connection=connection)
                if first is None:
                    conflict = AssistantRequestConflict("旧提案含新增或移动占用，请用 mode=calendar 重新准备")
            if conflict is not None:
                failure = self._domain_error_result(tool_name, conflict)
                await self._repository.insert_operation(
                    AssistantOperation(
                        operation_key=operation_key,
                        assistant_id=ASSISTANT_ID,
                        run_id=context.agentrun_id,
                        call_id=context.tool_call_id,
                        tool_name=tool_name,
                        arguments_hash=arguments_hash,
                        request_id=input.request_id,
                        result=failure,
                        created_at=now,
                    ),
                    connection=connection,
                )
                return failure
            return request

        request_or_failure = await self._in_transaction(read_proposal)
        if isinstance(request_or_failure, AssistantOperationResult):
            return request_or_failure
        request = request_or_failure
        # 运行时的每个未执行子动作均须独立核权，提醒引用本身没有事务的时间字段。
        # 旧内部调用没有执行器，只允许沿用不涉及提醒或日程的普通事务提案。
        if self.calendar_tools.executor is not None or context.scope is not None or any(
                not isinstance(item.target, AssistantTaskRef) or item.target.planning.event_time
                or item.target.planning.scheduled_time for item in request.proposal.items):
            try:
                await require_release_batch(self, context, request)
                pending = []
                for index, item in enumerate(request.proposal.items):
                    key = self._batch_child_key(request.id, input.proposal_hash, index)
                    if await self._repository.get_operation(key) is not None:
                        continue
                    command = item.command
                    args = command.model_dump(mode="json", exclude_unset=True, exclude={"action", "priority"})
                    if isinstance(command, ReminderStatusAction):
                        args["action"] = args.pop("status")
                    pending.append((self._batch_item_tool_name(command), args))
                await preflight_calls(self.calendar_tools.executor, context, pending)
            except CalendarFailure as error:
                # 核权期间已释放写锁。重新核对原调用及提案，再按原键记录失败，不创建批量成功汇总。
                return await self._in_transaction(partial(read_proposal, denied=error))
        child_results: list[AssistantBatchItemResult] = []
        final_result: AssistantOperationResult | None = None

        for index, proposal_item in enumerate(request.proposal.items):
            command = proposal_item.command
            child_key = self._batch_child_key(request.id, input.proposal_hash, index)
            child_arguments = {"request_id": request.id, "proposal_hash": input.proposal_hash, "index": index, "command": command.model_dump(mode="python", exclude_unset=True)}
            child_hash_value = json.dumps(
                {"tool_name": tool_name, "assistant_id": ASSISTANT_ID, "arguments": child_arguments},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                default=self._json_default,
            )
            child_hash = sha256(child_hash_value.encode("utf-8")).hexdigest()
            is_final = index == len(request.proposal.items) - 1

            async def apply_item(connection, task_service, reminder_service, now, *, item_index=index, item_command=command, key=child_key, hash_value=child_hash, finalize=is_final):
                previous = await self._repository.get_operation(key, connection=connection)
                if previous is not None:
                    if previous.arguments_hash != hash_value:
                        raise AssistantRequestConflict(key)
                    item_result = previous.result
                else:
                    current_request = await self._repository.get_request(ASSISTANT_ID, request.id, connection=connection)
                    if current_request is None or current_request.status != "awaiting_confirmation" or current_request.version != input.expected_version or current_request.proposal_hash != input.proposal_hash:
                        raise AssistantRequestConflict(request.id)
                    await asyncio.to_thread(connection.execute, "SAVEPOINT effect")
                    try:
                        item_result = await self._execute_batch_command(item_command, task_service, reminder_service)
                    except _DOMAIN_ERRORS as error:
                        await asyncio.to_thread(connection.execute, "ROLLBACK TO effect")
                        await asyncio.to_thread(connection.execute, "RELEASE effect")
                        item_result = self._domain_error_result(self._batch_item_tool_name(item_command), error)
                    else:
                        await asyncio.to_thread(connection.execute, "RELEASE effect")
                    child_record = AssistantOperation(
                        operation_key=key,
                        assistant_id=ASSISTANT_ID,
                        run_id=context.agentrun_id,
                        call_id=f"{context.tool_call_id}:{item_index}",
                        tool_name=self._batch_item_tool_name(item_command),
                        arguments_hash=hash_value,
                        request_id=request.id,
                        result=item_result,
                        created_at=now,
                    )
                    await self._repository.insert_operation(child_record, connection=connection)
                if not finalize:
                    return None

                all_results: list[AssistantOperationResult] = []
                for result_index in range(len(request.proposal.items)):
                    record = await self._repository.get_operation(self._batch_child_key(request.id, input.proposal_hash, result_index), connection=connection)
                    if record is None:
                        raise AssistantStorageError("批量汇总缺少已提交子项回执")
                    all_results.append(record.result)
                results = [self._batch_item_result(result_index, result) for result_index, result in enumerate(all_results)]
                all_succeeded = all(item.outcome == "succeeded" for item in results)
                refs = list(dict.fromkeys(
                    [ref.id for result in all_results for ref in (*result.task_refs, *result.reminder_refs)]
                ))
                updated = AssistantRequest(
                    id=request.id,
                    assistant_id=request.assistant_id,
                    kind=request.kind,
                    summary=request.summary,
                    status="resolved" if all_succeeded else "awaiting_input",
                    payload=request.payload.model_copy(update={"last_error": None if all_succeeded else "批量操作有失败项，请检查结果并重新准备提案"}),
                    source_refs=request.source_refs,
                    proposal=request.proposal if all_succeeded else None,
                    proposal_hash=request.proposal_hash if all_succeeded else None,
                    proposal_run_id=request.proposal_run_id if all_succeeded else None,
                    result_refs=list(dict.fromkeys((*request.result_refs, *refs))),
                    version=request.version + 1,
                    created_at=request.created_at,
                    updated_at=now,
                )
                await self._repository.save_request(updated, expected_version=request.version, connection=connection)
                summary_result = self._result(
                    "batch.apply",
                    outcome="succeeded" if all_succeeded else "partial",
                    request_id=request.id,
                    items=results,
                )
                summary_record = AssistantOperation(
                    operation_key=self._batch_summary_key(request.id, input.proposal_hash),
                    assistant_id=ASSISTANT_ID,
                    run_id=context.agentrun_id,
                    call_id=context.tool_call_id,
                    tool_name=tool_name,
                    arguments_hash=arguments_hash,
                    request_id=request.id,
                    result=summary_result,
                    created_at=now,
                )
                await self._repository.insert_operation(summary_record, connection=connection)
                await self._repository.insert_operation(
                    AssistantOperation(
                        operation_key=operation_key,
                        assistant_id=ASSISTANT_ID,
                        run_id=context.agentrun_id,
                        call_id=context.tool_call_id,
                        tool_name=tool_name,
                        arguments_hash=arguments_hash,
                        request_id=request.id,
                        result=summary_result,
                        created_at=now,
                    ),
                    connection=connection,
                )
                return summary_result

            final_result = await self._in_transaction(apply_item)
            if final_result is not None:
                return final_result
        raise AssistantStorageError("批量执行结束时没有汇总回执")

    @staticmethod
    def _batch_item_tool_name(command: AssistantBatchCommand) -> str:
        if isinstance(command, TaskUpdateAction):
            return "builtin.assistant.tasks.update"
        if isinstance(command, TaskStatusAction):
            return "builtin.assistant.tasks.status"
        if isinstance(command, ReminderUpdateAction):
            return "builtin.assistant.reminders.update"
        if isinstance(command, ReminderStatusAction):
            return "builtin.assistant.reminders.status"
        raise TypeError(f"未知助理批量命令：{type(command).__name__}")

    async def reconcile_controls(self, assistant_id: str, *, run_id: str | None = None) -> None:
        if assistant_id != ASSISTANT_ID:
            raise AssistantConfigurationError("请求状态同步只能针对个人助理归属")
        repository = self._run_repo()
        offset = 0
        pending: list[AssistantRequest] = []
        while True:
            requests, total = await self._repository.list_requests(
                assistant_id,
                keyword="",
                offset=offset,
                limit=50,
                statuses=("awaiting_confirmation", "awaiting_input"),
            )
            pending.extend(requests)
            offset += len(requests)
            if offset >= total or not requests:
                break
        await reconcile_calendar(self, pending, run_id=run_id)
        for request in pending:
            if request.payload.calendar_review is None:
                await self._reconcile_request(request, repository)

    async def _reconcile_request(self, request: AssistantRequest, repository: RunRepository) -> None:
        if request.status != "awaiting_confirmation" or request.proposal_run_id is None or request.proposal_hash is None:
            return
        run = await repository.find_run(request.proposal_run_id)
        if run is None:
            raise AssistantStorageError("批量提案来源运行不存在")
        if request.assistant_id != ASSISTANT_ID:
            raise AssistantRequestSourceError("批量提案来源运行归属无效")

        async def reconcile(connection, task_service, reminder_service, now):
            summary_key = self._batch_summary_key(request.id, request.proposal_hash)
            summary = await self._repository.get_operation(summary_key, connection=connection)
            if summary is not None:
                target_status = "resolved" if summary.result.outcome == "succeeded" else "awaiting_input"
                await self._save_reconciled_request(connection, request, target_status, summary.result, now)
                return

            if not run.state.is_ended():
                return
            ledger: ToolCallLedger | None = await repository.load_tool_ledger(run.scope, request.proposal_run_id)
            apply_record: ToolCallRecord | None = None
            if ledger is not None:
                apply_record = next((
                    record for record in ledger.calls
                    if record.call.name == "builtin.assistant.batch.apply"
                    and record.call.arguments.get("request_id") == request.id
                    and record.call.arguments.get("expected_version") == request.version
                    and record.call.arguments.get("proposal_hash") == request.proposal_hash
                ), None)
            if apply_record is None or apply_record.approval_decision is not False:
                return

            results: list[AssistantOperationResult] = []
            if request.proposal is not None:
                for index in range(len(request.proposal.items)):
                    child = await self._repository.get_operation(self._batch_child_key(request.id, request.proposal_hash, index), connection=connection)
                    if child is not None:
                        results.append(child.result)
            partial_refs = [
                ref.id
                for result in results
                for ref in (*result.task_refs, *result.reminder_refs)
            ]
            reason = "批量审批被拒绝"
            projection = self._result("batch.apply", outcome="partial", request_id=request.id, items=[self._batch_item_result(i, result) for i, result in enumerate(results)])
            await self._save_reconciled_request(connection, request, "awaiting_input", projection, now, partial_refs, reason)

        await self._in_transaction(reconcile)

    async def _save_reconciled_request(
        self,
        connection,
        request: AssistantRequest,
        status: str,
        result: AssistantOperationResult,
        now: datetime,
        result_refs: list[str] | None = None,
        reason: str | None = None,
    ) -> None:
        resolved = status == "resolved"
        refs = result_refs if result_refs is not None else [ref.id for ref in (*result.task_refs, *result.reminder_refs)]
        payload = request.payload if resolved else request.payload.model_copy(update={"last_error": reason or "批量提案已结束，请重新确认操作"})
        updated = AssistantRequest(
            id=request.id,
            assistant_id=request.assistant_id,
            kind=request.kind,
            summary=request.summary,
            status=status,
            payload=payload,
            source_refs=request.source_refs,
            proposal=request.proposal if resolved else None,
            proposal_hash=request.proposal_hash if resolved else None,
            proposal_run_id=request.proposal_run_id if resolved else None,
            result_refs=list(dict.fromkeys((*request.result_refs, *refs))),
            version=request.version + 1,
            created_at=request.created_at,
            updated_at=now,
        )
        try:
            await self._repository.save_request(updated, expected_version=request.version, connection=connection)
        except AssistantRequestConflict:
            latest = await self._repository.get_request(request.assistant_id, request.id, connection=connection)
            if latest is None or latest.version != request.version:
                return
            raise

    async def get_run_results(self, assistant_id: str, run_id: str) -> AssistantRunResults:
        if assistant_id != ASSISTANT_ID:
            raise AssistantRequestSourceError("运行结果只允许从个人助理归属读取")
        repository = self._run_repo()
        run = await repository.find_run(run_id)
        if run is None:
            raise AssistantRequestSourceError("助理运行不存在")
        result_sets, operations = await self._repository.list_run_results(assistant_id, run_id, visible=self._visibility(ASSISTANT_AGENT_ID))
        return AssistantRunResults(run_id=run_id, result_sets=result_sets, operations=operations)

    async def is_current_batch_proposal(self, run_id: str, request_id: str) -> bool:
        """只读判断本轮能否展示批量入口。读卡和提交仍在事务内核对全部目标。"""
        request = await self._repository.get_request(ASSISTANT_ID, request_id)
        return bool(request and request.status == "awaiting_confirmation" and request.proposal_run_id == run_id)

    async def get_proposal(
        self,
        assistant_id: str,
        request_id: str,
        version: int,
        proposal_hash: str,
        *,
        pending_run_id: str | None = None,
    ) -> AssistantProposalPreview:
        if assistant_id != ASSISTANT_ID:
            raise AssistantRequestSourceError("批量提案只允许从个人助理归属读取")

        async def load(connection: sqlite3.Connection | None = None) -> AssistantRequest:
            request = await self._repository.get_request(assistant_id, request_id, connection=connection)
            if request is None:
                raise AssistantRequestNotFound(request_id)
            if (request.version != version or request.proposal_hash != proposal_hash
                    or request.proposal is None or request.proposal_run_id is None):
                raise AssistantRequestConflict(request_id)
            return request

        async def require_source(run_id: str) -> None:
            if await self._run_repo().find_run(run_id) is None:
                raise AssistantRequestSourceError("批量提案来源运行不存在")

        # 历史回查允许已结算的提案。待批卡在同一短事务内核对原提案与所有目标，
        # 防止读第二项期间另一端先改掉第一项。运行仓储查询不占用业务库写锁。
        async def pending(connection, tasks, reminder_service, now):
            request = await load(connection)
            if (request.kind != "batch" or request.status != "awaiting_confirmation"
                    or request.proposal_run_id != pending_run_id
                    or sha256(request.proposal.canonical_json().encode("utf-8")).hexdigest() != proposal_hash):
                raise AssistantRequestConflict(request_id)
            for item in request.proposal.items:
                target = item.target
                if isinstance(target, AssistantReminderRef):
                    view, reminders = await tasks.get_detail(target.task_id)
                    matches = (isinstance(item.command, (ReminderUpdateAction, ReminderStatusAction))
                               and view.task.version == item.command.expected_task_version
                               and any(reminder.id == target.id and reminder.version == target.version
                                       for reminder in reminders))
                else:
                    matches = (await tasks.get(target.id)).task.version == target.version
                if not matches:
                    raise AssistantRequestConflict(request_id)
            return request

        if pending_run_id is None:
            request = await load()
            await require_source(request.proposal_run_id)
        else:
            await require_source(pending_run_id)
            request = await self._in_transaction(pending)
        return AssistantProposalPreview(request_id=request.id, version=request.version, hash=proposal_hash, items=request.proposal.items)
