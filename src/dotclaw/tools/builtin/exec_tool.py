"""Shell 命令工具；进程树所有权、超时和取消统一委托监管器。"""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Annotated

from dotclaw.tools.process_supervisor import ProcessSupervisor

from pydantic import Field

from dotclaw.common.tool_replay import ToolExecutionEvidence
from dotclaw.tools.base import ToolContext, ToolErrorCode, ToolResult
from dotclaw.tools.decorator import ToolPolicy, tool


@tool(
    name="builtin.process.execute",
    description="执行一条 Shell 命令。危险操作，执行前需用户确认。",
    policy=ToolPolicy.PROCESS,
    needs_approval=True,
    timeout=60.0,
)
async def execute(command: Annotated[str, Field(description="要执行的命令")], *, context: ToolContext) -> ToolResult:
    """执行命令，资源退出和超时统一交给本次调用的进程监管器。"""
    result = await ProcessSupervisor().run(command, context.timeout)
    output = json.dumps(asdict(result), ensure_ascii=False)
    if result.exit_code != 0:
        return ToolResult.from_error(
            code=ToolErrorCode.EXECUTION_ERROR, message=output, execution_evidence=ToolExecutionEvidence.RETURNED,
        )
    return ToolResult(output=output, execution_evidence=ToolExecutionEvidence.RETURNED)
