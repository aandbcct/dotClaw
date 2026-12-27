"""把受信授权模板与一次运行的成功回执绑定。"""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from .capability import CapabilityRequest, ResourceKind
from .policy import PolicyDecision, PolicyScope

if TYPE_CHECKING:
    from ..config.settings import TaskTemplate
    from .base import ToolExecutionContext

AUTHORIZE = "builtin.tools.authorize"


def template_version(name: str, template: TaskTemplate) -> str:
    raw = json.dumps([name, template.model_dump(mode="json")], sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode()).hexdigest()


def covers_operation(
    context: ToolExecutionContext, name: str, requests: list[CapabilityRequest], scopes: list[PolicyScope],
) -> bool:
    """仅全局普通询问可由任务授权满足，角色和执行绑定显式收窄优先。"""
    if not requests or any(
        scope.agent_rules.get(request.profile) is PolicyDecision.ASK
        for scope in scopes for request in requests
    ):
        return False
    binding = context.execution_binding
    base = Path(binding.workspace_root if binding and binding.workspace_root else scopes[0].workspace_root).resolve()
    for key, template in context.task_templates.items():
        if name not in template.tools or template_version(key, template) not in context.active_task_grants:
            continue
        # 真实目标逐项匹配同一模板，不能把两份授权拼接成一次越界移动。
        root = base / (template.root or ".")
        if root != root.resolve():
            continue
        if all(
            (request.kind in (ResourceKind.FILE_READ, ResourceKind.FILE_WRITE)
             and Path(request.absolute_path).is_relative_to(root))
            or (request.kind is ResourceKind.WEB_READ and request.host in template.hosts)
            for request in requests
        ):
            return True
    return False
