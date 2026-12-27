"""真实运行、工具账本与 SQLite 提案的手机审批。模型与审批策略在临时目录受控。"""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from dotclaw.assistant.context import AssistantContextReader
from dotclaw.assistant.history.work_refs import AssistantHistoryWorkRefs
from dotclaw.assistant.schemas import BatchApplyInput
from dotclaw.assistant.service import AssistantService
from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository
from dotclaw.background.sqlite_repository import SqliteBackgroundRepository
from dotclaw.bootstrap.session_interaction import SessionInteractionService
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.runtime.adapters import ToolExecutorAdapter
from dotclaw.runtime.application.run_coordinator import RunCoordinator
from dotclaw.runtime.application.run_watch_service import RunWatchService
from dotclaw.runtime.domain.facts import ApprovalStatus
from dotclaw.runtime.domain.scope import RunProfile
from dotclaw.tools.assistant_tools import register_assistant_tools
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.registry import ToolRegistry
from tests.assistant.test_runtime_integration import BatchApprovalModel, _runtime_engine


async def start_batch(mobile, tmp_path, *, gate="builtin.assistant.batch.apply", with_reminder=False,
                      with_third=False):
    zone = ZoneInfo("UTC")
    tasks = PersonalTaskService(mobile.db, timezone=zone)
    reminders = ({"kind": "at", "at": (datetime.now(UTC) + timedelta(days=1)).isoformat()},) if with_reminder else ()
    first = (await tasks.create(title="原名甲", reminders=reminders)).task
    second = (await tasks.create(title="原名乙")).task
    repo = SqliteAssistantRepository(mobile.history.db_path)
    service = AssistantService(mobile.history.db_path, timezone=zone, repository=repo)
    registry = ToolRegistry()
    register_assistant_tools(registry, service)
    model = BatchApprovalModel(first.id, second.id)
    if with_third:
        third = (await tasks.create(title="原名丙")).task
        model._task_ids += (third.id,)
    if with_reminder:
        _, (reminder,) = await tasks.get_detail(first.id)
        complete = model.complete

        async def mixed_batch(*args, **kwargs):
            reply = await complete(*args, **kwargs)
            if len(model.call_inputs) == 1:
                reply.tool_calls[0].arguments["items"][0] = {
                    "action": "change_reminder_status", "task_id": first.id, "reminder_id": reminder.id,
                    "expected_task_version": first.version, "expected_version": reminder.version, "status": "cancel",
                }
            return reply

        model.complete = mixed_batch
    engine = _runtime_engine(tmp_path, registry, model)
    runs = engine._run_repository
    service.bind_run_repository(runs)
    # 批量审批只决定外层调用，提醒和事务子动作仍按当前运行可见的工具逐项核权。
    grants = set(registry.all_names())
    executor = ToolExecutor(registry, approval_commands={gate} if gate else set(),
                            agent_tools_resolver=lambda _: tuple(grants))
    service.calendar_tools.executor = executor
    engine._tool_port = ToolExecutorAdapter(executor, run_repository=runs)
    notifier = engine._run_change_notifier
    coordinator = RunCoordinator(engine, run_change_notifier=notifier)
    entry = mobile.entry
    entry._assistant = service
    entry._reader = AssistantContextReader(repo, zone, False)
    entry._coordinator = coordinator
    entry._runs = runs
    entry._work_refs = AssistantHistoryWorkRefs(repo, runs, SqliteBackgroundRepository(mobile.db))
    entry._profile = RunProfile(("tools", "assistant_context", "conversation", "run_messages"), "", 8, True)
    approvals = engine._approval_service._repository
    mobile.host.personal_task_service = tasks
    mobile.host.assistant_service = service
    mobile.host.session_interaction = SessionInteractionService(
        None, None, coordinator, run_repository=runs, approval_repository=approvals,
        run_watch_service=RunWatchService(runs, engine._cancellation_service, notifier, "mobile-test"))
    body = {"client_request_id": str(uuid4()), "content": "把两项事务改名"}
    posted = await mobile.phone.post("messages", json=body)
    assert posted.status_code == 200, posted.text
    initial = json.loads(posted.text.splitlines()[1][6:])
    await asyncio.wait_for(asyncio.gather(*mobile.tasks), 20)
    run = initial["run_id"]
    path = f"runs/{run}"
    return SimpleNamespace(first=first, second=second, tasks=tasks, model=model, engine=engine, grants=grants,
                           approvals=approvals, path=path, run=run, repo=repo, body=body, episode=initial["episode_id"])


