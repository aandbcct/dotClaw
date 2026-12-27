"""工具基础类型定义（Tool v1 阶段一扩展）。

本模块只声明类型与契约，不涉及注册、校验或执行。所有新增注释使用中文。
"""

from __future__ import annotations

import logging
from math import isfinite
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Awaitable, Callable

from dotclaw.common.tool_replay import ToolExecutionEvidence, ToolReplayPolicy, ToolSideEffect

if TYPE_CHECKING:
    from pathlib import Path
    from ..config.settings import TaskTemplate
    from ..runtime.domain.facts import JSONMap
    from ..runtime.domain.scope import ExecutionBinding, RunScope
    from .file_access_guard import FileAccessGuard
    from .result_tools import StoredResult
    # HttpClient 协议由阶段二新增的 http_client.py 定义；此处仅用于类型标注，
    # 不在运行时导入，避免 base 模块过早依赖 httpx。
    from .http_client import HttpClient

logger = logging.getLogger("dotclaw.tools")


class ToolSource(str, Enum):
    """工具来源。"""

    BUILTIN = "builtin"
    MCP = "mcp"
    SKILL = "skill"
    CUSTOM = "custom"


class ToolErrorCode(str, Enum):
    """统一工具错误码（总体设计 §4.5）。

    所有工具的失败结果都应映射到此有限集合，便于审计与上游统一处理。
    """

    INVALID_ARGUMENTS = "INVALID_ARGUMENTS"
    POLICY_DENIED = "POLICY_DENIED"
    APPROVAL_DENIED = "APPROVAL_DENIED"
    TOOL_NOT_FOUND = "TOOL_NOT_FOUND"
    TIMEOUT = "TIMEOUT"
    MCP_UNAVAILABLE = "MCP_UNAVAILABLE"
    EXECUTION_ERROR = "EXECUTION_ERROR"
    EXECUTOR_ERROR = "EXECUTOR_ERROR"
    CONFIGURATION_ERROR = "CONFIGURATION_ERROR"
    NETWORK_ERROR = "NETWORK_ERROR"
    RESPONSE_TOO_LARGE = "RESPONSE_TOO_LARGE"


class ToolErrorType(str, Enum):
    """错误类别，与 ToolErrorCode 配套，用于审计归类与脱敏策略。"""

    VALIDATION = "validation"
    POLICY = "policy"
    APPROVAL = "approval"
    NOT_FOUND = "not_found"
    TIMEOUT = "timeout"
    EXECUTION = "execution"
    EXECUTOR = "executor"
    MCP_UNAVAILABLE = "mcp_unavailable"
    CONFIGURATION = "configuration"
    NETWORK = "network"
    RESPONSE_TOO_LARGE = "response_too_large"


