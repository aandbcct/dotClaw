"""PA5 迁移 fixture 的生成与当前旧存储读取校验。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dotclaw.runtime.adapters import RunRepositoryAdapter
from dotclaw.runtime.domain.facts import RunOriginKind
from dotclaw.runtime.domain.tool_recovery import ToolCallState
from dotclaw.session.session import SessionManager
from tests.runtime_v2.fixtures.pa5_legacy.builder import generate_pa5_legacy_fixtures


@pytest.mark.asyncio
async def test_pa5_legacy_fixture_generation_uses_loadable_v4_records(tmp_path: Path) -> None:
    """生成旧存储样本并核对来源、父子关系、未决提交和工具账本。"""
    identities = generate_pa5_legacy_fixtures(tmp_path)
    repository = RunRepositoryAdapter(tmp_path)

    ordinary = await repository.load_run(*identities["ordinary"])
    followup = await repository.load_run(*identities["assistant_followup"])
    assistant_chat = await repository.load_run(*identities["assistant_chat"])
    parent = await repository.load_run(*identities["parent"])
    child = await repository.load_run(*identities["child"])
    assert ordinary is not None and ordinary.origin.kind is RunOriginKind.USER
    assert followup is not None and followup.origin.kind is RunOriginKind.ASSISTANT_FOLLOWUP
    assert assistant_chat is not None and assistant_chat.origin.kind is RunOriginKind.USER
    assert assistant_chat.agent_id == "personal-assistant"
    assert parent is not None and child is not None
    assert child.parent_run_id == parent.run_id
    assert child.root_run_id == parent.run_id
    assert parent.session_id != child.session_id

    sessions = SessionManager(tmp_path)
    fixed_assistant_session = await sessions.load("personal-assistant")
    assert fixed_assistant_session is not None
    assert fixed_assistant_session.agent_id == "personal-assistant"
    assert fixed_assistant_session.conversations[0].agent_run_ids == ["run-assistant-chat"]
    assert "run-followup" not in fixed_assistant_session.conversations[0].agent_run_ids
    for session_id, run_id in identities.values():
        session_path = tmp_path / session_id / "session.json"
        assert session_path.is_file()
        assert json.loads(session_path.read_text(encoding="utf-8"))["id"] == session_id

    success_session, success_run = identities["success_commit"]
    success_path = tmp_path / success_session / "agent_runs" / success_run
    success_data = json.loads((success_path / "success_commit.json").read_text(encoding="utf-8"))
    assert success_data["version"] == 4
    assert success_data["run"]["run_id"] == success_run
    assert success_data["success_intent"]["run_id"] == success_run
    success_run_data = json.loads((success_path / "run.json").read_text(encoding="utf-8"))
    assert success_run_data["state"]["mode"]["type"] == "running"

    cancel_session, cancel_run = identities["cancellation_commit"]
    cancel_path = tmp_path / cancel_session / "agent_runs" / cancel_run / "cancel_commit.json"
    cancel_data = json.loads(cancel_path.read_text(encoding="utf-8"))
    assert cancel_data["version"] == 1
    assert cancel_data["run"]["run_id"] == cancel_run
    assert cancel_data["settled_record"]["phase"] == "settled"
    assert (await repository.load_run(cancel_session, cancel_run)).state.is_active()

    ledger_session, ledger_run = identities["unresolved_tool_ledger"]
    ledger = await repository.load_tool_ledger(ledger_session, ledger_run)
    assert ledger is not None
    assert ledger.calls[0].state is ToolCallState.STARTED
    assert ledger.calls[0].result is None

    run_payload = json.loads((success_path / "run.json").read_text(encoding="utf-8"))
    assert run_payload["version"] == 4
    assert json.loads((tmp_path / "session-ordinary" / "agent_runs" / "run-ordinary" / "run.json").read_text(encoding="utf-8"))["version"] == 4
