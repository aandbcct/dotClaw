"""E3 多 Owner Context Slot 的 Port、生命周期与接入契约测试。"""

from __future__ import annotations

from tests.runtime_v2.pa5_test_support import runtime_scope
from dotclaw.runtime.domain.scope import RunProfile

from dataclasses import dataclass, field, replace
from types import SimpleNamespace

import pytest

from dotclaw.context import (
    ContextCacheScope,
    ContextContribution,
    ContextDependencies,
    ContextOwnerPlanConfiguration,
    ContextPlanResolver,
    ContextProvider,
    ContextRefreshPolicy,
    ContextRefreshReason,
    ContextRefreshSignal,
    InMemoryContextPlanConfiguration,
    ContextSignalBus,
    ContextSlotBinding,
    ContextSlotDescriptor,
    ContextSlotManager,
    ContextSlotRegistry,
    build_context_provider,
)
from dotclaw.runtime.application.dto import ContextBundle, ConversationMessage, InputSnapshot, RunRequest
from dotclaw.runtime.application.execution import RunBudget, RunExecution
from dotclaw.runtime.domain.context import ContextVersion, ContextContributionKind, ContextOwner, ContextPersistenceMode, ContextSlotStatus, TextSlotContent, ToolDefinitionsSlotContent
from dotclaw.runtime.domain.events import RunEvent, RunEventType
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, MessageRole, RunMessage, RunMessageKind, ToolCall
from dotclaw.runtime.domain.state import AgentRunState, Created, Running, Suspended, Ended, RunStage, SuspendReason, RunOutcome
from dotclaw.context.provider import _available_agents_text
from dotclaw.agent.identity import AgentIdentity


@dataclass
class RecordingSlot:
    """记录加载、刷新和释放次数的 InMemory Slot。"""

    contribution: ContextContribution
    loads: int = 0
    refreshes: int = 0
    releases: int = 0

    async def load(self, binding: ContextSlotBinding) -> ContextContribution:
        """返回预设贡献并记录加载。"""
        self.loads += 1
        return self.contribution

    async def refresh(self, binding: ContextSlotBinding) -> None:
        """记录下一安全点的定向刷新。"""
        self.refreshes += 1

    def should_refresh(self, binding: ContextSlotBinding, signal: ContextRefreshSignal) -> bool:
        """默认接受精确指向当前绑定的刷新事件。"""
        return (
            signal.slot_id == binding.descriptor.slot_id
            and signal.owner is binding.descriptor.owner
            and signal.owner_key == binding.owner_key
        )

    async def release(self) -> None:
        """记录 Owner 生命周期释放。"""
        self.releases += 1


class FailingSlot:
    """模拟 Slot 加载失败，验证 Provider 返回结构化失败快照。"""

    async def load(self, binding: ContextSlotBinding) -> ContextContribution:
        """抛出可被 Manager 隔离的异常。"""
        raise RuntimeError("来源不可用")

    async def refresh(self, binding: ContextSlotBinding) -> None:
        """失败 Slot 不保存刷新状态。"""

    def should_refresh(self, binding: ContextSlotBinding, signal: ContextRefreshSignal) -> bool:
        """失败 Slot 仍只接收自己的精确事件。"""
        return signal.slot_id == binding.descriptor.slot_id and signal.owner_key == binding.owner_key

    async def release(self) -> None:
        """失败 Slot 不持有资源。"""


@dataclass
class PayloadFilteringSlot:
    """按事件载荷决定是否刷新的可观测 Slot。"""

    contribution: ContextContribution
    refreshes: int = 0
    received_payloads: list[bool] = field(default_factory=list)

    async def load(self, binding: ContextSlotBinding) -> ContextContribution:
        """返回固定贡献。"""
        return self.contribution

    async def refresh(self, binding: ContextSlotBinding) -> None:
        """记录真正被当前实例接受的刷新。"""
        self.refreshes += 1

    def should_refresh(self, binding: ContextSlotBinding, signal: ContextRefreshSignal) -> bool:
        """读取事件载荷，仅在显式标记时刷新当前 Owner。"""
        raw_should_refresh = signal.payload.get("should_refresh")
        should_refresh: bool = raw_should_refresh is True
        self.received_payloads.append(should_refresh)
        return (
            signal.slot_id == binding.descriptor.slot_id
            and signal.owner is binding.descriptor.owner
            and signal.owner_key == binding.owner_key
            and should_refresh
        )

    async def release(self) -> None:
        """测试 Slot 不持有外部资源。"""


