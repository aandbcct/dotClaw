"""同库业务服务和真实 SQLite 的跨入口事务、执行归属、事件版本与恢复。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest

from dotclaw.background.models import ExecutionOutcome, SourceEntry, SourceRef
from dotclaw.awareness.reports import ReportService
from dotclaw.background.schemas import CreateJobInput
from dotclaw.background.service import BackgroundService
from dotclaw.background.sqlite_repository import SqliteBackgroundRepository
from dotclaw.channel.web.app import create_app
from dotclaw.personal_tasks.notification_service import NotificationService
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


@pytest.fixture
async def business(mobile, tmp_path):
    now = datetime.now(UTC)
    tasks = PersonalTaskService(mobile.db, timezone=ZoneInfo("UTC"), clock=lambda: now)
    jobs = SqliteBackgroundRepository(mobile.db)
    service = BackgroundService(jobs, workspace_root=tmp_path)
    mobile.host.personal_task_service = tasks
    mobile.host.report_service = ReportService(mobile.history.db_path, SimpleNamespace(list_grants=lambda *a, **kw: ()))
    mobile.host.assistant_history_service.source_visible = mobile.host.report_service.visible
    mobile.host.notification_service = NotificationService(mobile.db)
    mobile.entry._notifications = mobile.host.notification_service
    mobile.host.background_service = service
    accepted = await mobile.entry.accept("登记委托", "computer")
    await mobile.entry.drive(accepted.run_id)

    async def create(task_id, entry=SourceEntry.ASSISTANT, periodic=False, run_id=accepted.run_id, mode="each"):
        call = uuid4().hex
        fields = {"title": "同名委托", "task_id": task_id, "objective": "测试", "instructions": "测试",
                  "schedule": {"kind": "immediate"}, "notification_mode": mode}
        if periodic:
            fields.update(schedule={"kind": "daily", "local_time": "09:00", "timezone": "UTC"},
                          valid_until=(now + timedelta(days=3)).isoformat())
        source = SourceRef(entry) if entry is SourceEntry.WEB else SourceRef(
            entry, "workbench" if entry is SourceEntry.WORKBENCH else None, run_id, call)
        # 构造升级前的历史归属，包括缺少真实轮次的旧记录。新建助理委托必须在活跃轮次内完成。
        job = await service.create_job(CreateJobInput.model_validate(fields),
            SourceRef(SourceEntry.WEB) if entry is SourceEntry.ASSISTANT else source, call)
        if entry is SourceEntry.ASSISTANT:
            with mobile.db._connection_scope(write=True) as c:
                c.execute("""UPDATE background_jobs SET source_json=json_set(source_json,
                    '$.value.entry','assistant','$.value.run_id',?,'$.value.call_id',?) WHERE id=?""",
                    (run_id, call, job.id))
        return job.id

    return SimpleNamespace(tasks=tasks, jobs=jobs, create=create, now=now,
                           later=now + timedelta(seconds=10), episode=accepted.episode_id, turn=accepted.turn_id)


async def test_same_title_conflict_and_reminder_change(mobile, business):
    rule = {"kind": "at", "at": (business.now + timedelta(days=2)).isoformat()}
    task = (await business.tasks.create(title="同名", reminders=(rule,))).task
    other = (await business.tasks.create(title=task.title)).task
    page = (await mobile.phone.get("tasks?filter=active&limit=1")).json()
    assert page["has_more"] and page["total"] == 2 and page["timezone"] == "UTC"
    first = (await mobile.phone.get(f"tasks/{task.id}")).json()
    assert first["reminders"][0]["status"] == "active"
    await business.tasks.update(task.id, title="刚修改", description="", deadline=None, expected_version=1)
    path = f"tasks/{task.id}/status"
    body = {"status": "completed", "expected_version": 1}
    assert (await mobile.phone.post(path, json=body)).status_code == 409
    assert (await mobile.phone.post(path, json={**body, "status": "cancelled"})).status_code == 422
    body["expected_version"] = 2
    result = await mobile.phone.post(path, json=body)
    assert result.json()["status"] == "completed"
    assert result.json()["reminder_changes"][0]["action"] == "cancelled"
    assert (await mobile.phone.get(f"tasks/{task.id}")).json()["version"] == 3
    assert (await mobile.phone.get(f"tasks/{other.id}")).json()["status"] == "pending"
    assert (await mobile.phone.delete(f"tasks/{task.id}")).status_code == 405


async def test_two_startup_scans_keep_one_recovery_summary_and_one_expired_execution(mobile, business, tmp_path):
    task_ids = []
    for minute in (10, 11):
        at = (business.now + timedelta(minutes=minute)).isoformat()
        view = await business.tasks.create(title=f"例会{minute}", reminders=({"kind": "at", "at": at},))
        task_ids.append(view.task.id)
    job = await business.create(task_ids[0], periodic=True)
    zone = ZoneInfo("UTC")
    await mobile.db.process_due(now=business.now, timezone=zone, startup=True)
    for cycle in range(2):
        # 模拟离线五天后连续两次打开原库。过期执行保留预分配的运行号，不能据此判断已启动。
        now = business.now + timedelta(days=5, minutes=cycle)
        reopened = SqlitePersonalTaskRepository(tmp_path / "tasks.sqlite3")
        await reopened.initialize()
        await reopened.process_due(now=now, timezone=zone, startup=True)
        current = await SqliteBackgroundRepository(reopened).enqueue_due_job(job, now, True)
        if cycle == 0:
            assert current.outcome is ExecutionOutcome.EXPIRED and current.job_snapshot is None
            assert current.started_at is None and current.request_json is None
            assert current.run_id not in mobile.case.runtime.runs
            expired_id = current.id
        else:
            assert current is None
        inbox = (await mobile.phone.get("notifications")).json()
        assert inbox["unread_count"] == len(inbox["items"]) == 2
        summary, = [item for item in inbox["items"] if item["kind"] == "recovery_summary"]
        assert set(summary["task_ids"]) == set(task_ids)
        background, = [item for item in inbox["items"] if item["kind"] == "background"]
        assert background["background_execution_id"] == expired_id and background["body"] == "未启动 · 已过期"
        record, = (await mobile.phone.get(f"jobs/{job}/executions")).json()["items"]
        assert record["id"] == expired_id and "run_id" not in record
        with mobile.history.connection_scope() as db:
            assert db.execute("SELECT COUNT(*) FROM reminder_occurrences").fetchone()[0] == 2
            assert db.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0] == 0
        assert len(mobile.case.runtime.starts) == 1


async def test_only_verifiable_assistant_jobs_before_pagination_and_expired_delivery(mobile, business):
    task = (await business.tasks.create(title="例会")).task
    expired_at = business.now + timedelta(days=5)
    first = await business.create(task.id, periodic=True)
    missed = await business.jobs.enqueue_due_job(first, expired_at, True)
    assert missed.outcome == ExecutionOutcome.EXPIRED and missed.job_snapshot is None
    hidden = []
    for index, source in enumerate((SourceEntry.WEB, SourceEntry.WORKBENCH, SourceEntry.ASSISTANT)):
        job_id = await business.create(task.id, source, periodic=True, run_id="无真实轮次")
        record = await business.jobs.enqueue_due_job(job_id, expired_at + timedelta(seconds=index + 1), True)
        hidden.append(record.id)
        assert (await mobile.phone.get(f"jobs/{job_id}/executions")).status_code == 404
        assert (await mobile.phone.get(f"executions/{record.id}")).status_code == 404
    last = await business.create(task.id)
    before = (await mobile.phone.get(f"jobs/{last}/executions")).json()
    assert before["items"] == [] and before["job"]["title"] == "同名委托"
    queued = await business.jobs.enqueue_due_job(last, business.later, False)
    current = (await mobile.phone.get(f"jobs/{last}/executions")).json()
    assert current["items"][0]["summary"] == "排队中"
    assert "run_id" not in current["items"][0] and queued.job_snapshot is None
    page = (await mobile.phone.get(f"tasks/{task.id}/jobs?limit=1")).json()
    assert page["items"][0]["id"] == page["next_before_id"] == last
    second = (await mobile.phone.get(f"tasks/{task.id}/jobs?limit=1&before_id={last}")).json()
    assert second["items"][0]["id"] == first and second["next_before_id"] is None
    inbox = (await mobile.phone.get("notifications?limit=1")).json()
    assert len(inbox["items"]) == inbox["unread_count"] == 1
    item = inbox["items"][0]
    assert item["background_execution_id"] == missed.id and item["body"] == "未启动 · 已过期"
    assert (await mobile.phone.get(f"executions/{missed.id}")).json()["summary"] == item["body"]
    with mobile.history.connection_scope() as c:
        denied = c.execute("SELECT id FROM notifications WHERE background_execution_id=?", (hidden[0],)).fetchone()[0]
        assert not c.execute("SELECT 1 FROM notification_deliveries").fetchone()
    assert (await mobile.phone.get(f"notifications/{denied}")).status_code == 404
    assert (await mobile.phone.post(f"notifications/{denied}/read", json={"expected_revision": "x"})).status_code == 404
    assert len(mobile.case.runtime.starts) == 1


async def test_periodic_executions_page_by_exact_id_without_notifications(mobile, business):
    task = (await business.tasks.create(title="例会")).task
    job_id = await business.create(task.id, periodic=True, mode="silent")
    other_id = await business.create(task.id)
    history = []
    for index in range(2):
        when = (await business.jobs.get_job(job_id)).next_fire_at + timedelta(seconds=1)
        queued = await business.jobs.enqueue_due_job(job_id, when, False)
        if index == 0:
            await business.jobs.claim_execution(job_id, when)
        history.append(queued.id)
    assert not (await mobile.phone.get("notifications")).json()["items"]
    path = f"jobs/{job_id}/executions?limit=1"
    page = (await mobile.phone.get(path)).json()
    assert page["items"][0]["id"] == page["next_before_id"] == history[1]
    older = (await mobile.phone.get(path + "&before_id=" + history[1])).json()
    assert older["items"][0]["id"] == history[0] and older["next_before_id"] is None
    assert (await mobile.phone.get(f"jobs/{other_id}/executions?before_id={history[1]}")).status_code == 404
    assert (await mobile.phone.get(f"executions/{history[0]}")).json()["job_id"] == job_id
    # 静默任务结算后仍有站内记录，不能把不弹系统通知理解为不生成动态。
    await business.jobs.settle_execution(history[0], ExecutionOutcome.FAILED, None, "test_error",
                                         "内部错误", when + timedelta(seconds=2), False)
    assert (await mobile.phone.get("notifications")).json()["items"][0]["background_execution_id"] == history[0]
    with mobile.history.connection_scope() as c:
        assert c.execute("SELECT deliver_after FROM notifications").fetchone()[0] is None


@pytest.mark.parametrize("web_read", [False, True], ids=["mobile-read", "web-read"])
async def test_notification_event_replaced_conditional_read_and_safe_summary(mobile, business, web_read):
    task = (await business.tasks.create(title="交付")).task
    job = await business.create(task.id)
    await business.jobs.enqueue_due_job(job, business.later, False)
    execution = await business.jobs.claim_execution(job, business.later)
    marker = "RAW_PRIVATE_DATA_42"
    await business.jobs.record_execution_attention(execution.id, marker, marker, business.later, event_key="waiting:1")
    original = (await mobile.phone.get("notifications")).json()["items"][0]
    path = f"notifications/{original['id']}"
    assert marker not in str(original)
    await business.jobs.settle_execution(execution.id, ExecutionOutcome.FAILED, None,
                                         "internal_failure", marker, business.later + timedelta(minutes=1), False)
    latest = (await mobile.phone.get(path)).json()
    assert latest["id"] == original["id"] and latest["revision"] != original["revision"]
    assert marker not in str(latest)
    for endpoint in ("notifications", f"executions/{execution.id}", f"jobs/{job}/executions"):
        result = await mobile.phone.get(endpoint)
        assert result.status_code == 200 and marker not in result.text
    assert (await mobile.phone.post(path + "/read", json={"expected_revision": original["revision"]})).status_code == 409
    assert (await mobile.host.notification_service.get(original["id"])).read_at is None
    if web_read:
        # 原 Web 端仍按 ID 标读。手机只同步已读时间，不执行额外的认领或写入。
        app = create_app(host_factory=AsyncMock(return_value=mobile.host))
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765/api/v1/",
        ) as desktop:
            read = (await desktop.post(path + "/read")).raise_for_status().json()
        current = (await mobile.phone.get(path)).json()
        assert current["read_at"] and current["revision"] == latest["revision"]
        assert datetime.fromisoformat(current["read_at"]) == datetime.fromisoformat(read["read_at"])
        assert (await mobile.phone.get("notifications")).json()["unread_count"] == 0
        with mobile.history.connection_scope() as c:
            assert not c.execute("SELECT 1 FROM notification_deliveries").fetchone()
        return
    first = await mobile.phone.post(path + "/read", json={"expected_revision": latest["revision"]})
    again = await mobile.phone.post(path + "/read", json={"expected_revision": latest["revision"]})
    assert marker not in first.text and first.json()["read_at"] == again.json()["read_at"]
    assert (await mobile.phone.get("notifications")).json()["unread_count"] == 0
    assert (await mobile.host.notification_service.get(original["id"])).read_at is not None
    assert (await mobile.phone.post(f"executions/{execution.id}/resume", json={})).status_code == 404
    assert (await mobile.phone.post(f"executions/{execution.id}/approve", json={})).status_code == 404
    with mobile.history.connection_scope() as c:
        assert not c.execute("SELECT 1 FROM background_control_requests").fetchone()
    with mobile.history.connection_scope(write=True) as c:
        c.execute("UPDATE background_executions SET job_snapshot_json=NULL WHERE id=?", (execution.id,))
    broken = await mobile.phone.get(f"executions/{execution.id}")
    assert broken.status_code == 503 and marker not in broken.text


async def test_startup_summary_keeps_members_and_cannot_be_quoted_as_report(mobile, business):
    rule = {"kind": "at", "at": (business.now + timedelta(minutes=5)).isoformat()}
    tasks = [(await business.tasks.create(title="同名提醒", reminders=(rule,))).task.id for _ in range(2)]
    await mobile.db.process_due(now=business.now, timezone=ZoneInfo("UTC"), startup=True)
    await mobile.db.process_due(now=business.now + timedelta(hours=3), timezone=ZoneInfo("UTC"), startup=True)
    page = (await mobile.phone.get("notifications")).json()
    assert len(page["items"]) == 1
    item = page["items"][0]
    assert item["kind"] == "recovery_summary" and sorted(item["task_ids"]) == sorted(tasks)
    body = {"client_request_id": str(uuid4()), "content": "这件事", "reply_to_notification_id": item["id"]}
    assert (await mobile.phone.post("messages", json=body)).status_code == 404
    assert (await mobile.phone.get(f"reports/{item['id']}")).status_code == 404
    assert (await mobile.phone.get(f"receipts/{body['client_request_id']}")).status_code == 404
    await mobile.db.mark_notification_read(item["id"], now=business.later)
    assert (await mobile.phone.get("notifications")).json()["unread_count"] == 0
