"""从既有 AgentIdentity 和配置冻结 Runtime v4 执行策略。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from ...agent.identity import AgentIdentity
from ...config.settings import Config
from ...config.settings import RouterConfig
from ...orchestration.registry import AgentRegistry
from ...tools.base import ToolDefinition as LegacyToolDefinition
from ...tools.executor import ToolExecutor
from ..application.dto import RunRequest, ToolDefinition
from ..application.ports import RunPolicyPort, RunRepository
from ..application.sandbox import SANDBOX_INSTRUCTIONS, SANDBOX_TOOLS
from ..application.tool_permissions import can_delegate_to
from ..domain.facts import AgentPolicySnapshot


class AgentPolicyResolver(RunPolicyPort):
    """将 Agent 配置解析为一次 Run 不可变策略快照的适配器。"""

    def __init__(
        self,
        identity: AgentIdentity,
        config: Config,
        executor: ToolExecutor,
        project_root: Path,
        agent_registry: AgentRegistry | None = None,
        router_config: RouterConfig | None = None,
        run_repository: RunRepository | None = None,
    ) -> None:
        """绑定一个 Agent 的身份、配置和工具注册表。"""
        self._run_repository = run_repository
        self._identity: AgentIdentity = identity
        self._config: Config = config
        self._executor: ToolExecutor = executor
        self._project_root: Path = project_root
        self._agent_registry: AgentRegistry | None = agent_registry
        self._router_config: RouterConfig | None = router_config

    async def resolve(self, request: RunRequest) -> AgentPolicySnapshot:
        """冻结身份、模型、工具定义、提示词和上下文预算。"""
        identity: AgentIdentity = self._resolve_identity(request.agent_id)
        tools: tuple[ToolDefinition, ...] = tuple(
            ToolDefinition(definition.name, definition.description, definition.parameters)
            for definition in self._allowed_definitions(identity)
        ) if "tools" in request.profile.context_slots else ()
        if request.execution_binding is None or request.execution_binding.artifact_root is None:
            tools = tuple(tool for tool in tools if tool.name != "builtin.background.save_artifact")
        if request.execution_binding is not None:
            allowed = set(request.execution_binding.allowed_tool_names)
            tools = tuple(tool for tool in tools if tool.name in allowed)
        isolated = request.execution_binding is not None and request.execution_binding.sandbox_id is not None
        tools = tuple(tool for tool in tools if (tool.name in SANDBOX_TOOLS) == isolated)
        if isolated and not {"builtin.sandbox.import", "builtin.sandbox.execute"} <= {tool.name for tool in tools}:
            raise ValueError("当前身份未启用隔离执行工具，请检查沙箱角色授权")
        if not request.memory_input:
            tools = tuple(t for t in tools if t.name not in {"builtin.memory.lookup", "builtin.memory.change"})
        elif not request.memory_input.get("session"):
            tools = tuple(t for t in tools if t.name != "builtin.memory.change")
        resource_policy = self._executor.policy_snapshot(identity.agent_id)
        lookup_parents = []
        if request.parent_run_id is not None and (request.execution_binding is not None or request.memory_input):
            if self._run_repository is None:
                raise ValueError("无法读取父运行冻结策略")
            parent = await self._run_repository.find_run(request.parent_run_id)
            if parent is None:
                raise ValueError("找不到委派父运行")
            if request.execution_binding is not None:
                parent_policy = dict(parent.policy.policy_data.get("resource_policy", {}))
                ancestors = parent_policy.pop("parents", [])
                resource_policy["parents"] = [*ancestors, {**parent_policy, "agent_id": parent.agent_id}]
            else:
                # 前台委派没有文件绑定，仅对记忆查询跟随祖先撤权，保留原业务工具策略。
                lookup_parents = [*parent.policy.policy_data.get("lookup_parents", []), parent.agent_id]

        names = {tool.name for tool in tools}
        if (not isolated and "tools" in request.profile.context_slots and "available_agents" in request.profile.context_slots
                and "delegate" in self._executor.granted_tool_names(identity.agent_id)
                and (request.execution_binding is None or "delegate" in request.execution_binding.allowed_tool_names)
                and self._agent_registry is not None
                and any(can_delegate_to(names, identity.agent_id, target.agent_id,
                                        target.context_slot_ids, self._executor.granted_tool_names)
                        for target in self._agent_registry.list_all())):
            tools += (ToolDefinition("delegate", "将任务交给可用子 Agent。", {
                "type": "object",
                "properties": {key: {"type": "string"} for key in ("target_agent_id", "title", "objective")},
                "required": ["target_agent_id", "title", "objective"],
            }),)
        identity_version: str = _identity_version(identity)
        model_name: str = request.model_id
        if not model_name:
            raise ValueError("RunRequest 缺少 Session 冻结的 model_id")
        context_window, tokenizer_encoding = self._model_budget_settings(model_name)
        compaction_model, compaction_tokenizer = resolve_compaction_settings(
            model_name, self._router_config
        )
        system_prompt = request.profile.system_instructions
        if isolated:
            system_prompt += SANDBOX_INSTRUCTIONS
        return AgentPolicySnapshot(
            agent_id=identity.agent_id,
            identity_version=identity_version,
            model_id=model_name,
            max_iterations=request.profile.max_iterations,
            policy_data={
                "system_prompt": system_prompt,
                "tool_correction": {"version": 1, "repeat_failure_limit": identity.tool_repeat_failure_limit},
                "tools": [tool.to_dict() for tool in tools],
                "default_tool_names": [tool.name for tool in tools if isolated or tool.name in identity.default_tools],
                "resource_policy": resource_policy,
                **({"lookup_parents": lookup_parents} if lookup_parents else {}),
                "project_root": str(self._project_root),
                "max_context_tokens": self._config.agent.max_context_tokens,
                "context_window": context_window,
                "tokenizer_encoding": tokenizer_encoding,
                "context_compaction_model": compaction_model,
                "context_compaction_tokenizer_encoding": compaction_tokenizer,
                "allow_model_fallback": request.profile.allow_model_fallback,
            },
        )

    def _resolve_identity(self, agent_id: str) -> AgentIdentity:
        """解析主 Agent 或登记的 delegation target Identity。"""
        if agent_id == self._identity.agent_id:
            return self._identity
        if self._agent_registry is None:
            raise ValueError(f"策略端口未装配 Agent {agent_id}")
        identity: AgentIdentity | None = self._agent_registry.get(agent_id)
        if identity is None:
            raise ValueError(f"未找到 delegation target Agent {agent_id}")
        return identity

    def _allowed_definitions(self, identity: AgentIdentity) -> list[LegacyToolDefinition]:
        """冻结注册表中角色可调用的定义，与常驻偏好无关。"""
        allowed = set(self._executor.granted_tool_names(identity.agent_id))
        return [item for item in self._executor.snapshot_definitions() if item.name in allowed]

    def _model_budget_settings(self, model_name: str) -> tuple[int, str]:
        """冻结模型窗口与显式 Tokenizer 编码；未配置时拒绝由后续预算端口处理。"""
        if self._router_config is None:
            return self._config.agent.max_context_tokens, ""
        model = self._router_config.models.get(model_name)
        if model is None:
            return self._config.agent.max_context_tokens, ""
        return model.context_window, model.tokenizer_encoding


def _identity_version(identity: AgentIdentity) -> str:
    """根据身份约束生成稳定版本，供 scoped cache 隔离。"""
    source = repr(identity).encode("utf-8")
    return hashlib.sha256(source).hexdigest()[:16]


def resolve_compaction_settings(
    model_name: str,
    router_config: RouterConfig | None,
) -> tuple[str, str]:
    """确定性解析上下文压缩模型与 Tokenizer 编码（开发计划阶段4 修改项5）。

    优先级：RouterConfig 中该模型项 -> 回退到请求模型名；
    Tokenizer 编码缺失时回退空串，由预算端口在真正需要时拒绝。去除原硬编码的魔法字符串。
    """
    if router_config is None:
        return model_name, ""
    model = router_config.models.get(model_name)
    if model is None:
        return model_name, ""
    return model.model_id, model.tokenizer_encoding
