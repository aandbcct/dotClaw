"""用隔离宿主的真实日历提案核对手机回执与跨轮审批边界。"""

import asyncio
from contextlib import aclosing
from datetime import datetime, timedelta
import json

import pytest

from dotclaw.assistant.schemas import BatchApplyInput
from dotclaw.channel.mobile.chat import _events
from dotclaw.tools.base import ToolExecutionContext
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
        if arguments.get("direct"):
            tools.append("builtin.assistant.batch.apply")

        async def scenario(messages, **kwargs):
            count = sum(message.role == "tool" for message in messages)
            if count == 0:
                yield call("builtin.tools.discover", query=action)
            elif count == 1:
                yield call("builtin.tools.load", names=tools)
            elif count == 2:
                yield call(name, **arguments)
            elif count == 3 and arguments.get("direct"):
                # 原提案可能超出入模长度，按本轮真实回执取标识，不拼造摘要。
                turn = await host.assistant_history_service.repository.find_turn("personal", client_request_id=key)
                prepared, = (await host.assistant_service.get_run_results("personal", turn.run_id)).operations
                request = prepared.result.data.request
                yield call("builtin.assistant.batch.apply", request_id=request.id,
                           expected_version=request.version, proposal_hash=request.proposal_hash)
            else:
                yield answer("日程操作结束。")

        host._llm_proxy.chat = scenario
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
    return desktop, host, invoke, items, timing


async def test_calendar_preview_does_not_claim_an_applied_change(mobile, calendar_host):
    desktop, host, invoke, items, _ = calendar_host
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


@pytest.mark.parametrize("unchanged", [True, False], ids=["unchanged-preview", "applied"])
async def test_calendar_receipt_distinguishes_no_change_from_a_real_move(mobile, calendar_host, unchanged):
    desktop, host, invoke, items, timing = calendar_host
    text = "把阅读改到后天10点到11点，先预览" if unchanged else "把阅读改到后天14点到15点"
    task_id = items[0]["task_id"]
    args = {"task_id": task_id, "expected_version": 1, "source_quote": text,
            "patch": {"planning": timing(10 if unchanged else 14)}}
    if unchanged:
        args["mode"] = "preview"
    run = await invoke("move", text, "tasks.update", args)
    operation, = (await host.assistant_service.get_run_results("personal", run)).operations
    result = operation.result
    assert result.outcome == "succeeded" and result.calendar_review is None
    receipt, = (await mobile.phone.get(f"runs/{run}/results")).json()["operations"]
    task = (await desktop.get("/api/v1/personal-tasks/" + task_id)).json()
    if unchanged:
        assert result.impacts and not result.receipt_id and task["version"] == 1
        assert receipt["status"] == "unchanged" and "未写入" in receipt["summary"] and not receipt["changes"]
    else:
        assert result.receipt_id and task["version"] == 2
        assert receipt["status"] == "succeeded" and [item["id"] for item in receipt["changes"]] == [task_id]


async def test_calendar_approval_in_a_new_turn_stays_on_desktop(mobile, calendar_host):
    desktop, host, invoke, items, _ = calendar_host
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
    device = mobile.devices.authenticate(mobile.phone.headers["Authorization"].removeprefix("Bearer "))
    async with aclosing(_events(host, device, run, None)) as events:
        event = await asyncio.wait_for(anext(events), 5)
        assert json.loads(event.split("data: ")[1])["approval_kind"] == "desktop"
    assert (await mobile.phone.get(route + "/approval")).status_code == 403
    body = {**args, "call_id": pending.call.call_id, "approval_id": pending.approval_id, "approved": True}
    assert (await mobile.phone.post(route + "/approvals/" + pending.approval_id, json=body)).status_code == 403
    assert (await runs.load_tool_ledger(scope, run)).calls[-1].approval_decision is None
    denied = await desktop.post("/api/v1/approvals/" + pending.approval_id, json={"approved": False})
    assert denied.status_code == 200 and (await runs.load_tool_ledger(scope, run)).calls[-1].approval_decision is False
    for item in items:
        assert (await desktop.get("/api/v1/personal-tasks/" + item["task_id"])).json()["version"] == 1


async def test_direct_calendar_batch_keeps_denial_when_child_permission_is_restored(mobile, calendar_host, monkeypatch):
    desktop, host, invoke, items, _ = calendar_host
    executor = host.tool_executor
    executor._approval_commands.add("builtin.assistant.batch.apply")
    executor._unattended_allow_profiles.discard("assistant.write")
    text = "把阅读改到后天14点到15点，锻炼改到后天15点到16点"
    run = await invoke("direct", text, "batch.prepare",
                       {"mode": "calendar", "direct": True, "summary": text, "source_quote": text, "items": items})
    route = f"runs/{run}"
    assert (await mobile.phone.get(route + "/activity")).json()["approval_kind"] == "batch"
    card = (await mobile.phone.get(route + "/approval")).json()
    grants = executor._agent_tools_resolver
    with monkeypatch.context() as patch:
        patch.setattr(executor, "_agent_tools_resolver",
                      lambda actor: tuple(name for name in grants(actor) if name != "builtin.assistant.tasks.update"))
        body = {key: value for key, value in card.items() if key != "items"}
        response = await mobile.phone.post(route + "/approvals/" + card["approval_id"], json={**body, "approved": True})
        assert response.status_code == 202, response.text
        await asyncio.wait_for(asyncio.gather(*mobile.tasks), 25)
    scope = host.assistant_entry_service.foreground_scope
    ledger = await host._runtime_services.run_repository.load_tool_ledger(scope, run)
    assert ledger.calls[-1].approval_decision is True
    operations = (await mobile.phone.get(route + "/results")).json()["operations"]
    failed, = [item for item in operations if item["operation"] == "batch.apply"]
    assert failed["status"] == "failed" and "权限" in failed["summary"] and not failed["changes"]
    receipts = await host.assistant_service.get_run_results("personal", run)
    refusal, = [item for item in receipts.operations if item.call_id == card["call_id"]]
    assert refusal.request_id == card["request_id"] and refusal.result.error.code == "forbidden"
    turn = await host.assistant_history_service.repository.find_turn("personal", run_id=run)
    context = ToolExecutionContext(agentrun_id=run, tool_call_id=card["call_id"], scope=scope, approved=True,
                                   agent_id="personal-assistant", input_message_id=turn.user_message_id,
                                   available_tool_names=grants("personal-assistant"), idempotency_key=refusal.operation_key)
    args = BatchApplyInput.model_validate(ledger.calls[-1].call.arguments)
    assert await host.assistant_service.apply_batch(args, context) == refusal.result
    assert (await mobile.phone.get(route + "/results")).json()["operations"] == operations
    for item in items:
        assert (await desktop.get("/api/v1/personal-tasks/" + item["task_id"])).json()["version"] == 1
