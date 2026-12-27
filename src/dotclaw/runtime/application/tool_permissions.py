"""运行冻结授权与当前角色授权的交集。"""

from collections.abc import Callable
from hashlib import sha256

from ..domain.facts import AgentPolicySnapshot, JSONMap, ToolCall
from ..domain.scope import ExecutionBinding


NON_BUSINESS_TOOLS = frozenset({
    "builtin.tools.authorize", "builtin.results.read", "builtin.results.search",
    "delegate", "builtin.tools.discover", "builtin.tools.load", "builtin.memory.lookup", "builtin.memory.change",
})


def writes_reference(call: ToolCall) -> bool:
    return call.name == "builtin.files.write_text" and call.arguments.get("content_ref") is not None


def needs_approval_preview(call: ToolCall) -> bool:
    """这些操作仅靠模型参数无法核对实际来源或授权范围。"""
    return writes_reference(call) or call.name in {
        "builtin.web.read", "builtin.web.download", "builtin.results.read",
        "builtin.results.search", "builtin.tools.authorize",
    }


def checked_approval_preview(data: JSONMap, live: str | None = None) -> str:
    """按首次预检的完整内容核验展示副本，旧的截短预览没有此凭据。"""
    preview = live if live is not None else data.get("approval_preview")
    if not isinstance(preview, str) or not preview.strip():
        return ""
    return preview if data.get("approval_preview_sha256") == sha256(preview.encode()).hexdigest() else ""


def supports_result_reference(name: str, *, same_run: bool = False) -> bool:
    """涉及专属授权和临时取材的结果必须从原业务入口复查。"""
    if name.startswith("builtin.browser."):
        # 大页面仅供原运行分段读取，页面版本、操作回执和许可不能转成跨轮引用。
        return same_run and name in (
            "builtin.browser.open", "builtin.browser.observe", "builtin.browser.act", "builtin.browser.extract",
        )
    return name != "delegate" and not name.startswith((
        "builtin.memory.", "builtin.tools.", "builtin.results.", "builtin.awareness.", "builtin.assistant.history_",
        "builtin.sandbox.",
    ))


def effective_tool_names(
    policy: AgentPolicySnapshot,
    binding: ExecutionBinding | None,
    grants: Callable[[str], tuple[str, ...]] | None,
) -> set[str]:
    """恢复时只收窄冻结上限，后台子运行同时受祖先当前权限限制。"""
    names = {item["name"] for item in policy.policy_data.get("tools", [])}
    if binding is not None:
        names.intersection_update(binding.allowed_tool_names)
    if grants is not None:
        names.intersection_update(grants(policy.agent_id))
        if "builtin.memory.lookup" in names and any(
            "builtin.memory.lookup" not in grants(parent) for parent in policy.policy_data.get("lookup_parents", ())
        ):
            names.remove("builtin.memory.lookup")
        resource_policy = policy.policy_data.get("resource_policy")
        if isinstance(resource_policy, dict):
            for parent in resource_policy.get("parents", []):
                names.intersection_update(grants(parent["agent_id"]))
    return names


def can_delegate_to(
    parent_tools: set[str],
    parent_id: str,
    target_id: str,
    target_slots: tuple[str, ...] | None,
    grants: Callable[[str], tuple[str, ...]],
) -> bool:
    """仅有委派入口或子运行禁用工具槽时，没有可共享的业务能力。"""
    return (
        target_id != parent_id
        and (target_slots is None or "tools" in target_slots)
        and bool((parent_tools - NON_BUSINESS_TOOLS).intersection(grants(target_id)))
    )