def _descriptor(slot_id: str, owner: ContextOwner, kind: ContextContributionKind, scope: ContextCacheScope, order: int) -> ContextSlotDescriptor:
    """构造测试使用的精确 Slot 描述符。"""
    mode: ContextPersistenceMode = ContextPersistenceMode.FACT_REFERENCE if kind is ContextContributionKind.RUN_MESSAGE_REFERENCES else ContextPersistenceMode.SNAPSHOT
    return ContextSlotDescriptor(slot_id, owner, kind, mode, scope, ContextRefreshPolicy.SIGNAL, order)


def _request(slots: tuple[str, ...]) -> RunRequest:
    """构造含一条历史消息的冻结请求。"""
    history = ConversationMessage("history-1", MessageRole.ASSISTANT, "历史回答", "")
    user = ConversationMessage("user-1", MessageRole.USER, "当前问题", "")
    return RunRequest(runtime_scope("session-1"), "lease-1", "agent-1", user, InputSnapshot((history,), 1), RunProfile(slots, "", 8, True), "session-1", None)


def _provider(
    registry: ContextSlotRegistry,
    manager: ContextSlotManager,
    slot_ids: tuple[str, ...],
) -> ContextProvider:
    """按已注册 Descriptor 构造测试专用的 Owner 可配置 Context Plan。"""
    grouped: dict[ContextOwner, list[str]] = {}
    slot_id: str
    for slot_id in slot_ids:
        owner: ContextOwner = registry.descriptor(slot_id).owner
        grouped.setdefault(owner, []).append(slot_id)
    configurations: tuple[ContextOwnerPlanConfiguration, ...] = tuple(
        ContextOwnerPlanConfiguration(owner, tuple(grouped[owner]))
        for owner in ContextOwner
        if owner in grouped
    )
    configuration: InMemoryContextPlanConfiguration = InMemoryContextPlanConfiguration(configurations)
    return ContextProvider(ContextPlanResolver(registry, configuration), manager, ContextDependencies())


def _execution(request: RunRequest, run_messages: tuple[RunMessage, ...] = ()) -> RunExecution:
    """构造带工具 Schema 的冻结执行态。"""
    policy = AgentPolicySnapshot(
        request.agent_id,
        "identity-v1",
        "model-v1",
        8,
        policy_data={
            "system_prompt": "身份提示词",
            "tools": [{"name": "lookup", "description": "查询", "parameters": {"type": "object"}}],
        },
    )
    return RunExecution("run-1", request, policy, AgentRunState(mode=Running(RunStage.CALLING_LLM)), RunBudget(8), run_messages=run_messages)


async def test_bound_slots_are_snapshotted_and_unenabled_slot_is_absent() -> None:
    """已绑定 Slot 全部写入 INCLUDED、EMPTY 或 FAILED；未启用的不出现。"""
    registry = ContextSlotRegistry()
    included = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.INCLUDED, TextSlotContent("自定义内容")))
    empty = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.EMPTY))
    registry.register(_descriptor("custom", ContextOwner.AGENT, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.AGENT, 10), lambda: included)
    registry.register(_descriptor("empty", ContextOwner.SCOPE, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.SCOPE, 20), lambda: empty)
    registry.register(_descriptor("failed", ContextOwner.RUN, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.RUN, 30), FailingSlot)
    registry.register(_descriptor("unenabled", ContextOwner.GLOBAL, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.AGENT, 40), lambda: empty)
    provider = _provider(
        registry,
        ContextSlotManager(registry, ContextSignalBus()),
        ("custom", "empty", "failed"),
    )
    request = _request(('custom', 'empty', 'failed'))

    bundle: ContextBundle = await provider.build(request, _execution(request).view())

    assert [snapshot.slot_id for snapshot in bundle.metadata.slot_snapshots] == ["custom", "empty", "failed"]
    assert [snapshot.status for snapshot in bundle.metadata.slot_snapshots] == [ContextSlotStatus.INCLUDED, ContextSlotStatus.EMPTY, ContextSlotStatus.FAILED]
    assert "unenabled" not in bundle.metadata.source_names
    assert [message.content for message in bundle.messages] == ["自定义内容"]


