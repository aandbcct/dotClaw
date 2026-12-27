"""工作区文件工具，审批后的变更必须在路径锁内再次核对。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import tempfile
from contextlib import nullcontext
from io import StringIO
from itertools import islice
from pathlib import Path
from typing import Annotated

from pydantic import Field

from dotclaw.common.tool_replay import ToolExecutionEvidence, ToolReplayPolicy, ToolSideEffect
from dotclaw.tools.base import ToolContext, ToolErrorCode, ToolResult
from dotclaw.tools.decorator import ToolPolicy, tool
from dotclaw.tools.file_access_guard import check_path, locked_file_change, read_bytes
from dotclaw.tools.file_operations import check_resource, list_entries, managed, scan, workspace_root
from dotclaw.tools.function_handler import _await_io_completion

WORKSPACE_PATH_DESCRIPTION = (
    "以当前 workspace 为根的路径；优先使用相对路径，例如 out/result.json。"
    "也接受工作区内绝对路径；不要重复拼接 workspace 根目录"
)
WorkspacePath = Annotated[str, Field(description=WORKSPACE_PATH_DESCRIPTION)]
Limit = Annotated[int, Field(strict=True, ge=1, le=500)]
Line = Annotated[int, Field(strict=True, ge=1)]
READ = dict(
    policy=ToolPolicy.WORKSPACE_READ, timeout=10.0,
    replay_policy=ToolReplayPolicy.SAFE_RETRY, replay_contract_version="1",
    side_effect=ToolSideEffect.NONE, recovery_max_retries=3,
)
WRITE = dict(
    policy=ToolPolicy.WORKSPACE_WRITE, needs_approval=True, timeout=10.0,
    side_effect=ToolSideEffect.PRESENT,
)


def _error(message: str, code: ToolErrorCode = ToolErrorCode.EXECUTION_ERROR) -> ToolResult:
    return ToolResult.from_error(code=code, message=message, execution_evidence=ToolExecutionEvidence.NOT_STARTED)


async def _perform(context: ToolContext, function, *args, **kwargs) -> str | ToolResult:
    binding = context.execution_binding
    if binding and binding.file_guard_required and not context.file_access_guard:
        return _error("文件保护器未装配", ToolErrorCode.CONFIGURATION_ERROR)
    try:
        return await _await_io_completion(asyncio.to_thread(function, *args, **kwargs))
    except PermissionError as error:
        return _error(str(error), ToolErrorCode.POLICY_DENIED)
    except (ValueError, OSError) as error:
        return _error(str(error))


@tool(name="builtin.files.read_text", description="读取 UTF-8 文件，可指定从 1 开始的起止行（含两端）。", **READ)
async def read_text(
    path: WorkspacePath, start_line: Line | None = None, end_line: Line | None = None, *, context: ToolContext,
) -> str | ToolResult:
    if start_line is not None and end_line is not None and start_line > end_line:
        return _error("起始行不能大于结束行", ToolErrorCode.INVALID_ARGUMENTS)
    target = Path(path).absolute()
    guard = context.file_access_guard
    binding = context.execution_binding
    root = workspace_root(context)
    registered = None
    if managed(target, root, context) and not (
        binding and binding.artifact_root and target.is_relative_to(Path(binding.artifact_root).resolve())
    ):
        if guard is None or guard.artifacts is None:
            return _error("后台产物索引未装配", ToolErrorCode.CONFIGURATION_ERROR)
        try:
            registered = await guard.artifacts.registered_digest(target)
        except ValueError as error:
            return _error(str(error), ToolErrorCode.POLICY_DENIED)

    def perform() -> str:
        with guard.lock(target) if guard else nullcontext():
            check_path(target)
            if root and not target.is_relative_to(root):
                raise PermissionError("文件超出工作区")
            raw = read_bytes(target)
            if registered is not None and hashlib.sha256(raw).hexdigest() != registered:
                raise PermissionError("历史产物内容与登记摘要不符")
            try:
                text = raw.decode()
            except UnicodeDecodeError as error:
                raise ValueError("文件不是有效的 UTF-8 文本，原样复制请使用 builtin.files.copy") from error
            if guard and context.agentrun_id:
                guard.observe(context.agentrun_id, target, raw)
            if start_line is None and end_line is None:
                return text
            return "".join(islice(StringIO(text, newline=""), (start_line or 1) - 1, end_line))

    return await _perform(context, perform)


@tool(name="builtin.files.list_directory", description="按名称列出目录，offset 从 0 开始。", **READ)
async def list_directory(
    path: WorkspacePath = ".", offset: Annotated[int, Field(strict=True, ge=0)] = 0,
    limit: Limit = 100, *, context: ToolContext,
) -> str | ToolResult:
    return await _perform(context, list_entries, Path(path).absolute(), context, offset, limit)


@tool(name="builtin.files.find", description="递归查找名称匹配通配符的文件和目录，不跟随链接。", **READ)
async def find(path: WorkspacePath, pattern: str = "*", limit: Limit = 100, *, context: ToolContext) -> str | ToolResult:
    return await _perform(context, scan, Path(path).absolute(), context, limit, pattern=pattern)


@tool(name="builtin.files.search", description="递归搜索 UTF-8 文件中的字面文本，返回路径、行号和片段。", **READ)
async def search(
    path: WorkspacePath, query: Annotated[str, Field(min_length=1, pattern=r"^[^\r\n]+$")], limit: Limit = 100, *, context: ToolContext,
) -> str | ToolResult:
    return await _perform(context, scan, Path(path).absolute(), context, limit, query=query)


@tool(name="builtin.files.info", description="显示类型、大小和修改时间。checksum=true 可核对文件 SHA256，供移动或删除前确认版本。", **READ)
async def info(
    path: WorkspacePath, checksum: Annotated[bool, Field(strict=True)] = False, *, context: ToolContext,
) -> str | ToolResult:
    def perform() -> str:
        target = Path(path).absolute()
        guard = context.file_access_guard
        with guard.lock(target) if guard else nullcontext():
            check_resource(target, workspace_root(context), context)
            stat = target.stat()
            details = f"{target.name} {'目录' if target.is_dir() else '文件'} {stat.st_size} bytes mtime={stat.st_mtime}"
            if not checksum:
                return details
            if not target.is_file():
                raise ValueError("只能核对普通文件的摘要")
            with target.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if guard and context.agentrun_id:
                guard.observe_digest(context.agentrun_id, target, digest)
            return f"{details} SHA256={digest}"

    return await _perform(context, perform)


def _copy_verified(path: Path, destination: Path, expected: str) -> None:
    """复核临时文件的实际字节，再通过硬链接排他发布。"""
    parent = destination.parent.stat()
    descriptor, name = tempfile.mkstemp(dir=destination.parent)
    temporary = Path(name)
    identity = os.fstat(descriptor)
    try:
        with os.fdopen(descriptor, "w+b") as target, path.open("rb") as source:
            shutil.copyfileobj(source, target)
            target.flush()
            os.fsync(descriptor)
            target.seek(0)
            if hashlib.file_digest(target, "sha256").hexdigest() != expected:
                raise ValueError("file_changed：实际复制内容与审批版本不符，请重新读取")
            check_path(destination)
            if not os.path.samestat(parent, destination.parent.stat()):
                raise ValueError("file_changed：复制目标目录被替换")
            if not os.path.samestat(identity, temporary.lstat()):
                raise ValueError("file_changed：复制临时文件被替换")
            os.link(temporary, destination)
    finally:
        # 目标可能已被外部创建，仅删除本次创建的临时文件。
        if temporary.exists() and os.path.samestat(identity, temporary.lstat()):
            temporary.unlink()


def _change(context: ToolContext, operation: str, **args: object) -> str | ToolResult:
    guard = context.file_access_guard
    root = workspace_root(context)
    for field in ("path", "destination"):
        if field in args:
            check_resource(Path(str(args[field])).absolute(), root, context, change=True)
    original = (context.approval_operation_keys or ()) if guard else None
    with locked_file_change(
        f"builtin.files.{operation}", args, guard, context.agentrun_id, original,
    ) as (_, path, destination, raw, before):
        try:
            if raw is not None:
                if guard:
                    guard.atomic_write(path, raw)
                    if context.agentrun_id:
                        guard.observe(context.agentrun_id, path, raw)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with open(path, "wb") as stream:
                        stream.write(raw)
                return f"成功写入 {path} ({len(raw)} bytes)"
            if operation == "make_directory":
                path.mkdir(parents=True)
            elif operation == "delete":
                if path.is_dir():
                    path.rmdir()
                else:
                    path.unlink()
            elif operation == "copy":
                _copy_verified(path, destination, before)
            elif os.name == "nt":
                path.rename(destination)
            else:
                # POSIX 的 rename 会覆盖目标，先排他创建硬链接。
                os.link(path, destination)
                path.unlink()
            if guard and operation in ("move", "delete"):
                guard.forget(context.agentrun_id, path)
            return f"成功执行 {operation} {path}" + (f" → {destination}" if destination else "")
        except OSError as error:
            return ToolResult.from_error(
                code=ToolErrorCode.EXECUTION_ERROR, message=str(error),
                execution_evidence=ToolExecutionEvidence.UNKNOWN,
            )


@tool(name="builtin.files.write_text", description="写入 UTF-8 文件，content 和 content_ref 必须二选一。原样保存已有结果时直接传来源 ref，无需逐页回读。修改前先读，append 为真时追加。", **WRITE)
async def write_text(
    path: WorkspacePath, content: str | None = None,
    content_ref: Annotated[str | None, Field(description="来源调用的 run_id:call_id，使用完整结果或已取全的网页正文")] = None,
    append: Annotated[bool, Field(strict=True)] = False, *, context: ToolContext,
) -> str | ToolResult:
    if content is None or content_ref is not None:
        return _error("content 与 content_ref 必须二选一，引用需由执行器解析", ToolErrorCode.INVALID_ARGUMENTS)
    return await _perform(context, _change, context, "write_text", path=path, content=content, append=append)


@tool(name="builtin.files.edit", description="先读取文件，再将唯一匹配的原文替换为新文本。", **WRITE)
async def edit(path: WorkspacePath, old_text: str, new_text: str, *, context: ToolContext) -> str | ToolResult:
    return await _perform(context, _change, context, "edit", path=path, old_text=old_text, new_text=new_text)


@tool(name="builtin.files.make_directory", description="创建目录及缺失的父目录。", **WRITE)
async def make_directory(path: WorkspacePath, *, context: ToolContext) -> str | ToolResult:
    return await _perform(context, _change, context, "make_directory", path=path)


@tool(name="builtin.files.move", description="移动普通文件到不存在的目标路径。先读取正文或用 builtin.files.info 的 checksum=true 核对版本。", **WRITE)
async def move(path: WorkspacePath, destination: WorkspacePath, *, context: ToolContext) -> str | ToolResult:
    return await _perform(context, _change, context, "move", path=path, destination=destination)


@tool(name="builtin.files.copy", description="复制普通文件到不存在的目标路径。", **WRITE)
async def copy(path: WorkspacePath, destination: WorkspacePath, *, context: ToolContext) -> str | ToolResult:
    return await _perform(context, _change, context, "copy", path=path, destination=destination)


@tool(name="builtin.files.delete", description="删除文件或空目录，禁止递归删除。文件需先读取正文或用 builtin.files.info 的 checksum=true 核对版本。", **WRITE)
async def delete(path: WorkspacePath, *, context: ToolContext) -> str | ToolResult:
    return await _perform(context, _change, context, "delete", path=path)
