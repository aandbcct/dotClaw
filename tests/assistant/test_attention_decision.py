from dataclasses import asdict
from datetime import UTC, datetime, timedelta
import json

import pytest

from dotclaw.assistant.followup_prompt import parse_followup_decision
from dotclaw.personal_tasks.followup_models import (
    FollowupArrangementSnapshot,
    FollowupCheckpoint,
    FollowupCheckContext,
    FollowupContactPreferenceSnapshot,
    FollowupNodeKind,
    FollowupSource,
    FollowupSourceKind,
    FollowupStatus,
    FollowupTaskSnapshot,
    FollowupWaiting,
)
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository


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
        FollowupContactPreferenceSnapshot("09:00", "20:00", 1), (), (), (), 0, 1, version,
    )


def test_v1_and_v2_snapshot_roundtrip_and_decision_contracts():
    v1 = _context(1)
    old_raw = json.loads(json.dumps(asdict(v1), default=lambda value: value.isoformat()))
    old_raw.pop("schema_version")
    for key in ("mode", "discovery_basis", "next_action_reason", "review_basis", "review_count"):
        old_raw["arrangement"].pop(key)
    decoded_v1 = SqliteFollowupRepository._context(old_raw)
    assert decoded_v1.schema_version == 1
    assert decoded_v1.arrangement.mode.value == "explicit"

    v2 = _context(2)
    new_raw = json.loads(json.dumps(asdict(v2), default=lambda value: value.isoformat()))
    decoded_v2 = SqliteFollowupRepository._context(new_raw)
    assert decoded_v2.schema_version == 2
    assert decoded_v2.arrangement.discovery_basis == v2.arrangement.discovery_basis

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