def decision(card, approved=True):
    return {**{key: card[key] for key in ("approval_id", "call_id", "request_id", "expected_version", "proposal_hash")},
            "approved": approved}


@pytest.mark.parametrize("approved", [True, False])
async def test_real_pending_batch_bound_to_call_and_proposal(mobile, tmp_path, approved):
    case = await start_batch(mobile, tmp_path)
    phone = mobile.phone
    snapshot = (await phone.get(case.path + "/activity")).json()
    assert snapshot["approval_kind"] == "batch" and snapshot["status"] == "waiting_approval", snapshot
    response = await phone.get(case.path + "/approval")
    assert response.status_code == 200, response.text
    card = response.json()
    assert [item["before"]["title"] for item in card["items"]] == ["原名甲", "原名乙"]
    assert [item["after"]["title"] for item in card["items"]] == ["新标题1", "新标题2"]
    assert card["call_id"] == "apply-call"
    url = case.path + "/approvals/" + card["approval_id"]
    body = decision(card, approved)
    for change in ({"proposal_hash": "0" * 64}, {"expected_version": 41}, {"call_id": "other"},
                   {"request_id": "other"}, {"approval_id": "other"}):
        assert (await phone.post(url, json={**body, **change})).status_code == 409
    assert (await phone.post(url, json={**body, "tool": "builtin.assistant.batch.apply"})).status_code == 422
    assert (await case.approvals.load(card["approval_id"])).status == ApprovalStatus.PENDING
    assert (await phone.post(url, json=body)).status_code == 202
    await asyncio.wait_for(asyncio.gather(*mobile.tasks), 20)
    assert (await case.approvals.load(card["approval_id"])).decision is approved
    assert (await phone.post(url, json=body)).status_code == 409
    assert (await phone.get(case.path + "/activity")).json()["terminal"]
    assert (await case.tasks.get(case.first.id)).task.title == ("新标题1" if approved else "原名甲")
    assert (await case.tasks.get(case.second.id)).task.title == ("新标题2" if approved else "原名乙")
    receipt = await phone.get("receipts/" + case.body["client_request_id"])
    assert receipt.json()["phase"] == "ended"
    assert (await phone.post("messages", json=case.body)).status_code == 200
    assert len(case.model.call_inputs) == 3
    if approved:
        operations = (await phone.get(case.path + "/results")).json()["operations"]
        applied, = [item for item in operations if item["operation"] == "batch.apply"]
        assert applied["status"] == "succeeded"
        assert [item["status"] for item in operations if item["operation"] == "tasks.update"] == [
            "succeeded", "succeeded"]
        assert {change["id"] for change in applied["changes"]} == {case.first.id, case.second.id}
        refs = (await phone.get(f"episodes/{case.episode}/turns")).json()["items"][0]["work_refs"]
        assert {item["entity_id"] for item in refs if item["kind"] == "personal_task"} == {case.first.id, case.second.id}
        assert (await case.tasks.get(case.first.id)).task.version == 2


@pytest.mark.parametrize("with_reminder", [False, True], ids=["task", "reminder-parent"])
async def test_desktop_decision_first_and_changed_task_never_authorized(mobile, tmp_path, with_reminder):
    case = await start_batch(mobile, tmp_path, with_reminder=with_reminder)
    card = (await mobile.phone.get(case.path + "/approval")).json()
    url = case.path + "/approvals/" + card["approval_id"]
    await case.tasks.update(case.first.id, title="电脑调整", description="", deadline=None, expected_version=1)
    if with_reminder:
        view, (reminder,) = await case.tasks.get_detail(case.first.id)
        assert view.task.version == 2 and reminder.version == card["items"][0]["target"]["version"] == 1
    assert (await mobile.phone.get(case.path + "/approval")).status_code == 409
    assert (await mobile.phone.post(url, json=decision(card))).status_code == 409
    assert (await case.approvals.load(card["approval_id"])).status == ApprovalStatus.PENDING
    assert (await case.tasks.get(case.second.id)).task.version == 1
    assert not mobile.tasks
    if with_reminder:
        _, (reminder,) = await case.tasks.get_detail(case.first.id)
        assert reminder.version == 1 and reminder.status.value == "active"
    await mobile.host.session_interaction.resolve_approval(card["approval_id"], False)
    assert (await mobile.phone.post(url, json=decision(card))).status_code == 409
    assert (await case.approvals.load(card["approval_id"])).decision is False
    assert (await case.tasks.get(case.second.id)).task.title == "原名乙"


