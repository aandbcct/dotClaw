"""跟进 Runtime 的文件事实与 SQLite 检查集成回归。"""

import asyncio
import json
import sqlite3
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from dotclaw.assistant.followup_runner import RuntimeFollowupRunner
from dotclaw.assistant.followup_coordinator import FollowupCoordinator
from dotclaw.assistant.followup_prompt import followup_system_prompt
from dotclaw.assistant.service import ASSISTANT_AGENT_ID, ASSISTANT_SESSION_ID
from dotclaw.agent.identity import AgentIdentity
from dotclaw.config.settings import Config
from dotclaw.context.provider import ContextProvider
from dotclaw.personal_tasks.followup_models import (
    FollowupCheckpointInput,
    FollowupNodeKind,
    FollowupSetInput,
    FollowupSource,
    FollowupSourceKind,
)
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.models import TaskDeadline
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.runtime.adapters import RunRepositoryAdapter
from dotclaw.runtime.application.run_change_notifier import RunChangeNotifier
from dotclaw.runtime.application.dto import ConversationMessage, ConversationSnapshot, ContextBundle, RunMessage, RunRequest
from dotclaw.runtime.application.ports import LLMPort, LLMOutputPort, RunPolicyPort
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, MessageRole, RunMessageKind, RunOrigin, RunOriginKind
from dotclaw.runtime.adapters.agent_policy_resolver import AgentPolicyResolver
from dotclaw.runtime.application.session_run_coordinator import SessionRunCoordinator
from dotclaw.session.session import SessionManager
from tests.runtime_v2.test_e4_runtime_safety import ScriptedCompactor, ScriptedCounter, _engine


class _SessionModelPolicy(RunPolicyPort):
    """按固定助理 Session 模型构造 Runtime 冻结策略。"""

    def __init__(self) -> None:
        self.calls = 0

    async def resolve(self, request):
        self.calls += 1
        return AgentPolicySnapshot(
            request.agent_id,
            "policy-test",
            request.model_id,
            4,
            policy_data={"context_window": 4096, "tokenizer_encoding": "cl100k_base"},
        )


class _WaitDecisionLLM(LLMPort):
    """Fake 模型给出只引用冻结节点的等待决定。"""

    def __init__(self, node_id: str, schema_version: int = 1) -> None:
        self.node_id = node_id
        self.schema_version = schema_version
        self.calls = 0

    async def complete(self, context: ContextBundle, execution, output_port: LLMOutputPort | None = None) -> RunMessage:
        self.calls += 1
        decision = (
            '{"action":"wait","reason":"暂不联系","evidence_refs":[],"message":null,'
            f'"node_results":[{{"node_id":"{self.node_id}","outcome":"defer",'
            '"reason":"等待明确结果","next_at":"2030-01-02T11:00:00+00:00"}]}'
        )
        if self.schema_version == 2:
            decision = (
                '{"action":"wait","reason":"暂不联系","evidence_refs":[],"message":null,'
                f'"node_results":[{{"node_id":"{self.node_id}","outcome":"wait",'
                '"reason":"暂不联系"}],"next_plan":null,"waiting_reason":"等待用户提供进展"}'
            )
        return RunMessage(
            "followup-final",
            1,
            RunMessageKind.LLM_RESPONSE,
            MessageRole.ASSISTANT,
            decision,
        )


@pytest.mark.asyncio
async def test_followup_context_has_fixed_roles_and_no_tools():
    request = RunRequest(
        session_id=ASSISTANT_SESSION_ID,
        lease_id="followup-lease:check-id:1",
        agent_id=ASSISTANT_AGENT_ID,
        user_message=ConversationMessage(
            "followup-input:check-id:1", MessageRole.SYSTEM, "冻结快照", "2030-01-02T10:00:00+00:00"
        ),
        conversation=ConversationSnapshot(ASSISTANT_SESSION_ID, (), 0),
        run_id="followup-check-id-1",
        model_id="test-model",
        origin=RunOrigin(RunOriginKind.ASSISTANT_FOLLOWUP, "check-id"),
    )
    execution = SimpleNamespace(
        run_id=request.run_id,
        policy=SimpleNamespace(policy_data={"system_prompt": "固定系统提示"}),
    )
    context = await ContextProvider(None, None, None).build(request, execution)

    assert [message.role for message in context.messages] == [
        MessageRole.SYSTEM,
        MessageRole.SYSTEM,
        MessageRole.ASSISTANT,
    ]
    assert [message.content for message in context.messages] == [
        "固定系统提示",
        "冻结快照",
        "开始本次后台检查，仅依据系统提供的快照输出结构化决定。",
    ]
    assert context.tools == ()


