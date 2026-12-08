"""冻结并校验脱敏的旧版 Runtime 存储字节。"""

from __future__ import annotations

import json
from pathlib import Path

from tests.runtime_v2.fixtures.pa5_legacy.builder import generate_pa5_legacy_fixtures


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_pa5_legacy_fixture_loader_preserves_frozen_v4_records(tmp_path: Path) -> None:
    """只复制真实旧格式样本，固定核验容器版本、归属和未决账本。"""
    identities = generate_pa5_legacy_fixtures(tmp_path)
    source = Path(__file__).parent / "fixtures" / "pa5_legacy" / "data"
    for session_id, run_id in identities.values():
        session_path = tmp_path / session_id / "session.json"
        assert session_path.is_file()
        assert _read(session_path)["id"] == session_id
        run_path = tmp_path / session_id / "agent_runs" / run_id / "run.json"
        assert run_path.is_file()
        assert _read(run_path)["version"] == 4
        assert run_path.read_bytes() == (source / session_id / "agent_runs" / run_id / "run.json").read_bytes()

    followup = _read(tmp_path / "personal-assistant" / "agent_runs" / "run-followup" / "run.json")
    chat = _read(tmp_path / "personal-assistant" / "agent_runs" / "run-assistant-chat" / "run.json")
    assert followup["origin"] == {"kind": "assistant_followup", "reference_id": "fixture-followup"}
    assert chat["origin"]["kind"] == "user"
    assert chat["agent_id"] == "personal-assistant"
    assistant_session = _read(tmp_path / "personal-assistant" / "session.json")
    assert assistant_session["conversations"][0]["agent_run_ids"] == ["run-assistant-chat"]

    parent = _read(tmp_path / "session-parent" / "agent_runs" / "run-parent" / "run.json")
    child = _read(tmp_path / "session-child" / "agent_runs" / "run-child" / "run.json")
    assert child["parent_run_id"] == parent["run_id"]
    assert child["root_run_id"] == parent["run_id"]
    assert parent["session_id"] != child["session_id"]

    success = _read(tmp_path / "session-success" / "agent_runs" / "run-success" / "success_commit.json")
    assert success["version"] == 4
    assert success["run"]["run_id"] == "run-success"
    assert success["success_intent"]["run_id"] == "run-success"
    cancellation = _read(tmp_path / "session-cancel" / "agent_runs" / "run-cancel" / "cancel_commit.json")
    assert cancellation["version"] == 1
    assert cancellation["settled_record"]["phase"] == "settled"
    ledger = _read(tmp_path / "session-ledger" / "agent_runs" / "run-ledger" / "tool_calls.json")
    assert ledger["schema_version"] in {1, 2}
    assert "storage_version" not in ledger
