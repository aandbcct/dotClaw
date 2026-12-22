"""合成运行的来源、相邻展示与断线恢复。"""

from dataclasses import replace
import json
from unittest.mock import AsyncMock

import pytest

from dotclaw.agent.identity import AgentIdentity
from dotclaw.bootstrap.session_interaction import SessionInteractionService
from dotclaw.config.settings import SharedMemoryConfig
from dotclaw.orchestration.registry import AgentRegistry
from dotclaw.runtime.adapters.in_memory_run_repository import InMemoryRunRepository
from dotclaw.runtime.application.dto import run_request_from_dict
from dotclaw.runtime.application.engine import _request_with_compressed_history
from dotclaw.runtime.application.history_compaction import ConversationBatch
from dotclaw.runtime.domain.facts import MessageRole, RunMessage, RunMessageKind
from dotclaw.runtime.domain.state import AgentRunState, Ended, RunOutcome
from dotclaw.runtime.domain.tool_recovery import _agent_run_from_dict
from dotclaw.session.session import SessionManager
from dotclaw.shared_memory.delivery import target_for
from tests.assistant.history.conftest import history
from tests.assistant.history.entry_support import entry_case
from tests.runtime_v2.test_delegation_lifecycle import _node, _stack
from tests.runtime_v2.test_tool_projection_recovery import _run


CONFIG = SharedMemoryConfig("http://test", "hub-a", "default", "default", "desktop", "TEST_TOKEN")


async def test_frozen_memory_roundtrip_and_changed_target(tmp_path):
    memory = {"target": target_for(CONFIG), "previous": [{"ref": "M1", "memory_id": "V1"}]}
    request = replace(_node("memory-run"), model_id="model-v1", memory_input=memory)
    memory["previous"].clear()
    assert request.memory_input["previous"][0]["ref"] == "M1"
    engine, runs, coordinator, _, _ = _stack(tmp_path)
    await coordinator.prepare_run(request)
    checkpoint = await engine._checkpoint_repository.load(request.scope, request.run_id)
    assert run_request_from_dict(checkpoint.pending["prepared_request"]) == request
    restarted, reopened, _, _, _ = _stack(tmp_path)
    run = await reopened.load_run(request.scope, request.run_id)
    assert run.memory == request.memory_input
    assert _agent_run_from_dict(run.to_dict()) == run
    await restarted._validate_frozen_resume_request(request, run)
    changed = replace(request, memory_input={"target": target_for(replace(CONFIG, instance_id="hub-b"))})
    with pytest.raises(ValueError, match="冻结准备请求不一致"):
        await coordinator.prepare_run(changed)
    with pytest.raises(ValueError, match="完整恢复请求"):
        await restarted._validate_frozen_resume_request(changed, run)
    batch = ConversationBatch("prior", (), 0)
    assert _request_with_compressed_history(request, (batch,), "摘要", 1).memory_input == run.memory


def test_legacy_encoding_does_not_authorize_memory():
    original = _node("legacy")
    payload = original.to_dict()
    assert "memory_input" not in payload
    assert run_request_from_dict(payload) == original
    assert "memory" not in _run().to_dict()
    with pytest.raises(ValueError):
        run_request_from_dict({**payload, "memory_input": []})
    with pytest.raises(ValueError):
        run_request_from_dict({**payload, "memory_input": {}, "extra": True})


async def test_assistant_reuses_accepted_source_after_config_change(history):
    case = entry_case(history)
    case.entry._memory_config = CONFIG
    accepted = await case.entry.accept("记住青禾计划", "req")
    turn = await history.find_turn("personal", run_id=accepted.run_id)
    request = case.runtime.requests[accepted.run_id]
    assert request.memory_input == {
        "target": target_for(CONFIG), "session": f"personal:{turn.episode_id}",
        "auto": True, "at": int(case.clock.now.timestamp()),
    }
    case.entry._memory_config = replace(CONFIG, instance_id="hub-b")
    duplicate = await case.entry.accept("记住青禾计划", "req")
    assert duplicate.duplicate and duplicate.run_id == accepted.run_id
    assert len(case.runtime.prepares) == 1


@pytest.mark.parametrize(("answer", "expected"), [
    ("周五试用", ["M1"]), ("日期已定", []), ("周五试用，周六上线", ["M1", "M2"]),
])
async def test_workbench_inherits_only_immediate_display(tmp_path, answer, expected):
    sessions = SessionManager(tmp_path)
    registry = AgentRegistry()
    registry.register(AgentIdentity(agent_id="a1", agent_name="A"))
    runs = InMemoryRunRepository()
    coordinator = AsyncMock()

    async def submit(scope, make, output):
        return await make()

    coordinator.submit_prepared.side_effect = submit
    entry = SessionInteractionService(sessions, registry, coordinator, run_repository=runs,
                                      preferred_model="model-v1", shared_memory_config=CONFIG)
    session = await sessions.create(agent_id="a1", model="model-v1")
    first = await entry.submit(session, "查进度")
    assert first.memory_input == {"target": target_for(CONFIG), "session": session.id, "auto": True}
    run = replace(_run(), scope=first.scope, final_message_id="final", memory=first.memory_input,
                  state=AgentRunState(Ended(RunOutcome.COMPLETED)), projection_session_id=session.id)
    await runs.create_run(run)
    items = [
        {"ref": f"M{i}", "memory_id": f"V{i}", "fact_id": f"F{i}", "content": content,
         "state": "current", "use": "normal"}
        for i, content in enumerate(("周五试用", "周六上线"), 1)
    ]
    await runs.save_messages(first.scope, run.run_id, (
        RunMessage("tool", 1, RunMessageKind.TOOL_RESULT, MessageRole.TOOL,
                   json.dumps({"memories": {"normal": items}}), name="builtin.memory.lookup"),
        RunMessage("final", 2, RunMessageKind.FINAL_RESPONSE, MessageRole.ASSISTANT, answer),
    ))
    session.add_conversation("查进度", answer, [run.run_id])
    await sessions.save(session)
    second = await entry.submit(session, "那就改到周日")
    refs = second.memory_input.get("previous", [])
    assert [r["ref"] for r in refs] == expected
    assert all("content" not in r for r in refs)
    entry._memory_config = replace(CONFIG, instance_id="hub-b")
    assert "previous" not in (await entry.submit(session, "换库")).memory_input
    entry._memory_config = CONFIG
    session.add_conversation("其他问题", "其他答复", ["another"])
    await sessions.save(session)
    assert "previous" not in (await entry.submit(session, "隔轮")).memory_input