@pytest.mark.asyncio
async def test_followup_policy_disables_model_fallback_without_changing_user_policy(tmp_path):
    resolver = AgentPolicyResolver(
        AgentIdentity(ASSISTANT_AGENT_ID),
        Config(),
        SimpleNamespace(snapshot_definitions=lambda: ()),
        tmp_path,
    )
    background = RunRequest(
        ASSISTANT_SESSION_ID,
        "lease-background",
        ASSISTANT_AGENT_ID,
        ConversationMessage("background-input", MessageRole.SYSTEM, '{"schema_version":1}', "2030-01-02T10:00:00Z"),
        ConversationSnapshot(ASSISTANT_SESSION_ID, (), 0),
        run_id="followup-check-id-1",
        model_id="test-model",
        origin=RunOrigin(RunOriginKind.ASSISTANT_FOLLOWUP, "check-id"),
    )
    regular = RunRequest(
        ASSISTANT_SESSION_ID,
        "lease-user",
        ASSISTANT_AGENT_ID,
        ConversationMessage("user-input", MessageRole.USER, "hello", "2030-01-02T10:00:00Z"),
        ConversationSnapshot(ASSISTANT_SESSION_ID, (), 0),
        run_id="user-run",
        model_id="test-model",
    )

    background_policy = await resolver.resolve(background)
    regular_policy = await resolver.resolve(regular)
    background_v2 = RunRequest(
        ASSISTANT_SESSION_ID,
        "lease-background-v2",
        ASSISTANT_AGENT_ID,
        ConversationMessage("background-input-v2", MessageRole.SYSTEM, '{"schema_version":2}', "2030-01-02T10:00:00Z"),
        ConversationSnapshot(ASSISTANT_SESSION_ID, (), 0),
        run_id="followup-check-v2-1",
        model_id="test-model",
        origin=RunOrigin(RunOriginKind.ASSISTANT_FOLLOWUP, "check-v2"),
    )
    background_v2_policy = await resolver.resolve(background_v2)

    assert background_policy.policy_data["allow_model_fallback"] is False
    assert background_policy.policy_data["system_prompt"] == followup_system_prompt(1)
    assert background_v2_policy.policy_data["system_prompt"] == followup_system_prompt(2)
    assert "allow_model_fallback" not in regular_policy.policy_data


@pytest.mark.asyncio
async def test_waiting_foreground_submission_precedes_another_background_attempt():
    class _BusyEngine:
        def __init__(self) -> None:
            self.background_started = asyncio.Event()
            self.release_background = asyncio.Event()
            self.executed: list[str] = []

        async def active_run(self, session_id):
            return None

        async def execute(self, request, output_port=None):
            self.executed.append(request.run_id)
            if request.origin.kind is RunOriginKind.ASSISTANT_FOLLOWUP:
                self.background_started.set()
                await self.release_background.wait()
            return SimpleNamespace(run_id=request.run_id, control_status=None)

    engine = _BusyEngine()
    coordinator = SessionRunCoordinator(engine, run_change_notifier=RunChangeNotifier())
    background_request = RunRequest(
        ASSISTANT_SESSION_ID,
        "background-lease",
        ASSISTANT_AGENT_ID,
        ConversationMessage("background-input", MessageRole.SYSTEM, "snapshot", "2030-01-02T10:00:00Z"),
        ConversationSnapshot(ASSISTANT_SESSION_ID, (), 0),
        run_id="followup-check-id-1",
        model_id="test-model",
        origin=RunOrigin(RunOriginKind.ASSISTANT_FOLLOWUP, "check-id"),
    )
    foreground_request = RunRequest(
        ASSISTANT_SESSION_ID,
        "foreground-lease",
        ASSISTANT_AGENT_ID,
        ConversationMessage("user-input", MessageRole.USER, "hello", "2030-01-02T10:00:00Z"),
        ConversationSnapshot(ASSISTANT_SESSION_ID, (), 0),
        run_id="foreground-run",
        model_id="test-model",
    )

    async def bind_first_background():
        return background_request

    background = asyncio.create_task(
        coordinator.try_submit_background(ASSISTANT_SESSION_ID, bind_first_background)
    )
    await engine.background_started.wait()
    foreground = asyncio.create_task(coordinator.submit(foreground_request))
    while coordinator._foreground_waiters.get(ASSISTANT_SESSION_ID, 0) == 0:
        await asyncio.sleep(0)

    async def must_not_bind():
        raise AssertionError("已有等待前台时后台不得准备或绑定检查")

    assert await coordinator.try_submit_background(ASSISTANT_SESSION_ID, must_not_bind) is None
    engine.release_background.set()
    await background
    await foreground
    assert engine.executed == ["followup-check-id-1", "foreground-run"]


