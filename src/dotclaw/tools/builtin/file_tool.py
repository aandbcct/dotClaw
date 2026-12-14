"""文件读写工具（builtin 子包 — Tool v1 阶段二 @tool 迁移）。

工具名：builtin.files.read_text / write_text / list_directory。
业务参数由函数签名声明并由发现器生成内部模型；业务行为与迁移前保持一致。所有新增注释使用中文。
"""

from __future__ import annotations

from typing import Annotated
from pathlib import Path

import asyncio
import hashlib
from ..function_handler import _await_io_completion
from pydantic import Field

from dotclaw.tools.base import ToolContext, ToolErrorCode, ToolResult
from dotclaw.tools.decorator import ToolPolicy, tool
from dotclaw.tools.file_access_guard import is_managed_artifact
from dotclaw.common.tool_replay import ToolExecutionEvidence, ToolReplayPolicy, ToolSideEffect
from dotclaw.runtime.domain.scope import RunScopeKind

MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
WORKSPACE_PATH_DESCRIPTION = (
    "以当前 workspace 为根的路径；优先使用相对路径，例如 out/result.json。"
    "也接受工作区内绝对路径；不要重复拼接 workspace 根目录"
)


@tool(
    name="builtin.files.read_text",
    description="读取工作区内的 UTF-8 文本文件。",
    policy=ToolPolicy.WORKSPACE_READ,
    timeout=10.0,
    replay_policy=ToolReplayPolicy.SAFE_RETRY, replay_contract_version="1",
    side_effect=ToolSideEffect.NONE, recovery_max_retries=3,
)
async def read_text(path: Annotated[str, Field(description=WORKSPACE_PATH_DESCRIPTION)], *, context: ToolContext) -> str | ToolResult:
    binding = context.execution_binding
    registered = None
    if binding and binding.workspace_root:
        workspace = Path(binding.workspace_root).resolve()
        target = Path(path).resolve()
        if is_managed_artifact(workspace, target) and (
            not binding.artifact_root or not target.is_relative_to(Path(binding.artifact_root).resolve())
        ):
            guard = context.file_access_guard
            if guard is None or guard.artifacts is None:
                return ToolResult.from_error(code=ToolErrorCode.CONFIGURATION_ERROR, message="后台产物索引未装配", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
            try:
                registered = await guard.artifacts.registered_digest(target)
            except ValueError as error:
                return ToolResult.from_error(code=ToolErrorCode.POLICY_DENIED, message=str(error), execution_evidence=ToolExecutionEvidence.NOT_STARTED)

    def perform() -> str | ToolResult:
        """读取文件全部内容。"""
        try:
            file_path = Path(path).expanduser()
            guard = context.file_access_guard
            if context.execution_binding is not None and context.execution_binding.file_guard_required and guard is None:
                return ToolResult.from_error(code=ToolErrorCode.CONFIGURATION_ERROR, message="后台文件保护器未装配", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
            lock = guard.lock(file_path) if guard is not None else None
            if lock is not None:
                lock.acquire()
            try:
                if not file_path.exists():
                    return f"错误：文件不存在 '{path}'"
                if not file_path.is_file():
                    return f"错误：'{path}' 不是文件"
                if file_path.stat().st_size > MAX_FILE_SIZE:
                    return f"错误：文件过大（{file_path.stat().st_size} bytes），超过限制 {MAX_FILE_SIZE} bytes"
                raw = file_path.read_bytes()
                if registered is not None and hashlib.sha256(raw).hexdigest() != registered:
                    return ToolResult.from_error(code=ToolErrorCode.POLICY_DENIED, message="历史产物内容与登记摘要不符", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
                if guard is not None and context.scope is not None and context.scope.kind is RunScopeKind.BACKGROUND:
                    digest = guard.observe(context.agentrun_id, file_path, raw)
                    return f"{raw.decode('utf-8', errors='replace')}\n\n[本次读取版本 SHA256: {digest}]"
                return raw.decode("utf-8", errors="replace")
            finally:
                if lock is not None:
                    lock.release()
        except Exception as e:
            return f"错误：{e}"

    return await _await_io_completion(asyncio.to_thread(perform))


@tool(
    name="builtin.files.write_text",
    description="写入内容到文件（覆盖）。",
    policy=ToolPolicy.WORKSPACE_WRITE,
    needs_approval=True,
    timeout=10.0,
    side_effect=ToolSideEffect.PRESENT,
)
async def write_text(
    path: Annotated[str, Field(description=WORKSPACE_PATH_DESCRIPTION)],
    content: Annotated[str, Field(description="要写入的内容")],
    *, context: ToolContext,
) -> str | ToolResult:
    def perform() -> str | ToolResult:
        """写入文件。"""
        try:
            file_path = Path(path).expanduser()
            guard = context.file_access_guard
            lock = guard.lock(file_path) if guard is not None else None
            if lock is not None:
                lock.acquire()
            try:
                binding = context.execution_binding
                guarded = binding is not None and binding.file_guard_required
                if guarded:
                    if context.scope is None or context.scope.kind is not RunScopeKind.BACKGROUND:
                        return ToolResult.from_error(code=ToolErrorCode.POLICY_DENIED, message="冻结文件保护绑定与运行归属不匹配", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
                    if guard is None:
                        return ToolResult.from_error(code=ToolErrorCode.CONFIGURATION_ERROR, message="后台文件保护器未装配", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
                    if binding.workspace_root is not None:
                        workspace = Path(binding.workspace_root).resolve()
                        resolved = file_path.resolve(strict=False)
                        if not resolved.is_relative_to(workspace) or is_managed_artifact(workspace, resolved):
                            return ToolResult.from_error(code=ToolErrorCode.POLICY_DENIED, message="普通写工具不能越界或修改托管产物目录", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
                    expected = guard.expected(context.agentrun_id, file_path) if guard is not None else None
                    exists = file_path.exists()
                    if exists and expected is None:
                        return ToolResult.from_error(code=ToolErrorCode.EXECUTION_ERROR, message="file_changed：必须先在本次运行中读取该文件", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
                    if not exists and expected is not None:
                        return ToolResult.from_error(code=ToolErrorCode.EXECUTION_ERROR, message="file_changed：文件已被删除", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
                    if exists and expected is not None and hashlib.sha256(file_path.read_bytes()).hexdigest() != expected:
                        return ToolResult.from_error(code=ToolErrorCode.EXECUTION_ERROR, message="file_changed：文件内容已变化", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
                raw = content.encode("utf-8")
                if guard is not None:
                    guard.atomic_write(file_path, raw)
                    if guarded:
                        guard.observe(context.agentrun_id, file_path, raw)
                else:
                    file_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(file_path, "wb") as stream:
                        stream.write(raw)
            finally:
                if lock is not None:
                    lock.release()
            return f"成功写入 {path} ({len(content)} 字符)"
        except Exception as e:
            return f"错误：{e}"

    return await _await_io_completion(asyncio.to_thread(perform))


@tool(
    name="builtin.files.list_directory",
    description="列出目录内容。",
    policy=ToolPolicy.WORKSPACE_READ,
    timeout=10.0,
    replay_policy=ToolReplayPolicy.SAFE_RETRY, replay_contract_version="1",
    side_effect=ToolSideEffect.NONE, recovery_max_retries=3,
)
async def list_directory(path: Annotated[str, Field(description=WORKSPACE_PATH_DESCRIPTION)] = ".", *, context: ToolContext) -> str:
    def perform() -> str:
        """列出目录。"""
        try:
            dir_path = Path(path).expanduser()
            if not dir_path.exists():
                return f"错误：目录不存在 '{path}'"
            if not dir_path.is_dir():
                return f"错误：'{path}' 不是目录"

            entries = []
            for entry in sorted(dir_path.iterdir()):
                if context.entry_allowed is not None and not context.entry_allowed(entry):
                    continue
                mark = "/" if entry.is_dir() else ""
                entries.append(f"  {entry.name}{mark}")
            return "\n".join(entries) if entries else "(空目录)"
        except Exception as e:
            return f"错误：{e}"

    return await _await_io_completion(asyncio.to_thread(perform))
