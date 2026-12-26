"""审批后在本机隔离汇总单个工作区 CSV 文件。"""

import json
import os
from pathlib import Path
from typing import Annotated

from pydantic import Field

from dotclaw.common.tool_replay import ToolExecutionEvidence
from dotclaw.runtime.domain.scope import RunScopeKind
from dotclaw.tools.base import ToolContext, ToolErrorCode, ToolResult
from dotclaw.tools.decorator import ToolPolicy, tool
from dotclaw.tools.sandbox.csv_summary import DockerError, summarize


@tool(
    name="builtin.sandbox.summarize_csv",
    description="在本地 Docker 中汇总一份不超过 1 MiB 的 UTF-8 CSV，仅返回数据行数和列数，首行为表头。",
    policy=ToolPolicy.WORKSPACE_READ,
    needs_approval=True,
    timeout=30.0,
)
async def summarize_csv(
    path: Annotated[str, Field(description="工作区内的 CSV 文件路径")], *, context: ToolContext,
) -> ToolResult:
    binding = context.execution_binding
    source = Path(path)
    roots = [Path(root) for root in (
        binding.workspace_root if binding else None,
        (context.frozen_policy or {}).get("workspace_root"),
    ) if root]
    try:
        # 与执行器按最终绝对路径生成的单一读审批键一致，禁止复用其他调用的许可。
        key = json.dumps(["file.read", os.path.normcase(path)], ensure_ascii=False, separators=(",", ":"))
        if (
            not context.approved or context.approval_operation_keys != (key,)
            or not source.is_absolute() or not roots or source.resolve() != source
            or any(not source.is_relative_to(root.resolve()) for root in roots)
            or (context.scope and context.scope.kind is RunScopeKind.BACKGROUND)
            or (binding and binding.file_guard_required)
            or (binding and binding.artifact_root and source.is_relative_to(Path(binding.artifact_root).resolve()))
        ):
            raise PermissionError
        result = await summarize(source)
    except PermissionError:
        return ToolResult.from_error(code=ToolErrorCode.POLICY_DENIED, message="不允许隔离读取此文件",
                                     execution_evidence=ToolExecutionEvidence.NOT_STARTED)
    except ValueError:
        return ToolResult.from_error(code=ToolErrorCode.INVALID_ARGUMENTS, message="CSV 文件类型、大小或格式不符合要求")
    except TimeoutError:
        return ToolResult.from_error(code=ToolErrorCode.TIMEOUT, message="隔离汇总超时")
    except DockerError as error:
        return ToolResult.from_error(code=ToolErrorCode.EXECUTION_ERROR, message=str(error))
    except OSError:
        return ToolResult.from_error(code=ToolErrorCode.EXECUTION_ERROR, message="无法读取 CSV 文件或创建私有快照")
    return ToolResult(output=json.dumps(result))
