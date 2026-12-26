"""工具装饰器与策略档案（Tool v1 阶段一新增）。

@tool 只负责把声明元数据附着到函数上，不在导入时向全局 Registry 写入状态。
真正的注册由阶段二的 ToolDiscovery 完成。所有新增注释使用中文。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, TypeVar

from pydantic import BaseModel

from .base import ToolDefinition, ToolExecutionContext, ToolSource
from ..common.tool_replay import ToolReplayPolicy, ToolSideEffect


class ToolPolicy(str, Enum):
    """内置资源访问档案（总体设计 §4.3）。

    工具作者只能从中选择，不能自由组合能力；Broker 按档案与参数自动形成
    资源请求。MCP 的 MCP(server) 档案由 Provider 自动生成，不在此枚举。
    """

    WORKSPACE_READ = "workspace.read"
    WORKSPACE_WRITE = "workspace.write"
    ARTIFACT_CREATE = "background.artifact.create"
    PROCESS = "process.exec"
    NETWORK = "network.http"
    WEB_READ = "web.read"
    MCP = "mcp.call"
    ASSISTANT_READ = "assistant.read"
    ASSISTANT_WRITE = "assistant.write"
    BROWSER_READ = "browser.read"
    BROWSER_WRITE = "browser.write"


@dataclass(frozen=True)
class ToolMeta:
    """@tool 装饰器附着的元数据对象。

    仅描述工具自身，不持有全局状态。FunctionToolHandler 依据它构造
    ToolDefinition 并调用被装饰函数。

    args_style 决定已验证参数如何传入被装饰函数：
    - "model"：函数第一个非上下文形参接收整个 args_model 实例（显式模型场景）。
    - "fields"：函数各业务形参直接对应 args_model 的字段，由 Discovery 从签名
      推导后拆包传入（签名推导场景）。
    """

    name: str
    description: str
    args_model: type[BaseModel] | None = None
    policy: ToolPolicy | None = None
    source: ToolSource = ToolSource.BUILTIN
    needs_approval: bool = False
    timeout: float = 60.0
    metadata: dict = field(default_factory=dict)
    args_style: str = "model"
    path_param: str | None = None
    network_service: str | None = None        # 网络类静态声明：Provider 服务标识
    network_hosts: list[str] = field(default_factory=list)  # 网络类静态声明：精确主机集合
    replay_policy: ToolReplayPolicy = ToolReplayPolicy.NO_AUTO_RETRY
    replay_contract_version: str = ""
    side_effect: ToolSideEffect = ToolSideEffect.UNKNOWN
    recovery_max_retries: int = 0
    recovery_initial_delay_s: float = 1.0
    recovery_backoff_multiplier: float = 2.0
    recovery_max_delay_s: float = 30.0

    def build_definition(self) -> ToolDefinition:
        """由元数据构造面向 LLM 的 ToolDefinition。

        parameters 来自 args_model 的 JSON Schema；无 args_model 时退化为
        无参对象。
        """
        from .schema import to_json_schema

        if self.args_model is not None:
            parameters: dict = to_json_schema(self.args_model)
        else:
            parameters = {"type": "object", "properties": {}, "required": []}
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters=parameters,
            source=self.source,
            needs_approval=self.needs_approval,
            timeout=self.timeout,
            metadata=dict(self.metadata),
            policy_profile=self.policy.value if self.policy is not None else None,
            path_param=self.path_param,
            network_service=self.network_service,
            network_hosts=list(self.network_hosts),
            replay_policy=self.replay_policy,
            replay_contract_version=self.replay_contract_version,
            side_effect=self.side_effect,
            recovery_max_retries=self.recovery_max_retries,
            recovery_initial_delay_s=self.recovery_initial_delay_s,
            recovery_backoff_multiplier=self.recovery_backoff_multiplier,
            recovery_max_delay_s=self.recovery_max_delay_s,
        )


FuncT = TypeVar("FuncT", bound=Callable[..., Any])


def tool(
    *,
    name: str,
    description: str,
    args_model: type[BaseModel] | None = None,
    policy: ToolPolicy | None = None,
    source: ToolSource = ToolSource.BUILTIN,
    needs_approval: bool = False,
    timeout: float = 60.0,
    metadata: dict | None = None,
    path_param: str | None = None,
    network_service: str | None = None,
    network_hosts: list[str] | None = None,
    replay_policy: ToolReplayPolicy = ToolReplayPolicy.NO_AUTO_RETRY,
    replay_contract_version: str = "",
    side_effect: ToolSideEffect = ToolSideEffect.UNKNOWN,
    recovery_max_retries: int = 0,
    recovery_initial_delay_s: float = 1.0,
    recovery_backoff_multiplier: float = 2.0,
    recovery_max_delay_s: float = 30.0,
) -> Callable[[FuncT], FuncT]:
    """声明一个工具的元数据。

    新工具优先直接声明业务参数：
        @tool(name="builtin.files.read_text", policy=ToolPolicy.WORKSPACE_READ)
        async def read_text(path: Annotated[str, Field(description="路径")], *,
                            context: ToolExecutionContext) -> str:
            ...

    旧自定义工具仍可通过 args_model 保持兼容：
        @tool(name="custom.web.search", args_model=SearchArgs, policy=ToolPolicy.NETWORK,
              network_service="tavily", network_hosts=["api.tavily.com"])
        async def search(args: SearchArgs, context: ToolExecutionContext) -> str:
            ...

    网络类工具通过 ``network_service`` / ``network_hosts`` 静态声明固定 Provider 主机，
    Broker 不读取 Agent 参数中的 URL（开发计划 §2.2）。该装饰器仅把 ToolMeta 记录到
    func.__tool_meta__，不执行任何注册动作，也不导入全局 Registry。
    """

    def _wrap(func: FuncT) -> FuncT:
        meta = ToolMeta(
            name=name,
            description=description,
            args_model=args_model,
            policy=policy,
            source=source,
            needs_approval=needs_approval,
            timeout=timeout,
            metadata=metadata or {},
            path_param=path_param,
            network_service=network_service,
            network_hosts=list(network_hosts or []),
            replay_policy=replay_policy,
            replay_contract_version=replay_contract_version,
            side_effect=side_effect,
            recovery_max_retries=recovery_max_retries,
            recovery_initial_delay_s=recovery_initial_delay_s,
            recovery_backoff_multiplier=recovery_backoff_multiplier,
            recovery_max_delay_s=recovery_max_delay_s,
        )
        func.__tool_meta__ = meta  # type: ignore[attr-defined]
        return func

    return _wrap


def get_tool_meta(func: Callable[..., Any]) -> ToolMeta | None:
    """从函数上读取 @tool 元数据（若存在）。"""
    return getattr(func, "__tool_meta__", None)
