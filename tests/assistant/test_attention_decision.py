from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
import json

import pytest

from dotclaw.assistant.followup_prompt import followup_system_prompt, parse_followup_decision
from dotclaw.assistant.followup_runner import _snapshot_json
from dotclaw.personal_tasks.followup_models import (
    FollowupArrangementSnapshot,
    FollowupCheckpoint,
    FollowupCheckContext,
    FollowupContactPreferenceSnapshot,
    FollowupDecisionV2,
    FollowupNodeKind,
    FollowupSource,
    FollowupSourceKind,
    FollowupStatus,
    FollowupTaskSnapshot,
    FollowupWaiting,
)
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_rules import followup_evidence_ids


def _context(version: int) -> FollowupCheckContext:
    now = datetime(2030, 1, 2, 10, tzinfo=UTC)
    source = FollowupSource(FollowupSourceKind.TASK_CHANGE, now, task_version=1)
    checkpoint = FollowupCheckpoint("review-1", FollowupNodeKind.REVIEW, now, "核对结果", "event:task-1:event:2030-01-01", False)
    arrangement = FollowupArrangementSnapshot(
        FollowupStatus.ACTIVE, None, "事件后结果核对（系统主动关注）", source,
        FollowupWaiting.CHECKPOINT, (checkpoint,), now, None, None, 0, 1,
        discovery_basis=checkpoint.basis_ref,
    )
    task = FollowupTaskSnapshot("task-1", "面试", "", "pending", None, None, "date", "2030-01-01", None, None, "", 1)
    return FollowupCheckContext(
        "check-1", (checkpoint,), now, "UTC", task, None, (), arrangement,
        FollowupContactPreferenceSnapshot("09:00", "20:00", 1), (), (), (), 0, 1, version, now if version == 2 else None,
    )


def test_v1_and_v2_snapshot_roundtrip_and_decision_contracts(tmp_path):
    v1 = _context(1)
    old_raw = json.loads(json.dumps(asdict(v1), default=lambda value: value.isoformat()))
    old_raw.pop("schema_version")
    for key in ("mode", "discovery_basis", "next_action_reason", "review_basis", "review_count"):
        old_raw["arrangement"].pop(key)
    decoded_v1 = SqliteFollowupRepository._context(old_raw)
    assert decoded_v1.schema_version == 1
    assert decoded_v1.arrangement.mode.value == "explicit"

    v2 = _context(2)
    new_encoded = json.dumps(asdict(v2), default=lambda value: value.isoformat())
    new_raw = json.loads(new_encoded)
    decoded_v2 = SqliteFollowupRepository._context(new_raw)
    assert decoded_v2.schema_version == 2
    assert decoded_v2.arrangement.discovery_basis == v2.arrangement.discovery_basis

    model_snapshot_v1 = json.loads(_snapshot_json(v1))
    model_snapshot_v2 = json.loads(_snapshot_json(v2))
    assert "allowed_evidence_refs" not in model_snapshot_v1
    assert model_snapshot_v2["allowed_evidence_refs"] == sorted(followup_evidence_ids(v2))
    assert v2.now.isoformat() not in model_snapshot_v2["allowed_evidence_refs"]
    assert "contact_preferences:version:1" not in model_snapshot_v2["allowed_evidence_refs"]
    assert "now_local" not in model_snapshot_v1
    assert model_snapshot_v2["now_local"] == v2.now.isoformat()
    assert model_snapshot_v2["contact_allowed_local"] == v2.contact_allowed_at.isoformat()
    assert model_snapshot_v2["currently_allowed"] is True
    assert model_snapshot_v2["earliest_next_plan_at"] == (v2.now + timedelta(seconds=60)).isoformat()
    local_snapshot = json.loads(_snapshot_json(replace(v2, timezone="Asia/Shanghai")))
    assert local_snapshot["now_local"] == "2030-01-02T18:00:00+08:00"
    assert local_snapshot["contact_allowed_local"] == "2030-01-02T18:00:00+08:00"
    assert local_snapshot["earliest_next_plan_at"] == "2030-01-02T18:01:00+08:00"
    not_allowed = replace(v2, contact_allowed_at=v2.now + timedelta(minutes=15))
    assert json.loads(_snapshot_json(not_allowed))["currently_allowed"] is False
    assert "allowed_evidence_refs" in followup_system_prompt(2)
    assert "首次关心" in followup_system_prompt(2)
    assert "currently_allowed" in followup_system_prompt(2)
    assert "绝对时刻" in followup_system_prompt(2)

    legacy_json = json.dumps({
        "action": "wait", "reason": "等待", "evidence_refs": [], "message": None,
        "node_results": [{"node_id": "review-1", "outcome": "wait", "reason": "等待", "next_at": None}],
    })
    assert parse_followup_decision(legacy_json, decoded_v1).node_results[0].node_id == "review-1"

    decision = {
        "action": "wait", "reason": "等待新结果", "evidence_refs": [v2.due_checkpoints[0].basis_ref], "message": None,
        "node_results": [{"node_id": "review-1", "outcome": "wait", "reason": "等待"}],
        "next_plan": {"at": (v2.now + timedelta(hours=1)).isoformat(), "purpose": "核对结果", "basis_ref": v2.due_checkpoints[0].basis_ref},
        "waiting_reason": "等待用户提供结果",
    }
    parsed = parse_followup_decision(json.dumps(decision), decoded_v2)
    assert parsed.next_plan.at == v2.now + timedelta(hours=1)
    stored = SqliteFollowupRepository(tmp_path / "unused.sqlite3")._check({
        "id": "check-1", "task_id": "task-1", "node_id": "review-1", "due_node_ids_json": '["review-1"]',
        "scheduled_at": v2.now.isoformat(), "task_version": 1, "followup_version": 1,
        "progress_sequence": 0, "state": "applied", "attempt": 1, "run_id": "followup-check-1-1",
        "input_json": new_encoded, "request_json": None, "attempts_json": "[]",
        "decision_json": json.dumps(decision), "notification_id": None, "retry_at": None,
        "error_code": None, "error_message": None, "created_at": v2.now.isoformat(),
        "updated_at": v2.now.isoformat(),
    })
    assert isinstance(stored.decision, FollowupDecisionV2)

    unknown = {**decision, "unexpected": True}
    with pytest.raises(ValueError):
        parse_followup_decision(json.dumps(unknown), decoded_v2)
    invalid_basis = {**decision, "next_plan": {**decision["next_plan"], "basis_ref": "unknown"}}
    with pytest.raises(ValueError, match="basis_ref"):
        parse_followup_decision(json.dumps(invalid_basis), decoded_v2)
    invalid_time = {**decision, "next_plan": {**decision["next_plan"], "at": (v2.now + timedelta(seconds=30)).isoformat()}}
    with pytest.raises(ValueError, match="60 秒"):
        parse_followup_decision(json.dumps(invalid_time), decoded_v2)
    legacy_defer = {**decision, "node_results": [{"node_id": "review-1", "outcome": "defer", "reason": "稍后", "next_at": (v2.now + timedelta(hours=1)).isoformat()}]}
    with pytest.raises(ValueError):
        parse_followup_decision(json.dumps(legacy_defer), decoded_v2)