async def test_mobile_approval_checks_one_snapshot_then_reports_later_conflict(mobile, tmp_path, monkeypatch):
    case = await start_batch(mobile, tmp_path, with_reminder=True)
    card = (await mobile.phone.get(case.path + "/approval")).json()
    get = PersonalTaskService.get
    execute = case.engine._tool_port.execute
    checked = False

    async def read_second(tasks, task_id):
        nonlocal checked
        if task_id == case.second.id and not checked:
            # 已核对第一项提醒，第二项还没读完。另一个连接此时不能先写入父事务。
            with closing(sqlite3.connect(mobile.history.db_path, timeout=0)) as desktop:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    desktop.execute("BEGIN IMMEDIATE")
            checked = True
        return await get(tasks, task_id)

    async def change_after_approval(invocation, execution):
        if invocation.call.name == "builtin.assistant.batch.apply":
            assert checked and invocation.approved
            assert (await case.approvals.load(card["approval_id"])).decision is True
            await case.tasks.update(case.first.id, title="电脑调整", description="", deadline=None, expected_version=1)
        return await execute(invocation, execution)

    monkeypatch.setattr(PersonalTaskService, "get", read_second)
    monkeypatch.setattr(case.engine._tool_port, "execute", change_after_approval)
    url = case.path + "/approvals/" + card["approval_id"]
    assert (await mobile.phone.post(url, json=decision(card))).status_code == 202
    await asyncio.wait_for(asyncio.gather(*mobile.tasks), 20)
    assert (await mobile.phone.post(url, json=decision(card))).status_code == 409
    view, (reminder,) = await case.tasks.get_detail(case.first.id)
    assert view.task.title == "电脑调整" and view.task.version == 2
    assert reminder.version == 1 and reminder.status.value == "active"
    assert (await case.tasks.get(case.second.id)).task.version == 2
    operations = (await mobile.phone.get(case.path + "/results")).json()["operations"]
    summary, = [item for item in operations if item["operation"] == "batch.apply"]
    assert summary["status"] == "partial" and "1/2" in summary["summary"]


async def test_desktop_partial_result_keeps_both_outcomes_and_one_mobile_summary(mobile, tmp_path):
    case = await start_batch(mobile, tmp_path, with_third=True)
    card = (await mobile.phone.get(case.path + "/approval")).json()
    first, second, third = [item["target"]["id"] for item in card["items"]]
    for task_id in (first, third):
        await case.tasks.update(task_id, title="电脑先修改", description="", deadline=None, expected_version=1)
    # 电脑走原决策入口。失败回执没有变更引用，手机仍应能按原卡片项次辨认失败项。
    await mobile.host.session_interaction.resolve_approval(card["approval_id"], True)
    operations = (await mobile.phone.get(case.path + "/results")).json()["operations"]
    summary, = [item for item in operations if item["operation"] == "batch.apply"]
    assert summary["status"] == "partial" and "1/3" in summary["summary"]
    assert "第 1、3 项未生效" in summary["summary"]
    assert [change["id"] for change in summary["changes"]] == [second]
    assert sorted(item["status"] for item in operations if item["operation"] == "tasks.update") == [
        "failed", "failed", "succeeded"]
    assert (await case.tasks.get(first)).task.title == (await case.tasks.get(third)).task.title == "电脑先修改"
    assert (await case.tasks.get(second)).task.title == "新标题2"


async def test_other_tools_and_default_policy(mobile, tmp_path):
    case = await start_batch(mobile, tmp_path, gate="builtin.assistant.batch.prepare")
    activity = (await mobile.phone.get(case.path + "/activity")).json()
    assert activity["approval_kind"] == "desktop"
    assert (await mobile.phone.get(case.path + "/approval")).status_code == 403
    approval_id = (await case.engine._run_repository.find_run(case.run)).state.mode.control_id
    body = {"approval_id": approval_id, "call_id": "prepare-call", "request_id": "unknown",
            "expected_version": 1, "proposal_hash": "3" * 64, "approved": True}
    assert (await mobile.phone.post(case.path + "/approvals/" + approval_id, json=body)).status_code == 403
    assert (await mobile.phone.post("messages", json={"content": "同意", "client_request_id": str(uuid4())})).status_code == 409
    assert (await case.approvals.load(approval_id)).status == ApprovalStatus.PENDING


