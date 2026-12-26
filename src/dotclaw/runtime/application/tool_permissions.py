"""运行冻结授权与当前角色授权的交集。"""

from collections.abc import Callable

from ..domain.facts import AgentPolicySnapshot
from ..domain.scope import ExecutionBinding


NON_BUSINESS_TOOLS = frozenset({
    "builtin.tools.authorize", "builtin.results.read", "builtin.results.search",
    "delegate", "builtin.tools.discover", "builtin.tools.load", "builtin.memory.lookup", "builtin.memory.change",
})


def supports_result_reference(name: str) -> bool:
    """涉及专属授权和临时取材的结果必须从原业务入口复查。"""
    return name != "delegate" and not name.startswith((
        "builtin.memory.", "builtin.tools.", "builtin.results.", "builtin.awareness.", "builtin.assistant.history_",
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
