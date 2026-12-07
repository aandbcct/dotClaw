"""后台运行专用的产物保存工具。"""

from __future__ import annotations

import hashlib
import json
import asyncio
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from ..common.tool_replay import ToolExecutionEvidence, ToolReplayPolicy, ToolSideEffect
from ..runtime.domain.scope import RunScopeKind
from .base import ToolDefinition, ToolErrorCode, ToolExecutionContext, ToolResult, ToolSource
from .decorator import ToolPolicy
from .file_access_guard import FileAccessGuard
from .handler import ToolHandler
from .registry import ToolRegistry
from ..background.artifacts import BackgroundArtifactService
from .function_handler import _await_io_completion


class SaveArtifactArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    relative_path: Annotated[str, Field(min_length=1, max_length=240, description="相对产物目录的文件路径")]
    content: Annotated[str, Field(max_length=10 * 1024 * 1024, description="UTF-8 文本内容，最多 10 MiB")]
    media_type: Annotated[str, Field(description="媒体类型：text/markdown、text/plain、application/json、text/csv 或 text/html")]


class _SaveArtifactHandler(ToolHandler):
    def __init__(self, guard: FileAccessGuard, artifacts: BackgroundArtifactService) -> None:
        self._guard = guard
        self._artifacts = artifacts

    @property
    def name(self) -> str:
        return "builtin.background.save_artifact"

    @property
    def args_model(self) -> type[BaseModel]:
        return SaveArtifactArgs

    def definition(self) -> ToolDefinition:
        from .schema import to_json_schema
        return ToolDefinition(
            self.name, "将 UTF-8 文本保存为本次后台执行的交付产物。", to_json_schema(SaveArtifactArgs),
            ToolSource.BUILTIN, policy_profile=ToolPolicy.WORKSPACE_WRITE.value,
            path_param="relative_path", replay_policy=ToolReplayPolicy.NO_AUTO_RETRY,
            side_effect=ToolSideEffect.PRESENT,
        )

    async def execute(self, arguments: dict[str, Any], context: ToolExecutionContext | None = None) -> ToolResult:
        if context is None or context.scope is None or context.scope.kind is not RunScopeKind.BACKGROUND or context.execution_binding is None or context.execution_binding.artifact_root is None or not context.agentrun_id:
            return ToolResult.from_error(code=ToolErrorCode.POLICY_DENIED, message="产物工具仅可用于已绑定产物目录的后台运行", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        args = arguments if isinstance(arguments, SaveArtifactArgs) else SaveArtifactArgs.model_validate(arguments, strict=True)
        raw = args.content.encode("utf-8")
        if len(raw) > 10 * 1024 * 1024:
            return ToolResult.from_error(code=ToolErrorCode.INVALID_ARGUMENTS, message="产物超过 10 MiB 限制", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        mime_types = {"text/markdown", "text/plain", "application/json", "text/csv", "text/html"}
        if args.media_type not in mime_types:
            return ToolResult.from_error(code=ToolErrorCode.INVALID_ARGUMENTS, message="不支持该产物媒体类型", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        try:
            root_run_id = context.root_run_id or context.agentrun_id
            execution = await self._artifacts.resolve_execution(root_run_id)
            artifact_root = self._artifacts.artifact_root_for(execution)
            if execution.job_id != context.scope.owner_id or Path(context.execution_binding.artifact_root).resolve() != artifact_root:
                return ToolResult.from_error(code=ToolErrorCode.POLICY_DENIED, message="冻结产物目录与后台执行不匹配", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
            receipt = await _await_io_completion(asyncio.to_thread(self._write_receipt, args, raw, context, execution.id, artifact_root))
        except ValueError as error:
            return ToolResult.from_error(code=ToolErrorCode.EXECUTION_ERROR, message=str(error), execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        return ToolResult(output=json.dumps(receipt, sort_keys=True, separators=(",", ":")), execution_evidence=ToolExecutionEvidence.RETURNED)

    def _write_receipt(self, args: SaveArtifactArgs, raw: bytes, context: ToolExecutionContext, execution_id: str, artifact_root: Path) -> dict[str, Any]:
        path = Path(args.relative_path)
        target = path.resolve() if path.is_absolute() else (artifact_root / path).resolve()
        if target == artifact_root or not target.is_relative_to(artifact_root):
            raise ValueError("产物路径超出冻结产物目录")
        relative = target.relative_to(artifact_root).as_posix()
        receipt = self._artifacts.build_receipt(execution_id, relative, args.media_type, raw)
        lock = self._guard.lock(target)
        with lock:
            expected = self._guard.expected(context.agentrun_id, target)
            exists = target.exists()
            if exists and expected is None:
                raise ValueError("覆盖产物前必须在本次运行中读取文件")
            if not exists and expected is not None:
                raise ValueError("file_changed，产物文件已删除")
            if exists and hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                raise ValueError("file_changed，产物文件已变化")
            self._guard.atomic_write(target, raw)
            self._guard.observe(context.agentrun_id, target, raw)
        return receipt


def register_background_artifact_tool(registry: ToolRegistry, guard: FileAccessGuard, artifacts: BackgroundArtifactService) -> None:
    registry.register(_SaveArtifactHandler(guard, artifacts))
