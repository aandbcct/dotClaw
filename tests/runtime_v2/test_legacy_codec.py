"""旧载荷只在显式归属映射下解码。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from dotclaw.runtime.adapters.legacy_codec import (
    LegacyBinding,
    decode_legacy_cancellation,
    decode_legacy_event,
    decode_legacy_run,
    decode_legacy_success_commit,
    decode_legacy_tool_ledger,
)
from dotclaw.runtime.adapters.run_repository import (
    _cancellation_intent_from_dict,
    _run_event_from_dict,
    _success_commit_intent_from_dict,
    _agent_run_from_dict,
)
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.runtime.domain.events import RunEvent, RunEventType
from dotclaw.runtime.migrate_storage import _scan, _validate_legacy_payloads, migrate


_FIXTURES = Path(__file__).parent / "fixtures" / "pa5_legacy" / "data"


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _binding(session_id: str) -> LegacyBinding:
    return LegacyBinding(session_id, RunScope(RunScopeKind.SESSION, session_id, session_id), session_id,
                         None, None, None)


def test_legacy_run_requires_explicit_binding_and_maps_scope() -> None:
    session_id = "session-ordinary"
    payload = _read(_FIXTURES / session_id / "agent_runs" / "run-ordinary" / "run.json")
    mapped = decode_legacy_run(payload, _binding(session_id))
    assert mapped["version"] == 5
    assert mapped["scope"] == {"kind": "session", "owner_id": session_id, "context_id": session_id}
    assert "session_id" not in mapped


def test_legacy_run_without_origin_keeps_original_user_semantics() -> None:
    """早期普通运行没有来源字段，迁移仍应可读且不改原始载荷。"""
    session_id = "session-ordinary"
    payload = _read(_FIXTURES / session_id / "agent_runs" / "run-ordinary" / "run.json")
    payload.pop("origin")
    run = _agent_run_from_dict(decode_legacy_run(payload, _binding(session_id)))
    assert run.origin.kind.value == "user"
    assert run.origin.reference_id is None
    assert "origin" not in payload


def test_legacy_control_ledgers_receive_storage_version_without_changing_tool_schema() -> None:
    success = _read(_FIXTURES / "session-success" / "agent_runs" / "run-success" / "success_commit.json")
    mapped_success = decode_legacy_success_commit(success, _binding("session-success"))
    assert mapped_success["storage_version"] == 5
    assert mapped_success["run"]["scope"]["context_id"] == "session-success"
    assert _success_commit_intent_from_dict(mapped_success).completed_event.scope == _binding("session-success").scope

    cancellation = _read(_FIXTURES / "session-cancel" / "agent_runs" / "run-cancel" / "cancel_commit.json")
    mapped_cancellation = decode_legacy_cancellation(cancellation, _binding("session-cancel"))
    assert mapped_cancellation["storage_version"] == 5
    assert mapped_cancellation["settled_record"]["request"]["scope"]["owner_id"] == "session-cancel"
    parsed_cancellation = _cancellation_intent_from_dict(mapped_cancellation)
    assert parsed_cancellation.settled_record.request.scope == _binding("session-cancel").scope

    ledger = _read(_FIXTURES / "session-ledger" / "agent_runs" / "run-ledger" / "tool_calls.json")
    mapped_ledger = decode_legacy_tool_ledger(ledger, _binding("session-ledger"))
    assert mapped_ledger["schema_version"] == ledger["schema_version"]
    assert mapped_ledger["scope"]["context_id"] == "session-ledger"


def test_legacy_event_maps_scope_and_new_event_round_trips() -> None:
    binding = _binding("session-event")
    old_event = {"run_id": "run-event", "sequence": 1, "event_type": "run_started",
                 "occurred_at": "2026-11-12T00:00:00+00:00", "message_ids": [], "summary": "", "data": {}}
    mapped = decode_legacy_event(old_event, binding)
    assert _run_event_from_dict(mapped).scope == binding.scope
    event = RunEvent("run-event", binding.scope, 1, RunEventType.RUN_STARTED,
                     "2026-11-12T00:00:00+00:00")
    assert _run_event_from_dict(event.to_dict()) == event


def test_full_migration_validation_decodes_running_run_with_success_intent(tmp_path: Path) -> None:
    """待补交付且无准备请求的运行可在无恢复画像时严格解码。"""
    source = _FIXTURES / "session-success"
    shutil.copytree(source, tmp_path / source.name)
    legacy_run = _read(tmp_path / source.name / "agent_runs" / "run-success" / "run.json")
    assert legacy_run["state"]["mode"]["type"] == "running"
    assert legacy_run["policy"]["policy_data"] == {}
    assert (tmp_path / source.name / "agent_runs" / "run-success" / "success_commit.json").is_file()
    runs, _, approvals = _scan(tmp_path, tmp_path)
    _validate_legacy_payloads(runs, approvals)


def test_migration_check_decodes_without_creating_runtime_root(tmp_path: Path) -> None:
    """--check 共用完整解码校验，且不创建目标 Runtime。"""
    sessions = tmp_path / "sessions"
    shutil.copytree(_FIXTURES / "session-success", sessions / "session-success")
    runtime = tmp_path / "runtime"
    config = tmp_path / "config.yaml"
    config.write_text(
        f"session:\n  directory: {sessions.as_posix()}\nruntime:\n  directory: {runtime.as_posix()}\n",
        encoding="utf-8",
    )
    result = migrate(str(config), apply=False)
    assert result["run_count"] == 1
    assert not runtime.exists()
