"""通过真实前台消息、运行账本和网页验证日程。在临时宿主中只替换模型。"""

import asyncio
from contextlib import closing
from datetime import datetime, timedelta
import json
import multiprocessing
import sqlite3

import httpx
import pytest

from dotclaw.assistant.service import AssistantService
from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository
from dotclaw.bootstrap.application_host import ApplicationHost
from dotclaw.runtime.adapters.approval_repository import ApprovalRepositoryAdapter
from dotclaw.runtime.adapters.run_repository import RunRepositoryAdapter
from dotclaw.channel.web.app import create_app
from tests.background.test_host_e2e import answer, call, live_client


@pytest.mark.parametrize("continuation", ["accept", "reminder", "undo"])
async def test_g24_foreground_history_tool_discovery_conflict_and_web_display(live_client, continuation):
    client, host = live_client
    zone = host.assistant_service._timezone
    day = (datetime.now(zone) + timedelta(days=2)).date().isoformat()
    calendar = "/api/v1/calendar"

    def at(clock):
        return datetime.fromisoformat(f"{day}T{clock}:00").replace(tzinfo=zone).isoformat()

    def planning(start, end):
        return {"kind": "event", "event_time": {"kind": "datetime", "value": at(start)},
                "end_time": {"kind": "datetime", "value": at(end)}}

    async def send(key, text, operation, arguments, *children):
        name = "builtin.assistant." + operation
        required = [name, *("builtin.assistant." + child for child in children)]

        def scenario(user, outputs):
            if not outputs:
                return call("builtin.tools.discover", query=operation)
            if len(outputs) == 1:
                return call("builtin.tools.load", names=required)
            if len(outputs) == 2:
                return call(name, **arguments)
            return answer("本轮工具调用结束。")

        model = host._llm_proxy
        model.scenario = scenario
        response = await client.post("/api/v1/assistant/messages", json={"client_request_id": key, "content": text})
        assert "本轮工具调用结束" in response.text, response.text[-1300:]
        outputs = model.requests[-1][2]
        assert name in {item["name"] for item in json.loads(outputs[0])["tools"]}
        assert json.loads(outputs[1])["loaded"] == required
        result = json.loads(outputs[2])
        rejected = key == "undo" and continuation == "reminder"
        if key == "move" or rejected:
            assert result["status"] == "failed" and result["tool_name"] == name
            result = json.loads(result["message"])
        assert "receipt_id" in result, result
        turn = await host.assistant_history_service.repository.find_turn("personal", client_request_id=key)
        assert turn.user_text == text
        ledger = await host._runtime_services.run_repository.load_tool_ledger(
            host.assistant_entry_service.foreground_scope, turn.run_id)
        assert [r.call.name for r in ledger.calls] == ["builtin.tools.discover", "builtin.tools.load", name]
        assert ledger.calls[-1].call.arguments == arguments
        visible = await client.get("/api/v1/assistant/results", params={"run_id": turn.run_id})
        operations = visible.json()["operations"]
        if rejected:
            # 原写后版本检查在业务操作之前拒绝，不产生新的成功回执。
            assert result["outcome"] == "failed" and not result["receipt_id"]
            assert not any(row["result"]["receipt_id"] for row in operations)
            return result
        assert len(operations) == 1 and operations[0]["call_id"] == ledger.calls[-1].call.call_id, result
        assert operations[0]["result"]["receipt_id"] == result["receipt_id"]
        assert operations[0]["result"]["calendar_review"] == result["calendar_review"]
        return result

    meeting = await client.post("/api/v1/personal-tasks", json={
        "operation_id": "meeting", "title": "组会", "planning": planning("14:30", "15:30")})
    assert meeting.status_code == 201, meeting.text
    window = {"from": at("09:00"), "until": at("17:00")}
    slots = await send("query", "后天面试一小时有哪些空档？", "calendar.freebusy",
                       {**window, "duration_minutes": 60, "subject": "面试"})
    assert len(slots["data"]["free"]) == 2
    text = "安排后天10点到11点的面试"
    saved = await send("schedule", text, "tasks.create",
                       {"title": "面试", "planning": planning("10:00", "11:00"), "source_quote": text})
    task_id = saved["task_refs"][0]["id"]
    text = "面试改到后天15点"
    proposed = await send("move", text, "tasks.update", {"task_id": task_id, "source_quote": text,
        "expected_version": 1, "patch": {"planning": planning("15:00", "16:00")}})
    review = proposed["calendar_review"]
    assert proposed["error"]["code"] == "calendar_conflict" and review["conflicts"][0]["title"] == "组会"
    displayed = await client.post(f"{calendar}/reviews/{review['request_id']}/presented", json={
        "operation_id": "present", "version": review["version"], "display_digest": review["display_digest"]})
    assert displayed.status_code == 200, displayed.text
    if continuation == "accept":
        resolved = await send("accept", "保留重叠", "calendar.resolve", {
            "request_id": review["request_id"], "expected_version": review["version"],
            "decision": "accept_overlap"}, "tasks.update")
        assert resolved["task_refs"][0]["version"] == 2
        agenda = await client.get(calendar, params=window)
        assert [row["start"]["value"] for row in agenda.json()["items"] if row["task_id"] == task_id] == [at("15:00")]
        receipt = await client.get(f"{calendar}/receipts/{resolved['receipt_id']}?origin=tool")
        assert receipt.json() == resolved["calendar_receipt"]
        assert (await client.get(f"{calendar}/reviews?origin=tool")).json()["items"] == []
        return

    assert review["timezone"] == zone.key
    assert datetime.fromisoformat(review["alternatives"][0]["start"]).astimezone(zone).isoformat() == at("15:30")
    text = "那就改到三点半"
    changed = await send("reselect", text, "tasks.update", {
        "task_id": task_id, "source_quote": text, "expected_version": 1,
        "review_id": review["request_id"], "review_version": review["version"],
        "patch": {"planning": {"kind": "event", "event_time": {"kind": "datetime", "value": at("15:30")}}},
    })
    assert changed["task_refs"][0]["version"] == 2
    receipt_id = changed["receipt_id"]
    with_reminder = continuation == "reminder"
    if with_reminder:
        reminder = await send("reminder", "面试前半小时提醒我", "reminders.create", {
            "task_id": task_id, "expected_task_version": 2, "rule": {"kind": "before_event", "offset_minutes": 30}})
        assert len(reminder["reminder_refs"]) == 1

    # 关闭原宿主，以同一临时目录重新装配并从新的模型会话读取回执。
    await host.shutdown()
    host = ApplicationHost(host.config, host.project_root)

    async def reopen():
        await host.initialize()
        return host

    app = create_app(host_factory=reopen)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            back = await send("readback", "回查刚才改期", "calendar.receipt", {"receipt_id": receipt_id})
            web = (await client.get(f"{calendar}/receipts/{receipt_id}?origin=tool")).json()
            assert back["data"]["items"] == [web]
            assert web["can_undo"] is not with_reminder
            assert web["changes"] == changed["calendar_receipt"]["changes"]
            path = "/api/v1/personal-tasks/" + task_id
            before = (await client.get(path)).json()
            end = datetime.fromisoformat(before["planning"]["end_time"]["value"])
            assert end.astimezone(zone).isoformat() == at("16:30")
            assert len(before["reminders"]) == int(with_reminder)
            text = "撤销刚才面试改期"
            undone = await send("undo", text, "tasks.update", {
                "task_id": task_id, "source_quote": text, "undo_of": receipt_id, "expected_version": 2,
                "patch": {"planning": saved["task_refs"][0]["planning"]}})
            after = (await client.get(path)).json()
            if with_reminder:
                assert undone["error"]["code"] == "version_conflict"
                assert after == before
            else:
                assert undone["outcome"] == "succeeded"
                start = datetime.fromisoformat(after["planning"]["event_time"]["value"])
                assert after["version"] == 3 and start.astimezone(zone).isoformat() == at("10:00")


