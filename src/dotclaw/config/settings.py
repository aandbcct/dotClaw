"""配置模块：YAML 配置加载 + Phase 2 路由配置（Phase 5 升级）"""

from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

logger = logging.getLogger("dotclaw.config")


# ── Tool v1 阶段二：旧 builtin 工具名 → 新规范名的一次性迁移映射 ──
_BUILTIN_NAME_MIGRATION: dict[str, str] = {
    "read_file": "builtin.files.read_text",
    "write_file": "builtin.files.write_text",
    "list_dir": "builtin.files.list_directory",
    "exec": "builtin.process.execute",
    "system_info": "builtin.system.get_info",
    "get_time": "builtin.system.get_time",
}


def _migrate_tool_names(names: list[str]) -> list[str]:
    """将旧工具名迁移为新规范名，返回去重后的新列表。

    规则（开发计划阶段二·兼容与配置迁移）：
    - 旧名按映射表转换为新名；未命中映射的名称原样保留（如 'python'）。
    - 同一旧名/新名同时出现时，以新名设置为准（旧名丢弃）并记录警告。
    - 不新增代码读取旧名；迁移仅在加载时发生。
    """
    migrated: list[str] = [
        _BUILTIN_NAME_MIGRATION.get(name, name) for name in names
    ]
    seen: set[str] = set()
    result: list[str] = []
    for old, new in zip(names, migrated):
        if new in seen:
            logger.warning(
                "工具名 '%s' 与已迁移名 '%s' 冲突，已以新名为准", old, new
            )
            continue
        seen.add(new)
        if new != old:
            logger.warning("工具名 '%s' 已迁移为 '%s'，请更新配置", old, new)
        result.append(new)
    return result


# Tool v1 阶段三：合法的策略决策值（YAML 书写校验用）。
_VALID_POLICY_DECISIONS = ("allow", "ask", "deny")


def _parse_tool_policy(policy_raw: dict[str, Any]) -> "ToolPolicyConfig":
    """解析 tools.policy 配置为 ToolPolicyConfig。

    未提供的字段留空，由工厂装配时回退到设计默认值（default_policy_scope）。
    非法的决策值会被跳过并告警，避免错误配置悄悄放行或拒绝。
    """
    if not isinstance(policy_raw, dict):
        return ToolPolicyConfig()

    rules: dict[str, str] = {}
    for key, value in (policy_raw.get("rules") or {}).items():
        if isinstance(value, str) and value.lower() in _VALID_POLICY_DECISIONS:
            rules[key] = value.lower()
        else:
            logger.warning("工具策略规则 '%s' 的值为 '%s'，非法，已忽略", key, value)

    return ToolPolicyConfig(
        workspace_root=policy_raw.get("workspace_root", "."),
        rules=rules,
        denied_paths=list(policy_raw.get("denied_paths", []) or []),
        allowed_mcp_servers=list(policy_raw.get("allowed_mcp_servers", []) or []),
    )


def _coerce_network_enabled(value: Any, service: str) -> bool:
    """把 services 的 enabled 开关强制为 bool；仅接受真实布尔值。

    字符串 "false"/"true"、整数 1/0 等均会被显式告警并按关闭处理，避免
    ``bool("false") == True`` 这类意外启用（开发计划 §2.3）。
    """
    if isinstance(value, bool):
        return value
    logger.warning(
        "tools.network.%s.enabled 必须是布尔值，当前值 %r 将被视为 false",
        service,
        value,
    )
    return False


def _parse_network_tools(raw: dict[str, Any]) -> "NetworkToolsConfig":
    """解析 tools.network 配置为 NetworkToolsConfig。

    仅读取各服务的 enabled 开关；端点/主机等由代码固定（开发计划 §2.3）。
    未提供的服务缺省关闭；非法 enabled 值告警并按关闭处理。
    """
    if not isinstance(raw, dict):
        return NetworkToolsConfig()
    return NetworkToolsConfig(
        tavily=NetworkServiceConfig(
            enabled=_coerce_network_enabled(
                (raw.get("tavily") or {}).get("enabled", False), "tavily"
            )
        ),
        open_meteo=NetworkServiceConfig(
            enabled=_coerce_network_enabled(
                (raw.get("open_meteo") or {}).get("enabled", False), "open_meteo"
            )
        ),
    )


def _find_project_root() -> Path:
    """从 dotClaw 模块位置向上找到项目根目录（包含 config.yaml）"""
    import dotclaw
    module_path = Path(dotclaw.__file__).parent  # src/dotclaw/
    return module_path.parent.parent  # 项目根目录


def _expand_env(value: Any) -> Any:
    """递归替换 ${ENV_VAR} 为环境变量值（委托 common.utils）"""
    from dotclaw.common.utils import expand_env_vars
    return expand_env_vars(value)


def _load_project_env(project_root: Path) -> None:
    """加载项目根目录的 .env，并覆盖同名系统环境变量。

    Provider 与配置中的 ${VAR} 共用同一进程环境；项目配置优先使用仓库根目录
    .env 的值，确保 CLI 行为不受机器级同名变量影响。
    """
    load_dotenv(dotenv_path=project_root / ".env", override=True)


# ============================================================
# P1 遗留 dataclass（保持后向兼容）
# ============================================================

@dataclass
class LLMClientConfig:
    provider: str = "qwen"
    api_key: str = ""
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    model: str = "qwen-plus"


