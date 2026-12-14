"""后台运行专用的产物保存工具。"""

from __future__ import annotations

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
            self.name, "在本次后台交付目录新建 UTF-8 文本产物，同名文件不可覆盖。", to_json_schema(SaveArtifactArgs),
            ToolSource.BUILTIN, policy_profile=ToolPolicy.ARTIFACT_CREATE.value,
            path_param="relative_path", replay_policy=ToolReplayPolicy.NO_AUTO_RETRY,
            side_effect=ToolSideEffect.PRESENT,
        )

    async def resolve_target(self, context: ToolExecutionContext | None, path: Path) -> tuple[str, Path, Path]:
        """预检和执行分别查证根运行、委托归属和实际目标。"""
        if context is None or context.scope is None or context.scope.kind is not RunScopeKind.BACKGROUND or context.execution_binding is None or context.execution_binding.artifact_root is None or not context.agentrun_id:
            raise ValueError("产物工具仅可用于已绑定产物目录的后台运行")
        execution = await self._artifacts.resolve_execution(context.root_run_id or context.agentrun_id)
        root = self._artifacts.artifact_root_for(execution)
        binding = context.execution_binding
        if (execution.job_id != context.scope.owner_id or Path(binding.artifact_root) != root
                or not binding.workspace_root or not root.is_relative_to(Path(binding.workspace_root).resolve())):
            raise ValueError("冻结产物目录与后台执行不匹配")
        target = root / path
        if target == root or not target.is_relative_to(root) or target.resolve() != target:
            raise ValueError("产物路径超出冻结目录或被重定向")
        if target.exists():
            raise FileExistsError("产物同名冲突，不能覆盖已有文件")
        return execution.id, root, target

    async def execute(self, arguments: dict[str, Any], context: ToolExecutionContext | None = None) -> ToolResult:
        args = arguments if isinstance(arguments, SaveArtifactArgs) else SaveArtifactArgs.model_validate(arguments, strict=True)
        raw = args.content.encode("utf-8")
        if len(raw) > 10 * 1024 * 1024:
            return ToolResult.from_error(code=ToolErrorCode.INVALID_ARGUMENTS, message="产物超过 10 MiB 限制", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        mime_types = {"text/markdown", "text/plain", "application/json", "text/csv", "text/html"}
        if args.media_type not in mime_types:
            return ToolResult.from_error(code=ToolErrorCode.INVALID_ARGUMENTS, message="不支持该产物媒体类型", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        try:
            execution_id, root, target = await self.resolve_target(context, Path(args.relative_path))
            receipt = await _await_io_completion(asyncio.to_thread(self._write_receipt, args, raw, execution_id, root, target))
        except FileExistsError:
            return ToolResult.from_error(code=ToolErrorCode.EXECUTION_ERROR, message="产物同名冲突，不能覆盖已有文件", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        except ValueError as error:
            return ToolResult.from_error(code=ToolErrorCode.POLICY_DENIED, message=str(error), execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        return ToolResult(output=json.dumps(receipt, sort_keys=True, separators=(",", ":")), execution_evidence=ToolExecutionEvidence.RETURNED)

    def _write_receipt(self, args: SaveArtifactArgs, raw: bytes, execution_id: str, artifact_root: Path, target: Path) -> dict[str, Any]:
        relative = target.relative_to(artifact_root).as_posix()
        receipt = self._artifacts.build_receipt(execution_id, relative, args.media_type, raw)
        lock = self._guard.lock(target)
        with lock:
            if target.resolve() != target:
                raise ValueError("产物目标已被重定向")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(raw)
        return receipt


def register_background_artifact_tool(registry: ToolRegistry, guard: FileAccessGuard, artifacts: BackgroundArtifactService) -> None:
    registry.register(_SaveArtifactHandler(guard, artifacts))
    guard.artifacts = artifacts