async def test_no_additional_approval_when_default_policy_allows(mobile, tmp_path):
    case = await start_batch(mobile, tmp_path, gate=None)
    assert (await case.tasks.get(case.first.id)).task.title == "新标题1"
    assert (await mobile.phone.get(case.path + "/approval")).status_code == 409
    runs = case.engine._run_repository
    run = await runs.find_run(case.run)
    ledger = await runs.load_tool_ledger(run.scope, case.run)
    assert not any(record.approval_id for record in ledger.calls)


async def test_mobile_approval_cannot_restore_revoked_child_permission(mobile, tmp_path):
    case = await start_batch(mobile, tmp_path, with_reminder=True)
    card = (await mobile.phone.get(case.path + "/approval")).json()
    case.grants.remove("builtin.assistant.reminders.status")
    url = case.path + "/approvals/" + card["approval_id"]
    assert (await mobile.phone.post(url, json=decision(card))).status_code == 202
    await asyncio.wait_for(asyncio.gather(*mobile.tasks), 20)
    assert (await case.approvals.load(card["approval_id"])).decision is True
    runs = case.engine._run_repository
    run = await runs.find_run(case.run)
    messages = await runs.load_messages(run.scope, case.run)
    result, = [json.loads(message.content) for message in messages if message.tool_call_id == "apply-call"]
    error = json.loads(result["message"])["error"]
    assert error["code"] == "forbidden" and "builtin.assistant.reminders.status" in error["message"]
    view, (reminder,) = await case.tasks.get_detail(case.first.id)
    assert view.task.version == reminder.version == 1 and reminder.status.value == "active"
    assert (await case.tasks.get(case.second.id)).task.version == 1
    operations = (await mobile.phone.get(case.path + "/results")).json()["operations"]
    assert not any(item["changes"] for item in operations)
    failed, = [item for item in operations if item["operation"] == "batch.apply"]
    assert failed["status"] == "failed" and "权限" in failed["summary"]
    assert "builtin." not in failed["summary"]
    assert (await mobile.phone.get(case.path + "/results")).json()["operations"] == operations
    receipts = await mobile.host.assistant_service.get_run_results("personal", case.run)
    refusal, = [item for item in receipts.operations if item.call_id == card["call_id"]]
    assert refusal.request_id == card["request_id"] and refusal.result.error.code == "forbidden"
    # 重新授权不能把已失败的原调用变为一次新的写入。
    case.grants.add("builtin.assistant.reminders.status")
    args = BatchApplyInput(**{key: card[key] for key in ("request_id", "expected_version", "proposal_hash")})
    context = ToolExecutionContext(agentrun_id=case.run, tool_call_id=card["call_id"], scope=run.scope,
                                   idempotency_key=refusal.operation_key, approved=True)
    assert await mobile.host.assistant_service.apply_batch(args, context) == refusal.result
    assert (await mobile.phone.get(case.path + "/results")).json()["operations"] == operations
    assert (await case.tasks.get_detail(case.first.id))[1][0].version == 1
    assert (await case.tasks.get(case.second.id)).task.version == 1


async def test_desktop_and_mobile_race_after_response_loss(mobile, tmp_path, monkeypatch):
    case = await start_batch(mobile, tmp_path)
    phone = mobile.phone
    card = (await phone.get(case.path + "/approval")).json()
    interaction = mobile.host.session_interaction
    original = interaction.resolve_approval
    arrival = asyncio.Barrier(2)

    async def race(approval_id, approved):
        await arrival.wait()
        return await original(approval_id, approved)

    monkeypatch.setattr(interaction, "resolve_approval", race)
    url = case.path + "/approvals/" + card["approval_id"]
    # 第一个响应丢失，手机在决定尚未落库时重试，电脑同时拒绝。
    await phone.post(url, json=decision(card))
    assert (await phone.post(url, json=decision(card))).status_code == 409
    outcomes = await asyncio.wait_for(asyncio.gather(
        race(card["approval_id"], False), *mobile.tasks, return_exceptions=True), 20)
    errors = [result for result in outcomes if isinstance(result, BaseException)]
    assert len(errors) == 1 and isinstance(errors[0], ValueError) and "相反决议" in str(errors[0])
    decided = (await case.approvals.load(card["approval_id"])).decision
    assert decided is isinstance(outcomes[0], ValueError)
    assert (await phone.get(case.path + "/activity")).json()["terminal"]
    assert (await phone.get(case.path + "/approval")).status_code == 409
    for task in (case.first, case.second):
        assert (await case.tasks.get(task.id)).task.version == (2 if decided else 1)
