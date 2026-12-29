"""把后台任务业务服务注册为工作台与助理工具。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, is_dataclass
from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from ..background.models import BackgroundConflict, BackgroundInvalidTransition, BackgroundNotFound, JobLifecycle, SourceEntry, SourceRef, JobQuery, JobReceipt, JobDetail, JobPage, CancelExecutionReceipt, ControlReceipt, ExecutionPage, ExecutionDetail
from ..background.work_links import BackgroundAccessDenied
from ..background.schemas import LinkExecutionInput, CreateJobInput, UpdateJobInput, JobListInput, JobIdInput, VersionedJobInput, ExecutionIdInput, ExecutionListInput
from ..background.service import BackgroundService
from ..background.handoff import HandoffInput
from ..personal_tasks.repository import PersonalTaskStorageError
from ..runtime.domain.scope import RunScopeKind
from ..common.tool_replay import ToolExecutionEvidence, ToolReplayPolicy, ToolSideEffect
from .base import ToolDefinition, ToolErrorCode, ToolErrorType, ToolExecutionContext, ToolResult, ToolSource
from .decorator import ToolPolicy
from .handler import ToolHandler
from .registry import ToolRegistry
from .schema import ToolValidationError, to_json_schema, validate_args


def _json_value(value: Any):
    if is_dataclass(value):
        return {key: _json_value(item) for key, item in asdict(value).items()}
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    return value


class _BackgroundToolHandler(ToolHandler):
    def __init__(self, service: BackgroundService, name: str, description: str, args_model: type[BaseModel], policy: ToolPolicy, operation: str, *, writes: bool):
        self._service = service
        self._name = name
        self._description = description
        self._args_model = args_model
        self._policy = policy
        self._operation = operation
        self._writes = writes

    @property
    def args_model(self):
        return self._args_model

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self._name, description=self._description,
            parameters=to_json_schema(self._args_model), source=ToolSource.BUILTIN,
            policy_profile=self._policy.value,
            replay_policy=ToolReplayPolicy.KEYED_IDEMPOTENT if self._writes else ToolReplayPolicy.SAFE_RETRY,
            replay_contract_version="background-v1",
            side_effect=ToolSideEffect.PRESENT if self._writes else ToolSideEffect.NONE,
            recovery_max_retries=1 if self._writes else 0,
        )

    async def execute(self, arguments: dict[str, Any], context: ToolExecutionContext | None = None) -> ToolResult:
        evidence = ToolExecutionEvidence.NOT_STARTED
        if context is None or context.scope is None or not context.agentrun_id or not context.tool_call_id:
            return ToolResult.from_error(execution_evidence=evidence, code=ToolErrorCode.CONFIGURATION_ERROR, message="后台任务工具需要完整运行来源上下文")
        if context.scope.kind is RunScopeKind.BACKGROUND or context.agent_id == "background-default":
            return ToolResult.from_error(execution_evidence=evidence, code=ToolErrorCode.POLICY_DENIED, message="后台任务及子运行不能创建或管理后台任务")
        try:
            args = arguments if isinstance(arguments, self._args_model) else validate_args(self._args_model, arguments)
            if isinstance(args, LinkExecutionInput) or (
                isinstance(args, CreateJobInput) and (args.attention_ids or args.origin_check_id)
            ):
                if not context.agent_id or (context.scope.kind is RunScopeKind.ASSISTANT and
                        (context.scope.owner_id != "personal" or context.scope.context_id != "foreground")):
                    raise BackgroundAccessDenied("工作关联需要前台工具身份")
            source = SourceRef(
                SourceEntry.WORKBENCH if context.scope.kind is RunScopeKind.SESSION else SourceEntry.ASSISTANT,
                context.session_id, context.agentrun_id, context.tool_call_id,
            )
            operation_key = f"{context.agentrun_id}:{context.tool_call_id}"
            if self._operation == "update":
                command = UpdateJobInput.model_validate(args.model_dump(mode="python", exclude={"job_id", "expected_version"}, exclude_unset=True))
            elif self._operation == "list":
                lifecycle = JobLifecycle(args.lifecycle) if args.lifecycle else None
            # 服务调用后若存储或回执转换异常，无法断言写入尚未发生。
            evidence = ToolExecutionEvidence.UNKNOWN
            if isinstance(args, CreateJobInput):
                result: JobReceipt | JobDetail | JobPage | CancelExecutionReceipt | ControlReceipt | ExecutionPage | ExecutionDetail | dict = await self._service.create_job(args, source, operation_key, actor=context.agent_id)
            elif self._operation in ("work", "handoff"):
                if (context.agent_id != "personal-assistant" or context.scope.kind is not RunScopeKind.ASSISTANT
                        or context.scope.owner_id != "personal" or context.scope.context_id != "foreground"):
                    raise BackgroundAccessDenied("只有本人前台助理可管理工作")
                if self._operation == "work":
                    result = await asyncio.to_thread(self._service.handoff.detail, args.kind, args.target)
                else:
                    result = await self._service.control_work(args, context.agentrun_id)
            elif isinstance(args, LinkExecutionInput):
                receipt = await self._service.link_execution(args, operation_key, actor=context.agent_id)
                result = receipt.model_dump(mode="json")
            elif self._operation == "update":
                result = await self._service.update_job(args.job_id, command, args.expected_version, operation_key,
                    consent_run=context.agentrun_id if context.scope.kind is RunScopeKind.ASSISTANT else None)
            elif self._operation == "stop":
                result = await self._service.stop_schedule(args.job_id, args.expected_version, operation_key)
            elif self._operation == "archive":
                result = await self._service.archive_job(args.job_id, args.expected_version, operation_key)
            elif self._operation == "cancel":
                result = await self._service.cancel_execution(args.execution_id, operation_key)
            elif self._operation == "list":
                result = await self._service.list_jobs(JobQuery(lifecycle, args.task_id, args.before_id, args.limit))
            elif self._operation == "get":
                result = await self._service.get_job(args.job_id)
            elif self._operation == "list_executions":
                result = await self._service.list_executions(args.job_id, args.before_id, args.limit)
            elif self._operation == "get_execution":
                result = await self._service.get_execution(args.execution_id)
            elif self._operation == "resume":
                result = await self._service.request_resume(args.execution_id, operation_key, args.target_version)
            else:
                raise ValueError(f"未知后台工具操作：{self._operation}")
            output = json.dumps(_json_value(result), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            if isinstance(result, ControlReceipt) and result.status in {"failed", "stale"}:
                return ToolResult.from_error(
                    code=ToolErrorCode.EXECUTION_ERROR, message=output, execution_evidence=ToolExecutionEvidence.RETURNED,
                )
            return ToolResult(output=output, execution_evidence=ToolExecutionEvidence.RETURNED)
        except ToolValidationError as error:
            return ToolResult.from_error(execution_evidence=ToolExecutionEvidence.NOT_STARTED, code=ToolErrorCode.INVALID_ARGUMENTS, message=str(error))
        except BackgroundAccessDenied as error:
            return ToolResult.from_error(execution_evidence=ToolExecutionEvidence.NOT_STARTED, code=ToolErrorCode.POLICY_DENIED, message=str(error))
        except BackgroundConflict as error:
            return ToolResult.from_error(execution_evidence=ToolExecutionEvidence.NOT_STARTED, code=ToolErrorCode.EXECUTION_ERROR, message=f"后台任务发生版本、状态或幂等冲突：{error}。请重新读取当前任务后再决定是否重试。")
        except ValueError as error:
            return ToolResult.from_error(execution_evidence=evidence, code=ToolErrorCode.INVALID_ARGUMENTS, message=str(error))
        except BackgroundInvalidTransition as error:
            return ToolResult.from_error(execution_evidence=ToolExecutionEvidence.NOT_STARTED, code=ToolErrorCode.EXECUTION_ERROR, message=str(error))
        except BackgroundNotFound as error:
            return ToolResult.from_error(execution_evidence=ToolExecutionEvidence.NOT_STARTED, code=ToolErrorCode.EXECUTION_ERROR, error_type=ToolErrorType.NOT_FOUND, message=str(error))
        except PersonalTaskStorageError as error:
            return ToolResult.from_error(execution_evidence=evidence, code=ToolErrorCode.EXECUTION_ERROR, message=str(error))


class WorkQuery(BaseModel):
    kind: Literal["job", "attention"]
    target: str = Field(min_length=1)


class ResumeExecutionArgs(ExecutionIdInput):
    target_version: str = Field(min_length=1, description="本次执行详情中继续操作的目标版本。")


class UpdateJobArgs(UpdateJobInput):
    job_id: str = Field(min_length=1, description="要修改的后台任务 ID。")
    expected_version: Annotated[int, Field(ge=1, description="读取任务时返回的当前版本。")]


def register_background_tools(registry: ToolRegistry, service: BackgroundService) -> tuple[str, ...]:
    """注册共享业务工具；后台 scope 在执行边界被拒绝。"""
    tools = (
        ("builtin.background.work.get", "读取单项经办人、步骤与控制和进度版本。", WorkQuery, ToolPolicy.ASSISTANT_READ, "work", False),
        ("builtin.background.work.control", "仅在用户明确点名接管、更新进度或交还时使用。先读取 work.get，按原文填写步骤及两个版本。停止本次或以后不使用本工具。", HandoffInput, ToolPolicy.ASSISTANT_WRITE, "handoff", True),
        ("builtin.background.jobs.create", "创建一次性或周期后台任务。保留委托的完整目标和审批条件，需审批的操作由后台提交审批。登记不代表已经执行。", CreateJobInput, ToolPolicy.ASSISTANT_WRITE, "create", True),
        ("builtin.background.jobs.update", "按当前版本局部修改后台任务。改期只影响未来执行，显式 null 清除可空字段。", UpdateJobArgs, ToolPolicy.ASSISTANT_WRITE, "update", True),
        ("builtin.background.jobs.stop_schedule", "停止后续调度，保留已领取的执行。", VersionedJobInput, ToolPolicy.ASSISTANT_WRITE, "stop", True),
        ("builtin.background.jobs.cancel_execution", "提交停止指定执行的持久化意图；回执表示请求已记录，不代表执行已停止。", ExecutionIdInput, ToolPolicy.ASSISTANT_WRITE, "cancel", True),
        ("builtin.background.jobs.archive", "归档已停止或结束的任务；保留任务和执行历史。", VersionedJobInput, ToolPolicy.ASSISTANT_WRITE, "archive", True),
        ("builtin.background.jobs.list", "按状态或关联事务分页查询后台任务。", JobListInput, ToolPolicy.ASSISTANT_READ, "list", False),
        ("builtin.background.jobs.get", "读取指定后台任务的定义、状态和最近执行摘要。", JobIdInput, ToolPolicy.ASSISTANT_READ, "get", False),
        ("builtin.background.executions.list", "查询指定任务的历史执行记录。", ExecutionListInput, ToolPolicy.ASSISTANT_READ, "list_executions", False),
        ("builtin.background.executions.get", "按执行 ID 查看后台运行状态、结果、产物或错误。只有任务 ID 时先查后台任务详情。", ExecutionIdInput, ToolPolicy.ASSISTANT_READ, "get_execution", False),
        ("builtin.background.executions.link", "查到同一任务的真实执行后，按明确依据只为这一轮追加关注或判断，至少提供一项。可关联已结束执行，不启动、恢复或审批。", LinkExecutionInput, ToolPolicy.ASSISTANT_WRITE, "link", True),
        ("builtin.background.executions.resume", "仅在用户明确要求继续且执行详情含 resume 时，申请继续原执行。受理不代表完成，不能代替审批。", ResumeExecutionArgs, ToolPolicy.ASSISTANT_WRITE, "resume", True),
    )
    names = []
    for name, description, args_model, policy, operation, writes in tools:
        registry.register(_BackgroundToolHandler(service, name, description, args_model, policy, operation, writes=writes))
        names.append(name)
    return tuple(names)
