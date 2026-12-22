"""基于 Context Plan 的 ContextPort 实现。"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from hashlib import sha256

from dotclaw.runtime.application.dto import ContextBundle, ContextMetadata, RunRequest, ToolDefinition
from dotclaw.runtime.application.execution import RunExecutionView
from dotclaw.runtime.application.tool_permissions import can_delegate_to, effective_tool_names
from dotclaw.runtime.domain.context import (
    ContextContributionKind,
    ContextOwner,
    ContextPersistenceMode,
    ContextSlotSnapshot,
    ContextSlotStatus,
    ConversationMessagesSlotContent,
    RunMessageReferencesSlotContent,
    TextSlotContent,
    ToolDefinitionSlotContent,
    ToolDefinitionsSlotContent,
)
from dotclaw.runtime.domain.facts import JSONMap, JSONValue, MessageRole, RunMessage, RunMessageKind
from dotclaw.runtime.domain.events import RunEvent, RunEventType
from dotclaw.runtime.domain.control import AgentAction

from ..shared_memory.delivery import target_for
from ..shared_memory.task import encode_batch
from .contracts import ContextContribution, ContextOwnerSnapshot, ContextPlan, ContextSlotBinding
from .plan_resolver import ContextPlanResolver
from .ports import ContextDependencies, MemorySearchRecord
from .signals import ContextRefreshSignal
from .slot_manager import ContextSlotManager


class ContextProvider:
    """从 Owner 快照解析 Plan 并物化为结构化模型上下文。"""

    def __init__(self, resolver: ContextPlanResolver, manager: ContextSlotManager, dependencies: ContextDependencies) -> None:
        self._resolver: ContextPlanResolver = resolver
        self._manager: ContextSlotManager = manager
        self._dependencies: ContextDependencies = dependencies

    async def build(self, request: RunRequest, execution: RunExecutionView) -> ContextBundle:
        """加载当前有效 Slot，并把事实引用型消息直接还原到本次输入。"""
        # 工具原件仍在运行账本。恢复或后续调用只重放当时保留的材料。
        omitted = None
        if execution.active_context_version and request.memory_input:
            omitted = next((s for s in execution.active_context_version.slots if s.slot_id == "memory_omissions"), None)
            if omitted:
                execution = replace(execution, run_messages=tuple(
                    replace(m, content='{"truncated":true}') if m.message_id in omitted.content.message_ids else m
                    for m in execution.run_messages
                ))
        task = request.memory_input if request.memory_input and request.memory_input.get("task") else None
        if task:
            use = self._dependencies.memory_use
            if not use or task["target"] != target_for(use.config) or "builtin.memory.lookup" not in effective_tool_names(
                execution.policy, execution.execution_binding, self._dependencies.granted_tool_names,
            ):
                # 权限撤回后保留工具配对，但不再将此前取材展示给模型。
                task = None
                execution = replace(execution, run_messages=tuple(
                    replace(m, content='{"unavailable":true}') if m.name == "builtin.memory.lookup" else m
                    for m in execution.run_messages
                ))
                if execution.active_context_version:
                    execution = replace(execution, active_context_version=replace(
                        execution.active_context_version,
                        slots=tuple(s for s in execution.active_context_version.slots if s.slot_id != "memory"),
                    ))
        if execution.replay_active_context and execution.active_context_version is not None:
            return _bundle_from_active_version(execution, self._dependencies, request.profile.context_slots)
        owner_data: dict[ContextOwner, ContextOwnerSnapshot] = await self._owner_data(request, execution, task)
        plan = self._resolver.resolve(owner_data)
        plan = ContextPlan(tuple(
            binding
            for binding in plan.bindings
            if binding.descriptor.slot_id in request.profile.context_slots
        ))
        if "assistant_context" in request.profile.context_slots and not any(
            binding.descriptor.slot_id == "assistant_context" for binding in plan.bindings
        ):
            raise ValueError("personal-assistant 缺少有效 assistant_context Slot")
        if any(binding.descriptor.slot_id == "assistant_context" for binding in plan.bindings):
            run_snapshot = owner_data[ContextOwner.RUN]
            run_data = dict(run_snapshot.data)
            # 资料由助理入口随请求冻结，恢复和工具往返不得重新读取业务状态。
            run_data["assistant_context_text"] = request.input_snapshot.assistant_context_text
            run_snapshot = ContextOwnerSnapshot(run_snapshot.owner_key, run_data)
            owner_data[ContextOwner.RUN] = run_snapshot
            plan = ContextPlan(tuple(
                ContextSlotBinding(binding.descriptor, binding.owner_key, run_snapshot.data)
                if binding.descriptor.owner is ContextOwner.RUN
                else binding
                for binding in plan.bindings
            ))
        contributions: tuple[ContextContribution, ...] = await self._manager.load_plan(plan)
        snapshots: tuple[ContextSlotSnapshot, ...] = _snapshots(plan.bindings, contributions)
        if omitted:
            snapshots = (*snapshots, omitted)
        context_run_messages = _filter_legacy_approval_results(execution.run_messages, execution.run_events)
        messages: tuple[RunMessage, ...] = _messages_from_contributions(execution.run_id, contributions, context_run_messages)
        if "assistant_context" in request.profile.context_slots:
            _validate_assistant_model_input(
                tuple(binding.descriptor.slot_id for binding in plan.bindings),
                contributions,
                execution.input_message_id,
                context_run_messages,
                messages,
            )
        if execution.action is AgentAction.INVOKE_LLM:
            _validate_tool_message_pairs(messages)
        tools: tuple[ToolDefinition, ...] = _tools_from_contributions(contributions)
        visible_ids = {message.message_id for message in context_run_messages}
        fact_ids: tuple[str, ...] = tuple(message_id for message_id in _fact_reference_ids(contributions) if message_id in visible_ids)
        return ContextBundle(messages, tools, ContextMetadata(0, tuple(binding.descriptor.slot_id for binding in plan.bindings), slot_snapshots=snapshots, fact_reference_message_ids=fact_ids))

    def reduce_memory(self, context: ContextBundle, run_messages: tuple[RunMessage, ...]) -> ContextBundle:
        """超限时先撤下本次新增的档案批次，不切断条目、路径或工具配对。"""
        slots = list(context.metadata.slot_snapshots)
        messages = list(context.messages)
        changed = False
        for i, slot in enumerate(slots):
            if slot.slot_id != "memory" or not isinstance(slot.content, TextSlotContent):
                continue
            text = slot.content.text
            if not text.startswith("{") or '"memories":' not in text:
                continue
            value = json.loads(text)
            shortened = encode_batch({"truncated": True, "lookup_key": value["lookup_key"]})
            content = TextSlotContent(shortened)
            contribution = ContextContribution(slot.contribution_kind, slot.status, content)
            slots[i] = replace(slot, content=content, content_hash=_content_hash(contribution))
            index = next(j for j, msg in enumerate(messages) if msg.role is MessageRole.SYSTEM and msg.content == text)
            messages[index] = replace(messages[index], content=shortened)
            changed = True
        omitted_calls = set()
        for index, message in enumerate(messages):
            if message.role is not MessageRole.TOOL or message.name != "builtin.memory.lookup":
                continue
            if not message.content.startswith("{") or '"notice":' not in message.content:
                continue
            messages[index] = replace(message, content='{"truncated":true}')
            omitted_calls.add(message.tool_call_id)
            changed = True
        if omitted_calls:
            # 事实引用槽平常不落快照，仅在缩短时记下被省略的事实号，不注入第二条消息。
            previous = next((slot for slot in slots if slot.slot_id == "memory_omissions"), None)
            ids = list(previous.content.message_ids) if previous else []
            if previous:
                slots.remove(previous)
            ids.extend(m.message_id for m in run_messages
                       if m.role is MessageRole.TOOL and m.tool_call_id in omitted_calls)
            refs = RunMessageReferencesSlotContent(tuple(ids))
            marker = ContextContribution(ContextContributionKind.RUN_MESSAGE_REFERENCES, ContextSlotStatus.EMPTY, refs)
            slots.append(ContextSlotSnapshot(
                "memory_omissions", ContextOwner.RUN, marker.kind, ContextPersistenceMode.SNAPSHOT,
                marker.status, 100, refs, _content_hash(marker),
            ))
        if not changed:
            return context
        return replace(context, messages=tuple(messages), metadata=replace(
            context.metadata, truncation_applied=True, slot_snapshots=tuple(slots),
        ))

    async def release_scope(self, owner: ContextOwner, owner_key: str) -> None:
        """由 Owner 生命周期终点释放对应缓存实例。"""
        await self._manager.release_scope(owner, owner_key)

    async def release_all(self) -> None:
        """Host 关闭时释放全部缓存 Slot 实例。"""
        await self._manager.release_all()

    def request_refresh(self, slot_id: str, owner: ContextOwner, owner_key: str) -> None:
        """向 Manager 请求精确 Owner 的 Slot 在下一安全点刷新。"""
        self._manager.request_refresh(slot_id, owner, owner_key)

    def publish_signal(self, signal: ContextRefreshSignal) -> None:
        """通过 ContextPort 发布类型化刷新事件。"""
        self._manager.publish_signal(signal)

    async def _owner_data(self, request: RunRequest, execution: RunExecutionView, task: dict | None = None) -> dict[ContextOwner, ContextOwnerSnapshot]:
        """在 Provider 边界读取 Owner 数据；Manager 永不读取外部领域数据。"""
        slots = frozenset(request.profile.context_slots)
        visible = _visible_tool_names(self._dependencies, execution) if "tools" in slots else set()
        policy_tools = [tool for tool in execution.policy.policy_data.get("tools", []) if tool["name"] in visible]
        history_text: str = request.input_snapshot.compressed_history.content if request.input_snapshot.compressed_history is not None else ""
        memory_text = await _memory_text(self._dependencies, request) if "memory" in slots else ""
        if task and execution.active_context_version:
            memory_text = next((s.content.text for s in execution.active_context_version.slots
                                if s.slot_id == "memory" and isinstance(s.content, TextSlotContent)), "")
            task = None
        return {
            ContextOwner.AGENT: ContextOwnerSnapshot(request.agent_id, {
                "system_prompt": _string_value(execution.policy.policy_data, "system_prompt"),
                "skills_text": _skills_text(self._dependencies) if "skills" in slots else "",
                "tools": policy_tools,
            }),
            ContextOwner.SCOPE: ContextOwnerSnapshot(request.scope.key, {
                "history_compression": history_text if "history_compressions" in slots else "",
                "user_info_text": _user_info_text(self._dependencies) if "user_info" in slots else "",
            }),
            ContextOwner.RUN: ContextOwnerSnapshot(execution.run_id, {
                "conversation_messages": [message.to_dict() for message in request.input_snapshot.messages] if "conversation" in slots else [],
                "message_ids": [message.message_id for message in execution.run_messages] if "run_messages" in slots else [],
                "memory_text": memory_text,
                "memory_task": task,
                "knowledge_text": await _knowledge_text(self._dependencies, request.user_message.content) if "knowledge" in slots else "",
            }),
            ContextOwner.GLOBAL: ContextOwnerSnapshot("global", {
                "available_agents_text": _available_agents_text(self._dependencies, execution)
                if "available_agents" in slots and "delegate" in visible else "",
            }),
        }


def _messages_from_contributions(run_id: str, contributions: tuple[ContextContribution, ...], run_messages: tuple[RunMessage, ...]) -> tuple[RunMessage, ...]:
    """按 Slot 顺序将快照内容和事实引用还原为实际 LLM 输入。"""
    messages: list[RunMessage] = []
    sequence: int = 1
    contribution: ContextContribution
    for contribution in contributions:
        if contribution.status is not ContextSlotStatus.INCLUDED:
            continue
        content = contribution.content
        if contribution.kind is ContextContributionKind.SYSTEM_CONTENT and isinstance(content, TextSlotContent):
            messages.append(_context_message(run_id, sequence, MessageRole.SYSTEM, content.text))
            sequence += 1
        elif contribution.kind is ContextContributionKind.HISTORY_COMPRESSIONS and isinstance(content, TextSlotContent):
            messages.append(_context_message(run_id, sequence, MessageRole.SYSTEM, f"以下是此前对话的压缩摘要：\n{content.text}"))
            sequence += 1
        elif contribution.kind is ContextContributionKind.CONVERSATION_MESSAGES and isinstance(content, ConversationMessagesSlotContent):
            for conversation_message in content.messages:
                messages.append(_context_message(run_id, sequence, conversation_message.role, conversation_message.content))
                sequence += 1
        elif contribution.kind is ContextContributionKind.RUN_MESSAGE_REFERENCES and isinstance(content, RunMessageReferencesSlotContent):
            indexed: dict[str, RunMessage] = {message.message_id: message for message in run_messages}
            for message_id in content.message_ids:
                message: RunMessage | None = indexed.get(message_id)
                if message is not None:
                    messages.append(_replay_message(run_id, sequence, message))
                    sequence += 1
    return tuple(messages)


def _tools_from_contributions(contributions: tuple[ContextContribution, ...]) -> tuple[ToolDefinition, ...]:
    """仅从 tools Slot 的实际筛选 Schema 构造 ContextBundle.tools。"""
    for contribution in contributions:
        if contribution.kind is ContextContributionKind.TOOL_DEFINITIONS and isinstance(contribution.content, ToolDefinitionsSlotContent):
            return tuple(ToolDefinition(item.name, item.description, item.parameters) for item in contribution.content.tools)
    return ()


def _fact_reference_ids(contributions: tuple[ContextContribution, ...]) -> tuple[str, ...]:
    """提取本轮 LLM_STARTED 必须记录的动态事实引用。"""
    for contribution in contributions:
        if contribution.kind is ContextContributionKind.RUN_MESSAGE_REFERENCES and isinstance(contribution.content, RunMessageReferencesSlotContent):
            return contribution.content.message_ids
    return ()


def _visible_tool_names(dependencies: ContextDependencies, execution: RunExecutionView) -> set[str]:
    """旧运行沿用冻结的工具列表作为原常驻项。"""
    granted = effective_tool_names(execution.policy, execution.execution_binding, dependencies.granted_tool_names)
    defaults = execution.policy.policy_data.get("default_tool_names", granted)
    visible = granted.intersection(set(defaults).union(execution.loaded_tool_names))
    if "delegate" in visible and not _available_agents_text(dependencies, execution):
        visible.remove("delegate")
    return visible


def _bundle_from_active_version(
    execution: RunExecutionView, dependencies: ContextDependencies, slots: tuple[str, ...],
) -> ContextBundle:
    """审批或中断恢复时以活动快照加当前事实重新构造输入。"""
    active: tuple[ContextSlotSnapshot, ...] = execution.active_context_version.slots if execution.active_context_version is not None else ()
    contributions: list[ContextContribution] = []
    filtered: list[ContextSlotSnapshot] = []
    visible = _visible_tool_names(dependencies, execution) if "tools" in slots else set()
    for slot in active:
        content, status = slot.content, slot.status
        if slot.slot_id == "tools":
            # 重放允许加入此前尚不可见的定义，来源仍是本次运行冻结的完整授权。
            content = ToolDefinitionsSlotContent(tuple(
                ToolDefinitionSlotContent(tool["name"], tool["description"], tool["parameters"])
                for tool in execution.policy.policy_data.get("tools", []) if tool["name"] in visible
            ))
            status = ContextSlotStatus.INCLUDED if content.tools else ContextSlotStatus.EMPTY
        contribution = ContextContribution(slot.contribution_kind, status, content, slot.error_code)
        contributions.append(contribution)
        filtered.append(replace(slot, content=content, status=status, content_hash=_content_hash(contribution))
                        if content != slot.content or status != slot.status else slot)
    active = tuple(filtered)
    context_run_messages = _filter_legacy_approval_results(execution.run_messages, execution.run_events)
    fact_content: RunMessageReferencesSlotContent = RunMessageReferencesSlotContent(tuple(message.message_id for message in context_run_messages))
    contributions.append(ContextContribution(ContextContributionKind.RUN_MESSAGE_REFERENCES, ContextSlotStatus.INCLUDED if fact_content.message_ids else ContextSlotStatus.EMPTY, fact_content))
    frozen: tuple[ContextContribution, ...] = tuple(contributions)
    messages = _messages_from_contributions(execution.run_id, frozen, context_run_messages)
    if any(slot.slot_id == "assistant_context" for slot in active):
        input_message = next(
            (message for message in context_run_messages if message.message_id == execution.input_message_id),
            None,
        )
        if input_message is None:
            raise ValueError("personal-assistant 缺少当前输入 RunMessage")
        if input_message.role is MessageRole.USER:
            _validate_assistant_model_input(
                (*tuple(slot.slot_id for slot in active), "run_messages"),
                frozen,
                execution.input_message_id,
                context_run_messages,
                messages,
            )
    if execution.action is AgentAction.INVOKE_LLM:
        _validate_tool_message_pairs(messages)
    return ContextBundle(messages, _tools_from_contributions(frozen), ContextMetadata(0, tuple(slot.slot_id for slot in active), slot_snapshots=active, fact_reference_message_ids=fact_content.message_ids))


def _validate_assistant_model_input(
    slot_ids: tuple[str, ...],
    contributions: tuple[ContextContribution, ...],
    input_message_id: str,
    run_messages: tuple[RunMessage, ...],
    messages: tuple[RunMessage, ...],
) -> None:
    """确保个人助理调用模型前具有摘要和当前用户输入事实。"""
    by_slot = dict(zip(slot_ids, contributions, strict=True))
    assistant_context = by_slot.get("assistant_context")
    if "assistant_context" in slot_ids and (
        assistant_context is None
        or assistant_context.status is not ContextSlotStatus.INCLUDED
        or not isinstance(assistant_context.content, TextSlotContent)
        or not assistant_context.content.text
    ):
        raise ValueError("personal-assistant 缺少有效 assistant_context Slot")
    references = by_slot.get("run_messages")
    source = next((message for message in run_messages if message.message_id == input_message_id), None)
    if (
        references is None
        or references.status is not ContextSlotStatus.INCLUDED
        or not isinstance(references.content, RunMessageReferencesSlotContent)
        or input_message_id not in references.content.message_ids
        or source is None
        or source.kind is not RunMessageKind.USER_INPUT
        or source.role is not MessageRole.USER
    ):
        raise ValueError("personal-assistant 缺少当前用户输入 RunMessage")
    if not any(message.role is MessageRole.USER and message.content == source.content for message in messages):
        raise ValueError("personal-assistant 模型输入未包含当前用户消息")


def _filter_legacy_approval_results(messages: tuple[RunMessage, ...], events: tuple[RunEvent, ...]) -> tuple[RunMessage, ...]:
    """仅从模型输入中排除旧审批事件精确引用的假工具结果。"""
    indexed = {message.message_id: message for message in messages}
    excluded: set[str] = set()
    for event in events:
        if (
            event.event_type is not RunEventType.TOOL_COMPLETED
            or event.data.get("status") != "approval_required"
            or event.data.get("tool_protocol_version") is not None
            or event.data.get("commit_id") is not None
        ):
            continue
        call_id = event.data.get("call_id")
        if not isinstance(call_id, str):
            raise ValueError("旧审批假结果事件缺少 call_id")
        source_id = event.data.get("source_response_message_id")
        if not isinstance(source_id, str):
            source_id = next((message.message_id for message in messages if message.role is MessageRole.ASSISTANT and any(call.call_id == call_id for call in message.tool_calls)), None)
        explicit_result_id = event.data.get("result_message_id")
        references = set(event.message_ids)
        if explicit_result_id is not None and explicit_result_id != "":
            if not isinstance(explicit_result_id, str):
                raise ValueError("旧审批假结果引用格式无效")
            references.add(explicit_result_id)
        for message_id in references:
            message = indexed.get(message_id)
            if message is None:
                if message_id != source_id:
                    raise ValueError("旧审批事件引用的消息不存在")
                continue
            if message.kind is RunMessageKind.TOOL_RESULT and message.role is MessageRole.TOOL:
                if message.tool_call_id != call_id:
                    raise ValueError("旧审批事件引用了其他工具调用的结果消息")
                excluded.add(message_id)
            elif message_id != source_id:
                raise ValueError("旧审批事件引用未匹配源助手或假工具结果消息")
    return tuple(message for message in messages if message.message_id not in excluded)


def _validate_tool_message_pairs(messages: tuple[RunMessage, ...]) -> None:
    """进入模型前核对助手工具调用与真实结果严格配对。"""
    call_ids = [call.call_id for message in messages if message.role is MessageRole.ASSISTANT for call in message.tool_calls]
    result_ids = [message.tool_call_id for message in messages if message.role is MessageRole.TOOL and message.tool_call_id]
    call_counts = Counter(call_ids)
    result_counts = Counter(result_ids)
    if any(count != 1 for count in call_counts.values()) or any(result_counts.get(call_id, 0) != 1 for call_id in call_counts):
        raise ValueError("模型上下文中的助手工具调用缺少唯一真实结果")
    if any(call_id not in call_counts for call_id in result_counts):
        raise ValueError("模型上下文包含没有来源助手调用的工具结果")


def _snapshots(bindings: tuple[ContextSlotBinding, ...], contributions: tuple[ContextContribution, ...]) -> tuple[ContextSlotSnapshot, ...]:
    """只将 SNAPSHOT 绑定转换为可审计 Context Version Slot。"""
    snapshots: list[ContextSlotSnapshot] = []
    for index, contribution in enumerate(contributions):
        binding: ContextSlotBinding = bindings[index]
        if binding.descriptor.persistence_mode is not ContextPersistenceMode.SNAPSHOT:
            continue
        snapshots.append(ContextSlotSnapshot(binding.descriptor.slot_id, binding.descriptor.owner, contribution.kind, binding.descriptor.persistence_mode, contribution.status, binding.descriptor.order, contribution.content, _content_hash(contribution), contribution.error_code))
    return tuple(snapshots)


def _content_hash(contribution: ContextContribution) -> str:
    """为单个直接载荷生成审计哈希。"""
    from json import dumps
    content_json: str = dumps(_content_json(contribution), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(content_json.encode("utf-8")).hexdigest()


def _content_json(contribution: ContextContribution) -> JSONValue:
    """复用快照序列化以获得规范化内容。"""
    temporary: ContextSlotSnapshot = ContextSlotSnapshot("hash", ContextOwner.RUN, contribution.kind, ContextPersistenceMode.SNAPSHOT, contribution.status, 0, contribution.content)
    return temporary.to_dict()["content"]


def _context_message(run_id: str, sequence: int, role: MessageRole, content: str) -> RunMessage:
    """为快照内容建立仅供 LLM 调用的临时消息。"""
    return RunMessage(f"context-{run_id}-{sequence}", sequence, RunMessageKind.LLM_REQUEST, role, content)


def _replay_message(run_id: str, sequence: int, message: RunMessage) -> RunMessage:
    """将唯一真实 Run Message 重新编号后用于当前模型调用。"""
    return RunMessage(f"context-{run_id}-{sequence}", sequence, RunMessageKind.LLM_REQUEST, message.role, message.content, tool_call_id=message.tool_call_id, name=message.name, tool_calls=message.tool_calls, metadata=message.metadata)


def _string_value(data: JSONMap, key: str) -> str:
    """从冻结策略读取可选文本字段。"""
    value: JSONValue | None = data.get(key)
    return value if isinstance(value, str) else ""


def _skills_text(dependencies: ContextDependencies) -> str:
    """读取技能摘要并保持 Owner 数据读取位于 Provider。"""
    registry = dependencies.skill_registry
    descriptions: str = registry.get_descriptions_block(max_desc_len=20) if registry is not None else ""
    return f"## 可用技能\n\n{descriptions}" if descriptions else ""


def _user_info_text(dependencies: ContextDependencies) -> str:
    """格式化可选用户资料。"""
    profile = dependencies.user_profile
    if profile is None:
        return ""
    lines: list[str] = []
    if profile.name:
        lines.append(f"用户: {profile.name}")
    if profile.preferred_language:
        lines.append(f"偏好语言: {profile.preferred_language}")
    return "\n".join(lines)


def _available_agents_text(dependencies: ContextDependencies, execution: RunExecutionView) -> str:
    """格式化全局 Agent 目录摘要。"""
    registry = dependencies.agent_registry
    if registry is None:
        return ""
    lines: list[str] = []
    grants = dependencies.granted_tool_names
    parent_tools = effective_tool_names(execution.policy, execution.execution_binding, grants)
    if grants is not None and "delegate" not in parent_tools:
        return ""
    for agent in registry.list_all():
        if grants is not None and not can_delegate_to(
            parent_tools, execution.policy.agent_id, agent.agent_id, agent.context_slot_ids, grants
        ):
            continue
        lines.append(f"- **{agent.agent_id}** ({agent.agent_name}): {agent.description or agent.agent_name}。能力：{', '.join(agent.capabilities) if agent.capabilities else '通用'}")
    return "## 可用子 Agent\n" + "\n".join(lines) if lines else ""


async def _memory_text(dependencies: ContextDependencies, request: RunRequest) -> str:
    """仅展示上一答实际引用的位置，正文仍来自已有对话。"""
    if request.memory_input is not None:
        previous = request.memory_input.get("previous", [])
        lines = []
        if previous:
            lines.append("上一答已展示的档案引用（字符位置左闭右开）：")
            lines.extend(f"{item['ref']}：{item['span']}，{item['state']}，{item['use']}" for item in previous)
        for receipt in request.memory_input.get("receipts", ()):
            lines.append(f"上一轮记忆操作 {receipt['ref']}：{receipt.get('mode', '')} "
                         f"{receipt['status']} {receipt.get('outcome', '')}。仅为原操作回执，待确认时可用 lookup 的 receipt 查询。")
        return "\n".join(lines)
    query = request.user_message.content
    manager = dependencies.memory_manager
    if manager is None:
        return ""
    results: tuple[MemorySearchRecord, ...] = await manager.search(query)
    return "## 相关记忆\n\n" + "\n".join(f"- ({record.source}:{record.path}) {'[' + record.title + '] ' if record.title else ''}{record.snippet}" for record in results) if results else ""


async def _knowledge_text(dependencies: ContextDependencies, query: str) -> str:
    """读取 Run 检索出的知识摘要。"""
    knowledge_base = dependencies.knowledge_base
    result: str | None = await knowledge_base.search(query) if knowledge_base is not None else None
    return f"## 相关知识\n\n{result}" if result else ""