async def test_run_messages_slot_only_snapshots_identifiers_and_tools_stay_structured() -> None:
    """RunMessagesSlot 不复制正文，实际工具 Schema 仅进入 ContextBundle.tools。"""
    request = _request(('identity', 'tools', 'conversation', 'run_messages'))
    source = RunMessage("assistant-1", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "", tool_calls=(ToolCall("call-1", "lookup", {}),))
    run_message = RunMessage("tool-result-1", 2, RunMessageKind.TOOL_RESULT, MessageRole.TOOL, "私有工具输出", tool_call_id="call-1")
    bundle = await build_context_provider(ContextDependencies()).build(request, _execution(request, (source, run_message)).view())

    tools_snapshot = next(snapshot for snapshot in bundle.metadata.slot_snapshots if snapshot.slot_id == "tools")
    assert all(snapshot.slot_id != "run_messages" for snapshot in bundle.metadata.slot_snapshots)
    assert bundle.metadata.fact_reference_message_ids == ("assistant-1", "tool-result-1")
    assert tools_snapshot.status is ContextSlotStatus.INCLUDED
    assert isinstance(tools_snapshot.content, ToolDefinitionsSlotContent)
    assert [item.to_dict() for item in tools_snapshot.content.tools] == [tool.to_dict() for tool in bundle.tools]
    assert bundle.tools[0].name == "lookup"
    assert all("lookup" not in message.content for message in bundle.messages if message.role is MessageRole.SYSTEM)
    assert bundle.messages[-1].content == "私有工具输出"


async def test_signal_and_direct_refresh_take_effect_at_next_build() -> None:
    """外部只能请求刷新或发布信号，具体 Slot 在下一个安全点刷新。"""
    registry = ContextSlotRegistry()
    slot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.INCLUDED, TextSlotContent("内容")))
    registry.register(_descriptor("refreshable", ContextOwner.AGENT, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.AGENT, 10), lambda: slot)
    signals = ContextSignalBus()
    manager = ContextSlotManager(registry, signals)
    provider = _provider(registry, manager, ("refreshable",))
    request = _request(('refreshable',))

    await provider.build(request, _execution(request).view())
    provider.request_refresh("refreshable", ContextOwner.AGENT, "agent-1")
    await provider.build(request, _execution(request).view())
    provider.publish_signal(ContextRefreshSignal(
        "refreshable",
        ContextOwner.AGENT,
        "agent-1",
        ContextRefreshReason.CONFIGURATION_CHANGED,
        {"version": "v2"},
    ))
    await provider.build(request, _execution(request).view())
    provider.publish_signal(ContextRefreshSignal(
        "unbound",
        ContextOwner.AGENT,
        "agent-1",
        ContextRefreshReason.CONFIGURATION_CHANGED,
        {},
    ))
    await provider.build(request, _execution(request).view())

    assert slot.loads == 4
    assert slot.refreshes == 2


async def test_release_scope_releases_cached_owner_instances() -> None:
    """Run、Session 与 Agent 生命周期均可释放对应缓存，不混用旧 Scope 语义。"""
    registry = ContextSlotRegistry()
    agent_slot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.EMPTY))
    session_slot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.EMPTY))
    run_slot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.EMPTY))
    registry.register(_descriptor("agent", ContextOwner.AGENT, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.AGENT, 10), lambda: agent_slot)
    registry.register(_descriptor("session", ContextOwner.SCOPE, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.SCOPE, 20), lambda: session_slot)
    registry.register(_descriptor("run", ContextOwner.RUN, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.RUN, 30), lambda: run_slot)
    provider = _provider(
        registry,
        ContextSlotManager(registry, ContextSignalBus()),
        ("agent", "session", "run"),
    )
    request = _request(('agent', 'session', 'run'))

    await provider.build(request, _execution(request).view())
    await provider.release_scope(ContextOwner.RUN, "run-1")
    await provider.release_scope(ContextOwner.SCOPE, runtime_scope("session-1").key)
    await provider.release_scope(ContextOwner.AGENT, "agent-1")

    assert (agent_slot.releases, session_slot.releases, run_slot.releases) == (1, 1, 1)


