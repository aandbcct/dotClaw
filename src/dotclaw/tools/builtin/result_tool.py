"""允许模型分页读取或检索已授权的工具结果。"""

import json
from typing import Annotated

from pydantic import Field

from dotclaw.common.tool_replay import ToolReplayPolicy, ToolSideEffect
from dotclaw.tools.base import ToolContext
from dotclaw.tools.decorator import tool
from dotclaw.tools.result_tools import RESULT_TOOLS

Ref = Annotated[str, Field(min_length=3, description="执行记录里的 run_id:call_id")]
Offset = Annotated[int, Field(strict=True, ge=0, description="从零开始的字符偏移")]
_READ = dict(
    side_effect=ToolSideEffect.NONE, replay_policy=ToolReplayPolicy.SAFE_RETRY,
    replay_contract_version="1", recovery_max_retries=2,
)


@tool(name=RESULT_TOOLS[0], description="按引用读取本次或同一会话此前工具的原始结果，可分页。引用不代表权限。", **_READ)
async def read_result(
    ref: Ref, offset: Offset = 0, limit: Annotated[int, Field(strict=True, ge=1, le=4000)] = 3000,
    *, context: ToolContext,
) -> str:
    result = context.stored_result
    text = result.output
    part = text[offset:offset + limit]
    return json.dumps({
        "ref": ref, "tool": result.name, "status": result.status, "offset": offset,
        "total": len(text), "has_more": offset + len(part) < len(text), "text": part,
    }, ensure_ascii=False, separators=(",", ":"))


@tool(name=RESULT_TOOLS[1], description="在同一会话的指定工具结果里查找字面文本，返回片段及字符偏移。", **_READ)
async def search_result(
    ref: Ref, query: Annotated[str, Field(min_length=1, max_length=128)], offset: Offset = 0, *,
    context: ToolContext,
) -> str:
    result = context.stored_result
    text = result.output
    matches = []
    index = text.find(query, offset)
    while index >= 0 and len(matches) < 10:
        matches.append({"offset": index, "text": text[max(index - 64, 0):index + len(query) + 64]})
        index = text.find(query, index + len(query))
    return json.dumps({
        "ref": ref, "tool": result.name, "status": result.status, "matches": matches,
        "has_more": index >= 0, "next_offset": index if index >= 0 else None,
    }, ensure_ascii=False, separators=(",", ":"))
