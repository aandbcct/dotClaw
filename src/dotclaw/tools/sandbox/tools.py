"""只在受信隔离任务中开放的工具及其资源级审批。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from ...common.tool_replay import ToolExecutionEvidence, ToolSideEffect
from ...runtime.application.sandbox import SANDBOX_TOOLS
from ...runtime.domain.scope import RunScopeKind
from ..base import ToolDefinition, ToolErrorCode, ToolExecutionContext, ToolResult, ToolSource
from ..decorator import ToolPolicy
from ..executor import ToolExecutor
from ..function_handler import _await_io_completion
from ..handler import ToolHandler
from ..policy import PolicyDecision
from ..process_supervisor import OutputLimitExceeded
from ..schema import to_json_schema, validate_args
from .docker_backend import DockerError
from .files import INPUT_LIMIT, MEDIA_TYPES, TEXT_TYPES, input_snapshot, relative_file, require_file_policy
from .service import Permit, SandboxNotStarted, SandboxService

INSPECT, IMPORT, EXECUTE, EXPORT = SANDBOX_TOOLS


class InspectArgs(BaseModel):
    """查看已安装环境不需要传入路径或容器标识。"""

    model_config = ConfigDict(extra="forbid", strict=True)


class ImportArgs(BaseModel):
    """一次批准的任务范围。文件只允许工作区内相对路径。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    environment: Annotated[str, Field(min_length=1, max_length=64)]
    inputs: Annotated[list[str], Field(max_length=16, description="输入文件相对路径，合计最多 16 MiB")]
    outputs: Annotated[list[str], Field(max_length=8, description="允许取回的文件名，最多 8 个，每个 10 MiB")]
    return_output: Annotated[bool, Field(description="允许将程序标准输出和错误文本返回模型，可能包含输入内容")]
    input_sha256: dict[str, str] = Field(default_factory=dict, description="需另行授权读取的文件须由用户提供 SHA256")


class ExecuteArgs(BaseModel):
    """仅向容器内解释器的标准输入写入程序。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    language: Literal["python", "sh"]
    code: Annotated[str, Field(min_length=1, max_length=65536)]


class ExportArgs(BaseModel):
    """从授权清单中选择一个产物。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    filename: Annotated[str, Field(min_length=1, max_length=240)]


_OPERATIONS = {
    INSPECT: (InspectArgs, "列出沙箱环境及可用性、当前任务的授权范围。"),
    IMPORT: (ImportArgs, "申请本次离线沙箱的程序执行、只读输入、输出可见性及产物清单。重新申请会销毁原环境。"),
    EXECUTE: (ExecuteArgs, "在已授权的沙箱中运行程序，工作目录 /work，读取 /input，产物写到 /output。"),
    EXPORT: (ExportArgs, "从 /output 取回一份已批准的普通文件，不覆盖已有结果。"),
}


def _failure(error: Exception) -> ToolResult:
    if isinstance(error, PermissionError):
        code, message = ToolErrorCode.POLICY_DENIED, str(error) if error.errno is None else "文件访问被拒绝"
    elif isinstance(error, TimeoutError):
        code, message = ToolErrorCode.TIMEOUT, "沙箱操作超时"
    elif isinstance(error, OutputLimitExceeded):
        code, message = ToolErrorCode.RESPONSE_TOO_LARGE, "沙箱程序输出超过限制"
    elif isinstance(error, DockerError):
        code, message = ToolErrorCode.EXECUTION_ERROR, str(error)
    elif isinstance(error, FileExistsError):
        code, message = ToolErrorCode.EXECUTION_ERROR, "同名结果已存在，不可覆盖"
    elif isinstance(error, ValueError):
        code, message = ToolErrorCode.INVALID_ARGUMENTS, "请核对输入版本、文件名、类型和大小限制"
    else:
        code, message = ToolErrorCode.EXECUTION_ERROR, "沙箱文件不可用"
    return ToolResult.from_error(code=code, message=message)


