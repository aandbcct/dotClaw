"""按名称查看或启用本次运行可用的任务授权。"""

import json

from dotclaw.common.tool_replay import ToolSideEffect
from dotclaw.tools.base import ToolContext
from dotclaw.tools.decorator import tool
from dotclaw.tools.task_grants import AUTHORIZE, template_version


@tool(
    name=AUTHORIZE,
    description="批量处理文件或读取网页前，省略 template 查看受信任务授权，传入模板名可为本次运行申请范围内授权。不会加载工具，也不能跳过禁令和逐次确认。",
    side_effect=ToolSideEffect.NONE,
)
async def authorize(template: str | None = None, *, context: ToolContext) -> str:
    if template is None:
        data = {key: item.model_dump(mode="json", exclude={"agents"}) for key, item in context.task_templates.items()}
        return json.dumps({"templates": data}, ensure_ascii=False, separators=(",", ":"))
    selected = context.task_templates[template]
    return json.dumps({
        "run_id": context.agentrun_id, "template": template,
        "version": template_version(template, selected),
    }, ensure_ascii=False, separators=(",", ":"))
