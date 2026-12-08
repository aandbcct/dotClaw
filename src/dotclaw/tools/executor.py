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

from typing import Any, Callable
from urllib.parse import urlparse

from .base import (
    ToolErrorCode,
    ToolErrorType,
    ToolExecutionContext,
    ToolResult,
)
from dotclaw.common.tool_replay import ToolExecutionEvidence, ToolReplayPolicy
from .capability import CapabilityBroker, CapabilityRequest, ResourceKind
from .decorator import ToolPolicy
from .handler import ToolHandler
from .policy import (
    WORKSPACE_ESCAPE_REASON,
    PolicyDecision,
    PolicyEngine,
    PolicyScope,
    default_policy_scope,
)
from .registry import ToolRegistry
from .schema import ToolValidationError, validate_args, validate_json_schema
from .approval import ApprovalManager
from dotclaw.journal import Journal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .http_client import HttpClient, ProviderHttpResponse
    from .parser import SkillParser
    from dotclaw.runtime.application.dto import ToolRecoveryContract

logger = logging.getLogger("dotclaw.tools.executor")


class ToolExecutor:
    """工具执行调度器 — 固定安全链路编排。"""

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
    ):
        self._registry = registry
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
        # Agent 级策略解析器：按 agent_id 解析其 policy_rules，供每次调用冻结
        # 独立的策略作用域（P1 修复：Agent 级策略不再保存在全局 Executor，避免
        # delegation 子 Agent 继承主 Agent 规则或主 Agent 规则污染所有 Agent）。
        self._agent_policy_resolver = agent_policy_resolver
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
                        "assistant_session_id": definition.metadata["assistant_session_id"],
                    }
                    if definition.name.startswith("builtin.assistant.")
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
        explicit_approval = definition.needs_approval or definition.name in self._approval_commands
        if explicit_approval and not self._is_unattended_allow(definition.policy_profile, execution_context):
            return True
        profile = definition.policy_profile
        if profile is not None:
            try:
                ToolPolicy(profile)
            except ValueError:
                return False
            scope = self._effective_scope(execution_context)
            global_decision = scope.global_rules.get(profile, PolicyDecision.ASK)
            agent_decision = scope.agent_rules.get(profile, global_decision)
            # Agent 只能收窄：取更严格者（severity 大者为最终决策）。
            effective = (
                global_decision
                if global_decision.severity >= agent_decision.severity
                else agent_decision
            )
            if effective is PolicyDecision.ASK:
                return True
        return False

    def _is_unattended_allow(
        self, profile: str | None, execution_context: ToolExecutionContext | None
    ) -> bool:
        """仅当全局与 Agent 最终策略均为 ALLOW 时跳过声明式人工审批。"""
        if profile is None or profile not in self._unattended_allow_profiles:
            return False
        scope = self._effective_scope(execution_context)
        global_decision = scope.global_rules.get(profile, PolicyDecision.ASK)
        agent_decision = scope.agent_rules.get(profile, global_decision)
        return (
            global_decision is PolicyDecision.ALLOW
            and agent_decision is PolicyDecision.ALLOW
        )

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
            if request.kind in {ResourceKind.ASSISTANT_READ, ResourceKind.ASSISTANT_WRITE}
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

        # ② 固定执行绑定后翻译资源请求，确保预检与执行检查同一目标。
        scope = self._effective_scope(execution_context)
        binding = execution_context.execution_binding if execution_context is not None else None
        if binding is not None:
            available_tool_names = execution_context.available_tool_names if execution_context is not None else ()
            if name not in available_tool_names or name not in binding.allowed_tool_names:
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message="工具不在当前身份与冻结执行许可交集中",
                    error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
        if binding is not None and binding.workspace_root is not None:
            binding_root = Path(binding.workspace_root).expanduser().resolve()
            global_root = Path(self._policy_scope.workspace_root).expanduser().resolve()
            if not binding_root.is_relative_to(global_root):
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message="冻结工作区超出全局工作区范围",
                    error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
        if binding is not None and binding.artifact_root is not None and name == "builtin.background.save_artifact":
            relative_path = validated.get("relative_path") if isinstance(validated, dict) else getattr(validated, "relative_path")
            if not isinstance(relative_path, str) or Path(relative_path).is_absolute():
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.INVALID_ARGUMENTS, message="产物路径必须是相对路径",
                    error_type=ToolErrorType.VALIDATION, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
            artifact_root = Path(binding.artifact_root).expanduser().resolve()
            if binding.workspace_root is None or not artifact_root.is_relative_to(Path(binding.workspace_root).expanduser().resolve()):
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message="冻结产物目录超出执行工作区",
                    error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
            resolved = (artifact_root / relative_path).resolve()
            if resolved == artifact_root or not resolved.is_relative_to(artifact_root):
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message="产物路径超出冻结产物目录",
                    error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
            if isinstance(validated, dict):
                validated = {**validated, "relative_path": str(resolved)}
            else:
                validated = validated.model_copy(update={"relative_path": str(resolved)})
        elif binding is not None and binding.workspace_root is not None and definition.policy_profile in {
            ToolPolicy.WORKSPACE_READ.value, ToolPolicy.WORKSPACE_WRITE.value,
        }:
            field = definition.path_param or "path"
            requested = validated.get(field) if isinstance(validated, dict) else getattr(validated, field)
            binding_root = Path(binding.workspace_root).expanduser().resolve()
            supplied = Path(requested).expanduser()
            resolved = (supplied if supplied.is_absolute() else binding_root / supplied).resolve()
            if not resolved.is_relative_to(binding_root):
                return self._finish(ToolResult.from_error(
                    code=ToolErrorCode.POLICY_DENIED, message="文件路径超出冻结工作区",
                    error_type=ToolErrorType.POLICY, execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                ), name, journal, handler)
            if isinstance(validated, dict):
                validated = {**validated, field: str(resolved)}
            else:
                validated = validated.model_copy(update={field: str(resolved)})
        requests = self._broker.resolve(definition, validated, scope.workspace_root)
        summary = _summarize_requests(requests)
        approval_operation_keys = self._approval_operation_keys(requests)

        # ③ Policy Engine：全局、身份与冻结运行范围取交集。
        outcome = self._policy_engine.evaluate(requests, scope)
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

        if preflight_only:
            if (outcome.decision is PolicyDecision.ASK and not pre_approved) or (
                (definition.needs_approval or definition.name in self._approval_commands)
                and not self._is_unattended_allow(definition.policy_profile, execution_context)
                and not pre_approved
            ):
                return ToolResult(approval_required=True, execution_evidence=ToolExecutionEvidence.NOT_STARTED, approval_operation_keys=approval_operation_keys)
            return ToolResult(execution_evidence=ToolExecutionEvidence.NOT_STARTED, approval_operation_keys=approval_operation_keys)

        # ④ 审批：ask 或声明式 needs_approval（且未预先批准）时，经 Approval Port 询问。
        # needs_approval 用于没有资源档案、仍需显式审批的工具（如配置 approval_commands
        # 指定的工具）；无交互通道时一律拒绝（设计不变量 §10.1.3）。
        needs_explicit_approval = (
            (definition.needs_approval or definition.name in self._approval_commands)
            and not self._is_unattended_allow(definition.policy_profile, execution_context)
            and not pre_approved
        )
        if (outcome.decision is PolicyDecision.ASK or needs_explicit_approval) and not pre_approved:
            if runtime_approval:
                return ToolResult(
                    approval_required=True,
                    execution_evidence=ToolExecutionEvidence.NOT_STARTED,
                    approval_operation_keys=approval_operation_keys,
                )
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
        # ⑤½ 路径回填：将 Broker 校验过的绝对路径写回参数，确保 handler 实际操作目标
        # 与策略检查目标完全一致（P0 修复：自定义 workspace_root 时，若 handler 自行用
        # CWD 解析相对路径，安全边界会在 Broker 批准但实际落到错误位置时失效）。
        validated = _apply_resolved_paths(validated, requests)
        try:
            result = await self._execute_handler(
                name, validated, handler, execution_context, journal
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
    ) -> ToolResult:
        """执行已通过策略/审批的工具，含超时控制与异常归一化。"""
        definition = handler.definition()
        timeout: float = definition.timeout
        ctx = self._build_context(timeout, execution_context, journal, name)

        try:
            result = await asyncio.wait_for(handler.execute(validated, ctx), timeout=timeout)
            return result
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
            logger.exception("工具 %s 调度出错", name)
            return ToolResult.from_error(
                code=ToolErrorCode.EXECUTION_ERROR,
                message=f"错误：工具调度异常 - {exc}",
                error_type=ToolErrorType.EXECUTOR,
                execution_evidence=ToolExecutionEvidence.UNKNOWN,
            )

    def _effective_scope(
        self, execution_context: ToolExecutionContext | None
    ) -> "PolicyScope":
        """按当前 Run 的 Agent 冻结策略作用域（P1 修复）。

        Agent 级策略不再保存在全局 Executor，而是每次调用依据
        execution_context.agent_id 解析该 Agent 的 policy_rules 并构造独立作用域，
        避免 delegation 子 Agent 继承主 Agent 规则、或主 Agent 规则污染所有 Agent。
        无解析器或 agent_id 时回退全局作用域（兼容测试/直接调用）。
        """
        if self._agent_policy_resolver and execution_context is not None and execution_context.agent_id:
            try:
                rules = self._agent_policy_resolver(execution_context.agent_id)
            except Exception:  # 解析失败不阻断执行，回退全局作用域
                logger.warning("解析 Agent 策略失败: %s", execution_context.agent_id)
                rules = None
            agent_rules: dict[str, PolicyDecision] = {}
            if rules:
                for profile, decision in rules.items():
                    try:
                        agent_rules[profile] = PolicyDecision(decision)
                    except ValueError:
                        logger.warning("忽略非法 Agent 策略规则: %s=%s", profile, decision)
            # 冻结绑定中的策略上限继续收窄当前 Agent，供预检与执行共用。
            binding = execution_context.execution_binding
            if binding is not None:
                for profile, value in binding.policy_ceiling:
                    decision = PolicyDecision(value)
                    current = agent_rules.get(profile, self._policy_scope.global_rules.get(profile, PolicyDecision.ASK))
                    if decision.severity > current.severity:
                        agent_rules[profile] = decision
            # 无论该 Agent 是否有规则，都返回独立 scope：有规则用其收窄规则，
            # 无规则则 agent_rules 为空（仅全局上限生效），绝不回退已被污染的共享
            # scope，避免 delegation 子 Agent 继承主 Agent 的收窄规则（四次审计修复）。
            return dataclasses.replace(self._policy_scope, agent_rules=agent_rules)
        binding = execution_context.execution_binding if execution_context is not None else None
        if binding is not None and binding.policy_ceiling:
            agent_rules = dict(self._policy_scope.agent_rules)
            for profile, value in binding.policy_ceiling:
                decision = PolicyDecision(value)
                current = agent_rules.get(profile, self._policy_scope.global_rules.get(profile, PolicyDecision.ASK))
                if decision.severity > current.severity:
                    agent_rules[profile] = decision
            return dataclasses.replace(self._policy_scope, agent_rules=agent_rules)
        return self._policy_scope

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
        if execution_context is not None:
            return ToolExecutionContext(
                timeout=timeout,
                agentrun_id=execution_context.agentrun_id,
                session_id=execution_context.session_id,
                agent_id=execution_context.agent_id,
                tool_call_id=execution_context.tool_call_id,
                attempt=execution_context.attempt,
                idempotency_key=execution_context.idempotency_key,
                approved=execution_context.approved,
                input_message_id=execution_context.input_message_id,
                input_created_at=execution_context.input_created_at,
                scope=execution_context.scope,
                execution_binding=execution_context.execution_binding,
                root_run_id=execution_context.root_run_id,
                file_access_guard=self._file_access_guard,
                available_tool_names=execution_context.available_tool_names,
                http_client=http_client,
            )
        return ToolExecutionContext(timeout=timeout, http_client=http_client, file_access_guard=self._file_access_guard)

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


def _apply_resolved_paths(validated: Any, requests: list[CapabilityRequest]) -> Any:
    """将 Broker 校验过的绝对路径回填到对应参数，使 handler 实际操作目标与策略检查一致。

    P0 修复核心：Broker 检查的是相对 workspace_root 解析后的路径，而文件/memory handler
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
                validated[field] = req.absolute_path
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
