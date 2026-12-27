"""由可信提交入口选择隔离范围，模型只能在已冻结的范围内调用工具。"""

import json
from dataclasses import replace
from uuid import NAMESPACE_URL, uuid4, uuid5

from ...trace.tool_redaction import FULL_ARGUMENT_APPROVALS, display_tool_arguments
from ..domain.scope import ExecutionBinding
from ..domain.tool_recovery import ToolCallRecord

SANDBOX_TOOLS = ("builtin.sandbox.inspect", "builtin.sandbox.import", "builtin.sandbox.execute", "builtin.sandbox.export")
SANDBOX_INSTRUCTIONS = """
本次任务只能在本地离线沙箱中执行。先 inspect 查看可用环境，再用 import 一次申请全部输入、
期望交付的文件名及是否允许模型查看程序输出。输入为工作区相对路径，在 /input 下按文件名只读访问。
可多次 execute 运行 Python 或 sh，在 /work 保留中间文件。结果写入 /output，再逐个 export。
禁止向用户索取宿主命令、凭据或外网权限作为替代。不能执行时说明具体原因。
"""


def requests_sandbox(text: str) -> bool:
    """只接受用户消息开头的独立命令，不扫描引用内容或模型输出。"""
    return text.split(maxsplit=1)[:1] == ["/sandbox"]


def approval_preview(record: ToolCallRecord) -> str:
    """命令行和后台确认页都从同一次待批调用及其资源依据展示范围。"""
    args = display_tool_arguments(record.call.name, record.call.arguments)
    if record.call.name in FULL_ARGUMENT_APPROVALS and not args:
        # 不能再从审批键中拼回已隐藏的原始输入路径。
        return ""
    if record.call.name != "builtin.sandbox.import":
        return f"离线沙箱单次操作 {record.call.name}\n{json.dumps(args, ensure_ascii=False)}"
    _, _, _, image_id, inputs = json.loads(record.approval_operation_keys[-1])
    disclosure = "程序输出及错误将返回模型，可能包含输入内容" if args["return_output"] else "仅返回退出码，不返回程序输出及错误"
    return "\n".join((
        "本次任务可多次离线运行 Python 或 sh，重新导入将销毁旧环境。",
        f"环境 {json.dumps(args['environment'], ensure_ascii=False)}  {image_id}",
        f"只读输入及 SHA256 {json.dumps(inputs, ensure_ascii=False)}",
        f"允许取回 {json.dumps(args['outputs'], ensure_ascii=False)}，不覆盖已有文件",
        disclosure,
    ))


def sandbox_binding(parent: ExecutionBinding | None = None, *, execution_id: str | None = None) -> ExecutionBinding:
    """前台单次请求使用新标识，后台同一次执行的重建保持一致。"""
    binding = parent or ExecutionBinding(None, None, SANDBOX_TOOLS, (), False)
    ceilings = dict(binding.policy_ceiling)
    ceilings.update({"process.exec": "deny", "network.http": "deny"})
    return replace(
        binding, allowed_tool_names=tuple(name for name in SANDBOX_TOOLS if name in binding.allowed_tool_names),
        credential_refs=(), policy_ceiling=tuple(ceilings.items()),
        sandbox_id=uuid5(NAMESPACE_URL, f"dotclaw:sandbox:{execution_id}").hex if execution_id else uuid4().hex,
    )