@dataclass
class ToolDefinition:
    """面向 LLM 的工具定义（稳定契约）。

    字段在迁移期间保持稳定：新增字段均带默认值，旧构造方式保持兼容。
    """

    name: str
    description: str
    parameters: dict = field(default_factory=dict)   # JSON Schema（来自 args_model 或手写）
    source: ToolSource = ToolSource.BUILTIN
    needs_approval: bool = False                      # 声明式审批需求
    timeout: float = 60.0                             # 执行超时（秒）
    metadata: dict = field(default_factory=dict)      # 扩展字段
    policy_profile: str | None = None                 # ToolPolicy 档案值，Policy 阶段使用
    path_param: str | None = None                     # WORKSPACE 类档案对应的路径参数名；
                                                       # 为 None 时 Broker 默认读 "path"。
    network_service: str | None = None                # 网络类静态声明：Provider 服务标识
                                                       # （如 "tavily" / "open_meteo"）；为 None
                                                       # 时不持有网络能力，Broker 不生成 NETWORK 请求。
    network_hosts: list[str] = field(default_factory=list)  # 网络类静态声明：该工具
                                                       # 精确 HTTPS 主机集合；Broker 据此为每个
                                                       # 主机生成一条 NETWORK_HTTP 请求，绝不读取
                                                       # Agent 参数中的 URL。
    replay_policy: ToolReplayPolicy = ToolReplayPolicy.NO_AUTO_RETRY
    replay_contract_version: str = ""
    side_effect: ToolSideEffect = ToolSideEffect.UNKNOWN
    recovery_max_retries: int = 0
    recovery_initial_delay_s: float = 1.0
    recovery_backoff_multiplier: float = 2.0
    recovery_max_delay_s: float = 30.0

    def __post_init__(self) -> None:
        if self.replay_policy in {ToolReplayPolicy.SAFE_RETRY, ToolReplayPolicy.KEYED_IDEMPOTENT} and not self.replay_contract_version:
            raise ValueError("安全恢复策略必须声明非空契约版本")
        if self.replay_policy is ToolReplayPolicy.SAFE_RETRY and self.side_effect is not ToolSideEffect.NONE:
            raise ValueError("SAFE_RETRY 仅允许副作用声明为 NONE 的工具")
        if not isinstance(self.recovery_max_retries, int) or isinstance(self.recovery_max_retries, bool) or self.recovery_max_retries < 0:
            raise ValueError("recovery_max_retries 必须是非负整数")
        values = (self.recovery_initial_delay_s, self.recovery_backoff_multiplier, self.recovery_max_delay_s)
        if any(not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(value) for value in values):
            raise ValueError("恢复退避参数必须是有限数字")
        if self.recovery_initial_delay_s < 0 or self.recovery_backoff_multiplier < 1 or self.recovery_max_delay_s < self.recovery_initial_delay_s:
            raise ValueError("恢复退避参数范围无效")


@dataclass
class ToolResult:
    """工具执行结果（结构化契约）。

    output 在兼容期继续保留，供现有调用方读取；内部已为内容块表达预留空间。
    """

    output: str = ""
    is_error: bool = False
    error_code: str | None = None      # ToolErrorCode 的值
    error_type: str | None = None      # ToolErrorType 的值
    metadata: dict = field(default_factory=dict)  # 扩展字段
    execution_evidence: ToolExecutionEvidence | None = None
    approval_required: bool = False
    approval_operation_keys: tuple[str, ...] = ()
    approval_preview: str = ""

    @classmethod
    def from_error(
        cls,
        *,
        code: ToolErrorCode,
        message: str,
        error_type: ToolErrorType | None = None,
        execution_evidence: ToolExecutionEvidence | None = None,
    ) -> "ToolResult":
        """由标准错误码构造统一的错误结果，避免调用方重复指定类别。"""
        if error_type is None:
            error_type = _default_error_type(code)
        return cls(
            output=message,
            is_error=True,
            error_code=code.value,
            error_type=error_type.value,
            execution_evidence=execution_evidence,
        )


@dataclass
class StructuredToolResult(ToolResult):
    """只在授权读取内部传递，普通工具返回值不含此载荷。"""

    payload: dict | None = field(default=None, repr=False)
    retry_after: int | None = None


def _default_error_type(code: ToolErrorCode) -> ToolErrorType:
    """为错误码提供缺省类别映射。"""
    return {
        ToolErrorCode.INVALID_ARGUMENTS: ToolErrorType.VALIDATION,
        ToolErrorCode.POLICY_DENIED: ToolErrorType.POLICY,
        ToolErrorCode.APPROVAL_DENIED: ToolErrorType.APPROVAL,
        ToolErrorCode.TOOL_NOT_FOUND: ToolErrorType.NOT_FOUND,
        ToolErrorCode.TIMEOUT: ToolErrorType.TIMEOUT,
        ToolErrorCode.MCP_UNAVAILABLE: ToolErrorType.MCP_UNAVAILABLE,
        ToolErrorCode.EXECUTION_ERROR: ToolErrorType.EXECUTION,
        ToolErrorCode.EXECUTOR_ERROR: ToolErrorType.EXECUTOR,
        ToolErrorCode.CONFIGURATION_ERROR: ToolErrorType.CONFIGURATION,
        ToolErrorCode.NETWORK_ERROR: ToolErrorType.NETWORK,
        ToolErrorCode.RESPONSE_TOO_LARGE: ToolErrorType.RESPONSE_TOO_LARGE,
    }[code]


