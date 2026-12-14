"""Agent 角色卡声明行为与常驻偏好，工具授权由宿主的 RBAC 统一解析。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class AgentIdentity:
    """Agent 角色声明式约束 —— 纯数据，零运行时依赖。

    Identity 定义三个维度的约束：
    1. 身份：id + name（注入 system prompt 占位符）
    2. 常驻偏好：default_tools（空列表表示无常驻工具）
    3. 行为：system_prompt_template + max_loop_steps
    """

    # ── 身份标识 ──
    agent_id: str
    """Agent 唯一标识。用于配置文件定位、session 命名空间等。"""

    agent_name: str = ""
    """Agent 显示名称，会注入 system prompt ({agent_name} 占位符)。"""

    default_tools: list[str] = field(default_factory=list)
    """首轮常驻工具名，不能扩大角色授权。"""

    # ── 行为约束 ──
    agent_prompt: str = ""
    """Agent 级 system prompt 模板。
    支持 {agent_name} / {workspace} 占位符。
    "" 表示回退到 config.agent.system_prompt。"""

    max_loop_steps: int = 10
    """ReAct 循环最大迭代次数。"""

    tool_repeat_failure_limit: int = 3
    """同一工具和规范化参数的连续执行失败上限。"""

    workspace: str = ""
    """工作目录。用于 system prompt 中 {workspace} 占位符替换。"""

    # ── 元数据 ──
    description: str = ""
    """Agent 用途描述，用于 human-readable 展示。"""

    tags: list[str] = field(default_factory=list)
    """标签，未来用于 Agent 路由。"""

    # ── A2A AgentCard ──
    capabilities: list[str] = field(default_factory=list)
    """能力标签。对标 A2A AgentCard.skills。
    示例：["web_search", "code_generation", "file_ops", "memory_retrieval"]。
    用于父 Agent 决定 spawn 哪个子 Agent。"""

    input_modes: list[str] = field(default_factory=lambda: ["text"])
    """支持的输入模式。对标 A2A AgentCard.defaultInputModes。
    示例：["text", "file", "structured_data"]。"""

    output_modes: list[str] = field(default_factory=lambda: ["text"])
    """支持的输出模式。对标 A2A AgentCard.defaultOutputModes。
    示例：["text", "file", "structured_data"]。"""

    context_slot_ids: tuple[str, ...] | None = None
    """Agent Owner 显式启用的 Context Slot；None 时使用 Context 组合根的默认计划。"""

    # ── 方法 ──

    def resolve_system_prompt(self) -> str:
        """用 Identity 字段替换 system_prompt_template 中的占位符。

        占位符：{agent_name} / {workspace}

        Returns:
            替换后的 system prompt 文本。template 为空时返回 ""（由调用方回退到 config）。
        """
        template = self.agent_prompt
        if not template:
            return ""
        return template.format(
            agent_name=self.agent_name,
            workspace=self.workspace,
        )

# ============================================================================
# load_agent_config — 从 YAML 加载 AgentIdentity
# ============================================================================

def _find_project_root() -> Path:
    """从 dotClaw 模块位置向上找到项目根目录（包含 config.yaml）。"""
    import dotclaw
    return Path(dotclaw.__file__).parent.parent.parent


def load_agent_config(
    agent_id: str = "default",
    path: str | Path | None = None,
) -> AgentIdentity:
    """从 {agent_id}.yaml 加载 AgentIdentity。

    路径解析：
    - 指定 path 时使用指定路径（绝对路径或相对于项目根目录）
    - 未指定时按约定路径：.dotclaw/agentConfig/{agent_id}.yaml
    - 支持 ${ENV_VAR} 环境变量展开
    - 配置不存在时返回无常驻工具的身份，错误配置显式报错

    Args:
        agent_id: Agent 标识，用于定位配置文件（默认 "default"）
        path: 显式配置文件路径，可选（优先级高于 agent_id）

    Returns:
        AgentIdentity 实例
    """
    if path is not None:
        if Path(path).is_absolute():
            config_path = Path(path)
        else:
            config_path = _find_project_root() / path
    else:
        config_path = _find_project_root() / ".dotclaw" / "agentConfig" / f"{agent_id}.yaml"

    if not config_path.exists():
        return AgentIdentity(agent_id=agent_id)

    with open(config_path, encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    if not isinstance(raw, dict):
        raise ValueError(f"角色卡必须是 YAML 映射: {config_path}")
    if "allowed_tools" in raw or "policy_rules" in raw:
        raise ValueError(f"角色卡尚未迁移到 RBAC: {config_path}")

    # 环境变量展开
    from ..common.utils import expand_env_vars
    raw = expand_env_vars(raw)
    # 显式角色卡必须声明自己的身份，缺失时不能沿用查找参数对应的权限。
    configured_id = raw.get("agent_id")
    if not isinstance(configured_id, str) or not configured_id.strip():
        raise ValueError(f"角色卡 agent_id 必须是非空字符串: {config_path}")

    raw_context_slot_ids = raw.get("context_slot_ids")
    context_slot_ids: tuple[str, ...] | None = (
        tuple(item for item in raw_context_slot_ids if isinstance(item, str))
        if isinstance(raw_context_slot_ids, list) and all(isinstance(item, str) for item in raw_context_slot_ids)
        else None
    )
    default_tools = raw.get("default_tools", [])
    if not isinstance(default_tools, list) or not all(isinstance(name, str) and name.strip() for name in default_tools):
        raise ValueError(f"default_tools 必须是工具名列表: {config_path}")
    max_loop_steps = raw.get("max_loop_steps", 10)
    tool_repeat_failure_limit = raw.get("tool_repeat_failure_limit", 3)
    for field_name, value, minimum in (
        ("max_loop_steps", max_loop_steps, 0),
        ("tool_repeat_failure_limit", tool_repeat_failure_limit, 1),
    ):
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            raise ValueError(f"{field_name} 必须是大于等于 {minimum} 的整数")
    return AgentIdentity(
        agent_id=configured_id,
        agent_name=str(raw.get("agent_name", "DotClaw")),
        workspace=str(raw.get("workspace", ".")),
        default_tools=default_tools,
        max_loop_steps=max_loop_steps,
        tool_repeat_failure_limit=tool_repeat_failure_limit,
        agent_prompt=str(raw.get("agent_prompt", "")),
        description=str(raw.get("description", "")),
        tags=list(raw.get("tags", [])),
        capabilities=list(raw.get("capabilities", [])),
        input_modes=list(raw.get("input_modes", ["text"])),
        output_modes=list(raw.get("output_modes", ["text"])),
        context_slot_ids=context_slot_ids,
    )