@pytest.mark.asyncio
@pytest.mark.parametrize("schema_version", [1, 2])
async def test_followup_runtime_runs_system_snapshot_without_projecting_dialogue(tmp_path, schema_version):
    """SQLite 检查复用 Runtime，以 SYSTEM 输入运行且不写入用户对话投影。"""
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    database = tmp_path / "assistant.sqlite3"
    task_repository = SqlitePersonalTaskRepository(database, ZoneInfo("UTC"))
    await task_repository.initialize()
    task_service = PersonalTaskService(task_repository, timezone=ZoneInfo("UTC"), clock=lambda: now)
    followup_repository = SqliteFollowupRepository(database)
    followup_service = FollowupService(
        followup_repository, timezone=ZoneInfo("UTC"), clock=lambda: now
    )
    task = await task_service.create(
        title="准备验收", deadline=TaskDeadline("date", date(2030, 1, 10))
    )
    await followup_service.set(
        FollowupSetInput(
            task_id=task.task.id,
            expected_task_version=task.task.version,
            expected_followup_version=None,
            agreement="完成后确认",
            first_checkpoint=FollowupCheckpointInput(
                kind=FollowupNodeKind.PROGRESS,
                at=now - timedelta(minutes=1),
                purpose="检查进度",
                explicit_time=False,
            ),
            source_quote="请跟进",
        ),
        FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id="input-test"),
        "set-test",
    )
    check = await followup_service.prepare_check(task.task.id, now)
    if schema_version == 1:
        # 用真实 SQLite 检查行构造历史冻结输入，模拟迁移前缺少 schema_version 的 v1 记录。
        raw = asdict(check.input)
        raw.pop("schema_version")
        raw.pop("contact_allowed_at")
        for key in ("mode", "discovery_basis", "next_action_reason", "review_basis", "review_count"):
            raw["arrangement"].pop(key)
        legacy_input = json.dumps(
            raw,
            ensure_ascii=False,
            default=lambda value: value.isoformat() if isinstance(value, datetime) else value.value,
        )
        with sqlite3.connect(database) as connection:
            connection.execute("UPDATE followup_checks SET input_json=? WHERE id=?", (legacy_input, check.id))
        check = await followup_service.load_check(check.id)
        assert check.input.schema_version == 1
        assert "schema_version" not in json.loads(legacy_input)
    else:
        assert check.input.schema_version == 2

    run_repository = RunRepositoryAdapter(tmp_path / "runtime")
    llm = _WaitDecisionLLM(check.input.due_checkpoints[0].id, check.input.schema_version)
    policy = _SessionModelPolicy()
    engine, _ = _engine(
        tmp_path / "runtime",
        ScriptedCounter(0),
        ScriptedCompactor(),
        llm,
        repository=run_repository,
        policy_port=policy,
    )
    class _CapturingEngine:
        def __init__(self, delegate):
            self.delegate = delegate
            self.requests = []

        def __getattr__(self, name):
            return getattr(self.delegate, name)

        async def execute(self, request, output_port=None):
            self.requests.append(request.to_dict())
            return await self.delegate.execute(request, output_port)

    captured_engine = _CapturingEngine(engine)
    runtime = SessionRunCoordinator(captured_engine, run_change_notifier=RunChangeNotifier())
    sessions = SessionManager(tmp_path / "sessions")
    waiting_runner = RuntimeFollowupRunner(runtime, sessions, followup_service, clock=lambda: now)
    waiting = await waiting_runner.run(check.input, check.run_id)
    assert waiting.status.value == "busy"
    assert (await followup_service.load_check(check.id)).state.value == "pending"
    await sessions.create(
        agent_id=ASSISTANT_AGENT_ID,
        title="个人助理",
        model="",
        session_id=ASSISTANT_SESSION_ID,
    )
    unconfigured_session = await sessions.load(ASSISTANT_SESSION_ID)
    assert unconfigured_session is not None
    waiting_for_model = await waiting_runner.run(check.input, check.run_id)
    assert waiting_for_model.status.value == "busy"
    assert (await followup_service.load_check(check.id)).state.value == "pending"
    unconfigured_session.model = "test-model"
    await sessions.save(unconfigured_session)
    runner = RuntimeFollowupRunner(
        runtime, sessions, followup_service, clock=lambda: now
    )

    # 先按正式准备路径冻结完整请求并持久化，模拟绑定后、Runtime 建 Run 前进程退出。
    original_request = await runner._prepare_and_bind(check.input, check.run_id)
    assert original_request is not None
    original_request_data = original_request.to_dict()
    if schema_version == 1:
        frozen_input = json.loads(original_request.user_message.content)
        assert "schema_version" not in frozen_input
        assert "contact_allowed_at" not in frozen_input
        assert not {
            "mode", "discovery_basis", "next_action_reason", "review_basis", "review_count"
        } & frozen_input["arrangement"].keys()
        legacy_request_content = json.dumps(
            json.loads(legacy_input), ensure_ascii=False, separators=(",", ":")
        )
        assert original_request.user_message.content == legacy_request_content
    else:
        altered_snapshot = json.loads(original_request.user_message.content)
        altered_snapshot.pop("schema_version")
        altered_request = replace(
            original_request,
            user_message=replace(
                original_request.user_message,
                content=json.dumps(altered_snapshot, ensure_ascii=False, separators=(",", ":")),
            ),
        )
        with pytest.raises(ValueError, match="冻结请求与跟进检查不匹配"):
            RuntimeFollowupRunner._validate_frozen_request(altered_request, check.input, check.run_id)
    stored_before_run = await followup_service.load_check(check.id)
    assert stored_before_run.request == original_request_data
    assert await runtime.get_run(check.run_id) is None
    assert await runtime.get_run_session_id(check.run_id) is None

    # 重启后当前 Session 已变化；恢复必须使用持久化请求中的完整快照。
    changed_session = await sessions.load(ASSISTANT_SESSION_ID)
    assert changed_session is not None
    changed_session.model = "changed-model"
    changed_session.add_conversation("后续对话", "新的历史", [])
    await sessions.save(changed_session)
    restarted_runner = RuntimeFollowupRunner(
        runtime, sessions, followup_service, clock=lambda: now
    )
    result = await restarted_runner.run(check.input, check.run_id)

    assert result.status.value == "completed"
    run = await runtime.get_run(check.run_id)
    assert run is not None
    assert run.session_id == ASSISTANT_SESSION_ID
    assert run.agent_id == ASSISTANT_AGENT_ID
    assert run.origin.kind.value == "assistant_followup"
    assert run.origin.reference_id == check.id
    assert run.policy.model_id == original_request_data["model_id"] == "test-model"
    assert captured_engine.requests == [original_request_data]
    assert captured_engine.requests[0]["user_message"] == original_request_data["user_message"]
    if schema_version == 1:
        assert captured_engine.requests[0]["user_message"]["content"] == legacy_request_content
    assert captured_engine.requests[0]["lease_id"] == original_request_data["lease_id"]
    assert captured_engine.requests[0]["model_id"] == original_request_data["model_id"]
    assert captured_engine.requests[0]["conversation"] == original_request_data["conversation"]
    assert captured_engine.requests[0]["origin"] == original_request_data["origin"]
    assert captured_engine.requests[0]["model_id"] == "test-model"
    assert captured_engine.requests[0]["conversation"]["version"] == 0
    assert captured_engine.requests[0]["user_message"]["role"] == "system"
    assert captured_engine.requests[0]["user_message"]["id"] == original_request_data["user_message"]["id"]
    assert captured_engine.requests[0]["user_message"]["created_at"] == original_request_data["user_message"]["created_at"]
    messages = await run_repository.load_messages(ASSISTANT_SESSION_ID, check.run_id)
    system_input = next(message for message in messages if message.kind is RunMessageKind.SYSTEM_INPUT)
    assert system_input.role is MessageRole.SYSTEM
    assert system_input.content == original_request_data["user_message"]["content"]
    assert system_input.metadata["created_at"] == original_request_data["user_message"]["created_at"]
    assert not any(message.kind.value == "user_input" for message in messages)
    assert await run_repository.load_conversation(ASSISTANT_SESSION_ID) == ()
    stored = await followup_service.load_check(check.id)
    assert stored.request == original_request_data
    assert stored.request["run_id"] == check.run_id
    assert stored.request["origin"] == {
        "kind": "assistant_followup",
        "reference_id": check.id,
    }
    assert stored.state.value == "running"

    # 模拟 Runtime 已完成、业务提交尚未执行时进程退出后的启动恢复。
    coordinator = FollowupCoordinator(followup_service, restarted_runner, clock=lambda: now)
    await coordinator.start()
    driver = coordinator._driver_task
    assert driver is not None
    await driver
    await coordinator.stop()
    recovered = await followup_service.load_check(check.id)
    assert recovered.state.value == "applied"
    assert llm.calls == 1
    assert policy.calls == 1
    assert recovered.decision is not None
    if schema_version == 1:
        assert recovered.decision.node_results[0].outcome.value == "defer"
        assert recovered.decision.node_results[0].next_at == now + timedelta(hours=1)
    else:
        assert recovered.decision.node_results[0].outcome.value == "wait"
