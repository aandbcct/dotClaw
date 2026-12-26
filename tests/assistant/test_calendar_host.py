"""通过真实前台消息、运行账本和网页验证日程。在临时宿主中只替换模型。"""

from datetime import datetime, timedelta
import json

from tests.background.test_host_e2e import answer, call, live_client


async def test_g24_foreground_history_tool_discovery_conflict_and_web_display(live_client):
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
        if key == "move":
            assert result["status"] == "failed" and result["tool_name"] == name
            result = json.loads(result["message"])
        assert "receipt_id" in result, result
        turn = await host.assistant_history_service.repository.find_turn("personal", client_request_id=key)
        ledger = await host._runtime_services.run_repository.load_tool_ledger(
            host.assistant_entry_service.foreground_scope, turn.run_id)
        assert [r.call.name for r in ledger.calls] == ["builtin.tools.discover", "builtin.tools.load", name]
        visible = await client.get("/api/v1/assistant/results", params={"run_id": turn.run_id})
        operations = visible.json()["operations"]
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
    resolved = await send("accept", "保留重叠", "calendar.resolve", {
        "request_id": review["request_id"], "expected_version": review["version"],
        "decision": "accept_overlap"}, "tasks.update")
    assert resolved["task_refs"][0]["version"] == 2
    agenda = await client.get(calendar, params=window)
    assert [row["start"]["value"] for row in agenda.json()["items"] if row["task_id"] == task_id] == [at("15:00")]
    receipt = await client.get(f"{calendar}/receipts/{resolved['receipt_id']}?origin=tool")
    assert receipt.json() == resolved["calendar_receipt"]
    assert (await client.get(f"{calendar}/reviews?origin=tool")).json()["items"] == []