def _recover_rejected_batch(database, runtime, zone, request_id):
    """在新进程重放实际拒批账本，不依赖原宿主内存或已结算的业务库。"""
    async def recover():
        repo = SqliteAssistantRepository(database)
        service = AssistantService(database, timezone=zone, repository=repo)
        service.bind_run_repository(RunRepositoryAdapter(runtime, approval_repository=ApprovalRepositoryAdapter(runtime)))
        before = await repo.get_request("personal", request_id)
        assert before.status == "awaiting_confirmation" and before.proposal_hash
        await service.reconcile_controls("personal")
        await service.reconcile_controls("personal")
        after = await repo.get_request("personal", request_id)
        assert after.status == "awaiting_input" and after.version == before.version + 1
        assert after.proposal_hash is None and after.payload.calendar_review.reason == "rejected"

    asyncio.run(recover())


async def test_g27_real_rejection_ledger_recovers_after_lost_projection_in_another_process(live_client, tmp_path):
    client, host = live_client
    zone = host.assistant_service._timezone
    day = (datetime.now(zone) + timedelta(days=2)).date()

    def timing(hour):
        def point(value):
            instant = datetime.combine(day, datetime.min.time(), zone).replace(hour=value)
            return {"kind": "datetime", "value": instant.isoformat()}
        return {"kind": "task", "scheduled_time": point(hour), "end_time": point(hour + 1)}

    items = []
    for index, title in enumerate(("阅读", "锻炼")):
        response = await client.post("/api/v1/personal-tasks", json={
            "operation_id": title, "title": title, "planning": timing(10 + index)})
        assert response.status_code == 201, response.text
        items.append({"action": "update", "task_id": response.json()["id"], "expected_version": 1,
                      "patch": {"planning": timing(14 + index)}})

    async def invoke(key, text, action, arguments):
        name = "builtin.assistant.batch." + action

        def script(user, outputs):
            if not outputs:
                return call("builtin.tools.discover", query="batch." + action)
            if len(outputs) == 1:
                return call("builtin.tools.load", names=[name, "builtin.assistant.tasks.update"])
            if len(outputs) == 2:
                return call(name, **arguments)
            return answer("批量调用结束。")

        host._llm_proxy.scenario = script
        response = await client.post("/api/v1/assistant/messages", json={"client_request_id": key, "content": text})
        assert response.status_code == 200, response.text[-800:]
        return await host.assistant_history_service.repository.find_turn("personal", client_request_id=key)

    text = "重新安排阅读和锻炼"
    prepared = await invoke("prepare", text, "prepare",
                            {"mode": "calendar", "summary": text, "source_quote": text, "items": items})
    # 批量预览超出入模长度时，引用须指向实际调用，网页仍能读到完整待决。
    projected = json.loads(host._llm_proxy.requests[-1][2][-1])
    visible = await client.get("/api/v1/assistant/results", params={"run_id": prepared.run_id})
    operation, = visible.json()["operations"]
    assert projected["truncated"] and projected["ref"] == f"{prepared.run_id}:{operation['call_id']}"
    result = operation["result"]
    request = result["data"]["request"]
    card = result["calendar_review"]
    display = await client.post(f"/api/v1/calendar/reviews/{request['id']}/presented", json={
        "operation_id": "display", "version": card["version"], "display_digest": card["display_digest"]})
    assert display.status_code == 200
    # 仅在临时宿主为本次应用开启独立审批。实际申请和决定都经过运行时和网页入口。
    host.tool_executor._approval_commands.add("builtin.assistant.batch.apply")
    host.tool_executor._unattended_allow_profiles.discard("assistant.write")
    args = {"request_id": request["id"], "expected_version": request["version"], "proposal_hash": request["proposal_hash"]}
    applying = await invoke("apply", "确认执行", "apply", args)
    assert applying.run_id != prepared.run_id
    runs = host._runtime_services.run_repository
    scope = host.assistant_entry_service.foreground_scope
    pending = (await runs.load_tool_ledger(scope, applying.run_id)).calls[-1]
    assert pending.call.arguments == args and pending.approval_id and pending.approval_decision is None
    # 保存拒批投影之前的业务快照，以复现运行账本已落盘而事务库尚未更新的中断点。
    database = tmp_path / "unreconciled.sqlite3"
    with closing(sqlite3.connect(host.assistant_service._db_path)) as source, closing(sqlite3.connect(database)) as target:
        source.backup(target)
    denied = await client.post(f"/api/v1/approvals/{pending.approval_id}", json={"approved": False})
    assert denied.status_code == 200, denied.text[-800:]
    rejected = (await runs.load_tool_ledger(scope, applying.run_id)).calls[-1]
    assert rejected.approval_decision is False and rejected.call.call_id == pending.call.call_id
    current = await host.assistant_service._repository.get_request("personal", request["id"])
    assert current.payload.calendar_review.reason == "rejected" and not current.proposal_hash
    for item in items:
        assert (await client.get("/api/v1/personal-tasks/" + item["task_id"])).json()["version"] == 1
    await host.shutdown()
    child = multiprocessing.get_context("spawn").Process(target=_recover_rejected_batch,
        args=(database, host.config.runtime.directory, zone, request["id"]))
    child.start()
    await asyncio.to_thread(child.join, 45)
    if child.is_alive():
        child.terminate()
        child.join()
        pytest.fail("独立进程未能按时恢复拒批记录")
    assert child.exitcode == 0