@dataclass
class LLMConfig:
    clients: dict[str, LLMClientConfig] = field(default_factory=dict)
    fallbacks: list[str] = field(default_factory=list)
    retry_max_retries: int = 3
    retry_base_delay: float = 1.0
    stream: bool = True


@dataclass
class AgentConfig:
    system_prompt: str = "你是一个有用、诚实且友好的 AI 助手。"
    max_context_tokens: int = 8000
    keep_recent_messages: int = 10
    truncated_continue: bool = True   # v2: finish_reason="length" 时自动续跑
    rules: str = ""   # P3 新增：额外行为规则，追加到 system prompt


@dataclass
class ToolPolicyConfig:
    """Tool v1 阶段三：策略配置（总体设计 §7.1）。

    全局规则是安全上限，Agent 级策略只能收窄（由 PolicyEngine 强制）。
    缺省值由 tools.policy.default_policy_scope 提供；此处未显式给出的字段
    在工厂装配时回退到设计默认值。
    """

    workspace_root: str = "."
    # 档案名 -> allow/ask/deny（字符串，便于 YAML 书写）。
    rules: dict[str, str] = field(default_factory=dict)
    denied_paths: list[str] = field(default_factory=list)
    allowed_mcp_servers: list[str] = field(default_factory=list)


@dataclass
class NetworkServiceConfig:
    """单个固定网络服务的启用开关（开发计划 §2.3）。

    启用即代表用户对该服务的显式预授权；未启用则不会产生任何该服务的网络能力。
    """

    enabled: bool = False


@dataclass
class NetworkToolsConfig:
    """Tool v1 阶段一：固定网络服务配置（总体设计 §7.1）。

    默认两项均关闭，不产生可用的网络能力。端点、方法、认证方式属于 Provider 代码，
    不在此配置（开发计划 §2.1 / §2.3）。
    """

    tavily: NetworkServiceConfig = field(default_factory=NetworkServiceConfig)
    open_meteo: NetworkServiceConfig = field(default_factory=NetworkServiceConfig)


class SandboxJobGrant(BaseModel):
    """管理员为指定后台任务版本预先批准的固定资源。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1)
    environment: str
    image_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    inputs: list[str]
    outputs: list[str]
    return_output: bool


class SandboxSettings(BaseModel):
    """只能引用本机已有的受信环境，不接受来自程序的镜像或 Docker 选项。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    environments: dict[str, str] = Field(default_factory=lambda: {"python": "python:3.13-slim"})
    background_jobs: dict[str, SandboxJobGrant] = Field(default_factory=dict)


