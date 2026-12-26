"""通过真实前台消息、运行账本和网页验证日程。在临时宿主中只替换模型。"""

from datetime import datetime, timedelta
import json

import httpx
import pytest

from dotclaw.bootstrap.application_host import ApplicationHost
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
        assert name in {item["name"] for item in json.loads(outputs[0])}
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