async def test_release_all_releases_every_cached_instance() -> None:
    """Host 关闭时 release_all 释放全部 Owner 的缓存实例，等价于逐个释放。"""
    registry = ContextSlotRegistry()
    agent_slot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.EMPTY))
    session_slot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.EMPTY))
    run_slot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.EMPTY))
    registry.register(_descriptor("agent", ContextOwner.AGENT, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.AGENT, 10), lambda: agent_slot)
    registry.register(_descriptor("session", ContextOwner.SCOPE, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.SCOPE, 20), lambda: session_slot)
    registry.register(_descriptor("run", ContextOwner.RUN, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.RUN, 30), lambda: run_slot)
    provider = _provider(
        registry,
        ContextSlotManager(registry, ContextSignalBus()),
        ("agent", "session", "run"),
    )
    request = _request(('agent', 'session', 'run'))

    await provider.build(request, _execution(request).view())
    await provider.release_all()

    assert (agent_slot.releases, session_slot.releases, run_slot.releases) == (1, 1, 1)



async def test_cache_instance_isolated_by_exact_owner_key() -> None:
    """相同 Slot 类型在不同 Agent Owner 下必须创建独立实例。"""
    registry = ContextSlotRegistry()
    instances: list[RecordingSlot] = []

    def create_slot() -> RecordingSlot:
        """为每个缓存键创建可观测的独立实例。"""
        slot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.EMPTY))
        instances.append(slot)
        return slot

    registry.register(_descriptor("agent_cache", ContextOwner.AGENT, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.AGENT, 10), create_slot)
    provider = _provider(
        registry,
        ContextSlotManager(registry, ContextSignalBus()),
        ("agent_cache",),
    )
    first_request = _request(('agent_cache',))
    second_request = replace(first_request, agent_id="agent-2")

    await provider.build(first_request, _execution(first_request).view())
    await provider.build(second_request, _execution(second_request).view())

    assert len(instances) == 2


async def test_owner_plan_configuration_composes_all_owner_scopes_without_global_slot_tuple() -> None:
    """Agent、Session、Run、Global 的有效配置独立组合，新增 Slot 只需写入配置。"""
    registry = ContextSlotRegistry()
    global_slot: RecordingSlot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.INCLUDED, TextSlotContent("全局")))
    agent_slot: RecordingSlot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.INCLUDED, TextSlotContent("Agent")))
    session_slot: RecordingSlot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.INCLUDED, TextSlotContent("Session")))
    run_slot: RecordingSlot = RecordingSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.INCLUDED, TextSlotContent("Run")))
    registry.register(_descriptor("global_extra", ContextOwner.GLOBAL, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.NONE, 10), lambda: global_slot)
    registry.register(_descriptor("agent_extra", ContextOwner.AGENT, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.AGENT, 20), lambda: agent_slot)
    registry.register(_descriptor("session_extra", ContextOwner.SCOPE, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.SCOPE, 30), lambda: session_slot)
    registry.register(_descriptor("run_extra", ContextOwner.RUN, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.RUN, 40), lambda: run_slot)
    configuration: InMemoryContextPlanConfiguration = InMemoryContextPlanConfiguration(
        default_configurations=(
            ContextOwnerPlanConfiguration(ContextOwner.GLOBAL, ("global_extra",)),
            ContextOwnerPlanConfiguration(ContextOwner.AGENT, ("agent_extra",)),
        ),
        owner_configurations={
            ContextOwner.SCOPE: {runtime_scope("session-1").key: ("session_extra",)},
            ContextOwner.RUN: {"run-1": ("run_extra",)},
        },
    )
    provider: ContextProvider = ContextProvider(
        ContextPlanResolver(registry, configuration),
        ContextSlotManager(registry, ContextSignalBus()),
        ContextDependencies(),
    )
    request: RunRequest = _request(('global_extra', 'agent_extra', 'session_extra', 'run_extra'))

    bundle: ContextBundle = await provider.build(request, _execution(request).view())

    assert bundle.metadata.source_names == ("global_extra", "agent_extra", "session_extra", "run_extra")
    assert [message.content for message in bundle.messages[:4]] == ["全局", "Agent", "Session", "Run"]