class SandboxHandler(ToolHandler):
    """授权仅来自受信运行上下文。模型参数不决定身份、镜像、挂载或网络。"""

    def __init__(self, name: str, service: SandboxService, executor: ToolExecutor):
        self._name = name
        self.service = service
        self._executor = executor

    @property
    def args_model(self) -> type[BaseModel]:
        return _OPERATIONS[self._name][0]

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            self._name, _OPERATIONS[self._name][1], to_json_schema(self.args_model), ToolSource.BUILTIN,
            timeout=120.0, side_effect=ToolSideEffect.NONE if self._name == INSPECT else ToolSideEffect.PRESENT,
        )

    def _check_scope(self, context: ToolExecutionContext) -> str:
        binding = context.execution_binding
        if (not binding or not binding.sandbox_id or not context.agentrun_id or not context.scope
                or context.scope.kind not in (RunScopeKind.SESSION, RunScopeKind.BACKGROUND)
                or binding.credential_refs
                or any(dict(binding.policy_ceiling).get(key) != "deny" for key in ("process.exec", "network.http"))
                or self._name not in binding.allowed_tool_names
                or not set(binding.allowed_tool_names).issubset(SANDBOX_TOOLS)
                or self._name not in context.available_tool_names or not context.frozen_policy
                or context.frozen_policy.get("agent_id") != context.agent_id):
            raise PermissionError("必须从已绑定的隔离任务调用")
        if self._name in (EXECUTE, EXPORT) and IMPORT not in context.available_tool_names:
            raise PermissionError("沙箱导入许可已撤销")
        return binding.sandbox_id

    def _policy(self, target: Path, profile: ToolPolicy, context: ToolExecutionContext) -> PolicyDecision:
        return require_file_policy(
            target, profile, self._executor.resource_scopes(context),
            self._executor.capability_broker, self._executor.policy_engine,
        )

    async def _snapshot(
        self, context: ToolExecutionContext, source: Path, remaining: int, expected: str | None,
    ) -> bytes:
        async with self.service.operation(context.agentrun_id, context.execution_binding.sandbox_id):
            return await _await_io_completion(asyncio.to_thread(
                input_snapshot, source, self.service.guard, remaining, expected,
            ))

    async def _locations(self, context: ToolExecutionContext) -> tuple[Path, Path, int | None]:
        binding = context.execution_binding
        root = Path(binding.workspace_root or context.frozen_policy["workspace_root"])
        if not root.is_absolute() or root.resolve() != root:
            raise PermissionError("缺少有效的冻结工作区")
        if context.scope.kind is RunScopeKind.BACKGROUND:
            artifacts = self.service.guard.artifacts
            if artifacts is None or not binding.artifact_root or not binding.file_guard_required:
                raise PermissionError("缺少后台产物绑定")
            execution = await artifacts.resolve_execution(context.agentrun_id)
            if execution.job_snapshot is None or execution.job_version != execution.job_snapshot.job.version:
                raise PermissionError("缺少一致的后台任务版本")
            job = execution.job_snapshot.job
            destination = artifacts.artifact_root_for(execution)
            if (job.id != context.scope.owner_id or execution.id != context.scope.context_id
                    or execution.run_id != context.agentrun_id or execution.job_id != job.id
                    or Path(binding.artifact_root) != destination or root != artifacts.workspace_root):
                raise PermissionError("后台执行与沙箱不匹配")
            return root, destination, job.version
        return root, root / "sandbox-results" / binding.sandbox_id, None

    def _matches_grant(self, permit: Permit, context: ToolExecutionContext) -> bool:
        grant = self.service.settings.background_jobs.get(context.scope.owner_id)
        return bool(grant and grant.version == permit.job_version and grant.environment == permit.environment
                    and grant.image_id == permit.image_id and grant.inputs == [path for path, _ in permit.inputs]
                    and grant.outputs == list(permit.outputs) and grant.return_output == permit.return_output)

    async def _prepare(
        self, args: ImportArgs, context: ToolExecutionContext, *, preflight: bool,
    ) -> tuple[Permit, dict[str, bytes]]:
        root, destination, job_version = await self._locations(context)
        image = self.service.settings.environments.get(args.environment)
        if not image:
            raise PermissionError("未登记此沙箱环境")
        automatic = job_version is not None
        if set(args.input_sha256) - set(args.inputs):
            raise ValueError("输入摘要缺少对应文件")
        selections = [(path, relative_file(path)) for path in args.inputs]
        if len({path.name.casefold() for _, path in selections}) != len(selections):
            raise ValueError("输入文件名重复")
        if len({name.casefold() for name in args.outputs}) != len(args.outputs):
            raise ValueError("输出文件名重复")
        for filename in args.outputs:
            output = relative_file(filename, flat=True)
            if output.suffix.lower() not in (TEXT_TYPES if job_version is not None else MEDIA_TYPES):
                raise ValueError("不允许导出该文件类型")
            profile = ToolPolicy.ARTIFACT_CREATE if job_version is not None else ToolPolicy.WORKSPACE_WRITE
            decision = self._policy(destination / output, profile, context)
            automatic = automatic and decision is PolicyDecision.ALLOW
        inputs: list[tuple[str, str]] = []
        snapshots: dict[str, bytes] = {}
        deferred: list[tuple[Path, str]] = []
        remaining = INPUT_LIMIT
        for path, relative in selections:
            source = root / relative
            if source.is_relative_to(self.service.root):
                raise PermissionError("禁止读取沙箱控制目录")
            decision = self._policy(source, ToolPolicy.WORKSPACE_READ, context)
            expected = args.input_sha256.get(path)
            if decision is PolicyDecision.ASK:
                automatic = False
                if not expected or not re.fullmatch("[0-9a-f]{64}", expected):
                    raise PermissionError("此文件需要单独的读取许可，请先提供预期 SHA256")
                # 未取得具体资源的审批前，连计算摘要也不得读取需单独批准的文件。
                inputs.append((path, expected))
                deferred.append((source, expected))
                continue
            data = await self._snapshot(context, source, remaining, expected)
            remaining -= len(data)
            inputs.append((path, hashlib.sha256(data).hexdigest()))
            snapshots[relative.name] = data
        image_id = await self.service.image_id(context.agentrun_id, context.execution_binding.sandbox_id, image)
        permit = Permit(context.agentrun_id, context.execution_binding.sandbox_id, args.environment, image_id,
                        tuple(inputs), tuple(args.outputs), args.return_output, root, destination, job_version)
        if automatic and self._matches_grant(permit, context) and not context.approved:
            permit = replace(permit, automatic=True)
        if not preflight:
            if not permit.automatic and not context.approved:
                raise PermissionError("沙箱授权范围与实际资源不一致")
            if (context.approved or context.approval_operation_keys is not None) and (
                not context.approval_operation_keys or context.approval_operation_keys[-1] != permit.key
            ):
                raise PermissionError("沙箱授权范围与实际资源不一致")
            for source, expected in deferred:
                data = await self._snapshot(context, source, remaining, expected)
                remaining -= len(data)
                snapshots[source.name] = data
        return permit, snapshots

    async def _check_active(self, permit: Permit, context: ToolExecutionContext) -> None:
        """执行和导出均重查原绑定，自动许可不能在撤权或收紧后继续使用。"""
        if (await self._locations(context) != (permit.workspace, permit.destination, permit.job_version)
                or permit.environment not in self.service.settings.environments
                or permit.automatic and not self._matches_grant(permit, context)):
            raise PermissionError("沙箱资源许可已失效")
        for name, _ in permit.inputs:
            outcome = self._policy(permit.workspace / relative_file(name), ToolPolicy.WORKSPACE_READ, context)
            if permit.automatic and outcome is not PolicyDecision.ALLOW:
                raise PermissionError("后台输入需要重新批准")
        profile = ToolPolicy.ARTIFACT_CREATE if permit.job_version is not None else ToolPolicy.WORKSPACE_WRITE
        for name in permit.outputs:
            outcome = self._policy(permit.destination / name, profile, context)
            if permit.automatic and outcome is not PolicyDecision.ALLOW:
                raise PermissionError("后台产物需要重新批准")

    async def preflight(
        self, arguments: dict, context: ToolExecutionContext, base: ToolResult,
    ) -> ToolResult:
        """通用裁定通过后附加专属审批，不能豁免已有的逐次审批。"""
        try:
            self._check_scope(context)
            if self._name != IMPORT:
                return base
            args = validate_args(ImportArgs, arguments)
            permit, _ = await self._prepare(args, context, preflight=True)
            keys = (*base.approval_operation_keys, permit.key)
            if (context.approved or context.approval_operation_keys is not None) and context.approval_operation_keys != keys:
                raise PermissionError("沙箱环境或文件版本已变化，请重新申请")
            return replace(base, approval_operation_keys=keys,
                           approval_required=base.approval_required or not (permit.automatic or context.approved))
        except (OSError, ValueError, DockerError, OutputLimitExceeded) as error:
            return replace(_failure(error), execution_evidence=ToolExecutionEvidence.NOT_STARTED)

    async def execute(self, arguments: BaseModel, context: ToolExecutionContext | None = None) -> ToolResult:
        if context is None or not isinstance(arguments, self.args_model):
            return ToolResult.from_error(code=ToolErrorCode.POLICY_DENIED, message="缺少运行许可",
                                         execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        try:
            identity = self._check_scope(context)
            run_id = context.agentrun_id
            permit = self.service.active(run_id)
            if isinstance(arguments, ImportArgs):
                if not context.approved and context.scope.kind is not RunScopeKind.BACKGROUND:
                    raise PermissionError("需要本次沙箱范围审批")
                permit, snapshots = await self._prepare(arguments, context, preflight=False)
            elif isinstance(arguments, (ExecuteArgs, ExportArgs)):
                if permit is None or permit.sandbox_id != identity:
                    raise PermissionError("没有有效的沙箱环境，请先申请导入")
                await self._check_active(permit, context)
                # 读取后台绑定会让出执行权，原许可可能已到期或被替换。
                if self.service.active(run_id) is not permit:
                    raise PermissionError("沙箱已结束，请重新申请")
                if isinstance(arguments, ExportArgs):
                    name = relative_file(arguments.filename, flat=True).name
                    if name not in permit.outputs:
                        raise PermissionError("该产物未获授权")
        except (OSError, ValueError, DockerError, OutputLimitExceeded) as error:
            # 此前只读核对授权、输入和镜像，尚未创建环境、执行程序或发布文件。
            return replace(_failure(error), execution_evidence=ToolExecutionEvidence.NOT_STARTED)

        # 发起操作后即使遇到同类错误，也不能断言尚未创建、执行或发布。
        try:
            if isinstance(arguments, ImportArgs):
                await self.service.open(permit, snapshots)
                result = {"inputs": list(snapshots), "outputs": permit.outputs, "environment": permit.environment,
                          "image_id": permit.image_id, "return_output": permit.return_output}
            elif isinstance(arguments, InspectArgs):
                environments = {}
                for alias, image in self.service.settings.environments.items():
                    try:
                        environments[alias] = await self.service.image_id(run_id, identity, image)
                    except DockerError as error:
                        environments[alias] = str(error)
                result = {"environments": environments, "network": "none", "timeout_seconds": 60,
                          "active": permit.environment if permit else None,
                          "inputs": [name for name, _ in permit.inputs] if permit else [],
                          "outputs": permit.outputs if permit else []}
            elif isinstance(arguments, ExecuteArgs):
                result = await self.service.execute(run_id, arguments.language, arguments.code)
            else:
                background = context.scope.kind is RunScopeKind.BACKGROUND
                data = await self.service.export(run_id, name)
                media_type = MEDIA_TYPES[Path(name).suffix.lower()]
                if background:
                    result = self.service.guard.artifacts.build_receipt(context.scope.context_id, name, media_type, data)
                else:
                    token = hashlib.sha256(context.tool_call_id.encode()).hexdigest()
                    session = quote(context.scope.owner_id, safe="")
                    result = {"path": (permit.destination / name).relative_to(permit.workspace).as_posix(),
                              "href": f"/api/v1/sessions/{session}/runs/{quote(run_id, safe='')}/sandbox/{token}",
                              "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "mime_type": media_type}
            return ToolResult(output=json.dumps(result, ensure_ascii=False), execution_evidence=ToolExecutionEvidence.RETURNED)
        except SandboxNotStarted as error:
            return replace(_failure(error.reason), execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        except (OSError, ValueError, DockerError, OutputLimitExceeded) as error:
            return _failure(error)
