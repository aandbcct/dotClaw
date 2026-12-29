"""工具执行调度器（Tool v1 阶段三重构 — 固定安全链路）。

固定执行顺序（总体设计 §4.5 / §8.1）：
    原始参数 → 入参验证 → Capability Broker → Policy Engine → 审批 → Handler → Journal

职责边界（总体设计 §6）：
- 只编排链路、超时与统一结果；不解析具体资源，也不直接做交互。
- 参数校验失败绝不进入 Broker / Policy / Handler。
- Policy 返回 deny 直接拒绝；返回 ask 时经 Approval Port 询问用户，无 Channel 即拒绝。
- 所有审计事件只写入脱敏后的策略/审批摘要，不含密钥、认证头或原始敏感值。

两个公开入口：
- execute()：走完整链路（含 channel 审批），供带交互通道的调用方使用。
- execute_approved()：走完整链路，但 ask 视为已批准（供 Runtime v2 适配器两阶段
  审批后复用，避免在已批准时重复询问）。

所有新增注释使用中文。
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import logging
from pathlib import Path
from ..common.resource_errors import ResourceCleanupError
from ..connectors.access import ConnectorAccess
from ..trace.tool_redaction import clean_tool_value, preview_url

from typing import Any, Callable
from urllib.parse import urlparse

from .base import (
    ToolSource,
    ToolErrorCode,
    ToolErrorType,
    ToolExecutionContext,
    ToolResult,
)
from dotclaw.common.tool_replay import ToolExecutionEvidence, ToolReplayPolicy
from .capability import CapabilityBroker, CapabilityRequest, ResourceKind
from .decorator import ToolPolicy
from .discovery import DISCOVERY_TOOL_NAMES
from .file_access_guard import is_managed_artifact, prepare_file_keys
from .handler import ToolHandler
from .policy import (
    WORKSPACE_ESCAPE_REASON,
    PolicyDecision,
    PolicyEngine,
    PolicyScope,
    default_policy_scope,
)
from .registry import ToolRegistry
from .result_tools import DIRECTORY_TOOLS, READ_RESULT, RESULT_TOOLS, StoredResult
from .schema import ToolValidationError, validate_args, validate_json_schema
from .task_grants import AUTHORIZE, covers_operation, template_version
from .approval import ApprovalManager
from dotclaw.journal import Journal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .browser_tools import BrowserSessions
    from ..config.settings import ReadGrant, TaskTemplate
    from ..mcp.tool_adapter import McpToolAdapter
    from .http_client import HttpClient, ProviderHttpResponse
    from .parser import SkillParser
    from dotclaw.runtime.application.dto import ToolRecoveryContract

logger = logging.getLogger("dotclaw.tools.executor")


class ToolExecutor:
    """工具执行调度器 — 固定安全链路编排。"""

    background_service = None

    def __init__(
        self,
        registry: ToolRegistry,
        approval_manager: ApprovalManager | None = None,
        policy_engine: PolicyEngine | None = None,
        capability_broker: CapabilityBroker | None = None,
        skill_parser: "SkillParser | None" = None,
        approval_commands: set[str] | None = None,
        unattended_allow_profiles: set[str] | None = None,
        agent_policy_resolver: "Callable[[str], dict[str, str] | None] | None" = None,
        http_client: "HttpClient | None" = None,
        file_access_guard: Any | None = None,
        agent_tools_resolver: Callable[[str], tuple[str, ...]] | None = None,
        read_grants: Callable[[], list[ReadGrant]] | None = None,
        task_templates: dict[str, TaskTemplate] | None = None,
        browser_sessions: BrowserSessions | None = None,
    ):
        self._registry = registry
        self.browser_sessions = browser_sessions
        self._approval = approval_manager or ApprovalManager()
        self._policy_scope = (
            policy_engine.scope
            if policy_engine is not None and policy_engine.scope is not None
            else default_policy_scope()
        )
        self._policy_engine = policy_engine or PolicyEngine(self._policy_scope)
        self._broker = capability_broker or CapabilityBroker()
        self._skill_parser = skill_parser
        # 配置级审批命令列表（新规范名）。与工具声明式 needs_approval 合并参与决策，
        # 解决"approval_commands 死配置"问题（开发计划阶段五审计）。
        self._approval_commands = set(approval_commands or [])
        # 仅供显式无人值守入口使用；Policy 为 ASK/DENY 时绝不跳过审批或拒绝。
        self._unattended_allow_profiles = set(unattended_allow_profiles or [])
        # 宿主按受信身份解析角色，隔离测试可直接提供策略作用域。
        self._agent_policy_resolver = agent_policy_resolver
        self.connectors = ConnectorAccess()
        self._agent_tools_resolver = (
            (lambda actor: tuple(agent_tools_resolver(actor)) + self.connectors.names(actor))
            if agent_tools_resolver is not None else None
        )
        self._read_grants = read_grants
        self._task_templates = task_templates or {}
        # 受控 HTTP 客户端（阶段二装配）：作为只读内部依赖注入 Tool 执行上下文，
        # 仅供网络 Tool 的固定 Provider 使用，Agent 不可见、不可覆盖。
        self._http_client = http_client
        self._file_access_guard = file_access_guard

    @property
    def registry(self) -> ToolRegistry:
        """工具注册表（供工厂/MCP 等需要直接操作注册表的场景）。"""
        return self._registry

    @property
    def policy_engine(self):
        """策略引擎（供工厂装配 MCP Provider 的连接网关复用）。"""
        return self._policy_engine

    @property
    def capability_broker(self):
        """能力 Broker（供工厂装配 MCP Provider 复用）。"""
        return self._broker

    def get_definitions(self) -> list:
        """返回所有工具定义（转发给 Registry）。"""
        return self._registry.get_definitions()

    def snapshot_definitions(self) -> tuple:
        """返回当前可用工具定义的不可变快照（Run 级隔离）。

        Registry.snapshot() 已对每个定义做深拷贝，因此本次返回的元组不受后续
        注册表增删影响（总体设计 §9 / 开发计划阶段四）。一次 Run 在创建时调用本
        方法捕获固定工具集，Run 内不再读取动态 Registry。
        """
        return self._registry.snapshot()

    def get_handler(self, name: str) -> ToolHandler | None:
        """按名称获取 Handler（转发给 Registry）。"""
        return self._registry.get(name)

    def describe_recovery(self, name: str, execution_context: ToolExecutionContext | None = None) -> "ToolRecoveryContract":
        """读取注册工具的恢复声明；未知工具使用默认禁止重试契约。"""
        from dotclaw.runtime.application.dto import ToolRecoveryContract

        handler = self._registry.get(name)
        if handler is None:
            return ToolRecoveryContract()
        definition = handler.definition()
        execution_scope = ""
        if definition.replay_policy in {ToolReplayPolicy.SAFE_RETRY, ToolReplayPolicy.KEYED_IDEMPOTENT}:
            scope = self._effective_scope(execution_context)
            execution_scope = json.dumps({
                "workspace_root": str(Path(scope.workspace_root).expanduser().resolve()),
                "global_rules": {key: value.value for key, value in scope.global_rules.items()},
                "agent_rules": {key: value.value for key, value in scope.agent_rules.items()},
                "denied_paths": sorted(scope.denied_paths),
                "allowed_mcp_servers": sorted(scope.allowed_mcp_servers),
                "network_services": {key: sorted(value) for key, value in scope.network_services.items()},
                **(
                    {
                        "assistant_database_path": definition.metadata["assistant_database_path"],
                        "assistant_id": definition.metadata["assistant_id"],
                    }
                    if definition.name.startswith(("builtin.assistant.", "builtin.awareness."))
                    else {}
                ),
            }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return ToolRecoveryContract(
            policy=definition.replay_policy,
            version=definition.replay_contract_version,
            side_effect=definition.side_effect,
            recovery_max_retries=definition.recovery_max_retries,
            recovery_initial_delay_s=definition.recovery_initial_delay_s,
            recovery_backoff_multiplier=definition.recovery_backoff_multiplier,
            recovery_max_delay_s=definition.recovery_max_delay_s,
            execution_scope=execution_scope,
        )

    def requires_approval(
        self, name: str, execution_context: ToolExecutionContext | None = None
    ) -> bool:
        """查询工具是否可能触发交互审批（不访问 Channel、不执行工具）。

        由声明式 needs_approval 或配置 approval_commands，或档案有效决策为 ask 推导；
        供适配器做粗粒度预判。Agent 级收窄通过 execution_context.agent_id 生效，与
        _run_chain 共用 _effective_scope，避免 Adapter 预检遗漏受限 Agent 收窄后的 ask
        策略（修复：预检只看全局规则导致收窄 Agent 的 ask 被直接 execute_approved 绕过）。
        """
        handler = self._registry.get(name)
        if handler is None:
            return False
        definition = handler.definition()
        if (name in self._approval_commands or name in {AUTHORIZE, "builtin.files.delete"}
                or definition.metadata.get("connector_write")):
            return True
        if definition.needs_approval and not self._is_unattended_allow(definition.policy_profile, execution_context):
            return True
        profile = definition.policy_profile
        if profile is not None:
            try:
                ToolPolicy(profile)
            except ValueError:
                return False
            return any(scope.decision(profile) is PolicyDecision.ASK for scope in self._resource_scopes(execution_context))
        return False

    def _is_unattended_allow(
        self, profile: str | None, execution_context: ToolExecutionContext | None
    ) -> bool:
        """仅当全局与 Agent 最终策略均为 ALLOW 时跳过声明式人工审批。"""
        if profile in (ToolPolicy.BROWSER_READ.value, ToolPolicy.BROWSER_WRITE.value):
            return False
        if profile is None or profile not in self._unattended_allow_profiles:
            return False
        scope = self._effective_scope(execution_context)
        global_decision = scope.global_rules.get(profile, PolicyDecision.ASK)
        agent_decision = scope.agent_rules.get(profile, global_decision)
        return (
            global_decision is PolicyDecision.ALLOW
            and agent_decision is PolicyDecision.ALLOW
        )

    def task_templates(self, context: ToolExecutionContext) -> dict[str, TaskTemplate]:
        """模板只有在冻结和当前授权交集内才有效，委派不继承父运行的回执。"""
        if AUTHORIZE not in context.granted_tool_descriptions:
            return {}
        frozen = context.frozen_policy or {}
        versions = frozen.get("task_templates", {})
        if versions and Path(frozen["workspace_root"]) != Path(self._policy_scope.workspace_root).expanduser().resolve():
            # 目录模板以工作区为基准，切换工作区后不能复用原授权。
            return {}
        return {
            key: item for key, item in self._task_templates.items()
            if context.agent_id in item.agents and versions.get(key) == template_version(key, item)
            and set(item.tools) <= context.granted_tool_descriptions.keys()
            and all(parent.get("task_templates", {}).get(key) == versions[key]
                    and parent["workspace_root"] == frozen["workspace_root"]
                    and parent["agent_id"] in item.agents for parent in frozen.get("parents", []))
        }

    async def _resolve_result(
        self, ref: str, context: ToolExecutionContext, scopes: list[PolicyScope], *, writing: bool,
    ) -> tuple[StoredResult, bool, tuple[str, ...]]:
        """用来源调用的真实目标重新判定读取权限，绝不执行来源工具。"""
        if context.read_result is None or (writing and READ_RESULT not in context.granted_tool_descriptions):
            raise ValueError("结果读取未获授权")
        source = await context.read_result(ref)
        ask, keys = self.check_result_access(source, context, scopes)
        # 拒绝的是这份结果及对应资源，不能靠显式填写默认偏移或改用搜索绕过。
        return source, ask, (json.dumps(["result.ref", ref], ensure_ascii=False, separators=(",", ":")), *keys)

    def check_result_access(
        self, source: StoredResult, context: ToolExecutionContext, scopes: list[PolicyScope],
    ) -> tuple[bool, tuple[str, ...]]:
        """回查和上下文重放复用同一裁定，只核对资源，不重做源操作。"""
        handler = self._registry.get(source.name)
        if (not handler or source.name not in context.granted_tool_descriptions
                or not self._static_allowed(source.name, scopes)):
            raise ValueError("来源工具已不可用")
        definition = handler.definition()
        args = validate_args(handler.args_model, source.arguments) if handler.args_model else source.arguments
        original = self._broker.resolve(definition, args, source.workspace_root or scopes[0].workspace_root)
        resource_keys = self._approval_operation_keys(original)
        if source.name.startswith("builtin.files.") or source.name == "builtin.web.download":
            # 读取时已经记住了当时的真实目标。旧记录无依据、联接点改向都不能放行。
            saved = []
            for key in source.operation_keys:
                entry = json.loads(key)
                if entry[0] == "result.ref":
                    break
                saved.append(entry)
            paths = [entry[1] for entry in saved if entry[0].startswith("file.")]
            paths.extend(entry[3] for entry in saved if entry[0] in ("file.move", "file.copy"))
            if paths != [os.path.normcase(item.absolute_path) for item in original if item.absolute_path]:
                raise ValueError("来源文件缺少原始目标依据或路径已变化，请重新读取")
        if source.name.startswith("builtin.awareness."):
            if handler.evidence_key(context.agent_id, original[0].operation_hash) not in source.operation_keys:
                raise ValueError("关注来源的授权已变化，请使用业务入口重新查询")
        resolved = _apply_resolved_paths(args, original)
        binding = context.execution_binding
        if binding and binding.workspace_root and any(
            r.absolute_path and not Path(r.absolute_path).is_relative_to(Path(binding.workspace_root).resolve())
            for r in original
        ):
            raise ValueError("来源文件超出本次工作区")
        if source.name in DIRECTORY_TOOLS and any(
            not source.policy_root or Path(scope.workspace_root).expanduser().resolve() != Path(source.policy_root)
            or set(scope.denied_paths).difference(source.denied_paths)
            for scope in scopes
        ):
            # 旧目录快照包含多条子路径，不解析不可信的文本片段来猜测逐项权限。
            raise ValueError("目录访问范围已变化，请重新列举或搜索")
        decisions = [
            self._policy_engine.evaluate(self._broker.resolve(definition, resolved, scope.workspace_root), scope).decision
            for scope in scopes
        ]
        if PolicyDecision.DENY in decisions:
            raise ValueError("当前策略不再允许读取该来源")
        ask = PolicyDecision.ASK in decisions and not covers_operation(context, source.name, original, scopes)
        return ask, resource_keys

    def granted_mcp_handler(self, grant: ReadGrant) -> McpToolAdapter | None:
        """检查当前原名、身份、资源和审批约束；不连接、不读取。"""
        from ..mcp.tool_adapter import McpToolAdapter, mcp_tool_name

        if self._read_grants is None or not any(item is grant for item in (*self._read_grants(), *self.connectors.reads())):
            return None
        name = mcp_tool_name(grant.server, grant.original_tool)
        handler = self._registry.get(name)
        if not isinstance(handler, McpToolAdapter) or name in self._approval_commands:
            return None
        definition = handler.definition()
        if definition.needs_approval and not handler.global_approval:
            return None
        if not self._tool_granted(grant.agent_id, name):
            return None
        scope = self._agent_scope(grant.agent_id)
        request, = self._broker.resolve(definition, {}, scope.workspace_root)
        if not self._policy_engine.allows_granted_read(request, scope, grant.server, grant.original_tool):
            return None
        return handler

    async def _read_granted_mcp(
        self, grant: ReadGrant, handler: McpToolAdapter, *,
        page_position: str | int | None, sync_position: str | int | None,
    ) -> ToolResult:
        """宿主专用入口。禁止由工具参数、普通运行上下文或审批标志进入。"""
        if self.granted_mcp_handler(grant) is not handler:
            return ToolResult(is_error=True, error_code="POLICY_DENIED")
        args = dict(grant.fixed_args)
        for key, value in ((grant.page_arg, page_position), (grant.sync_arg, sync_position)):
            if value is not None:
                if not key or type(value) not in (str, int):
                    return ToolResult(is_error=True, error_code="INVALID_ARGUMENTS")
                args[key] = value
        name = handler.name
        context = ToolExecutionContext(agent_id=grant.agent_id, available_tool_names=(name,))
        result = await self._run_chain(name, args, context, None, None, pre_approved=True, read_handler=handler)
        logger.info("授权读取 agent=%s grant=%s tool=%s status=%s",
                    grant.agent_id, grant.id, name, result.error_code or "ok")
        return result

    async def execute_approved(
        self,
        name: str,
        arguments: dict[str, Any],
        execution_context: ToolExecutionContext | None = None,
        journal: Journal | None = None,
    ) -> ToolResult:
        """执行已获结构化审批的调用：走完整链路，但 ask 视为已批准。"""
        return await self._run_chain(
            name, arguments, execution_context, journal, channel=None, pre_approved=True
        )

    async def execute_for_runtime(
        self,
        name: str,
        arguments: dict[str, Any],
        execution_context: ToolExecutionContext,
        *,
        approved: bool,
    ) -> ToolResult:
        """运行完整安全链；ASK 尚未批准时只返回审批需求，不调用处理器。"""
        return await self._run_chain(
            name, arguments, execution_context, None, channel=None,
            pre_approved=approved, runtime_approval=True,
        )

    async def preflight_for_runtime(
        self,
        name: str,
        arguments: dict[str, Any],
        execution_context: ToolExecutionContext,
        *,
        approved: bool = False,
    ) -> ToolResult:
        """按真实参数和当前策略判断审批需求，但不启动处理函数。"""
        return await self._run_chain(
            name, arguments, execution_context, None, channel=None,
            pre_approved=approved, runtime_approval=True, preflight_only=True,
        )

    def _approval_operation_keys(self, requests: list[CapabilityRequest]) -> tuple[str, ...]:
        """从已解析的文件或助理业务资源生成稳定审批键。"""
        keys = {
            json.dumps(
                [request.kind.value, os.path.normcase(request.absolute_path)],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            for request in requests
            if request.kind.value in {"file.read", "file.write"} and request.absolute_path is not None
        }
        keys.update(
            json.dumps(
                [request.kind.value, request.resource_id, request.operation_hash],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            for request in requests
            if request.kind in {ResourceKind.ASSISTANT_READ, ResourceKind.ASSISTANT_WRITE, ResourceKind.WEB_READ}
        )
        return tuple(sorted(keys))

    def _check_skill(self, tool_name: str, args: dict, journal: Any, status: str) -> None:
        """工具执行后检查是否命中 skill，命中则发射对应 journal 事件。"""
        if not self._skill_parser:
            return
        result = self._skill_parser.parse(tool_name, args)
        if result is None:
            return
        skill_name, part, osname = result
        if part == "body":
            journal.skill_body_loaded(skill_name, status=status)
        elif part == "reference":
            journal.skill_reference_load(skill_name, osname, status=status)
        elif part == "script":
            journal.skill_script_exec(skill_name, osname, status=status)

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        channel: Any | None = None,
        journal: Journal | None = None,
        execution_context: ToolExecutionContext | None = None,
    ) -> ToolResult:
        """执行工具：完整安全链路（含 channel 审批）。"""
        return await self._run_chain(
            name, arguments, execution_context, journal, channel=channel, pre_approved=False
        )

    async def _run_chain(
        self,
        name: str,
        arguments: dict[str, Any],
        execution_context: ToolExecutionContext | None,
        journal: Journal | None,
        channel: Any | None,
        pre_approved: bool,
        runtime_approval: bool = False,
        preflight_only: bool = False,
        read_handler: McpToolAdapter | None = None,
    ) -> ToolResult:
        """固定安全链路实现。

        顺序：tool_start → 校验 → Broker → Policy → (ask 审批) → Handler → tool_end。
        """
        if journal:
            # 不写入原始参数（设计 §7.2）；脱敏摘要经 tool_policy_resolved 记录。
            journal.tool_start(name)

        handler = self._registry.get(name)
        if handler is None:
            return self._finish(self._missing_tool_result(name), name, journal, handler=None)

        definition = handler.definition()

        # ① 参数校验（失败不进入 Broker / Policy / Handler）。
        # 本地工具走 Pydantic（args_model）；MCP 等外部工具走 JSON Schema（input_schema）。
        # 校验失败在调用 tools/call 之前返回 INVALID_ARGUMENTS（开发计划阶段四）。
        model = handler.args_model
        schema = handler.input_schema
        if model is not None and not isinstance(arguments, model):
            try:
                validated = validate_args(model, arguments)
            except ToolValidationError as exc:
                result = ToolResult.from_error(
                    code=ToolErrorCode.INVALID_ARGUMENTS,
                    message=str(exc),
                    error_type=ToolErrorType.VALIDATION,
                    execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                )
                return self._finish(result, name, journal, handler)
        elif schema:
            try:
                validated = validate_json_schema(arguments, schema)
            except ToolValidationError as exc:
                result = ToolResult.from_error(
                    code=ToolErrorCode.INVALID_ARGUMENTS,
                    message=str(exc),
                    error_type=ToolErrorType.VALIDATION,
                    execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                )
                return self._finish(result, name, journal, handler)
        else:
            validated = arguments

        from ..runtime.domain.scope import RunScopeKind

        # ② 固定执行绑定后翻译资源请求，确保预检与执行检查同一目标。
        binding = execution_context.execution_binding if execution_context else None
        frozen = execution_context.frozen_policy if execution_context else None
        parents = (frozen or {}).get("parents", [])
        background = bool(execution_context and execution_context.scope and execution_context.scope.kind is RunScopeKind.BACKGROUND)
        check_visible = (
            binding is not None or frozen is not None or self._agent_tools_resolver is not None
            or name in DISCOVERY_TOOL_NAMES or bool(execution_context and execution_context.granted_tool_descriptions)
        )
        if (
            (self._agent_tools_resolver is not None and (
                not execution_context or not execution_context.agent_id
                or not self._tool_granted(execution_context.agent_id, name)
                or any(not self._tool_granted(parent["agent_id"], name) for parent in parents)
            ))
            or (check_visible and (not execution_context or name not in execution_context.available_tool_names))
            or (binding and name not in binding.allowed_tool_names)
            or (definition.metadata.get("managed_connector") and (background or parents))
            or (background and (not binding or name.startswith(("builtin.background.jobs.", "builtin.background.executions."))))
            or (definition.policy_profile == ToolPolicy.ARTIFACT_CREATE.value and name != "builtin.background.save_artifact")
        ):
            return self._finish(ToolResult.from_error(
                code=ToolErrorCode.POLICY_DENIED, message="工具未在本轮绑定或不在当前身份与冻结执行许可交集中",
                error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
            ), name, journal, handler)
        scopes = self._resource_scopes(execution_context)
        scope = scopes[0]
        source_approval = False
        source_keys = ()
        provided_keys = execution_context.approval_operation_keys if execution_context else None
        approval_names = {name}
        writing = name == "builtin.files.write_text"
        if writing and (validated.content is None) == (validated.content_ref is None):
            return self._finish(ToolResult.from_error(
                code=ToolErrorCode.INVALID_ARGUMENTS, message="content 和 content_ref 必须且只能提供一个",
                error_type=ToolErrorType.VALIDATION, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
            ), name, journal, handler)
        if name in RESULT_TOOLS or (writing and validated.content_ref is not None):
            try:
                if execution_context is None:
                    raise ValueError("读取结果缺少运行上下文")
                ref = validated.content_ref if writing else validated.ref
                source, source_approval, source_keys = await self._resolve_result(
                    ref, execution_context, scopes, writing=writing,
                )
                approval_names.add(source.name)
                if writing:
                    approval_names.add(READ_RESULT)
                    validated = validated.model_copy(update={"content": source.text_for_write(), "content_ref": None})
                execution_context = dataclasses.replace(execution_context, stored_result=source)
            except (ValueError, ToolValidationError) as error:
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message=str(error),
                    error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
        if binding is not None and binding.workspace_root is not None:
            binding_root = Path(binding.workspace_root).expanduser().resolve()
            global_root = Path(self._policy_scope.workspace_root).expanduser().resolve()
            if not binding_root.is_relative_to(global_root) or binding_root != Path(binding.workspace_root).expanduser().absolute():
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message="冻结工作区超出全局工作区范围",
                    error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
        bound_requests = None
        if name == "builtin.background.save_artifact":
            from .background_artifact_tool import _SaveArtifactHandler

            if not isinstance(handler, _SaveArtifactHandler) or Path(validated.relative_path).anchor:
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.INVALID_ARGUMENTS, message="产物路径必须是相对路径",
                    error_type=ToolErrorType.VALIDATION, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
            try:
                _, _, resolved = await handler.resolve_target(execution_context, Path(validated.relative_path))
            except (ValueError, FileExistsError) as error:
                conflict = isinstance(error, FileExistsError)
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.EXECUTION_ERROR if conflict else ToolErrorCode.POLICY_DENIED,
                    message=str(error), error_type=ToolErrorType.EXECUTION if conflict else ToolErrorType.POLICY,
                    execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
            validated = validated.model_copy(update={"relative_path": str(resolved)})
        elif binding and binding.workspace_root:
            bound_requests = self._broker.resolve(definition, validated, binding.workspace_root)
            if any(request.escaped for request in bound_requests):
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message="文件路径超出冻结工作区",
                    error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
            validated = _apply_resolved_paths(validated, bound_requests)
        # 相对路径以冻结根为准，再以同一个绝对目标分别匹配当时和当前的禁令。
        root = frozen["workspace_root"] if frozen and "workspace_root" in frozen else scope.workspace_root
        requests = self._broker.resolve(definition, validated, root)
        # 比较回填前的原始路径，避免用户批准的是链接名，实际却删除、移动或覆盖链接目标。
        if any(item.kind is ResourceKind.FILE_WRITE for item in requests):
            submitted_root = binding_root if bound_requests is not None else Path(root).expanduser().resolve()
            if any(
                item.absolute_path and Path(os.path.abspath(submitted_root / Path(item.requested_path).expanduser()))
                != Path(item.absolute_path)
                for item in (bound_requests if bound_requests is not None else requests)
            ):
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message="文件变更路径经链接重定向，请使用实际目标",
                    error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
        validated = _apply_resolved_paths(validated, requests)
        summary = _summarize_requests(requests)
        approval_operation_keys = self._approval_operation_keys(requests)
        if name.startswith("builtin.awareness.") and execution_context:
            approval_operation_keys += (handler.evidence_key(execution_context.agent_id, requests[0].operation_hash),)
        template_approval = False
        if name == AUTHORIZE:
            if not execution_context or not execution_context.agentrun_id:
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message="任务授权仅限有运行账本的调用",
                    execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
            if validated.template is not None:
                template = execution_context.task_templates.get(validated.template)
                if template is None:
                    return self._finish(ToolResult.from_error(
                        code=ToolErrorCode.POLICY_DENIED, message="模板已变化或超出本次任务权限",
                        execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                    ), name, journal, handler)
                template_approval = not template.preapproved
                summary = json.dumps(
                    ["task.grant", execution_context.agentrun_id, validated.template,
                     template.model_dump(mode="json", exclude={"agents"}), template_version(validated.template, template)],
                    ensure_ascii=False, separators=(",", ":"),
                )
                approval_operation_keys = (summary,)
        for request in requests:
            if request.profile != ToolPolicy.WORKSPACE_WRITE.value:
                continue
            target = Path(request.absolute_path)
            roots = {Path(s.workspace_root).expanduser().resolve() for s in scopes}
            if binding and binding.workspace_root:
                roots.add(binding_root)
            if self._file_access_guard and self._file_access_guard.artifacts:
                roots.add(self._file_access_guard.artifacts.workspace_root)
            if target in roots or any(is_managed_artifact(base, target) for base in roots):
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message="普通写工具不能修改托管产物目录或工作区根",
                    error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)

        # ③ 父子身份与历次策略独立裁定，任何一次拒绝均不能被批准覆盖。
        outcomes = []
        for resource_scope in scopes:
            checked = requests if resource_scope.workspace_root == root else self._broker.resolve(
                definition, validated, resource_scope.workspace_root
            )
            outcomes.append(self._policy_engine.evaluate(checked, resource_scope))
        outcome = max(outcomes, key=lambda item: item.decision.severity)
        if outcome.decision is PolicyDecision.DENY:
            result = ToolResult.from_error(
                code=ToolErrorCode.POLICY_DENIED,
                message=_format_policy_denied_message(
                    outcome.reason,
                    requests,
                    scope.workspace_root,
                ),
                error_type=ToolErrorType.POLICY,
                execution_evidence=ToolExecutionEvidence.NOT_STARTED,
            )
            if journal:
                journal.tool_policy_resolved(name, "deny", outcome.matched_rule, summary)
            return self._finish(result, name, journal, handler)

        if name.startswith("builtin.browser."):
            from .browser_tools import approval_keys, foreground

            context = execution_context
            reason = None
            if (not runtime_approval or not context or not context.agentrun_id or not context.scope
                    or not context.tool_call_id or name not in context.available_tool_names):
                reason = "浏览器仅允许本次运行中已绑定的工具调用"
            elif definition.policy_profile == ToolPolicy.BROWSER_WRITE.value and not foreground(context):
                reason = "浏览器业务操作仅允许前台会话直接发起"
            else:
                approval_operation_keys = approval_keys(name, validated, context)
                if pre_approved and (not context.approved or context.approval_operation_keys != approval_operation_keys):
                    reason = "浏览器审批与当前调用或参数不匹配"
                elif preflight_only or not pre_approved:
                    reason = handler.preflight(validated, context)
            if reason:
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message=reason,
                    execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)

        if name.startswith("builtin.files.") and definition.policy_profile == ToolPolicy.WORKSPACE_WRITE.value:
            if self._file_access_guard is None and (background or (binding and binding.file_guard_required)):
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.CONFIGURATION_ERROR, message="文件保护器未装配",
                    execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
            if self._file_access_guard and execution_context and execution_context.agentrun_id:
                original = provided_keys[:1] if source_keys and provided_keys else provided_keys
                try:
                    approval_operation_keys = await asyncio.to_thread(
                        prepare_file_keys, name, validated.model_dump(), self._file_access_guard, execution_context.agentrun_id,
                        () if pre_approved and original is None and runtime_approval else original,
                    )
                except (OSError, ValueError) as error:
                    return self._finish(ToolResult.from_error(
                        code=ToolErrorCode.POLICY_DENIED, message=str(error),
                        execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                    ), name, journal, handler)
                execution_context = dataclasses.replace(execution_context, approval_operation_keys=approval_operation_keys)

        snapshots = [item for item in [frozen, *parents] if item and "global_rules" in item]
        if name == "builtin.tools.discover" and validated.load:
            approval_names.add("builtin.tools.load")
            load_name = "builtin.tools.load"
            if (
                load_name not in execution_context.available_tool_names
                or (binding and load_name not in binding.allowed_tool_names)
                or not self._static_allowed(load_name, scopes)
                or (self._agent_tools_resolver and any(
                    not self._tool_granted(agent, load_name)
                    for agent in (execution_context.agent_id, *(item["agent_id"] for item in parents))
                ))
            ):
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message="当前响应无加载工具权限",
                    error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
        explicit = not approval_names.isdisjoint(self._approval_commands) or any(
            not approval_names.isdisjoint(item["approval_commands"]) for item in snapshots
        )
        unattended = self._is_unattended_allow(definition.policy_profile, execution_context) and all(
            definition.policy_profile in item["unattended_allow_profiles"] for item in snapshots
        )
        approval_operation_keys += source_keys
        if name == "builtin.sandbox.import" and provided_keys:
            from .sandbox.tools import SandboxHandler

            # 通用层只比较自己生成的键。原上下文保留末尾的沙箱键，供预检和执行各自复核。
            if isinstance(handler, SandboxHandler):
                provided_keys = provided_keys[:-1]
        if (runtime_approval and (pre_approved or provided_keys is not None)
                and (approval_operation_keys or provided_keys) and provided_keys != approval_operation_keys):
            return self._finish(ToolResult.from_error(
                code=ToolErrorCode.POLICY_DENIED, message="审批操作或资源已变化，请重新提出调用",
                error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
            ), name, journal, handler)
        granted = bool(execution_context and execution_context.active_task_grants
                       and covers_operation(execution_context, name, requests, scopes))
        ordinary = (outcome.decision is PolicyDecision.ASK
                    or (background and any(r.profile == ToolPolicy.WORKSPACE_WRITE.value for r in requests))
                    or (definition.needs_approval and not unattended))
        needs_approval = not pre_approved and (
            explicit or name == "builtin.files.delete" or bool(definition.metadata.get("connector_write"))
            or template_approval or source_approval or (ordinary and not granted)
        )
        if preflight_only or (needs_approval and runtime_approval):
            preview = _approval_preview(
                name, arguments, validated, approval_operation_keys,
                execution_context.stored_result if execution_context else None,
            )
            # 操作键含真实路径。展示会隐藏其中任一部分时，不把残缺依据交给审批端。
            if preview and clean_tool_value(preview) != preview:
                preview = ""
            return ToolResult(
                approval_required=needs_approval, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                approval_operation_keys=approval_operation_keys,
                approval_preview=preview,
            )
        if needs_approval:
            approved = await self._approval.request(summary, channel)
            if journal:
                journal.tool_approval_outcome(
                    name, "approved" if approved else "denied", summary
                )
            if not approved:
                result = ToolResult.from_error(
                    code=ToolErrorCode.APPROVAL_DENIED,
                    message="需要审批但未获批准或无交互通道",
                    error_type=ToolErrorType.APPROVAL,
                    execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                )
                result = dataclasses.replace(result, approval_operation_keys=approval_operation_keys)
                return self._finish(result, name, journal, handler)

        # ⑤ Handler 执行（超时控制）。
        try:
            result = await self._execute_handler(
                name, validated, handler, execution_context, journal, read_handler=read_handler
            )
        except ResourceCleanupError:
            raise
        except Exception:  # 超时/调度异常已在 _execute_handler 内归一化
            result = ToolResult.from_error(
                code=ToolErrorCode.EXECUTOR_ERROR,
                message="工具调度异常",
                error_type=ToolErrorType.EXECUTOR,
            )
        if journal and not result.is_error:
            journal.tool_policy_resolved(name, "allow", outcome.matched_rule, summary)
        if result.execution_evidence is None:
            evidence = ToolExecutionEvidence.UNKNOWN if result.is_error else ToolExecutionEvidence.RETURNED
            result = dataclasses.replace(result, execution_evidence=evidence)
        return self._finish(result, name, journal, handler)

    async def _execute_handler(
        self,
        name: str,
        validated: Any,
        handler: ToolHandler,
        execution_context: ToolExecutionContext | None,
        journal: Journal | None,
        *, read_handler: McpToolAdapter | None = None,
    ) -> ToolResult:
        """执行已通过策略/审批的工具，含超时控制与异常归一化。"""
        from ..runtime.domain.scope import RunScopeKind

        definition = handler.definition()
        timeout: float = definition.timeout
        ctx = self._build_context(timeout, execution_context, journal, name)

        try:
            if read_handler is not None:
                if handler is not read_handler:
                    return ToolResult(is_error=True, error_code="POLICY_DENIED")
                return await asyncio.wait_for(read_handler.read_structured(validated, ctx), timeout=timeout)
            if self.background_service and ctx.scope and ctx.scope.kind is RunScopeKind.BACKGROUND:
                service = self.background_service
                args = (await service.execution_scope(ctx.scope), ctx.agentrun_id, ctx.tool_call_id)
                async with service.job_lock(ctx.scope.owner_id):
                    if not await asyncio.to_thread(service.handoff.admit, *args, name, definition.side_effect != "none"):
                        return ToolResult.from_error(code=ToolErrorCode.POLICY_DENIED, message="工作已冻结、已结束或调用已登记",
                                                     execution_evidence=ToolExecutionEvidence.NOT_STARTED)
                    task = asyncio.create_task(handler.execute(validated, ctx))
                status = "unknown"
                try:
                    result = await asyncio.wait_for(task, timeout=timeout)
                    status = result.execution_evidence or ("unknown" if result.is_error else "returned")
                    return result
                finally:
                    await asyncio.to_thread(service.handoff.finish, *args, status)
            return await asyncio.wait_for(handler.execute(validated, ctx), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("工具 %s 执行超时（%ss）", name, timeout)
            return ToolResult.from_error(
                code=ToolErrorCode.TIMEOUT,
                message=f"错误：工具执行超时（{int(timeout)}秒）",
                error_type=ToolErrorType.TIMEOUT,
                execution_evidence=ToolExecutionEvidence.UNKNOWN,
            )
        except ResourceCleanupError:
            raise
        except Exception as exc:  # 业务异常统一转为 EXECUTION_ERROR
            if read_handler is not None:
                logger.error("授权读取调度异常 tool=%s type=%s", name, type(exc).__name__)
                return ToolResult(is_error=True, error_code="EXECUTOR_ERROR")
            logger.exception("工具 %s 调度出错", name)
            return ToolResult.from_error(
                code=ToolErrorCode.EXECUTION_ERROR,
                message=f"错误：工具调度异常 - {exc}",
                error_type=ToolErrorType.EXECUTOR,
                execution_evidence=ToolExecutionEvidence.UNKNOWN,
            )

    def _agent_scope(self, agent_id: str) -> PolicyScope:
        if self._agent_policy_resolver is None or not agent_id:
            return self._policy_scope
        rules = self._agent_policy_resolver(agent_id) or {}
        return dataclasses.replace(
            self._policy_scope, agent_rules={key: PolicyDecision(value) for key, value in rules.items()},
            allowed_mcp_servers=[*self._policy_scope.allowed_mcp_servers, *self.connectors.aliases(agent_id)],
        )

    def _tool_granted(self, agent_id: str, name: str) -> bool:
        # 逐次鉴权只解析目标工具，沿用工具列表的角色和静态资源限制。
        return (self._agent_tools_resolver is not None and name in self._agent_tools_resolver(agent_id)
                and self._static_allowed(name, [self._agent_scope(agent_id)]))

    def granted_tool_names(self, agent_id: str) -> tuple[str, ...]:
        """身份只能获得已启用且未被静态资源策略禁止的工具。委派由运行内核处理。"""
        scope = self._agent_scope(agent_id)
        names = (self._agent_tools_resolver(agent_id) if self._agent_tools_resolver is not None
                 else tuple(item.name for item in self.get_definitions()))
        return tuple(name for name in names if self._static_allowed(name, [scope]))

    def _static_allowed(self, name: str, scopes: list[PolicyScope]) -> bool:
        """只评估无需调用参数即可判断的禁令，保留需要审批的候选。"""
        if name == "delegate":
            return True
        if name == AUTHORIZE and not self._task_templates:
            return False
        handler = self._registry.get(name)
        if handler is None:
            return False
        definition = handler.definition()
        profile = definition.policy_profile
        if profile == ToolPolicy.ARTIFACT_CREATE.value and name != "builtin.background.save_artifact":
            return False
        profiles = [profile] if profile else []
        if name == "builtin.files.copy":
            profiles.append(ToolPolicy.WORKSPACE_READ.value)
        if name == "builtin.web.download":
            profiles.append(ToolPolicy.WORKSPACE_WRITE.value)
        if any(scope.decision(p) is PolicyDecision.DENY for scope in scopes for p in profiles):
            return False
        if (definition.source is ToolSource.MCP or profile == ToolPolicy.NETWORK.value
                or (name.startswith("builtin.browser.") and definition.network_service)):
            requests = self._broker.resolve(definition, {}, scopes[0].workspace_root)
            return all(self._policy_engine.evaluate(requests, scope).decision is not PolicyDecision.DENY for scope in scopes)
        return True

    def policy_snapshot(self, agent_id: str) -> dict:
        """保存可序列化的资源规则，恢复时与现行规则分别裁定。"""
        scope = self._agent_scope(agent_id)
        return {
            "agent_id": agent_id,
            "workspace_root": str(Path(scope.workspace_root).expanduser().resolve()),
            "global_rules": {key: value.value for key, value in scope.global_rules.items()},
            "agent_rules": {key: value.value for key, value in scope.agent_rules.items()},
            "denied_paths": sorted(scope.denied_paths),
            "allowed_mcp_servers": sorted(scope.allowed_mcp_servers),
            "network_services": {key: sorted(value) for key, value in scope.network_services.items()},
            "approval_commands": sorted(self._approval_commands),
            "task_templates": {
                name: template_version(name, value) for name, value in self._task_templates.items()
                if agent_id in value.agents
            },
            "unattended_allow_profiles": sorted(self._unattended_allow_profiles),
        }

    def _effective_scope(self, execution_context: ToolExecutionContext | None) -> PolicyScope:
        scope = self._agent_scope(execution_context.agent_id if execution_context else "")
        binding = execution_context.execution_binding if execution_context else None
        if binding is None or not binding.policy_ceiling:
            return scope
        rules = dict(scope.agent_rules)
        for key, value in binding.policy_ceiling:
            decision = PolicyDecision(value)
            if decision.severity > rules.get(key, PolicyDecision.ALLOW).severity:
                rules[key] = decision
        return dataclasses.replace(scope, agent_rules=rules)

    def resource_scopes(self, context: ToolExecutionContext | None) -> tuple[PolicyScope, ...]:
        """供沙箱等专属适配器按实际资源逐项收窄，所有作用域都须满足。"""
        return tuple(self._resource_scopes(context))

    def _resource_scopes(self, context: ToolExecutionContext | None) -> list[PolicyScope]:
        scopes = [self._effective_scope(context)]
        frozen = context.frozen_policy if context else None
        for index, snapshot in enumerate((frozen or {}, *(frozen or {}).get("parents", []))):
            if index:
                scopes.append(self._agent_scope(snapshot["agent_id"]))
            if "global_rules" not in snapshot:
                # 旧运行没有冻结新建许可，沿用普通写裁定并保留现行专用禁令。
                current = scopes[-1]
                if ToolPolicy.ARTIFACT_CREATE.value not in current.global_rules:
                    continue
                ordinary = dict(current.global_rules)
                ordinary.pop(ToolPolicy.ARTIFACT_CREATE.value, None)
                scopes.append(dataclasses.replace(current, global_rules=ordinary))
                continue
            scopes.append(PolicyScope(
                global_rules={k: PolicyDecision(v) for k, v in snapshot["global_rules"].items()},
                agent_rules={k: PolicyDecision(v) for k, v in snapshot["agent_rules"].items()},
                workspace_root=snapshot["workspace_root"],
                denied_paths=snapshot["denied_paths"],
                network_services=snapshot["network_services"],
                allowed_mcp_servers=snapshot["allowed_mcp_servers"],
            ))
        return scopes

    def _build_context(
        self,
        timeout: float,
        execution_context: ToolExecutionContext | None,
        journal: Journal | None,
        tool_name: str,
    ) -> ToolExecutionContext:
        """合并 Runtime 注入的上下文与工具定义超时，并注入受控 HTTP 客户端。

        若提供了 Journal，则用审计包装客户端包裹真实客户端，使其在每次网络请求后
        写入脱敏的 network_audit 摘要（开发计划 §2.6）；HttpClient 本身不依赖 Journal。
        """
        http_client = self._http_client
        if journal is not None and http_client is not None:
            http_client = _AuditHttpClient(http_client, journal, tool_name)
        context = execution_context or ToolExecutionContext()
        if tool_name in DISCOVERY_TOOL_NAMES:
            # 在实际调用时重查可变的注册表和角色权限，不能依靠加载回执自行扩权。
            names = set(context.granted_tool_descriptions)
            if self.browser_sessions is not None:
                from .browser_tools import foreground

                if not foreground(context):
                    names.difference_update({"builtin.browser.authorize", "builtin.browser.confirm", "builtin.browser.submit"})
            binding = context.execution_binding
            if binding is not None:
                names.intersection_update(binding.allowed_tool_names)
            if binding is None or binding.artifact_root is None:
                names.discard("builtin.background.save_artifact")
            if context.scope and context.scope.kind.value == "background":
                names = {name for name in names if not name.startswith(("builtin.background.jobs.", "builtin.background.executions."))}
            if self._agent_tools_resolver is not None:
                names.intersection_update(self._agent_tools_resolver(context.agent_id))
                for parent in (context.frozen_policy or {}).get("parents", []):
                    names.intersection_update(self._agent_tools_resolver(parent["agent_id"]))
            scopes = self._resource_scopes(context)
            context = dataclasses.replace(context, granted_tool_descriptions={
                name: context.granted_tool_descriptions[name] for name in names if self._static_allowed(name, scopes)
            })
        if tool_name in DIRECTORY_TOOLS:
            scopes = self._resource_scopes(context)
            binding = context.execution_binding

            def entry_allowed(path: Path) -> bool:
                target = path.resolve()
                if binding and binding.workspace_root and not target.is_relative_to(Path(binding.workspace_root).resolve()):
                    return False
                for scope in scopes:
                    request = self._broker._file_request(ToolPolicy.WORKSPACE_READ, str(target), scope.workspace_root, "path")
                    if self._policy_engine.evaluate([request], scope).decision is PolicyDecision.DENY:
                        return False
                return True

            context = dataclasses.replace(context, entry_allowed=entry_allowed)
        binding = context.execution_binding
        root = (binding.workspace_root if binding else None) or (context.frozen_policy or {}).get(
            "workspace_root", self._policy_scope.workspace_root,
        )
        return dataclasses.replace(
            context, timeout=timeout, http_client=http_client, file_access_guard=self._file_access_guard,
            workspace_root=Path(root).expanduser().resolve(),
        )

    def _finish(
        self,
        result: ToolResult,
        name: str,
        journal: Journal | None,
        handler: ToolHandler | None,
    ) -> ToolResult:
        """统一收尾：发射 tool_end 与 skill 命中事件。"""
        if handler is not None and result.is_error:
            definition = handler.definition()
            operation = definition.metadata.get("assistant_operation")
            if isinstance(operation, str):
                try:
                    output = json.loads(result.output)
                except (TypeError, json.JSONDecodeError):
                    output = None
                if not isinstance(output, dict) or output.get("schema_version") != 1 or output.get("operation") != operation:
                    code = {
                        ToolErrorCode.INVALID_ARGUMENTS.value: "invalid_arguments",
                        ToolErrorCode.POLICY_DENIED.value: "policy_denied",
                        ToolErrorCode.APPROVAL_DENIED.value: "approval_denied",
                        ToolErrorCode.TIMEOUT.value: "timeout",
                        ToolErrorCode.CONFIGURATION_ERROR.value: "configuration_error",
                    }.get(result.error_code or "", "execution_error")
                    result = dataclasses.replace(
                        result,
                        output=json.dumps({
                            "schema_version": 1,
                            "operation": operation,
                            "outcome": "failed",
                            "data": None,
                            "task_refs": [],
                            "reminder_refs": [],
                            "changes": [],
                            "error": {"code": code, "message": result.output},
                            "result_set_id": None,
                            "request_id": None,
                            "items": [],
                        }, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                    )
        if journal:
            status = "error" if result.is_error else "success"
            journal.tool_end(
                name,
                result_len=len(result.output),
                status=status,
                error_type=result.error_type if result.is_error else "",
            )
            if not result.is_error and handler is not None:
                self._check_skill(name, {}, journal, status)
        return result

    def _missing_tool_result(self, name: str) -> ToolResult:
        """构造未注册工具的统一错误结果。"""
        return ToolResult.from_error(
            code=ToolErrorCode.TOOL_NOT_FOUND,
            message=f"错误：未找到工具 '{name}'",
            error_type=ToolErrorType.NOT_FOUND,
            execution_evidence=ToolExecutionEvidence.NOT_STARTED,
        )


def _status_class(status_code: int) -> str:
    """把 HTTP 状态码归约为脱敏的类别字符串（供 network_audit 记录）。"""
    if 200 <= status_code < 300:
        return "2xx"
    if 300 <= status_code < 400:
        return "3xx"
    if 400 <= status_code < 500:
        return "4xx"
    if 500 <= status_code < 600:
        return "5xx"
    return "other"


class _AuditHttpClient:
    """审计包装客户端：实现 HttpClient 协议，委托真实客户端并记录脱敏网络摘要。

    仅在每次请求成功后写入 Journal 的 network_audit 事件；不接触密钥、认证头、
    完整 URL 查询串或响应正文（开发计划 §2.6）。HttpClient 本身不依赖 Journal，
    审计职责由 ToolExecutor 通过本包装类承担。
    """

    def __init__(self, inner: "HttpClient", journal: "Journal", tool_name: str) -> None:
        self._inner = inner
        self._journal = journal
        self._tool_name = tool_name

    async def request(
        self,
        *,
        service: str,
        method: str,
        url: str,
        headers: dict | None = None,
        json: Any | None = None,
        retry_once: bool = False,
    ) -> "ProviderHttpResponse":
        """委托请求并记录脱敏审计摘要。"""
        resp = await self._inner.request(
            service=service,
            method=method,
            url=url,
            headers=headers,
            json=json,
            retry_once=retry_once,
        )
        host = urlparse(url).hostname or ""
        self._journal.tool_network_audit(
            tool_name=self._tool_name,
            service=service,
            host=host,
            status_class=_status_class(resp.status_code),
            elapsed_ms=resp.elapsed_ms,
            bytes_len=len(resp.text.encode("utf-8")),
            retries=resp.retries,
        )
        return resp

    async def close(self) -> None:
        """关闭时委托真实客户端。"""
        await self._inner.close()


def _approval_preview(
    name: str, arguments: dict, validated: Any, keys: tuple[str, ...], source: StoredResult | None,
) -> str:
    """只展示已校验的范围与引用内容，审批身份仍由不可变操作键决定。"""
    if name == AUTHORIZE:
        if validated.template is None:
            return "仅列出本次运行可用的任务模板，不会启用任何模板。"
        _, run_id, template, scope, _ = json.loads(keys[0])
        return (f"仅本次运行 {run_id}，申请模板 {template}，范围内可重复操作。\n"
                f"工具：{', '.join(scope['tools'])}\n目录：{scope['root'] or '无'}\n"
                f"主机：{', '.join(scope['hosts']) or '无'}\n禁止项和逐次审批仍生效。")
    if name in ("builtin.web.read", "builtin.web.download"):
        action = f"下载并新建文件（不覆盖） {validated.path}" if name == "builtin.web.download" else "读取静态网页正文"
        return f"GET {preview_url(validated.url)}\n{action}，仅本次请求，不跟随重定向。"
    if source is not None:
        ref = arguments.get("content_ref") or arguments["ref"]
        details = f"来源 {ref} · {source.name}"
        if source.name in ("builtin.web.read", "builtin.web.download"):
            details += f"\n网址 {preview_url(source.arguments['url'])}"
        if source.name.startswith("builtin.files.") or source.name == "builtin.web.download":
            for key in source.operation_keys:
                item = json.loads(key)
                if item[0] == "result.ref":
                    break
                if item[0].startswith("file."):
                    details += f"\n路径 {item[1]}"
                    if item[0] in ("file.copy", "file.move"):
                        details += f" → {item[3]}"
        if name in RESULT_TOOLS:
            action = "在结果中查找片段" if name != READ_RESULT else "读取结果片段"
            return f"{action}，不重新执行来源工具。\n{details}\n起始偏移 {validated.offset}"
        content = validated.content
        mode = "追加" if validated.append else "写入"
        digest = json.loads(keys[0])[-1] if keys else ""
        return (f"{mode} {validated.path}\n{details}\n拟写 SHA256 {digest}\n"
                f"引用正文\n{content}")
    return ""


def _apply_resolved_paths(validated: Any, requests: list[CapabilityRequest]) -> Any:
    """将 Broker 校验过的绝对路径回填到对应参数，使 handler 实际操作目标与策略检查一致。

    P0 修复核心：Broker 检查的是相对 workspace_root 解析后的路径，而文件 handler
    原本用 CWD 解析相对路径；回填绝对路径后，handler 落点与策略检查目标严格一致。
    仅对 FILE_READ / FILE_WRITE 请求、且携带已解析 absolute_path 与 param_field 时生效。
    """
    for req in requests:
        if (
            req.kind in (ResourceKind.FILE_READ, ResourceKind.FILE_WRITE)
            and req.param_field
            and req.absolute_path
        ):
            field = req.param_field
            if hasattr(validated, "model_copy"):
                validated = validated.model_copy(update={field: req.absolute_path})
            elif isinstance(validated, dict):
                validated = {**validated, field: req.absolute_path}
    return validated


def _summarize_requests(requests: list[CapabilityRequest]) -> str:
    """汇总资源请求为脱敏摘要（供审计与审批提示）。"""
    if not requests:
        return ""
    return "; ".join(req.describe() for req in requests)


def _format_policy_denied_message(
    reason: str,
    requests: list[CapabilityRequest],
    workspace_root: str,
) -> str:
    """为 workspace 路径逃逸返回可恢复诊断，其他拒绝保持原有简短消息。"""
    if reason != WORKSPACE_ESCAPE_REASON:
        return f"策略拒绝：{reason}"

    escaped_request = next(
        (
            request
            for request in requests
            if request.kind in (ResourceKind.FILE_READ, ResourceKind.FILE_WRITE)
            and request.escaped
        ),
        None,
    )
    if escaped_request is None:
        return f"策略拒绝：{reason}"

    original_path = escaped_request.requested_path or "(未知)"
    normalized_path = escaped_request.normalized_path or "(未知)"
    resolved_root = os.path.realpath(os.path.expanduser(workspace_root))
    return "\n".join(
        (
            "策略拒绝：路径逃逸 workspace 根目录",
            "错误类型：workspace 路径越界",
            f"原始路径：{original_path}",
            f"规范化路径：{normalized_path}",
            f"workspace 根目录：{resolved_root}",
            "处理结果：已拒绝，未执行文件操作",
            "恢复建议：请根据任务目标重新提交相对于 workspace 的路径，"
            "例如 out/result.json；不要包含或重复拼接 workspace 根目录。",
        )
    )