class TaskTemplate(BaseModel):
    """受信任务授权，只能满足指定身份、操作和资源范围内的普通询问。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    agents: tuple[str, ...] = Field(min_length=1)
    tools: tuple[str, ...] = Field(min_length=1)
    root: str | None = None
    hosts: tuple[str, ...] = ()
    preapproved: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def check_resources(self) -> "TaskTemplate":
        file_tools = {f"builtin.files.{operation}" for operation in (
            "read_text", "info", "find", "search", "list_directory", "make_directory",
            "write_text", "edit", "move", "copy",
        )}
        web_tools = {"builtin.web.read", "builtin.web.download"}
        if set(self.tools) - file_tools - web_tools:
            raise ValueError("任务授权只支持指定的文件操作和公开网页工具，删除须逐次审批")
        if set(self.tools) & (file_tools | {"builtin.web.download"}):
            if not self.root or PureWindowsPath(self.root).anchor or ".." in PureWindowsPath(self.root).parts:
                raise ValueError("任务授权必须指定工作区内的相对目录 root")
        if set(self.tools) & web_tools and (
            not self.hosts or any(not re.fullmatch(r"[a-z0-9.-]+", host) for host in self.hosts)
        ):
            raise ValueError("网页授权必须指定精确的小写主机名 hosts")
        return self


@dataclass
class BrowserConfig:
    enabled: bool = False
    sites: dict[str, dict] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("tools.browser.enabled 必须是布尔值")
        if self.enabled:
            from ..browser.session import validate_sites

            validate_sites(self.sites)


@dataclass
class ToolsConfig:
    # Phase 5 新增：source 级启停
    builtin_enabled: bool = True
    mcp_enabled: bool = True       # 是否启用 MCP（由 _build_mcp 检查）
    skill_enabled: bool = True      # Phase 5 预留，暂不消费

    # 危险命令审批列表（默认使用阶段二迁移后的新规范名）
    approval_commands: list[str] = field(default_factory=lambda: ["builtin.process.execute"])

    # 无人值守入口可显式预授权的策略档案；仅在最终策略为 ALLOW 时跳过声明式审批。
    unattended_allow_profiles: list[str] = field(default_factory=list)
    task_templates: dict[str, TaskTemplate] = field(default_factory=dict)

    # 单工具禁用列表（向后兼容旧 config.exec.enabled=false）
    disabled_tools: list[str] = field(default_factory=list)

    # exec 工具配置
    exec_timeout: float = 60.0

    # Tool v1 阶段一：固定网络服务配置（取代旧的 web_search_enabled）。
    network: NetworkToolsConfig = field(default_factory=NetworkToolsConfig)

    # Phase 6 新增：MCP 配置
    mcp_global: McpGlobalConfig = field(default_factory=lambda: McpGlobalConfig())
    mcp_servers: list[McpServerConfig] = field(default_factory=list)

    # Tool v1 阶段三：策略配置（全局上限 + 资源约束），缺省回退设计默认值。
    policy: "ToolPolicyConfig" = field(default_factory=lambda: ToolPolicyConfig())
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    sandbox: SandboxSettings = field(default_factory=SandboxSettings)


@dataclass
class McpGlobalConfig:
    """MCP 全局配置（默认值）"""
    startup_timeout: float = 4.0        # 握手超时（秒）
    tool_timeout: float = 60.0          # 工具调用超时（秒）
    restart_on_crash: bool = True       # 崩溃后是否自动重连
    max_restart_attempts: int = 3       # 最大重连次数


@dataclass
class McpServerConfig:
    """单个 MCP server 配置"""
    name: str = ""                      # server 名称（唯一标识）
    transport: str = "stdio"            # "stdio" | "streamable_http"

    # stdio 传输字段
    command: str = ""                   # 可执行命令
    args: list[str] = field(default_factory=list)

    # streamable_http 传输字段
    url: str = ""                       # HTTP endpoint
    headers: dict = field(default_factory=dict)  # 认证 headers

    # 覆盖全局配置（None 时使用全局默认）
    startup_timeout: float | None = None
    tool_timeout: float | None = None
    restart_on_crash: bool | None = None
    max_restart_attempts: int | None = None

    def get_startup_timeout(self, global_cfg: McpGlobalConfig) -> float:
        return self.startup_timeout if self.startup_timeout is not None else global_cfg.startup_timeout

    def get_tool_timeout(self, global_cfg: McpGlobalConfig) -> float:
        return self.tool_timeout if self.tool_timeout is not None else global_cfg.tool_timeout

    def get_restart_on_crash(self, global_cfg: McpGlobalConfig) -> bool:
        return self.restart_on_crash if self.restart_on_crash is not None else global_cfg.restart_on_crash

    def get_max_restart_attempts(self, global_cfg: McpGlobalConfig) -> int:
        return self.max_restart_attempts if self.max_restart_attempts is not None else global_cfg.max_restart_attempts

    def __post_init__(self):
        """M3 修复：dataclass 层面的基础校验"""
        if not self.name:
            raise ValueError("McpServerConfig.name 不能为空")
        if self.transport not in ("stdio", "streamable_http"):
            raise ValueError(f"不支持的 transport={self.transport}")


@dataclass
class SkillsConfig:
    """Phase 7 扩展：directory 支持列表 + enabled + skip_prefix"""
    directory: str | list[str] = "./skills"
    enabled: bool = True
    skip_prefix: str = "_"


@dataclass(frozen=True)
class SharedMemoryConfig:
    base_url: str
    instance_id: str
    app_id: str
    user_id: str
    client_id: str
    token_env: str

    def __post_init__(self) -> None:
        for name, value in vars(self).items():
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"shared_memory.{name} 必须是非空字符串")
            if "${" in value:
                raise ValueError(f"shared_memory.{name} 含未展开的环境变量")


@dataclass
class KnowledgeConfig:
    db_path: str = "./data/knowledge/knowledge.db"
    chunk_max_tokens: int = 500
    chunk_overlap_tokens: int = 50
    embedding_dimensions: int = 1024
    max_results: int = 5
    min_score: float = 0.1
    vector_weight: float = 0.7
    keyword_weight: float = 0.3

    def get_db_path(self, project_root: Path) -> Path:
        return project_root / self.db_path


@dataclass
class SessionConfig:
    directory: str = "./data/sessions"


@dataclass
class RuntimeConfig:
    """独立运行事实与控制账本目录。"""

    directory: str = "./data/runtime"


@dataclass
class PersonalTaskConfig:
    database_path: str = "./data/personal-assistant.sqlite3"
    timezone: str = "Asia/Shanghai"
    followup_enabled: bool = True
    native_notifications_enabled: bool = False
    web_origin: str = "http://127.0.0.1:8765"


@dataclass
class BackgroundConfig:
    enabled: bool = True
    model_id: str = ""
    max_concurrent: int = 2
    max_run_seconds: int = 1800
    workspace_root: str = "./data/background-workspace"


@dataclass
class EvalConfig:
    """评测 Dataset 存储配置（PR5：TraceToEvalCaseDraft 与目录 Dataset）。"""

    dataset_directory: str = "./data/datasets"
    """Dataset 根目录；经 _storage_root 解析为与 Session 相同的绝对根。"""


@dataclass
class SchedulerConfig:
    enabled: bool = True


@dataclass
class DebugConfig:
    level: str = "INFO"
    log_file: str = "./data/dotclaw.log"


@dataclass
class JournalConfig:
    """从 config.yaml 加载的 Journal 配置（含默认值）。"""
    trace_dir: str = "./data/sessions"
    snapshot_dir: str = "./data/snapshots"
    console: bool = True
    trace: bool = True
    snapshot: bool = True
    history: bool = True
    state: bool = True


@dataclass(frozen=True)
class PermissionRole:
    """一个权限角色的精确工具名和资源限制。"""

    tools: tuple[str, ...]
    rules: dict[str, str]


@dataclass
class RbacConfig:
    """宿主按受信身份查询唯一权限角色。"""

    bindings: dict[str, str] = field(default_factory=dict)
    roles: dict[str, PermissionRole] = field(default_factory=dict)

    def role_for(self, agent_id: str) -> PermissionRole:
        if agent_id not in self.bindings:
            raise ValueError(f"rbac.bindings 缺少身份 {agent_id}")
        return self.roles[self.bindings[agent_id]]


def _parse_rbac(raw: dict[str, Any]) -> RbacConfig:
    if not isinstance(raw, dict) or set(raw) - {"bindings", "roles"}:
        raise ValueError("rbac 仅接受 bindings 和 roles")
    bindings, roles = raw.get("bindings", {}), raw.get("roles", {})
    if not isinstance(bindings, dict) or not isinstance(roles, dict):
        raise ValueError("rbac.bindings 与 rbac.roles 必须是映射")
    result = RbacConfig(bindings=bindings)
    for name, role in roles.items():
        if (not isinstance(name, str) or not name.strip() or not isinstance(role, dict)
                or set(role) - {"tools", "rules"}):
            raise ValueError(f"rbac.roles 角色配置无效: {name}")
        tools, rules = role.get("tools"), role.get("rules", {})
        if not isinstance(tools, list) or not all(isinstance(tool, str) and tool.strip() and "*" not in tool for tool in tools):
            raise ValueError(f"rbac.roles.{name}.tools 必须为精确工具名列表")
        if not isinstance(rules, dict) or any(
            not isinstance(key, str) or not key.strip() or value not in _VALID_POLICY_DECISIONS
            for key, value in rules.items()
        ):
            raise ValueError(f"rbac.roles.{name}.rules 资源规则无效")
        result.roles[name] = PermissionRole(tuple(dict.fromkeys(tools)), rules)
    for agent_id, name in bindings.items():
        if (not isinstance(agent_id, str) or not agent_id.strip()
                or not isinstance(name, str) or name not in result.roles):
            raise ValueError(f"rbac.bindings 身份 {agent_id} 必须绑定一个已定义角色")
    return result


class ReadGrant(BaseModel):
    """仅由本机配置授予的精确读取范围。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    id: str
    agent_id: str
    server: str
    original_tool: str
    account_binding: str
    fixed_args: dict[str, JsonValue] = Field(default_factory=dict)
    page_arg: str | None = None
    sync_arg: str | None = None
    allowed_item_fields: list[str] = Field(min_length=1)
    min_interval_seconds: int = Field(gt=0)

    @model_validator(mode="after")
    def check_scope(self) -> "ReadGrant":
        dynamic = [key for key in (self.page_arg, self.sync_arg) if key is not None]
        for key in (self.id, self.agent_id, self.server, self.original_tool, self.account_binding,
                    *dynamic, *self.fixed_args, *self.allowed_item_fields):
            if not key.strip() or "*" in key:
                raise ValueError("读取授权必须指定非空的精确名称")
        # 固定过滤条件会进入来源配置。连接和认证信息只能在宿主 MCP 连接中配置。
        pending: list[JsonValue] = [self.fixed_args]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                for key, child in value.items():
                    if key.casefold().replace("-", "_") in {
                        "authorization", "headers", "api_key", "apikey", "password", "access_token",
                        "refresh_token", "client_secret", "cookie", "command", "script", "endpoint",
                    }:
                        raise ValueError("读取范围不得保存连接配置或凭据")
                    pending.append(child)
            elif isinstance(value, list):
                pending.extend(value)
        if len(set(dynamic)) != len(dynamic) or set(dynamic).intersection(self.fixed_args):
            raise ValueError("分页、增量和固定参数不得重叠")
        return self


class AwarenessConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    read_grants: list[ReadGrant] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_ids(self) -> "AwarenessConfig":
        if len({item.id for item in self.read_grants}) != len(self.read_grants):
            raise ValueError("读取授权 ID 不得重复")
        return self


@dataclass
class Config:
    llm: LLMConfig = field(default_factory=LLMConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    skills: SkillsConfig = field(default_factory=SkillsConfig)
    knowledge: KnowledgeConfig = field(default_factory=KnowledgeConfig)
    shared_memory: SharedMemoryConfig | None = None
    session: SessionConfig = field(default_factory=SessionConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    personal_tasks: PersonalTaskConfig = field(default_factory=PersonalTaskConfig)
    background: BackgroundConfig = field(default_factory=BackgroundConfig)
    eval: EvalConfig = field(default_factory=EvalConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    debug: DebugConfig = field(default_factory=DebugConfig)
    journal: JournalConfig = field(default_factory=JournalConfig)
    rbac: RbacConfig = field(default_factory=RbacConfig)
    awareness: AwarenessConfig = field(default_factory=AwarenessConfig)


# ============================================================
# P2 新增 — 路由配置 dataclass
# ============================================================

@dataclass
class ProviderRetryConfig:
    max_attempts: int = 3
    backoff_factor: float = 2.0


class LLMDriver(StrEnum):
    """LLM 供应商使用的通信协议。"""

    OPENAI_CHAT_COMPLETIONS = "openai_chat_completions"


@dataclass
class ProviderConfig:
    """供应商配置"""
    driver: LLMDriver
    api_key: str = ""
    base_url: str = "https://api.openai.com/v1"
    rate_limit: dict = field(default_factory=dict)
    circuit_breaker: dict = field(default_factory=dict)
    retry: ProviderRetryConfig = field(default_factory=ProviderRetryConfig)


# 标签模式下的标准默认标签（总体设计 §3.2）。
# 定义在 config 层（config 不依赖 llm），供 _parse_reasoning_config 使用。
_DEFAULT_REASONING_START = "<think>"
_DEFAULT_REASONING_END = "</think>"
_DEFAULT_RESPONSE_START = "<response>"
_DEFAULT_RESPONSE_END = "</response>"


@dataclass
class ModelReasoningConfig:
    """模型级推理输出配置（总体设计 §3.2）。

    mode 决定 Provider 如何识别 reasoning 与 response；tags 模式下可覆盖标签。
    mode=none（默认）保持旧模型的普通文本行为；tags 模式才要求标签非空且成对不重复。
    """

    mode: str = "none"  # none | native | tags
    reasoning_start: str = ""
    reasoning_end: str = ""
    response_start: str = "<response>"
    response_end: str = "</response>"


@dataclass
class ModelConfig:
    """模型配置"""
    provider: str = "qwen"
    driver: LLMDriver | None = None
    model_id: str = "qwen-plus"
    context_window: int = 32000
    tokenizer_encoding: str = ""
    capabilities: list[str] = field(default_factory=lambda: ["chat"])
    status: str = "active"
    reasoning: "ModelReasoningConfig" = field(default_factory=ModelReasoningConfig)


@dataclass
class PurposePriority:
    """用途路由优先级 — priority 越小越优先"""
    model: str = ""
    priority: int = 1


@dataclass
class PurposeConfig:
    """用途配置 — 降级链从 priority 列表自动生成"""
    description: str = ""
    priority: list[PurposePriority] = field(default_factory=list)


@dataclass
class DefaultsConfig:
    """跨模型共享的默认调用参数。"""
    parameters: dict = field(default_factory=dict)
    fallback_enabled: bool = True


@dataclass
class RouterConfig:
    """模型路由配置（聚合）"""
    defaults: DefaultsConfig = field(default_factory=DefaultsConfig)
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    models: dict[str, ModelConfig] = field(default_factory=dict)
    purposes: dict[str, PurposeConfig] = field(default_factory=dict)


# ============================================================
# P2 新增 — 路由配置加载
# ============================================================

def _parse_reasoning_config(raw: Any) -> ModelReasoningConfig:
    """解析模型的 reasoning 子配置（总体设计 §3.2 / 开发计划阶段二）。

    mode 非法、或 tags 模式下标签为空 / 起止相同，直接配置加载失败。
    旧 YAML 未提供 reasoning 字段时回退到 mode=none（保持兼容）。
    """
    if not isinstance(raw, dict):
        return ModelReasoningConfig()

    mode = raw.get("mode", "none")
    if mode not in ("none", "native", "tags"):
        raise ValueError(
            f"非法 reasoning.mode: {mode!r}，允许值: none, native, tags"
        )

    rtags = raw.get("reasoning_tags") or {}
    ptags = raw.get("response_tags") or {}

    # tags 模式未显式覆盖标签时回退到标准默认（总体设计 §3.2）。
    rstart = rtags.get("start", _DEFAULT_REASONING_START)
    rend = rtags.get("end", _DEFAULT_REASONING_END)
    pstart = ptags.get("start", _DEFAULT_RESPONSE_START)
    pend = ptags.get("end", _DEFAULT_RESPONSE_END)

    if mode == "tags":
        if not rstart or not rend:
            raise ValueError(
                "reasoning.mode=tags 时 reasoning_tags.start/end 均不能为空"
            )
        if rstart == rend:
            raise ValueError("reasoning_tags.start 与 reasoning_tags.end 不能相同")
        if not pstart or not pend:
            raise ValueError(
                "reasoning.mode=tags 时 response_tags.start/end 均不能为空"
            )
        if pstart == pend:
            raise ValueError("response_tags.start 与 response_tags.end 不能相同")

    return ModelReasoningConfig(
        mode=mode,
        reasoning_start=rstart,
        reasoning_end=rend,
        response_start=pstart,
        response_end=pend,
    )


def _parse_driver(raw: Any, *, path: str, required: bool) -> LLMDriver | None:
    """解析显式 driver；缺失或未知值均报告准确配置路径。"""
    if raw is None:
        if required:
            raise ValueError(f"{path} 缺少必填字段 driver")
        return None
    try:
        return LLMDriver(str(raw))
    except ValueError as exc:
        allowed = ", ".join(driver.value for driver in LLMDriver)
        raise ValueError(f"{path}.driver={raw!r} 未注册，允许值: {allowed}") from exc


def load_router_config(path: str | Path | None = None) -> RouterConfig:
    """
    加载 model_router_config.yaml。

    支持 ${ENV_VAR} 环境变量展开。
    """
    if path is None:
        path = _find_project_root() / "model_router_config.yaml"
    elif not Path(path).is_absolute():
        path = _find_project_root() / path

    from dotclaw.common.utils import safe_load_yaml, expand_env_vars
    raw = safe_load_yaml(Path(path))
    if not raw:
        return RouterConfig()

    return _parse_router_config(expand_env_vars(raw))


def _parse_router_config(raw: dict) -> RouterConfig:
    """解析结构，离线检查可直接传入未展开环境变量的映射。"""
    # defaults
    defaults_raw = raw.get("defaults", {})
    defaults = DefaultsConfig(
        parameters=defaults_raw.get("parameters", {}),
        fallback_enabled=defaults_raw.get("fallback_enabled", True),
    )

    # providers
    providers = {}
    for name, cfg in raw.get("providers", {}).items():
        for key, counts in (("rate_limit", ("requests_per_minute",)),
                            ("circuit_breaker", ("failure_threshold", "half_open_max"))):
            settings = cfg.get(key, {})
            if not isinstance(settings, dict):
                raise ValueError(f"providers.{name}.{key} 必须是映射")
            for field_name in counts:
                if field_name in settings and type(settings[field_name]) is not int:
                    raise ValueError(f"providers.{name}.{key}.{field_name} 必须是整数")
        cooldown = cfg.get("circuit_breaker", {}).get("cooldown_seconds", 30)
        if type(cooldown) not in (int, float) or not math.isfinite(cooldown):
            raise ValueError(f"providers.{name}.circuit_breaker.cooldown_seconds 必须是有限数值")
        retry_raw = cfg.get("retry", {})
        provider_driver = _parse_driver(
            cfg.get("driver"), path=f"providers.{name}", required=True
        )
        # required=True 已保证此处一定得到具体协议，断言同时收窄静态类型。
        assert provider_driver is not None
        providers[name] = ProviderConfig(
            driver=provider_driver,
            api_key=cfg.get("api_key", ""),
            base_url=cfg.get("base_url", "https://api.openai.com/v1"),
            rate_limit=cfg.get("rate_limit", {}),
            circuit_breaker=cfg.get("circuit_breaker", {}),
            retry=ProviderRetryConfig(
                max_attempts=retry_raw.get("max_attempts", 3),
                backoff_factor=retry_raw.get("backoff_factor", 2.0),
            ),
        )

    # models
    models = {}
    for name, cfg in raw.get("models", {}).items():
        models[name] = ModelConfig(
            provider=cfg.get("provider", "qwen"),
            driver=_parse_driver(
                cfg.get("driver"), path=f"models.{name}", required=False
            ),
            model_id=cfg.get("model_id", name),
            context_window=cfg.get("context_window", 32000),
            tokenizer_encoding=cfg.get("tokenizer_encoding", ""),
            capabilities=cfg.get("capabilities", ["chat"]),
            status=cfg.get("status", "active"),
            reasoning=_parse_reasoning_config(cfg.get("reasoning")),
        )

    # purposes
    purposes = {}
    for name, cfg in raw.get("purposes", {}).items():
        priorities = [
            PurposePriority(model=p.get("model", ""), priority=p.get("priority", p.get("weight", 1)))
            for p in cfg.get("priority", [])
        ]
        purposes[name] = PurposeConfig(
            description=cfg.get("description", ""),
            priority=priorities,
        )

    return RouterConfig(
        defaults=defaults,
        providers=providers,
        models=models,
        purposes=purposes,
    )


def _build_router_config_from_legacy(llm_config: LLMConfig) -> RouterConfig:
    """
    从旧 config.yaml 的 llm.clients 格式自动构建 RouterConfig。

    规则：
    - providers: 每个 client 的 provider 生成一个 ProviderConfig
    - models: 每个 client 映射为一个 ModelConfig
    - purposes.chat.priority: 按 clients 顺序排列，权重平均分配
    - purposes.chat.fallback_chain = llm_config.fallbacks
    """
    clients = llm_config.clients
    if not clients:
        return RouterConfig()

    defaults = DefaultsConfig(
        parameters={"temperature": 0.7, "max_tokens": 4096},
        fallback_enabled=True,
    )

    # 构建 providers（去重：同一 provider 只取第一个 client 的配置）
    providers = {}
    seen_providers = set()
    for name, cfg in clients.items():
        provider_name = cfg.provider or "qwen"
        if provider_name not in seen_providers:
            seen_providers.add(provider_name)
            providers[provider_name] = ProviderConfig(
                driver=LLMDriver.OPENAI_CHAT_COMPLETIONS,
                api_key=cfg.api_key,
                base_url=cfg.base_url,
                rate_limit={"requests_per_minute": 0},
                retry=ProviderRetryConfig(
                    max_attempts=llm_config.retry_max_retries,
                    backoff_factor=llm_config.retry_base_delay,
                ),
            )

    # 构建 models
    models = {}
    for name, cfg in clients.items():
        models[name] = ModelConfig(
            provider=cfg.provider or "qwen",
            model_id=cfg.model or name,
            context_window=32000,
            capabilities=["chat", "function_calling"],
            status="active",
        )

    # 构建 purposes
    n = len(clients)
    priorities = []
    for i, name in enumerate(clients):
        priorities.append(PurposePriority(model=name, priority=i + 1))

    purposes = {
        "chat": PurposeConfig(
            description="日常对话（从 config.yaml 自动生成）",
            priority=priorities,
        ),
    }

    return RouterConfig(
        defaults=defaults,
        providers=providers,
        models=models,
        purposes=purposes,
    )


# ============================================================
# P1 遗留 — load_config()（Phase 5 升级）
# ============================================================

def _raw_to_config(raw: dict[str, Any]) -> Config:
    """将字典转换为 Config dataclass（Phase 5 升级）"""
    llm_raw = raw.get("llm", {})
    clients = {}
    for name, cfg in llm_raw.get("clients", {}).items():
        clients[name] = LLMClientConfig(**cfg)

    llm = LLMConfig(
        clients=clients,
        fallbacks=llm_raw.get("fallbacks", []),
        retry_max_retries=llm_raw.get("retry", {}).get("max_retries", 3),
        retry_base_delay=llm_raw.get("retry", {}).get("base_delay", 1.0),
        stream=llm_raw.get("stream", True),
    )

    agent_raw = raw.get("agent", {})
    agent = AgentConfig(
        system_prompt=agent_raw.get("system_prompt", ""),
        max_context_tokens=agent_raw.get("max_context_tokens", 8000),
        keep_recent_messages=agent_raw.get("keep_recent_messages", 10),
        rules=agent_raw.get("rules", ""),
    )

    # Phase 5 升级：ToolsConfig 新格式（仅读取新规范字段）。
    tools_raw = raw.get("tools", {})

    # Tool v1 阶段二：旧工具名 → 新规范名一次性迁移（带弃用警告）。
    # 仅处理新格式字段中的旧名；旧嵌套格式（tools.exec.* / tools.python.*）
    # 的读取已在阶段五删除，不再兼容。
    approval_commands = _migrate_tool_names(list(tools_raw.get("approval_commands", [])))
    disabled_tools = _migrate_tool_names(list(tools_raw.get("disabled_tools", [])))

    tools = ToolsConfig(
        browser=BrowserConfig(**tools_raw.get("browser", {})),
        builtin_enabled=tools_raw.get("builtin_enabled", True),
        mcp_enabled=tools_raw.get("mcp_enabled", True),
        skill_enabled=tools_raw.get("skill_enabled", True),
        approval_commands=approval_commands,
        task_templates={
            name: TaskTemplate.model_validate(value)
            for name, value in tools_raw.get("task_templates", {}).items()
        },
        unattended_allow_profiles=[
            str(item) for item in tools_raw.get("unattended_allow_profiles", [])
        ],
        disabled_tools=disabled_tools,
        exec_timeout=tools_raw.get("exec_timeout", 60.0),
        # Tool v1 阶段一：固定网络服务配置（取代旧 web_search_enabled）。
        network=_parse_network_tools(tools_raw.get("network", {})),
        # Phase 6: MCP 配置解析
        mcp_global=_parse_mcp_global(tools_raw.get("mcp_global", {})),
        mcp_servers=_parse_mcp_servers(tools_raw.get("mcp_servers", [])),
        # Tool v1 阶段三：策略配置（缺省回退设计默认值）。
        policy=_parse_tool_policy(tools_raw.get("policy", {})),
        sandbox=SandboxSettings.model_validate(tools_raw.get("sandbox", {})),
    )

    # 旧 tools.web_search 配置已弃用：本次不再读取，出现时输出一次明确告警并忽略
    # （开发计划 §5.1 / §2.3）。用户应改用 tools.network.<tavily|open_meteo>.enabled。
    if "web_search" in tools_raw:
        logger.warning(
            "配置项 tools.web_search 已弃用，将被忽略。请改用 tools.network.tavily.enabled "
            "或 tools.network.open_meteo.enabled 启用对应的固定联网工具。"
        )

    skills_raw = raw.get("skills", {})
    # Phase 7: directory 支持字符串或列表
    dir_raw = skills_raw.get("directory", "./skills")
    if isinstance(dir_raw, list):
        directory = dir_raw
    else:
        directory = str(dir_raw)

    skills = SkillsConfig(
        directory=directory,
        enabled=skills_raw.get("enabled", True),
        skip_prefix=skills_raw.get("skip_prefix", "_"),
    )
    if "memory" in raw:
        logger.warning("旧 memory 配置已停用，请移除该段并保留旧资料。静态知识用 knowledge，长期记忆需单独配置 shared_memory。")
    session = SessionConfig(
        directory=raw.get("session", {}).get("directory", "./data/sessions"),
    )
    runtime_raw = raw.get("runtime", {})
    if not isinstance(runtime_raw, dict):
        raise ValueError("runtime 必须是映射")
    runtime_directory = runtime_raw.get("directory", "./data/runtime")
    if not isinstance(runtime_directory, str) or not runtime_directory.strip():
        raise ValueError("runtime.directory 必须是非空字符串")
    runtime = RuntimeConfig(runtime_directory)
    personal_raw = raw.get("personal_tasks", {})
    if not isinstance(personal_raw, dict):
        raise ValueError("personal_tasks 必须是映射")
    database_path = personal_raw.get("database_path", "./data/personal-assistant.sqlite3")
    timezone = personal_raw.get("timezone", "Asia/Shanghai")
    if not isinstance(database_path, str) or not database_path.strip() or not isinstance(timezone, str) or not timezone.strip():
        raise ValueError("personal_tasks.database_path 和 timezone 必须是非空字符串")
    followup_enabled = personal_raw.get("followup_enabled", True)
    native_notifications_enabled = personal_raw.get("native_notifications_enabled", False)
    web_origin = personal_raw.get("web_origin", "http://127.0.0.1:8765")
    if type(followup_enabled) is not bool or type(native_notifications_enabled) is not bool:
        raise ValueError("personal_tasks.followup_enabled 和 native_notifications_enabled 必须是布尔值")
    if not isinstance(web_origin, str) or not web_origin.strip():
        raise ValueError("personal_tasks.web_origin 必须是非空字符串")
    personal_tasks = PersonalTaskConfig(database_path, timezone, followup_enabled, native_notifications_enabled, web_origin)
    background_raw = raw.get("background", {})
    if not isinstance(background_raw, dict):
        raise ValueError("background 必须是映射")
    background_enabled = background_raw.get("enabled", True)
    background_model_id = background_raw.get("model_id", "")
    background_max_concurrent = background_raw.get("max_concurrent", 2)
    background_max_run_seconds = background_raw.get("max_run_seconds", 1800)
    background_workspace_root = background_raw.get("workspace_root", "./data/background-workspace")
    if type(background_enabled) is not bool:
        raise ValueError("background.enabled 必须是布尔值")
    if not isinstance(background_model_id, str):
        raise ValueError("background.model_id 必须是字符串")
    if type(background_max_concurrent) is not int or background_max_concurrent < 1:
        raise ValueError("background.max_concurrent 必须是正整数")
    if type(background_max_run_seconds) is not int or background_max_run_seconds < 1:
        raise ValueError("background.max_run_seconds 必须是正整数")
    if not isinstance(background_workspace_root, str) or not background_workspace_root.strip():
        raise ValueError("background.workspace_root 必须是非空字符串")
    background = BackgroundConfig(background_enabled, background_model_id, background_max_concurrent, background_max_run_seconds, background_workspace_root)
    eval_raw = raw.get("eval", {})
    eval_cfg = EvalConfig(
        dataset_directory=eval_raw.get("dataset_directory", "./data/datasets"),
    )
    scheduler = SchedulerConfig(
        enabled=raw.get("scheduler", {}).get("enabled", True),
    )
    debug_raw = raw.get("debug", {})
    debug = DebugConfig(
        level=debug_raw.get("level", "INFO"),
        log_file=debug_raw.get("log_file", "./data/dotclaw.log"),
    )

    journal_raw = raw.get("journal", {})
    journal = JournalConfig(
        trace_dir=journal_raw.get("trace_dir", "./data/sessions"),
        snapshot_dir=journal_raw.get("snapshot_dir", "./data/snapshots"),
        console=journal_raw.get("console", True),
        trace=journal_raw.get("trace", True),
        snapshot=journal_raw.get("snapshot", True),
    )

    return Config(
        llm=llm,
        agent=agent,
        tools=tools,
        rbac=_parse_rbac(raw.get("rbac", {})),
        awareness=AwarenessConfig.model_validate(raw.get("awareness", {})),
        skills=skills,
        knowledge=KnowledgeConfig(**raw.get("knowledge", {})),
        shared_memory=SharedMemoryConfig(**raw["shared_memory"]) if "shared_memory" in raw else None,
        session=session,
        runtime=runtime,
        personal_tasks=personal_tasks,
        background=background,
        eval=eval_cfg,
        scheduler=scheduler,
        debug=debug,
        journal=journal,
    )


def _parse_mcp_global(raw: dict) -> McpGlobalConfig:
    """解析 MCP 全局配置"""
    return McpGlobalConfig(
        startup_timeout=raw.get("startup_timeout", 4.0),
        tool_timeout=raw.get("tool_timeout", 60.0),
        restart_on_crash=raw.get("restart_on_crash", True),
        max_restart_attempts=raw.get("max_restart_attempts", 3),
    )


def _parse_mcp_servers(raw_servers: list[dict]) -> list[McpServerConfig]:
    """解析 MCP servers 列表，校验 transport/name/command/url"""
    servers = []
    seen_names: set[str] = set()
    for srv in raw_servers:
        name = srv.get("name", "")
        transport = srv.get("transport", "stdio")

        if not name:
            raise ValueError("MCP server 配置缺少 name 字段")
        if name in seen_names:
            raise ValueError(f"MCP server name 重复: {name}")
        seen_names.add(name)

        if transport not in ("stdio", "streamable_http"):
            raise ValueError(f"MCP server {name}: 不支持的 transport={transport}")

        if transport == "stdio" and not srv.get("command"):
            raise ValueError(f"MCP server {name}: stdio transport 缺少 command")
        if transport == "streamable_http" and not srv.get("url"):
            raise ValueError(f"MCP server {name}: streamable_http transport 缺少 url")

        servers.append(McpServerConfig(
            name=name,
            transport=transport,
            command=srv.get("command", ""),
            args=srv.get("args", []),
            url=srv.get("url", ""),
            headers=srv.get("headers", {}),
            startup_timeout=srv.get("startup_timeout"),
            tool_timeout=srv.get("tool_timeout"),
            restart_on_crash=srv.get("restart_on_crash"),
            max_restart_attempts=srv.get("max_restart_attempts"),
        ))
    return servers


class _ConfigLoader(yaml.SafeLoader):
    """在 YAML 转字典覆盖重复项之前拒绝歧义授权。"""

    def construct_mapping(self, node, deep=False):
        sections = [value for key, value in node.value if key.value == "rbac"]
        if len(sections) > 1:
            raise ValueError("rbac 不允许重复定义")
        for section in sections:
            pending, visited = [section], set()
            while pending:
                mapping = pending.pop()
                if not isinstance(mapping, yaml.MappingNode) or mapping in visited:
                    continue
                visited.add(mapping)
                keys = [key.value for key, _ in mapping.value]
                if len(keys) != len(set(keys)):
                    raise ValueError("rbac 不允许重复键")
                pending.extend(value for _, value in mapping.value)
        return super().construct_mapping(node, deep)


def load_config(path: str | Path = "config.yaml") -> Config:
    """
    加载 YAML 配置文件。

    支持 ${ENV_VAR} 环境变量展开。
    默认从项目根目录（config.yaml 所在目录）加载。
    """
    project_root = _find_project_root()
    _load_project_env(project_root)

    if Path(path).is_absolute():
        config_path = Path(path)
    else:
        config_path = project_root / path
    if not config_path.exists():
        return Config()

    with open(config_path, encoding="utf-8") as f:
        raw = yaml.load(f, Loader=_ConfigLoader)

    raw = _expand_env(raw)
    return _raw_to_config(raw)


# ---------------------------------------------------------------------------
# 全局配置单例（懒加载）
# ---------------------------------------------------------------------------
_config: Config | None = None


def get_config() -> Config:
    """获取全局配置单例"""
    global _config
    if _config is None:
        _config = load_config()
    return _config
