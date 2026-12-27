"""注册固定的助理业务工具并适配现有 ToolHandler 接口。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Awaitable, Callable, Generic, TypeVar

from pydantic import BaseModel

from ..common.tool_replay import ToolExecutionEvidence, ToolReplayPolicy, ToolSideEffect
from ..personal_tasks.repository import PersonalTaskStorageError
from ..assistant.models import AssistantError, AssistantOperationResult
from ..assistant.schemas import (
    BatchApplyInput,
    BatchPrepareInput,
    ReminderCreateInput,
    ReminderStatusInput,
    ReminderUpdateInput,
    RequestAbandonInput,
    RequestGetInput,
    RequestListInput,
    RequestSaveInput,
    ResultSetGetInput,
    TaskCreateInput,
    TaskGetInput,
    TaskQueryInput,
    TaskStatusInput,
    TaskUpdateInput,
    PlanSaveInput,
    PlanApplyInput,
    FollowupFeedbackToolInput,
    FollowupGetInput,
    FollowupPreferencesGetInput,
    FollowupPreferencesUpdateInput,
    FollowupSetToolInput,
    FollowupStopToolInput,
)
from ..assistant.calendar_inputs import (
    CalendarCheckInput, CalendarFreebusyInput, CalendarPreferencesGet, CalendarPreferencesUpdate,
    CalendarReceiptInput, CalendarResolveInput,
)
from ..personal_tasks.calendar_models import CalendarQuery
from ..assistant.service import (
    ASSISTANT_ID,
    ASSISTANT_TOOL_OPERATIONS,
    AssistantConfigurationError,
    AssistantRequestSourceError,
    AssistantService,
)
from .base import (
    ToolDefinition,
    ToolErrorCode,
    ToolErrorType,
    ToolExecutionContext,
    ToolResult,
    ToolSource,
)
from .decorator import ToolPolicy
from .handler import ToolHandler
from .registry import ToolRegistry
from .schema import ToolValidationError, to_json_schema, validate_args
from ..assistant.sqlite_repository import AssistantRequestConflict


InputT = TypeVar("InputT", bound=BaseModel)
AssistantCall = Callable[[InputT, ToolExecutionContext], Awaitable[AssistantOperationResult]]


class AssistantToolHandler(ToolHandler, Generic[InputT]):
    """把一个严格入参模型和固定 AssistantService 方法接入工具执行器。"""

    def __init__(
        self,
        *,
        service: AssistantService,
        name: str,
        description: str,
        args_model: type[InputT],
        policy: ToolPolicy,
        call: AssistantCall[InputT],
        replay_policy: ToolReplayPolicy = ToolReplayPolicy.KEYED_IDEMPOTENT,
        side_effect: ToolSideEffect = ToolSideEffect.PRESENT,
    ) -> None:
        self._name = name
        self._description = description
        self._args_model = args_model
        self._policy = policy
        self._call = call
        self._replay_policy = replay_policy
        self._side_effect = side_effect
        self._database_path = str(Path(service._db_path).expanduser().resolve())

    @property
    def args_model(self) -> type[InputT]:
        return self._args_model

    def definition(self) -> ToolDefinition:
        operation = ASSISTANT_TOOL_OPERATIONS[self._name]
        return ToolDefinition(
            name=self._name,
            description=self._description,
            parameters=to_json_schema(self._args_model),
            source=ToolSource.BUILTIN,
            needs_approval=False,
            metadata={
                "assistant_operation": operation,
                "assistant_database_path": self._database_path,
                "assistant_id": ASSISTANT_ID,
            },
            policy_profile=self._policy.value,
            replay_policy=self._replay_policy,
            replay_contract_version="assistant-v1",
            side_effect=self._side_effect,
            recovery_max_retries=1 if self._replay_policy is ToolReplayPolicy.KEYED_IDEMPOTENT else 0,
        )

    async def execute(
        self,
        arguments: Any,
        context: ToolExecutionContext | None = None,
    ) -> ToolResult:
        if context is None:
            return self._failure(
                "configuration_error",
                "助理工具必须由可信 Runtime 上下文调用",
                ToolErrorCode.CONFIGURATION_ERROR,
                ToolErrorType.CONFIGURATION,
            )
        try:
            if isinstance(arguments, self._args_model):
                validated = arguments
            else:
                validated = validate_args(self._args_model, arguments)
        except ToolValidationError as error:
            return self._failure(
                "invalid_arguments",
                str(error),
                ToolErrorCode.INVALID_ARGUMENTS,
                ToolErrorType.VALIDATION,
            )

        try:
            result = await self._call(validated, context)
        except AssistantConfigurationError as error:
            return self._failure(
                "configuration_error",
                str(error),
                ToolErrorCode.CONFIGURATION_ERROR,
                ToolErrorType.CONFIGURATION,
            )
        except AssistantRequestSourceError as error:
            return self._failure(
                "invalid_arguments",
                str(error),
                ToolErrorCode.INVALID_ARGUMENTS,
                ToolErrorType.VALIDATION,
            )
        except AssistantRequestConflict as error:
            return self._failure(
                "request_conflict",
                str(error),
                ToolErrorCode.EXECUTION_ERROR,
                ToolErrorType.EXECUTION,
            )
        except PersonalTaskStorageError as error:
            return self._failure(
                "execution_error",
                str(error),
                ToolErrorCode.EXECUTION_ERROR,
                ToolErrorType.EXECUTION,
                evidence=ToolExecutionEvidence.UNKNOWN,
            )

        output = _result_json(result)
        if result.outcome == "failed":
            error = result.error
            code = error.code if error is not None else "execution_error"
            tool_code, error_type = _tool_error(code)
            return ToolResult(
                output=output,
                is_error=True,
                error_code=tool_code.value,
                error_type=error_type.value,
                execution_evidence=ToolExecutionEvidence.RETURNED,
            )
        return ToolResult(output=output, execution_evidence=ToolExecutionEvidence.RETURNED)

    def _failure(
        self,
        code: str,
        message: str,
        tool_code: ToolErrorCode,
        error_type: ToolErrorType,
        *,
        evidence: ToolExecutionEvidence = ToolExecutionEvidence.NOT_STARTED,
    ) -> ToolResult:
        result = AssistantOperationResult(
            operation=ASSISTANT_TOOL_OPERATIONS[self._name],
            outcome="failed",
            error=AssistantError(code=code, message=message),
        )
        return ToolResult(
            output=_result_json(result),
            is_error=True,
            error_code=tool_code.value,
            error_type=error_type.value,
            execution_evidence=evidence,
        )


def _result_json(result: AssistantOperationResult) -> str:
    public = result.model_dump(mode="json", exclude={"calendar_guards", "web_task"})
    return json.dumps(public, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _tool_error(code: str) -> tuple[ToolErrorCode, ToolErrorType]:
    if code in {"invalid_arguments", "invalid_time"}:
        return ToolErrorCode.INVALID_ARGUMENTS, ToolErrorType.VALIDATION
    if code == "not_found":
        return ToolErrorCode.EXECUTION_ERROR, ToolErrorType.NOT_FOUND
    return ToolErrorCode.EXECUTION_ERROR, ToolErrorType.EXECUTION


def register_assistant_tools(registry: ToolRegistry, service: AssistantService) -> None:
    """把固定助理工具注册到现有 Registry。"""
    read = ToolPolicy.ASSISTANT_READ
    write = ToolPolicy.ASSISTANT_WRITE

    def register[RegisteredInput: BaseModel](
        name: str,
        description: str,
        args_model: type[RegisteredInput],
        policy: ToolPolicy,
        call: AssistantCall[RegisteredInput],
        *,
        replay_policy: ToolReplayPolicy = ToolReplayPolicy.KEYED_IDEMPOTENT,
        side_effect: ToolSideEffect = ToolSideEffect.PRESENT,
    ) -> None:
        handler = AssistantToolHandler(
            service=service,
            name=name,
            description=description,
            args_model=args_model,
            policy=policy,
            call=call,
            replay_policy=replay_policy,
            side_effect=side_effect,
        )
        registry.register(handler)

    safe_retry = ToolReplayPolicy.SAFE_RETRY
    no_effect = ToolSideEffect.NONE
    calendar = service.calendar_tools
    register("builtin.assistant.calendar.query", "读取本地日程、日期待补、截止和覆盖范围，按半开区间查询，单窗最多 31 当地日。", CalendarQuery, read, calendar.read)
    register("builtin.assistant.calendar.freebusy", "查空闲、完整空档和连续候选。可给时长、期限、绝对窗口与偏好。指定事项用 subject 引用用户原文。未核对的来源不能当空闲。", CalendarFreebusyInput, read, calendar.read)
    register("builtin.assistant.calendar.check", "只读试排并检查 1–20 项变更、冲突和影响，不授予执行权。", CalendarCheckInput, read, calendar.read)
    register("builtin.assistant.calendar.preferences.get", "读取当前可排窗口与版本，独立于联系时间。", CalendarPreferencesGet, read, calendar.read)
    register("builtin.assistant.calendar.preferences.set", "用户明确要求长期调整时，按读取版本替换完整周窗口。跨夜按日拆分，空数组清空。", CalendarPreferencesUpdate, write, calendar.preferences)
    register("builtin.assistant.calendar.resolve", "依据已展示的原待决编号和版本接受变更、保留重叠、接受风险或放弃。须本人后续明确选择，改选走原入口。", CalendarResolveInput, write, calendar.resolve)
    register("builtin.assistant.calendar.receipt", "按成功回执 ID 查看前后时间和可撤销性，省略 ID 查近期日程回执。", CalendarReceiptInput, read, calendar.read)
    register("builtin.assistant.tasks.query", "查询事务、待办和日程的有序列表，含已结束项时设 filter=all。列表不含提醒，核实提醒须用 tasks.get 读取事务详情。", TaskQueryInput, read, service.query_tasks)
    register("builtin.assistant.tasks.get", "按事务 ID 读取事务详情，含当前版本、完整安排和全部提醒。", TaskGetInput, read, service.get_task)
    register("builtin.assistant.tasks.create", "创建待办任务或事件。排期须引用本轮 source_quote。事件用 event_time，任务用 scheduled_time，结束用 end_time。仅日期不虚构时长。可按 constraints.duration_minutes 在窗口内择时。提醒与跟进须用户明确要求。", TaskCreateInput, write, service.create_task)
    register("builtin.assistant.tasks.update", "按当前版本改原事务。排期用 source_quote，未修改时长则省略结束。助理重新选时用 mode=preview，已发生的对方改期用 change_origin=reported。改选带 review_id 和 review_version。撤销带 undo_of 且仅恢复原安排。", TaskUpdateInput, write, service.update_task)
    register("builtin.assistant.tasks.status", "完成或取消事务，不清除时间。若还要移除安排，先更新安排，再用新版本改状态。", TaskStatusInput, write, service.change_task_status)
    register("builtin.assistant.reminders.create", "为个人事务创建提醒。", ReminderCreateInput, write, service.create_reminder)
    register("builtin.assistant.reminders.update", "修改提醒时间或重复规则。", ReminderUpdateInput, write, service.update_reminder)
    register("builtin.assistant.reminders.status", "暂停、恢复或取消指定提醒。", ReminderStatusInput, write, service.change_reminder_status)
    register("builtin.assistant.requests.list", "分页读取个人助理的未结请求。", RequestListInput, read, service.list_requests, replay_policy=safe_retry, side_effect=no_effect)
    register("builtin.assistant.requests.get", "读取指定助理请求及来源。", RequestGetInput, read, service.get_request, replay_policy=safe_retry, side_effect=no_effect)
    register("builtin.assistant.requests.save", "保存或更新待澄清的业务请求。跟进用 followup，规划另存计划草案。无已解析时间时 payload.temporal_values 填 []，source_refs 填 [] 由系统关联本轮输入。", RequestSaveInput, write, service.save_request)
    register("builtin.assistant.requests.abandon", "放弃等待处理的请求草案。", RequestAbandonInput, write, service.abandon_request)
    register("builtin.assistant.results.get", "读取已保存的有序查询结果快照。", ResultSetGetInput, read, service.get_result_set, replay_policy=safe_retry, side_effect=no_effect)
    register("builtin.assistant.batch.prepare", "保存批量修改提案，返回执行所需的请求编号、版本和提案摘要值。", BatchPrepareInput, write, service.prepare_batch)
    register("builtin.assistant.batch.apply", "执行当前批量提案。使用准备结果的 request_id、data.request.version 和 data.request.proposal_hash。", BatchApplyInput, write, service.apply_batch)
    register("builtin.assistant.plans.save", "保存或更新计划草案，不创建正式待办或提醒。event_ids 放已登记事件，items 只放准备任务。完整草案用 proposed，有关联事件时每项的 related_task_id 须指向其中一个事件。", PlanSaveInput, write, service.save_plan)
    register("builtin.assistant.plans.apply", "用户接受当前完整计划后将草案转为正式任务。用草案回执或请求详情中的 data.request.id 和 data.request.version。", PlanApplyInput, write, service.apply_plan)
    register("builtin.assistant.followups.get", "查询事务的跟进约定、进展、联系记录、失败状态和当前版本。", FollowupGetInput, read, service.get_followup, replay_policy=safe_retry, side_effect=no_effect)
    register("builtin.assistant.followups.set", "依据本轮用户原话设置或调整主动跟进，使版本取跟进详情。", FollowupSetToolInput, write, service.set_followup)
    register("builtin.assistant.followups.feedback", "记录事务跟进反馈，包括用户报告的进展或结果。source_quote 逐字截取本轮用户原话，保留原标点，不引用通知正文。用户未另指对象时优先匹配所回复的事务询问，多个候选须能确定对象或明确指向全部。版本取跟进详情。", FollowupFeedbackToolInput, write, service.record_followup_feedback)
    register("builtin.assistant.followups.stop", "停止主动跟进但保留普通提醒；使用最新事务与跟进版本。", FollowupStopToolInput, write, service.stop_followup)
    register("builtin.assistant.followups.preferences.get", "读取主动跟进的联系时间窗口。", FollowupPreferencesGetInput, read, service.get_followup_preferences, replay_policy=safe_retry, side_effect=no_effect)
    register("builtin.assistant.followups.preferences.update", "更新主动跟进联系窗口；必须使用 preferences.get 返回的版本。", FollowupPreferencesUpdateInput, write, service.update_followup_preferences)