async def test_signal_payload_filtering_and_owner_key_isolation() -> None:
    """同类 Slot 的事件载荷由实例判断，刷新绝不影响其他 Owner Key。"""
    registry = ContextSlotRegistry()
    instances: list[PayloadFilteringSlot] = []

    def create_slot() -> PayloadFilteringSlot:
        """创建可分别观察的 Agent 缓存实例。"""
        slot = PayloadFilteringSlot(ContextContribution(ContextContributionKind.SYSTEM_CONTENT, ContextSlotStatus.EMPTY))
        instances.append(slot)
        return slot

    registry.register(_descriptor("filtered", ContextOwner.AGENT, ContextContributionKind.SYSTEM_CONTENT, ContextCacheScope.AGENT, 10), create_slot)
    signals: ContextSignalBus = ContextSignalBus()
    provider: ContextProvider = _provider(registry, ContextSlotManager(registry, signals), ("filtered",))
    first_request: RunRequest = _request(('filtered',))
    second_request: RunRequest = replace(first_request, agent_id="agent-2")

    await provider.build(first_request, _execution(first_request).view())
    await provider.build(second_request, _execution(second_request).view())
    provider.publish_signal(ContextRefreshSignal(
        "filtered",
        ContextOwner.AGENT,
        "agent-1",
        ContextRefreshReason.EXTERNAL_SOURCE_CHANGED,
        {"should_refresh": False},
    ))
    provider.publish_signal(ContextRefreshSignal(
        "filtered",
        ContextOwner.AGENT,
        "agent-2",
        ContextRefreshReason.EXTERNAL_SOURCE_CHANGED,
        {"should_refresh": True},
    ))
    await provider.build(first_request, _execution(first_request).view())
    await provider.build(second_request, _execution(second_request).view())

    assert len(instances) == 2
    assert instances[0].received_payloads == [False]
    assert instances[1].received_payloads == [True]
    assert [slot.refreshes for slot in instances] == [0, 1]


async def test_replay_rechecks_frozen_defaults_and_parent_grants() -> None:
    """旧快照仅能移除撤权项，不能将新增权限写回冻结定义。"""
    grants = {"agent-1": ("lookup", "other"), "parent": ("lookup",)}
    provider = build_context_provider(ContextDependencies(granted_tool_names=grants.__getitem__))
    request = _request(("tools",))
    execution = _execution(request)
    execution.policy.policy_data["resource_policy"] = {"parents": [{"agent_id": "parent"}]}
    initial = await provider.build(request, execution.view())
    assert [tool.name for tool in initial.tools] == ["lookup"]
    execution.active_context_version = ContextVersion(1, "t", initial.metadata.slot_snapshots, "", "")
    execution.replay_active_context = True
    grants["parent"] = ("other",)
    replay = await provider.build(request, execution.view())
    assert replay.tools == ()
    assert replay.metadata.slot_snapshots[0].content == ToolDefinitionsSlotContent(())
    assert initial.metadata.slot_snapshots[0].content.tools[0].name == "lookup"
    execution.replay_active_context = False
    grants["parent"] = ("lookup",)
    execution.policy.policy_data["default_tool_names"] = []
    assert (await provider.build(request, execution.view())).tools == ()


