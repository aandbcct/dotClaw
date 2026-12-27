"""旧库与真实 PA4/PA7 接口的可重放断言。"""

import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock

import pytest

from dotclaw.assistant.followup_coordinator import FollowupCoordinator
from dotclaw.assistant.followup_ports import FollowupRunPort, FollowupRunResult, FollowupRunStatus
from dotclaw.personal_tasks.followup_models import FollowupSkip
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.repository import PersonalTaskStorageError
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository

from .conftest import NOW, ZONE, snapshot


class TaskReviewAdapter:
    """在 PA4 上验证 D–F 的任务分支，P3/P4 改接统一入口。"""

    def __init__(self, path):
        self.repository = SqlitePersonalTaskRepository(path, ZONE)
        self.followups = FollowupService(SqliteFollowupRepository(path), timezone=ZONE, clock=lambda: NOW)

    async def prepare_review(self, trigger, now):
        return await self.followups.prepare_check(trigger, now)

    async def apply_review(self, check_id, attempt, decision, now):
        check = await self.followups.load_check(check_id)
        assert check.attempt == attempt
        return await self.followups.apply_check(check_id, decision, now)

    async def resolve_report(self, notification_id):
        original = await self.repository.get_followup_message(notification_id)
        if original.followup_check_id is None:
            return original, None, None
        check = await self.followups.load_check(original.followup_check_id)
        return original, check, await self.followups.get(check.task_id)


async def test_v10_reopen_and_read_only_history(v10_history):
    path, ids, (job_id, other_job_id, executions) = v10_history
    before = snapshot(path)
    repository = SqlitePersonalTaskRepository(path, ZONE)
    await repository.initialize()
    await repository.initialize()
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZONE, clock=lambda: NOW)
    legacy = await followups.load_check("legacy-check")
    assert legacy.input is not None and legacy.input.schema_version == 1
    adapter = TaskReviewAdapter(path)
    deleted, basis, target = await adapter.resolve_report(ids["deleted"])
    assert basis is None and target is None
    assert deleted.read_at == NOW and deleted.followup_check_id is None and not deleted.members
    assert deleted.body == "结果怎么样？"
    assert [(item.claim_id, item.status) for item in deleted.deliveries] == [("old-delivery", "accepted")]
    feedback, check, target = await adapter.resolve_report(ids["feedback"])
    assert feedback.superseded_at == NOW and feedback.read_at is None
    assert check is not None and check.input is not None
    assert target is not None and target.progress is not None
    assert check.id == feedback.followup_check_id
    assert check.notification_id == feedback.id and check.input.schema_version == 2
    assert check.input.progress is None and target.progress.sequence == 1
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT notification_id FROM assistant_input_links WHERE input_message_id='old-reply'").fetchone() == (deleted.id,)
        assert db.execute("SELECT id FROM notifications WHERE kind='followup' AND followup_check_id IS NULL").fetchall() == [(deleted.id,)]
        assert db.execute("SELECT request_id,status FROM background_control_requests ORDER BY request_id").fetchall() == [
            ("control-1", "applied"), ("control-2", "applied")]
        assert db.execute("SELECT id FROM background_executions WHERE job_id=? AND state='settled' ORDER BY scheduled_first_at",
                          (job_id,)).fetchall() == [(key,) for key in executions]
        assert db.execute("SELECT count(*) FROM background_executions WHERE job_id=?", (other_job_id,)).fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM notifications WHERE background_execution_id=?", (executions[0],)).fetchone() == (1,)
    assert await repository.claim_native_delivery(deleted.id, claim_id="skip-old", now=NOW) is None
    assert await repository.claim_notification_delivery(deleted.id, channel="other", claim_id="skip-old", now=NOW) is None
    assert snapshot(path) == before


@pytest.fixture(params=["dangling", "one_way"])
def broken_history(v10_history, request, tmp_path):
    path, ids, _ = v10_history
    copy = tmp_path / f"{request.param}.sqlite3"
    with sqlite3.connect(path) as original, sqlite3.connect(copy) as db:
        original.backup(db)
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("UPDATE notifications SET followup_check_id=? WHERE id=?",
                   ("missing" if request.param == "dangling" else None, ids["feedback"]))
    return copy, ids["feedback"], request.param


async def test_broken_references_are_isolated(broken_history, v10_history):
    path, key, kind = broken_history
    with sqlite3.connect(path) as db:
        assert bool(db.execute("PRAGMA foreign_key_check").fetchall()) == (kind == "dangling")
        assert db.execute("""SELECT n.id FROM notifications n JOIN followup_checks c ON c.notification_id=n.id
                             WHERE n.followup_check_id IS NOT c.id""").fetchall() == [(key,)]
    before = snapshot(path)
    with pytest.raises(PersonalTaskStorageError, match=rf"主键 {key}|关联 {key}"):
        # 断链样本不能通过备份校验，此处独立验证历史迁移的原主键诊断。
        SqlitePersonalTaskRepository(path, ZONE)._migrate_sync()
    assert snapshot(path) == before
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (10,)
    with sqlite3.connect(v10_history[0]) as original:
        assert not original.execute("PRAGMA foreign_key_check").fetchall()
        assert original.execute("SELECT followup_check_id FROM notifications WHERE id=?", (key,)).fetchone()[0]


async def test_bound_run_replay_and_delivery_claim(v10_history):
    path, _, _ = v10_history
    repository = SqlitePersonalTaskRepository(path, ZONE)
    await repository.initialize()
    followups = FollowupService(SqliteFollowupRepository(path), timezone=ZONE, clock=lambda: NOW)
    check, = [item for item in await followups.list_recoverable() if item.state.value == "running"]
    assert check.input is not None
    decision = json.dumps({
        "action": "contact", "reason": "到期", "message": "录用结果如何？", "evidence_refs": [],
        "node_results": [{"node_id": node.id, "outcome": "contact", "reason": "到期"}
                         for node in check.input.due_checkpoints],
        "next_plan": None, "waiting_reason": "等待回答",
    })
    runner = AsyncMock(spec=FollowupRunPort)
    runner.run.return_value = FollowupRunResult(
        FollowupRunStatus.COMPLETED, check.id, "owner", "assistant", check.run_id, decision)
    coordinator = FollowupCoordinator(followups, runner, clock=lambda: NOW)
    await coordinator._process(check)
    runner.run.assert_awaited_once_with(check.input, check.run_id)
    applied = await followups.load_check(check.id)
    assert applied.state.value == "applied" and applied.request == check.request
    adapter = TaskReviewAdapter(path)
    replay = await adapter.apply_review(check.id, check.attempt, applied.decision, NOW)
    skipped = await adapter.prepare_review(check.task_id, NOW)
    assert isinstance(skipped, FollowupSkip) and skipped.reason == "not_due"
    assert replay.notification_id is not None and replay.notification_id == applied.notification_id
    claims = await asyncio.gather(*(repository.claim_notification_delivery(
        replay.notification_id, channel="browser", claim_id=f"browser-{index}", now=NOW) for index in range(2)))
    assert sum(claim is not None for claim in claims) == 1
    message = await repository.get_followup_message(replay.notification_id)
    assert message.body == "录用结果如何？" and len(message.deliveries) == 1