@dataclass
class ToolExecutionContext:
    """工具执行时的最小运行上下文（稳定字段）。

    由 Runtime 在每次调用时构造并注入；字段在阶段一固定，后续阶段如需扩展
    只读能力（如 workspace 根目录）再追加。
    """

    timeout: float = 60.0
    """执行超时，来自 ToolDefinition.timeout。"""

    agentrun_id: str = ""
    """当前 Run 标识，用于工具审计与审批关联。"""

    scope: RunScope | None = None
    """当前运行的完整归属。"""

    session_id: str | None = None
    """真实聊天投影标识；后台与委派运行保持为空。"""

    execution_binding: ExecutionBinding | None = None
    """Runtime 冻结的执行范围，工具参数不能覆盖。"""

    root_run_id: str | None = None
    """委派树根运行标识。"""

    agent_id: str = ""
    """Agent 标识，用于策略收窄与审计。"""

    http_client: "HttpClient | None" = None
    """内部只读依赖：受控 HTTP 客户端（阶段二装配）；网络 Tool 经此调用固定
    Provider，Agent 不可见、不可覆盖。"""

    tool_call_id: str = ""
    """当前逻辑工具调用 ID。"""

    attempt: int = 1
    """当前实际执行尝试序号。"""

    idempotency_key: str | None = None
    """由 Runtime 冻结并传给受支持提供方的稳定幂等键。"""

    approved: bool = False
    """Runtime 已持久化确认的调用批准状态，不能由工具参数覆盖。"""

    input_message_id: str = ""
    """本次 Run 对应的服务端用户输入消息标识。"""

    input_created_at: str = ""
    """本次 Run 对应的服务端用户输入消息时间。"""

    file_access_guard: "FileAccessGuard | None" = None
    """共享文件路径锁与运行内版本观察器。"""

    workspace_root: Path | None = None
    """执行器实际核验的工作区根，不能由调用参数覆盖。"""

    available_tool_names: tuple[str, ...] = ()
    """产生本次调用的模型响应实际可见且仍获授权的工具名。"""

    frozen_policy: dict | None = None
    """运行创建时冻结的资源策略，旧运行缺少此项。"""

    entry_allowed: Callable[[Path], bool] | None = None
    """列举目录时按真实路径逐项核对工作区及禁令。"""

    approval_operation_keys: tuple[str, ...] | None = None
    """账本中的原审批操作键，不能由模型参数指定。"""

    granted_tool_descriptions: dict[str, str] = field(default_factory=dict)
    """冻结上限与当前权限交集内的工具名称及冻结描述，仅供发现和加载。"""

    default_tool_names: tuple[str, ...] = ()
    """有效常驻项，发现时排除，按名称加载时视作已加载。"""

    granted_tool_parameters: dict[str, JSONMap] = field(default_factory=dict)
    """供检索提取字段提示的冻结定义，仅在发现工具时组装。"""

    task_templates: dict[str, TaskTemplate] = field(default_factory=dict)
    """当前与冻结策略共同可用的任务授权模板，由宿主注入。"""

    active_task_grants: frozenset[str] = frozenset()
    """本运行已成功启用的任务授权版本，完全来自运行账本。"""

    read_result: Callable[[str], Awaitable[StoredResult]] | None = None
    """按调用归属读取运行库中的原始结果。"""

    stored_result: StoredResult | None = None
    """已按本次操作授权的原始结果，仅在本次调用中可见。"""


# ToolContext 在模块末尾绑定为 ToolExecutionContext 的别名，供函数签名使用。
ToolContext = ToolExecutionContext  # type: ignore[assignment]