async def test_load_rebuilds_an_empty_tool_slot_without_refreshing_other_frozen_slots() -> None:
    request = _request(("identity", "tools", "conversation"))
    first = _execution(request)
    first.policy.policy_data["default_tool_names"] = []
    grants = {"agent-1": ("lookup", "new")}
    provider = build_context_provider(ContextDependencies(granted_tool_names=grants.__getitem__))
    initial = await provider.build(request, first.view())
    assert not initial.tools
    first.active_context_version = ContextVersion(1, "t", initial.metadata.slot_snapshots, "", "")
    first.replay_active_context = True
    first.loaded_tool_names = ("lookup", "new")
    first.policy.policy_data["system_prompt"] = "不应重新读取"
    rebuilt = await provider.build(request, first.view())
    assert [tool.name for tool in rebuilt.tools] == ["lookup"]
    for old, new in zip(initial.metadata.slot_snapshots, rebuilt.metadata.slot_snapshots, strict=True):
        if old.slot_id == "tools":
            assert old.status is ContextSlotStatus.EMPTY and new.status is ContextSlotStatus.INCLUDED
            assert old.content_hash != new.content_hash
        else:
            assert old == new
    # 同身份的另一个运行没有加载回执，空常驻及禁用工具槽都必须保持为空。
    other = replace(first, run_id="other", replay_active_context=False, active_context_version=None, loaded_tool_names=())
    assert not (await provider.build(request, other.view())).tools
    restricted = replace(request, profile=replace(request.profile, context_slots=("identity", "conversation")))
    assert not (await provider.build(restricted, first.view())).tools


def test_available_agents_filters_by_parent_tool_intersection() -> None:
    """后台运行只展示与父运行实际工具有交集的委派目标。"""
    execution = SimpleNamespace(
        execution_binding=SimpleNamespace(allowed_tool_names=("builtin.files.read_text", "delegate")),
        policy=SimpleNamespace(
            agent_id="background-default",
            policy_data={"tools": [{"name": "builtin.files.read_text"}, {"name": "delegate"}]},
        ),
    )
    registry = SimpleNamespace(list_all=lambda: [
        AgentIdentity(agent_id="background-default", agent_name="后台"),
        AgentIdentity(agent_id="reader", agent_name="读取者", default_tools=["builtin.files.read_text"]),
        AgentIdentity(agent_id="writer", agent_name="写入者", default_tools=["builtin.files.write_text"]),
    ])
    grants = {"reader": ("builtin.files.read_text",), "writer": ("builtin.files.write_text",),
              "background-default": ("builtin.files.read_text", "delegate"), "personal-assistant": ()}
    dependencies = ContextDependencies(agent_registry=registry, granted_tool_names=grants.__getitem__)
    discovery = ("builtin.tools.discover", "builtin.tools.load")
    execution.execution_binding.allowed_tool_names += discovery
    execution.policy.policy_data["tools"].extend({"name": name} for name in discovery)
    grants["background-default"] += discovery
    grants["writer"] += discovery
    text = _available_agents_text(dependencies, execution)
    assert "reader" in text
    assert "writer" not in text
    assert "background-default" not in text
    ordinary_execution = SimpleNamespace(
        execution_binding=None,
        policy=SimpleNamespace(agent_id="personal-assistant", policy_data={"tools": []}),
    )
    assert _available_agents_text(dependencies, ordinary_execution) == ""


def test_legacy_approval_filter_removes_only_exact_fake_result_and_keeps_empty_result() -> None:
    from dotclaw.context.provider import _filter_legacy_approval_results, _validate_tool_message_pairs
    from dotclaw.runtime.domain.facts import ToolCall

    source = RunMessage(
        "source", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "",
        tool_calls=(ToolCall("call-1", "lookup", {}),),
    )
    fake = RunMessage("fake", 2, RunMessageKind.TOOL_RESULT, MessageRole.TOOL, "approval required", "call-1")
    actual_empty = RunMessage("actual", 3, RunMessageKind.TOOL_RESULT, MessageRole.TOOL, "", "call-1")
    approval = RunEvent(
        "run-1", runtime_scope("session-1"), 1, RunEventType.TOOL_COMPLETED, "t1", ("fake",),
        data={"call_id": "call-1", "status": "approval_required", "result_message_id": "fake"},
    )

    filtered = _filter_legacy_approval_results((source, fake, actual_empty), (approval,))
    assert tuple(message.message_id for message in filtered) == ("source", "actual")
    _validate_tool_message_pairs(filtered)
    broken = replace(approval, message_ids=("source", "missing-fake"), data={"call_id": "call-1", "status": "approval_required"})
    with pytest.raises(ValueError, match="消息不存在"):
        _filter_legacy_approval_results((source,), (broken,))
