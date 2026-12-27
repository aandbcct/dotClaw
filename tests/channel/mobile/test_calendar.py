"""用隔离宿主的真实日历提案核对手机回执与跨轮审批边界。"""

from datetime import datetime, timedelta

import pytest

from tests.background.test_host_e2e import answer, call, live_client


@pytest.fixture
async def calendar_host(mobile, live_client):
    desktop, host = live_client
    mobile.app.state.host = host
    zone = host.assistant_service._timezone
    day = (datetime.now(zone) + timedelta(days=2)).date()

    def timing(hour):
        start = datetime.combine(day, datetime.min.time(), zone).replace(hour=hour)
        return {"kind": "task", "scheduled_time": {"kind": "datetime", "value": start.isoformat()},
                "end_time": {"kind": "datetime", "value": (start + timedelta(hours=1)).isoformat()}}

    async def invoke(key, text, action, arguments):
        name = "builtin.assistant." + action
        tools = [name]
        if action.startswith("batch."):
            tools.append("builtin.assistant.tasks.update")

        def scenario(user, outputs):
            if not outputs:
                return call("builtin.tools.discover", query=action)
            if len(outputs) == 1:
                return call("builtin.tools.load", names=tools)
            if len(outputs) == 2:
                return call(name, **arguments)
            return answer("日程操作结束。")

        host._llm_proxy.scenario = scenario
        response = await desktop.post("/api/v1/assistant/messages", json={"client_request_id": key, "content": text})
        assert response.status_code == 200, response.text[-800:]
        turn = await host.assistant_history_service.repository.find_turn("personal", client_request_id=key)
        return turn.run_id

    items = []
    for index, title in enumerate(("阅读", "锻炼")):
        response = await desktop.post("/api/v1/personal-tasks", json={
            "operation_id": title, "title": title, "planning": timing(10 + index)})
        assert response.status_code == 201, response.text
        items.append({"action": "update", "task_id": response.json()["id"], "expected_version": 1,
                      "patch": {"planning": timing(14 + index)}})
    return desktop, host, invoke, items


async def test_calendar_preview_does_not_claim_an_applied_change(mobile, calendar_host):
    desktop, host, invoke, items = calendar_host
    text = "把阅读改到后天下午两点，先给我看看"
    item = items[0]
    run = await invoke("preview", text, "tasks.update", {
        "task_id": item["task_id"], "expected_version": 1, "patch": item["patch"],
        "mode": "preview", "source_quote": text})
    operation, = (await host.assistant_service.get_run_results("personal", run)).operations
    assert operation.result.outcome == "succeeded" and operation.result.calendar_review
    assert (await desktop.get("/api/v1/personal-tasks/" + item["task_id"])).json()["version"] == 1
    receipt, = (await mobile.phone.get(f"runs/{run}/results")).json()["operations"]
    assert receipt["operation"] == "tasks.update" and receipt["status"] == "needs_attention"
    assert "未应用" in receipt["summary"] and "电脑" in receipt["summary"] and not receipt["changes"]


async def test_calendar_approval_in_a_new_turn_stays_on_desktop(mobile, calendar_host):
    desktop, host, invoke, items = calendar_host
    text = "重新安排阅读和锻炼"
    original = await invoke("prepare", text, "batch.prepare",
                            {"mode": "calendar", "summary": text, "source_quote": text, "items": items})
    operation, = (await host.assistant_service.get_run_results("personal", original)).operations
    review = operation.result.calendar_review
    request = operation.result.data.request
    shown = await desktop.post(f"/api/v1/calendar/reviews/{request.id}/presented", json={
        "operation_id": "display", "version": review.version, "display_digest": review.display_digest})
    assert shown.status_code == 200
    host.tool_executor._approval_commands.add("builtin.assistant.batch.apply")
    host.tool_executor._unattended_allow_profiles.discard("assistant.write")
    args = {"request_id": request.id, "expected_version": request.version, "proposal_hash": request.proposal_hash}
    run = await invoke("apply", "确认执行", "batch.apply", args)
    assert run != original
    runs = host._runtime_services.run_repository
    scope = host.assistant_entry_service.foreground_scope
    pending = (await runs.load_tool_ledger(scope, run)).calls[-1]
    assert pending.approval_id and pending.approval_decision is None
    route = f"runs/{run}"
    assert (await mobile.phone.get(route + "/activity")).json()["approval_kind"] == "desktop"
    assert (await mobile.phone.get(route + "/approval")).status_code == 403
    body = {**args, "call_id": pending.call.call_id, "approval_id": pending.approval_id, "approved": True}
    assert (await mobile.phone.post(route + "/approvals/" + pending.approval_id, json=body)).status_code == 403
    assert (await runs.load_tool_ledger(scope, run)).calls[-1].approval_decision is None
    denied = await desktop.post("/api/v1/approvals/" + pending.approval_id, json={"approved": False})
    assert denied.status_code == 200 and (await runs.load_tool_ledger(scope, run)).calls[-1].approval_decision is False
    for item in items:
        assert (await desktop.get("/api/v1/personal-tasks/" + item["task_id"])).json()["version"] == 1
