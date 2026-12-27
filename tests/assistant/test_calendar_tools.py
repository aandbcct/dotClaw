"""G 线单项工具、回执、反馈与网页联调。"""

from dataclasses import replace
from datetime import datetime, timedelta
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio

from dotclaw.channel.web.app import create_app
from dotclaw.personal_tasks.service import PersonalTaskService

from .calendar_support import Conversation, at, chat, decision, plan
from .test_service import make_service


@pytest.mark.asyncio
async def test_g02_suggestion_needs_display_and_exact_subject_and_choice(chat):
    await chat.create("会议", "13:00", "14:00")
    await chat.create("参观", "15:00", "16:00")
    chat.turn("明天13至18点健身，有90分钟的空闲吗？")
    lookup = {"from": at("13:00"), "until": at("18:00"), "duration_minutes": 90, "subject": "健身"}
    result = await chat.call("calendar.freebusy", lookup)
    card = result["calendar_suggestion"]
    assert card["alternatives"] == [{"start": at("16:00"), "end": at("17:30")}]
    assert len(await chat.tasks.list(None)) == 2
    await chat.show(card)
    quote = chat.turn("那就四点去")
    command = {"title": "健身", "planning": plan("16:00", "17:30"), "source_quote": quote}
    await chat.call("tasks.create", {**command, "title": "游泳"}, error="needs_confirmation")
    await chat.call("tasks.create", {**command, "planning": plan("16:00", "18:00")}, error="needs_confirmation")
    result = await chat.call("tasks.create", command)
    assert result["receipt_id"] == result["calendar_receipt"]["receipt_id"]
    assert (await chat.call("tasks.create", command, replay=True)) == result
    await chat.call("tasks.create", {**command, "title": "游泳"}, replay=True, error="key_conflict")
    assert len(await chat.tasks.list(None)) == 3


@pytest.mark.asyncio
async def test_g09_g20_g26_execution_needs_later_input_and_original_tool(chat):
    await chat.create("组会", "14:30", "15:30")
    quote = chat.turn("安排模拟面试明天15:00到16:00，保留重叠")
    args = {"title": "模拟面试", "planning": plan("15:00", "16:00"), "source_quote": quote}
    conflict = await chat.call("tasks.create", args, error="calendar_conflict")
    card = conflict["calendar_review"]
    confirm = decision(card)
    await chat.call("calendar.resolve", confirm, error="review_not_presented")
    await chat.show(card)
    await chat.call("calendar.resolve", confirm, error="forbidden")
    for other in ("为什么不保留重叠？", "保留重叠是什么意思", "晚课保留重叠", "后天15点的模拟面试保留重叠",
                  "明天16点的模拟面试保留重叠"):
        chat.turn(other)
        await chat.call("calendar.resolve", confirm, error="forbidden")
    chat.turn("保留重叠")
    chat.context.available_tool_names = ("builtin.assistant.calendar.resolve",)
    await chat.call("calendar.resolve", confirm, error="forbidden")
    assert len(await chat.tasks.list(None)) == 1
    chat.turn("保留重叠")
    result = await chat.call("calendar.resolve", confirm)
    assert result["operation"] == "calendar.resolve" and result["calendar_receipt"]["operation"] == "tasks.create"
    assert result["calendar_receipt"]["changes"][0]["title"] == "模拟面试"
    assert await chat.call("calendar.resolve", confirm, replay=True) == result
    await chat.call("calendar.resolve", confirm, error="request_conflict")
    assert len(await chat.tasks.list(None)) == 2


@pytest.mark.asyncio
async def test_g06_g20_refuse_spoofed_source_query_and_wrong_owner(chat):
    quote = chat.turn("只查空闲，不要安排健身")
    args = {"title": "健身", "planning": plan("11:00", "12:00"), "source_quote": "安排健身"}
    await chat.call("tasks.create", args, error="needs_confirmation")
    await chat.call("tasks.create", {**args, "source_quote": "替我安排"}, error="forbidden")
    chat.context.agent_id = "other"
    scope = {"from": at("10:00"), "until": at("17:00")}
    await chat.call("calendar.query", scope, error="forbidden")
    chat.turn(quote)
    chat.runs.runs[chat.context.agentrun_id].parent_run_id = "parent"
    await chat.call("calendar.query", scope, error="forbidden")
    assert not await chat.tasks.list(None)
    quote = chat.turn("周五前直接安排两小时论文修改")
    limits = {"from": at("10:00"), "until": at("17:00"), "duration_minutes": 120}
    result = await chat.call("tasks.create", {"title": "论文修改", "source_quote": quote, "constraints": limits})
    change = result["calendar_receipt"]["changes"][0]
    assert change["after"] == {"start": at("10:00"), "end": at("12:00")}
    assert "连续空档内" in result["calendar_receipt"]["impacts"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["expired", "progress_expired", "missing", "disabled", None])
async def test_g32_initial_followup_and_reminder_share_original_id_and_source(chat, monkeypatch, failure):
    await chat.create("组会", "14:30", "15:30")
    followup_text = "跟进准备进展" if failure == "progress_expired" else "跟进准备进展，今天13点再问"
    quote = chat.turn(f"安排明天15:00到16:00的面试，提前30分钟提醒，并{followup_text}")
    captured = []
    preflight = chat.executor.preflight_for_runtime

    async def observe(name, args, context, *, approved):
        assert not approved
        captured.append((name, args))
        return await preflight(name, args, context, approved=approved)

    monkeypatch.setattr(chat.executor, "preflight_for_runtime", observe)
    args = {"title": "面试", "planning": plan("15:00", "16:00", event=True), "source_quote": quote,
            "reminders": [{"kind": "before_event", "offset_minutes": 30}],
            "followup": {"agreement": "跟进准备进展", "source_quote": followup_text,
                         "first_checkpoint": {"kind": "user_time", "at": at("13:00", 5),
                                              "purpose": "问准备进展", "explicit_time": True}}}
    if failure == "progress_expired":
        args["followup"]["first_checkpoint"].update(kind="progress", explicit_time=False)
    original = chat.context.agentrun_id
    result = await chat.call("tasks.create", args, error="calendar_conflict")
    card = result["calendar_review"]
    await chat.show(card)
    task_id = card["changes"][0]["task_id"]
    assert {name for name, _ in captured} == {"builtin.assistant.reminders.create", "builtin.assistant.followups.set"}
    assert all(a["task_id"] == task_id and a["expected_task_version"] == 1 for _, a in captured)
    if failure in ("expired", "progress_expired"):
        chat.now += timedelta(hours=2)
    if failure == "missing":
        del chat.runs.messages[original]
    chat.turn("保留重叠")
    if failure == "disabled":
        chat.context.available_tool_names = tuple(n for n in chat.context.available_tool_names if not n.endswith("followups.set"))
    if failure:
        await chat.call("calendar.resolve", decision(card), error="invalid_arguments" if failure in ("expired", "progress_expired") else "forbidden")
        assert len(await chat.tasks.list(None)) == 1
        with sqlite3.connect(chat.service._db_path) as db:
            assert db.execute("SELECT count(*) FROM task_reminders").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM attentions WHERE kind='task_progress'").fetchone()[0] == 0
    else:
        saved = await chat.call("calendar.resolve", decision(card))
        assert (await chat.call("calendar.resolve", decision(card), replay=True)) == saved
        assert [t["id"] for t in saved["task_refs"]] == [task_id]
        assert len((await chat.tasks.get_detail(task_id))[1]) == 1
        assert saved["data"]["detail"]["arrangement"]["source"]["run_id"] == original
        assert [a["task_id"] for name, a in captured if name.endswith("reminders.create")] == [task_id, task_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [None, "source", "task", "followup"])
async def test_g28_original_feedback_mask_and_source_survive_new_decision(chat, changed):
    await chat.create("组会", "14:30", "15:30")
    quote = chat.turn("帮我安排明天10点到11点的材料，跟进完成进度")
    task = await chat.call("tasks.create", {"title": "材料", "planning": plan("10:00", "11:00"), "source_quote": quote,
        "followup": {"agreement": "跟进完成进度", "source_quote": "跟进完成进度"}})
    task_id = task["task_refs"][0]["id"]
    version = task["data"]["detail"]["arrangement"]["version"]
    quote = chat.turn("材料交了一半，改到三点，明早再问")
    original = chat.context.agentrun_id
    args = {"task_id": task_id, "expected_task_version": 1, "expected_followup_version": version, "report": "updated",
            "scheduled_time": {"kind": "datetime", "value": at("15:00")}, "summary": "交了一半",
            "next_contact": {"at": at("09:00"), "purpose": "再问进度"}, "source_quote": quote,
            "update_fields": ["summary", "scheduled_time", "next_contact"]}
    conflict = await chat.call("followups.feedback", args, error="calendar_conflict")
    assert (await chat.tasks.get_detail(task_id))[0].version == 1
    card = conflict["calendar_review"]
    await chat.show(card)
    if changed == "source":
        del chat.runs.messages[original]
    elif changed == "task":
        chat.turn("把材料改名为附件")
        await chat.call("tasks.update", {"task_id": task_id, "expected_version": 1, "patch": {"title": "附件"}})
    elif changed == "followup":
        update = chat.turn("只跟进最后的完成情况")
        await chat.call("followups.set", {"task_id": task_id, "expected_task_version": 1,
            "expected_followup_version": version, "agreement": update, "source_quote": update, "update_fields": []})
    chat.turn("保留重叠")
    if changed:
        code = {"source": "forbidden", "task": "version_conflict", "followup": "review_changed"}[changed]
        await chat.call("calendar.resolve", decision(card), error=code)
        current = (await chat.tasks.get_detail(task_id))[0]
        assert current.planning.start.value.isoformat() == at("10:00").replace("Z", "+00:00")
        assert current.version == (2 if changed == "task" else 1)
        with sqlite3.connect(chat.service._db_path) as db:
            assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
        return
    result = await chat.call("calendar.resolve", decision(card))
    assert await chat.call("calendar.resolve", decision(card), replay=True) == result
    detail = result["data"]["detail"]
    assert detail["progress"]["source"]["run_id"] == original
    assert detail["progress"]["quote"] == quote
    assert detail["progress"]["summary"] == "交了一半"
    assert detail["task"]["version"] == 2
    assert any(node["purpose"] == "再问进度" for node in detail["arrangement"]["checkpoints"])
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["那就四点半去", "那就五点去", "那就上午四点去", "那就去看看再说",
                                    "那就四点去开会", "好的，四点去游泳", "选第一个给开会", "那就四点到五点去"])
async def test_g02_a_sole_candidate_does_not_override_a_different_time_or_intent(chat, answer):
    chat.turn("明天下午健身有90分钟吗")
    query = {"from": at("16:00"), "until": at("18:00"), "duration_minutes": 90, "subject": "健身"}
    result = await chat.call("calendar.freebusy", query)
    await chat.show(result["calendar_suggestion"])
    quote = chat.turn(answer)
    await chat.call("tasks.create", {"title": "健身", "planning": plan("16:00", "17:30"),
                    "source_quote": quote}, error="needs_confirmation")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
async def test_g06_weekday_fact_hard_time_and_estimated_duration(chat):
    quote = chat.turn("周五面试")
    day = {"kind": "event", "event_time": {"kind": "date", "value": "2032-04-09"}}
    fact = await chat.call("tasks.create", {"title": "面试", "source_quote": quote, "planning": day})
    assert fact["task_refs"][0]["planning"]["end_time"] is None
    quote = chat.turn("明天16点安排健身一小时")
    await chat.call("tasks.create", {"title": "健身", "source_quote": quote,
                    "planning": plan("13:00", "14:00")}, error="invalid_time")
    await chat.call("tasks.create", {"title": "健身", "source_quote": quote,
                    "planning": plan("16:00", "18:00")}, error="invalid_time")
    quote = chat.turn("明天帮我安排写报告，时长你估计")
    result = await chat.call("tasks.create", {"title": "写报告", "source_quote": quote,
        "constraints": {"from": at("14:00"), "until": at("18:00"), "duration_minutes": 45},
        "planning": {"kind": "task", "estimated": True}})
    assert result["task_refs"][0]["planning"]["estimated"]
    assert "估计" in result["calendar_receipt"]["changes"][0]["reason"]


@pytest_asyncio.fixture
async def web_chat(chat):
    host = SimpleNamespace(assistant_service=chat.service, project_root=None, scheduler_enabled=False,
        personal_task_service=PersonalTaskService(chat.tasks, timezone=ZoneInfo("UTC"), clock=lambda: chat.now),
        assistant_entry_service=SimpleNamespace(reconcile=AsyncMock()), shutdown=AsyncMock())
    app = create_app(host_factory=AsyncMock(return_value=host))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, host


@pytest.mark.asyncio
@pytest.mark.parametrize("append_reminder", [True, False])
async def test_g24_reschedule_alternative_reminder_restart_and_guarded_undo(chat, web_chat, append_reminder):
    client, host = web_chat
    calendar = "/api/v1/calendar"
    await chat.create("组会", "14:30", "15:30")
    query = {"from": at("10:00"), "until": at("17:00"), "duration_minutes": 60}
    chat.turn("明天模拟面试有一小时空闲吗？")
    available = await chat.call("calendar.freebusy", {**query, "subject": "模拟面试"})
    slots = (await client.post(calendar + "/freebusy", json=query)).json()
    assert slots["candidates"] == available["data"]["candidates"]
    assert len(await chat.tasks.list(None)) == 1
    initial = await chat.create("模拟面试", "10:00", "11:00", event=True)
    task = initial["task_refs"][0]
    quote = chat.turn("模拟面试改到明天15点")
    edit = {"task_id": task["id"], "expected_version": 1, "source_quote": quote,
            "patch": {"planning": plan("15:00", event=True)}}
    response = await chat.call("tasks.update", edit, error="calendar_conflict")
    review = response["calendar_review"]
    assert (await client.get(calendar + "/reviews")).json()["items"] == []
    assert (await client.get(calendar + "/reviews?origin=tool")).json()["items"] == [review]
    web_record = await client.get("/api/v1/assistant/results", params={"run_id": chat.context.agentrun_id})
    assert web_record.json()["operations"][0]["result"]["calendar_review"] == review
    shown = await client.post(f"{calendar}/reviews/{review['request_id']}/presented", json={
        "version": review["version"], "display_digest": review["display_digest"], "operation_id": "web-shown"})
    assert shown.status_code == 200, shown.text
    cross = await client.post(calendar + "/resolve", json={**decision(review),
        "operation_id": "other", "display_digest": review["display_digest"]})
    assert cross.status_code == 403 and not cross.json()["error"].get("details")
    quote = chat.turn("那就改到三点半")
    args = {**edit, "source_quote": quote, "review_id": review["request_id"], "review_version": review["version"],
            "patch": {"planning": plan("15:30", event=True)}}
    saved = await chat.call("tasks.update", args)
    assert saved["task_refs"][0]["planning"]["end_time"]["value"] == at("16:30")
    receipt_id = saved["receipt_id"]
    if append_reminder:
        chat.turn("提前半小时提醒我")
        await chat.call("reminders.create", {"task_id": task["id"], "expected_task_version": 2,
                        "rule": {"kind": "before_event", "offset_minutes": 30}})
    restarted, tasks, runs = await make_service(chat.service._db_path)
    runs.runs.update(chat.runs.runs)
    runs.messages.update(chat.runs.messages)
    runs.ledgers.update(chat.runs.ledgers)
    reopened = Conversation(restarted, tasks, runs)
    reopened.number = chat.number
    reopened.calls = chat.calls
    reopened.now = chat.now
    reopened.turn("刚才几点改成的")
    readback = await reopened.call("calendar.receipt", {"receipt_id": receipt_id})
    host.assistant_service = restarted
    receipt = f"{calendar}/receipts/{receipt_id}"
    assert (await client.get(receipt)).status_code == 404
    assert (await client.post(receipt + "/undo", json={"operation_id": "web-undo"})).status_code == 404
    details = (await client.get(receipt + "?origin=tool")).json()
    assert details == readback["data"]["items"][0] and details["can_undo"] is not append_reminder
    item_path = "/api/v1/personal-tasks/" + task["id"]
    web_task = (await client.get(item_path)).json()
    assert web_task["version"] == 2 and len(web_task["reminders"]) == int(append_reminder)
    assert web_task["planning"]["event_time"]["value"] == at("15:30")
    quote = reopened.turn("把刚才改期撤销")
    await reopened.call("tasks.update", {"task_id": task["id"], "expected_version": 2,
            "source_quote": quote, "undo_of": receipt_id, "patch": {"planning": task["planning"]}},
            error="version_conflict" if append_reminder else None)
    assert (await tasks.get_detail(task["id"]))[0].version == (2 if append_reminder else 3)
    after = (await client.get(item_path)).json()
    assert after["planning"]["event_time"]["value"] == at("15:30" if append_reminder else "10:00")


@pytest.mark.asyncio
async def test_g32_reselect_keeps_original_agreement_reminder_and_allocated_target(chat):
    await chat.create("组会", "14:30", "15:30")
    quote = chat.turn("明天15点安排面试一小时，提前30分钟提醒，还要跟进结果")
    original = chat.context.agentrun_id
    created = await chat.call("tasks.create", {"title": "面试", "source_quote": quote,
        "planning": plan("15:00", "16:00", event=True),
        "followup": {"agreement": "跟进结果", "source_quote": "跟进结果"},
        "reminders": [{"kind": "before_event", "offset_minutes": 30}]}, error="calendar_conflict")
    first = created["calendar_review"]
    await chat.show(first)
    quote = chat.turn("面试改到明天14:00")
    move = {"title": "面试", "source_quote": quote, "planning": plan("14:00", "15:00", event=True),
            "review_id": first["request_id"], "review_version": first["version"]}
    await chat.call("tasks.create", {**move, "reminders": []}, error="forbidden")
    again = await chat.call("tasks.create", move, error="calendar_conflict")
    card = again["calendar_review"]
    assert card["version"] > first["version"]
    await chat.show(card)
    chat.turn("保留重叠")
    result = await chat.call("calendar.resolve", decision(card))
    assert result["data"]["detail"]["arrangement"]["source"]["run_id"] == original
    assert result["task_refs"][0]["id"] == first["changes"][0]["task_id"]
    assert len(result["reminder_refs"]) == 1
    assert "calendar_guards" not in result and "web_task" not in result


@pytest.mark.asyncio
async def test_g26_read_only_input_never_authorizes_feedback_or_unasked_followup(chat):
    quote = chat.turn("帮我安排明天10点到11点的材料")
    payload = {"title": "材料", "planning": plan("10:00", "11:00"), "source_quote": quote}
    await chat.call("tasks.create", {**payload, "followup": {"agreement": "每天跟进", "source_quote": "材料"}},
                    error="forbidden")
    await chat.call("tasks.create", {**payload, "reminders": [{"kind": "daily", "local_time": "09:00"}]},
                    error="forbidden")
    assert not await chat.tasks.list(None)
    payload["source_quote"] = chat.turn(quote + "，跟进完成进度")
    task = await chat.call("tasks.create", {**payload,
        "followup": {"agreement": "跟进完成进度", "source_quote": "跟进完成进度"}})
    task_id = task["task_refs"][0]["id"]
    args = {"task_id": task_id, "expected_task_version": 1,
            "expected_followup_version": task["data"]["detail"]["arrangement"]["version"], "report": "updated",
            "scheduled_time": {"kind": "datetime", "value": at("15:00")}, "update_fields": ["scheduled_time"]}
    quote = chat.turn("只查材料如果改到三点是否有冲突？")
    await chat.call("followups.feedback", {**args, "source_quote": "材料如果改到三点"}, error="needs_confirmation")
    quote = chat.turn("材料改到四点")
    await chat.call("followups.feedback", {**args, "source_quote": quote}, error="invalid_time")
    assert (await chat.tasks.get_detail(task_id))[0].version == 1


@pytest.mark.asyncio
async def test_g26_matching_title_must_identify_exactly_one_pending_change(chat):
    await chat.create("讨论", "14:00", "16:00")
    proposals = []
    for start, end in (("14:00", "15:00"), ("15:00", "16:00")):
        quote = chat.turn(f"安排明天{start}到{end}的面试")
        result = await chat.call("tasks.create", {"title": "面试", "source_quote": quote,
            "planning": plan(start, end, event=True)}, error="calendar_conflict")
        proposals.append(result["calendar_review"])
        await chat.show(proposals[-1])
    chat.turn("面试保留重叠")
    await chat.call("calendar.resolve", decision(proposals[0]), error="forbidden")
    chat.turn("明天14:00的面试保留重叠")
    await chat.call("calendar.resolve", decision(proposals[1]), error="forbidden")
    saved = await chat.call("calendar.resolve", decision(proposals[0]))
    assert saved["task_refs"][0]["id"] == proposals[0]["changes"][0]["task_id"]
    chat.turn("不要放弃面试")
    await chat.call("calendar.resolve", decision(proposals[1], "abandon"), error="forbidden")
    assert len(await chat.tasks.list(None)) == 2


@pytest.mark.asyncio
async def test_g09_reselecting_only_the_start_retains_original_duration(chat):
    await chat.create("会议", "14:30", "15:30")
    quote = chat.turn("明天15点安排面试一小时")
    proposal = await chat.call("tasks.create", {"title": "面试", "source_quote": quote,
        "planning": plan("15:00", "16:00", event=True)}, error="calendar_conflict")
    card = proposal["calendar_review"]
    await chat.show(card)
    quote = chat.turn("面试改到明天16:00")
    await chat.call("tasks.create", {"title": "面试", "source_quote": quote,
        "planning": plan("16:00", "18:00", event=True), "review_id": card["request_id"],
        "review_version": card["version"]}, error="invalid_time")
    assert len(await chat.tasks.list(None)) == 1
    result = await chat.call("tasks.create", {"title": "面试", "source_quote": quote,
        "planning": {"kind": "event", "event_time": {"kind": "datetime", "value": at("16:00")}},
        "review_id": card["request_id"], "review_version": card["version"]})
    assert result["calendar_receipt"]["changes"][0]["after"]["end"] == at("17:00")


@pytest.mark.asyncio
async def test_g29_assistant_cannot_reopen_a_cancelled_task(chat):
    current = (await chat.create("报告", "10:00", "11:00"))["task_refs"][0]
    chat.turn("取消报告")
    await chat.call("tasks.status", {"task_id": current["id"], "expected_version": 1, "status": "cancelled"})
    context = chat.begin("重新打开报告")
    result = await chat.executor.execute_for_runtime("builtin.assistant.tasks.status",
        {"task_id": current["id"], "expected_version": 2, "status": "pending", "source_quote": chat.text},
        context, approved=True)
    assert result.is_error and "status" in result.output
    saved = (await chat.tasks.get_detail(current["id"]))[0]
    assert saved.status.value == "cancelled" and saved.version == 2


@pytest.mark.asyncio
async def test_g20_feedback_cannot_end_an_item_without_instruction_and_status_permission(chat):
    quote = chat.turn("帮我安排明天10点到11点的材料，跟进完成进度")
    created = await chat.call("tasks.create", {"title": "材料", "source_quote": quote,
        "planning": plan("10:00", "11:00"), "followup": {"agreement": "跟进完成进度", "source_quote": "跟进完成进度"}})
    task_id = created["task_refs"][0]["id"]
    args = {"task_id": task_id, "expected_task_version": 1, "expected_followup_version": 1,
            "report": "completed", "scheduled_time": None, "update_fields": ["scheduled_time"]}
    quote = chat.turn("清空材料的执行时间")
    await chat.call("followups.feedback", {**args, "source_quote": quote}, error="forbidden")
    quote = chat.turn("材料已完成，清空执行时间")
    chat.context.available_tool_names = tuple(n for n in chat.context.available_tool_names if not n.endswith("tasks.status"))
    await chat.call("followups.feedback", {**args, "source_quote": quote}, error="forbidden")
    assert (await chat.tasks.get_detail(task_id))[0].version == 1
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
    chat.turn(quote)
    saved = await chat.call("followups.feedback", {**args, "source_quote": quote})
    assert saved["task_refs"][0]["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"title": "另一个任务"}, {"description": "新增说明"}, {"deadline": "2032-04-07"}])
async def test_g20_specified_move_does_not_authorize_other_fields(chat, extra):
    task_id = (await chat.create("复习", "10:00", "11:00"))["task_refs"][0]["id"]
    quote = chat.turn("把复习改到明天14点")
    await chat.call("tasks.update", {"task_id": task_id, "expected_version": 1, "source_quote": quote,
                    "patch": {"planning": plan("14:00", "15:00"), **extra}}, error="forbidden")
    assert (await chat.tasks.get_detail(task_id))[0].version == 1


@pytest.mark.asyncio
async def test_g09_empty_constraints_cannot_clear_a_previously_approved_limit(chat):
    await chat.create("会议", "14:30", "15:30")
    quote = chat.turn("明天15点安排面试一小时，16点前结束")
    item = await chat.call("tasks.create", {"title": "面试", "source_quote": quote,
        "planning": plan("15:00", "16:00", event=True), "constraints": {"until": at("16:00")}},
        error="calendar_conflict")
    card = item["calendar_review"]
    await chat.show(card)
    link = {"review_id": card["request_id"], "review_version": card["version"]}
    quote = chat.turn("把面试改到明天16点")
    await chat.call("tasks.create", {"title": "面试", "source_quote": quote, "constraints": {},
        "planning": plan("16:00", "17:00", event=True), **link}, error="invalid_time")
    assert len(await chat.tasks.list(None)) == 1
    quote = chat.turn("把面试改到明天13点")
    await chat.call("tasks.create", {"title": "面试", "source_quote": quote,
        "planning": plan("13:00", "14:00", event=True), **link})
    assert len(await chat.tasks.list(None)) == 2


@pytest.mark.asyncio
async def test_g05_preference_queries_and_local_changes_cannot_replace_the_week(chat):
    blocked = {"weekday": 1, "start": "19:00", "end": "22:00", "mode": "block"}
    chat.turn("查一下每周可排时间")
    initial = (await chat.call("calendar.preferences.get", {}))["data"]
    save = {"timezone": initial["timezone"], "expected_version": initial["version"], "windows": [blocked]}
    quote = chat.turn("把每周一19点到22点设为禁排时间")
    saved = (await chat.call("calendar.preferences.set", {**save, "source_quote": quote}))["data"]
    assert saved["windows"] == [blocked]
    reset = {**save, "expected_version": saved["version"], "windows": []}
    for text in ("请查一下我每周的可排时间", "不打算清空长期可排时间", "能不能恢复每周默认可排时间",
                 "记住每周一19点到22点禁排", "这次清空我的可排时间", "查看清空每周可排时间的办法"):
        quote = chat.turn(text)
        await chat.call("calendar.preferences.set", {**reset, "source_quote": quote}, error="forbidden")
    quote = chat.turn("请查一下我每周的可排时间")
    await chat.call("calendar.preferences.set", {**reset, "windows": [{**blocked, "mode": "allow"}],
                    "source_quote": quote}, error="forbidden")
    assert (await chat.call("calendar.preferences.get", {}))["data"] == saved
    quote = chat.turn("请清空我的每周可排时间，恢复默认")
    cleared = (await chat.call("calendar.preferences.set", {**reset, "source_quote": quote}))["data"]
    assert cleared["windows"] == [] and cleared["version"] == saved["version"] + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,choice", [("保留所列重叠及风险", "accept_overlap"),
                                             ("接受所列时间风险", "accept_risk"),
                                             ("放弃本次请求", "abandon")])
async def test_g26_the_exact_decision_labels_on_the_card_are_actionable(chat, answer, choice):
    if choice == "accept_risk":
        quote = chat.turn("安排明天14点的面试")
        await chat.call("tasks.create", {"title": "面试", "source_quote": quote,
                                       "planning": plan("14:00", event=True)})
        error = "calendar_uncertain"
    else:
        await chat.create("会议", "14:00", "15:00")
        error = "calendar_conflict"
    quote = chat.turn("安排健身明天14:00到15:00")
    pending = await chat.call("tasks.create", {"title": "健身", "source_quote": quote,
                              "planning": plan("14:00", "15:00")}, error=error)
    card = pending["calendar_review"]
    await chat.show(card)
    chat.turn(answer)
    await chat.call("calendar.resolve", decision(card, choice))
    assert len(await chat.tasks.list(None)) == (1 if choice == "abandon" else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["unknown", "duplicate", "existing", "stale", "new_duplicate"])
async def test_g02_freebusy_choice_binds_unique_original_id_and_version(chat, scenario):
    originals = []
    if scenario != "unknown":
        for _ in range(2 if scenario == "duplicate" else 1):
            chat.turn("记下健身")
            originals.append((await chat.call("tasks.create", {"title": "健身"}))["task_refs"][0]["id"])
    chat.turn("看看明天16点到18点有没有一个半小时" + ("" if scenario == "unknown" else "健身"))
    query = {"from": at("16:00"), "until": at("18:00"), "duration_minutes": 90}
    if scenario != "unknown":
        query["subject"] = "健身"
    found = await chat.call("calendar.freebusy", query)
    if scenario in ("unknown", "duplicate"):
        assert found["calendar_suggestion"] is None
        if scenario == "duplicate":
            assert "同名" in " ".join(found["data"]["reasons"])
    else:
        await chat.show(found["calendar_suggestion"])
    service = PersonalTaskService(chat.tasks, timezone=ZoneInfo("UTC"), clock=lambda: chat.now)
    if scenario == "stale":
        await service.update(originals[0], title="健身", expected_version=1, description="另一个地点", deadline=None)
    if scenario == "new_duplicate":
        originals.append((await service.create(title="健身")).task.id)
    quote = chat.turn("那就四点去")
    await chat.call("tasks.create", {"title": "健身", "planning": plan("16:00", "17:30"), "source_quote": quote},
                    error="needs_confirmation")
    if originals:
        move = {"task_id": originals[-1], "expected_version": 2 if scenario == "stale" else 1, "source_quote": quote,
                "patch": {"planning": plan("16:00", "17:30")}}
        await chat.call("tasks.update", move, error=None if scenario == "existing" else "needs_confirmation")
    rows = await chat.tasks.list(None)
    assert {r.id for r in rows} == set(originals)
    assert [r.id for r in rows if r.planning.start] == (originals if scenario == "existing" else [])


@pytest.mark.asyncio
async def test_g02_g19_same_name_reschedule_needs_the_original_time_not_just_a_model_id(chat):
    early = (await chat.create("面试", "09:00", "10:00", event=True))["task_refs"][0]
    late = (await chat.create("面试", "11:00", "12:00", event=True))["task_refs"][0]
    change = {"task_id": late["id"], "expected_version": 1, "patch": {"planning": plan("14:00", event=True)}}
    for text in ("面试改到明天14点", "把明天9点的面试改到14点"):
        await chat.call("tasks.update", {**change, "source_quote": chat.turn(text)}, error="needs_confirmation")
    quote = chat.turn("把明天11点的面试改到14点")
    await chat.call("tasks.update", {**change, "source_quote": quote})
    assert (await chat.tasks.get_detail(early["id"]))[0].version == 1
    assert (await chat.tasks.get_detail(late["id"]))[0].version == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("text,start,end", [
    ("明天18点后安排健身一小时", "10:00", "11:00"),
    ("明天下午六点以后安排健身一小时", "16:00", "17:00"),
    ("明天18:00之前安排健身一小时", "17:30", "18:30"),
    ("安排明天健身一小时，最晚18点结束", "18:00", "19:00"),
    ("明天16点到18点之间安排健身一小时", "15:30", "16:30"),
    ("明天16点到18点之间安排健身一小时", "17:30", "18:30"),
])
async def test_g06_time_limits_in_the_actual_message_cannot_be_omitted(chat, text, start, end):
    await chat.call("tasks.create", {"title": "健身", "source_quote": chat.turn(text),
                                    "planning": plan(start, end)}, error="invalid_time")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
async def test_g06_first_allocation_after_a_spoken_limit_can_still_be_autonomous(chat):
    quote = chat.turn("明天18点后安排健身一小时")
    result = await chat.call("tasks.create", {"title": "健身", "source_quote": quote, "planning": {"kind": "task"},
                                              "constraints": {"duration_minutes": 60}})
    assert result["task_refs"][0]["planning"]["scheduled_time"]["value"] == at("18:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["把面试改到明天18点前", "把面试改到明天13点以后",
                                  "把面试改到明天13点到18点之间", "把原来10点的面试改到明天下午"])
async def test_g31_a_bound_or_old_clock_does_not_authorize_direct_rescheduling(chat, text):
    original = (await chat.create("面试", "10:00", "11:00", event=True))["task_refs"][0]
    result = await chat.call("tasks.update", {"task_id": original["id"], "expected_version": 1,
        "source_quote": chat.turn(text), "patch": {"planning": plan("14:00", "15:00", event=True)}})
    card = result["calendar_review"]
    assert card and card["decisions"] == ["accept_change", "abandon"]
    assert (await chat.tasks.get_detail(original["id"]))[0].version == 1
    await chat.show(card)
    chat.turn("接受这版变更")
    await chat.call("calendar.resolve", decision(card, "accept_change"))
    assert (await chat.tasks.get_detail(original["id"]))[0].version == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["我没让你安排面试", "目前不打算安排面试", "怎么安排面试比较好",
                                  "我不准备安排面试", "小王明天下午三点有面试", "我没说过要安排面试"])
async def test_g26_negative_question_and_third_party_event_cannot_authorize_creation(chat, text):
    await chat.call("tasks.create", {"title": "面试", "source_quote": chat.turn(text),
                                    "planning": plan("15:00", event=True)}, error="needs_confirmation")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,end", [("我明天下午三点有面试", None), ("明天15:00到16:00我有一场面试", "16:00")])
async def test_g06_definite_first_person_event_uses_only_stated_times(chat, text, end):
    quote = chat.turn(text)
    args = {"title": "面试", "source_quote": quote}
    if end is None:
        await chat.call("tasks.create", {**args, "planning": plan("15:00", "16:00", event=True)},
                        error="needs_confirmation")
    result = await chat.call("tasks.create", {**args, "planning": plan("15:00", end, event=True)})
    event = result["task_refs"][0]["planning"]
    assert event["event_time"]["value"] == at("15:00")
    assert (event["end_time"]["value"] if event["end_time"] else None) == (at(end) if end else None)


@pytest.mark.asyncio
async def test_g19_undo_requires_an_affirmative_target_and_matching_recent_receipt(chat):
    first = await chat.create("面试", "09:00", "10:00", event=True)
    second = await chat.create("组会", "11:00", "12:00", event=True)
    task_id = first["task_refs"][0]["id"]
    args = {"task_id": task_id, "status": "cancelled", "expected_version": 1, "undo_of": first["receipt_id"]}
    for text in ("不要撤销刚才的面试", "为什么要撤销面试", "撤销刚才的组会", "把刚安排的撤掉",
                 "能撤销吗", "撤销面试改期", "撤销刚才面试", "我想知道撤销面试有什么影响"):
        await chat.call("tasks.status", {**args, "source_quote": chat.turn(text)}, error="forbidden")
    assert (await chat.tasks.get_detail(task_id))[0].version == 1
    assert (await chat.tasks.get_detail(second["task_refs"][0]["id"]))[0].version == 1
    result = await chat.call("tasks.status", {**args, "source_quote": chat.turn("撤销面试的安排")})
    assert result["task_refs"][0]["status"] == "cancelled"
    assert (await chat.tasks.get_detail(second["task_refs"][0]["id"]))[0].version == 1


@pytest.mark.asyncio
async def test_g19_undo_checks_if_the_previous_slot_has_been_taken(chat):
    original = (await chat.create("面试", "09:00", "10:00", event=True))["task_refs"][0]
    moved = await chat.call("tasks.update", {"task_id": original["id"], "expected_version": 1,
        "patch": {"planning": plan("11:00", event=True)}, "source_quote": chat.turn("面试改到明天11点")})
    taken = (await chat.create("组会", "09:00", "10:00"))["task_refs"][0]
    result = await chat.call("tasks.update", {"task_id": original["id"], "expected_version": 2,
        "source_quote": chat.turn("撤销面试改期"), "undo_of": moved["receipt_id"],
        "patch": {"planning": original["planning"]}}, error="calendar_conflict")
    assert result["calendar_review"]["conflicts"][0]["task_id"] == taken["id"]
    assert (await chat.tasks.get_detail(original["id"]))[0].version == 2
    assert (await chat.tasks.get_detail(taken["id"]))[0].version == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status,words", [("completed", "材料已完成"), ("cancelled", "取消材料")])
async def test_g20_empty_feedback_mask_still_requires_the_exact_status_and_permission(chat, status, words):
    quote = chat.turn("帮我安排明天10点到11点的材料，跟进完成进度")
    created = await chat.call("tasks.create", {"title": "材料", "source_quote": quote,
        "planning": plan("10:00", "11:00"), "followup": {"agreement": "跟进完成进度", "source_quote": "跟进完成进度"}})
    task_id = created["task_refs"][0]["id"]
    feedback = {"task_id": task_id, "expected_task_version": 1, "expected_followup_version": 1,
                "report": status, "update_fields": []}
    chat.turn(words)
    chat.context.available_tool_names = tuple(n for n in chat.context.available_tool_names if not n.endswith("tasks.status"))
    await chat.call("followups.feedback", {**feedback, "source_quote": words}, error="forbidden")
    quote = chat.turn("今天只看材料的状态")
    await chat.call("followups.feedback", {**feedback, "source_quote": quote}, error="needs_confirmation")
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
    assert (await chat.tasks.get_detail(task_id))[0].version == 1
    result = await chat.call("followups.feedback", {**feedback, "source_quote": chat.turn(words)})
    assert result["task_refs"][0]["status"] == status


@pytest.mark.asyncio
async def test_g20_bare_status_needs_user_authority_for_the_scheduled_item(chat):
    quote = chat.turn("安排明天10点到11点的组会，提前半小时提醒，并跟进会议结果")
    created = await chat.call("tasks.create", {"title": "组会", "source_quote": quote,
        "planning": plan("10:00", "11:00", event=True), "reminders": [{"kind": "before_event", "offset_minutes": 30}],
        "followup": {"agreement": "跟进会议结果", "source_quote": "跟进会议结果"}})
    task_id = created["task_refs"][0]["id"]
    status = {"task_id": task_id, "expected_version": 1, "status": "cancelled"}
    for text in ("把面试改到明天10点", "不要取消组会", "组会不取消", "取消面试", "请查一下组会取消了吗"):
        chat.turn(text)
        await chat.call("tasks.status", status, error="needs_confirmation")
    chat.turn("取消组会")
    chat.context.scope = None
    await chat.call("tasks.status", status, error="forbidden")
    task, reminders = await chat.tasks.get_detail(task_id)
    assert task.version == 1 and reminders[0].status == "active"
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT status FROM attentions WHERE task_id=?", (task_id,)).fetchone()[0] != "stopped"
    chat.turn("取消组会")
    done = await chat.call("tasks.status", status)
    assert done["task_refs"][0]["status"] == "cancelled"
    assert (await chat.tasks.get_detail(task_id))[1][0].status == "cancelled"


@pytest.mark.asyncio
async def test_g20_end_only_the_occurrence_named_in_the_request(chat):
    task_id = (await chat.create("组会", "10:00", "11:00"))["task_refs"][0]["id"]
    args = {"task_id": task_id, "expected_version": 1, "status": "cancelled"}
    for words in ("取消后天10点的组会", "取消明天11点的组会"):
        chat.turn(words)
        await chat.call("tasks.status", args, error="forbidden")
    assert (await chat.tasks.get_detail(task_id))[0].version == 1
    chat.turn("请把明天10点的组会取消了")
    result = await chat.call("tasks.status", args)
    assert result["task_refs"][0]["status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("words,status", [("请取消面试，组会照常", "cancelled"), ("面试已完成，组会照常", "completed")])
async def test_g20_terminal_action_must_belong_to_the_named_target_clause(chat, words, status):
    task_id = (await chat.create("组会", "10:00", "11:00"))["task_refs"][0]["id"]
    chat.turn(words)
    await chat.call("tasks.status", {"task_id": task_id, "expected_version": 1, "status": status}, error="forbidden")
    assert (await chat.tasks.get_detail(task_id))[0].version == 1


@pytest.mark.asyncio
async def test_g18_deadline_only_feedback_retains_update_permission_without_moving_time(chat):
    quote = chat.turn("帮我安排明天10点到11点的材料，跟进完成进度")
    saved = await chat.call("tasks.create", {"title": "材料", "source_quote": quote,
        "planning": plan("10:00", "11:00"), "followup": {"agreement": "跟进完成进度", "source_quote": "跟进完成进度"}})
    task_id = saved["task_refs"][0]["id"]
    feedback = {"task_id": task_id, "expected_task_version": 1, "expected_followup_version": 1,
        "report": "updated", "update_fields": ["deadline"], "deadline": {"kind": "date", "value": "2032-04-10"},
        "scheduled_time": None, "source_quote": "材料截止改到4月10日"}
    chat.turn(feedback["source_quote"])
    chat.context.available_tool_names = tuple(n for n in chat.context.available_tool_names if not n.endswith("tasks.update"))
    await chat.call("followups.feedback", feedback, error="forbidden")
    chat.turn(feedback["source_quote"])
    chat.context.scope = None
    await chat.call("followups.feedback", feedback, error="forbidden")
    before = (await chat.tasks.get_detail(task_id))[0]
    assert before.version == 1
    chat.turn(feedback["source_quote"])
    await chat.call("followups.feedback", feedback)
    after = (await chat.tasks.get_detail(task_id))[0]
    assert after.deadline.value.isoformat() == "2032-04-10"
    assert after.planning == before.planning


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["preview", "direct"])
async def test_g30_new_request_cannot_reuse_an_unresolved_report(chat, mode):
    item = (await chat.create("面试", "10:00", "11:00", event=True))["task_refs"][0]
    await chat.create("组会", "13:00", "15:00")
    args = {"task_id": item["id"], "expected_version": 1}
    result = await chat.call("tasks.update", {**args, "change_origin": "reported",
        "source_quote": chat.turn("对方把面试改到明天14点到16点"),
        "patch": {"planning": plan("14:00", "16:00", event=True)}}, error="calendar_conflict")
    report = result["calendar_review"]
    await chat.show(report)
    quote = chat.turn("先看看面试改到明天17点的方案" if mode == "preview" else "面试改到明天14点半")
    await chat.call("tasks.update", {**args, "mode": mode, "source_quote": quote,
        "review_id": report["request_id"], "review_version": report["version"],
        "patch": {"planning": plan("17:00" if mode == "preview" else "14:30", event=True)}},
        error="request_conflict")
    check = await chat.call("calendar.freebusy", {"from": at("15:00"), "until": at("16:00"),
                                                  "duration_minutes": 30})
    assert not check["data"]["free"] and not check["data"]["candidates"]
    assert (await chat.tasks.get_detail(item["id"]))[0].version == 1
    chat.turn("放弃本次请求")
    await chat.call("calendar.resolve", decision(report, "abandon"))
    after = await chat.call("calendar.freebusy", {"from": at("15:00"), "until": at("16:00")})
    assert len(after["data"]["free"]) == 1


@pytest.mark.asyncio
async def test_g07_feedback_tool_rejects_gap_before_utc_normalization(chat):
    quote = chat.turn("帮我安排明天10点到11点的材料，跟进进度")
    task = await chat.call("tasks.create", {"title": "材料", "planning": plan("10:00", "11:00"),
        "source_quote": quote, "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
    task_id = task["task_refs"][0]["id"]
    chat.service._timezone = chat.service.calendar.zone = ZoneInfo("America/New_York")
    # 归一化后会落到 03:30，即使同本轮给出的时刻一致也不能认可不存在的当地输入。
    request = {"task_id": task_id, "expected_task_version": 1, "expected_followup_version": 1,
        "report": "updated", "source_quote": chat.turn("材料改到三点半"), "update_fields": ["scheduled_time"],
        "scheduled_time": {"kind": "datetime", "value": "2033-03-13T02:30:00-05:00"}}
    error = await chat.call("followups.feedback", request, error="invalid_arguments")
    assert "偏移" in error["error"]["message"]
    assert (await chat.tasks.get_detail(task_id))[0].version == 1
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_g32_naive_first_checkpoint_is_an_input_error_without_any_write(chat):
    quote = chat.turn("安排明天10点到11点的材料，今天13点跟进进度")
    args = {"title": "材料", "planning": plan("10:00", "11:00"), "source_quote": quote,
        "followup": {"agreement": "跟进进度", "source_quote": "今天13点跟进进度",
                     "first_checkpoint": {"kind": "user_time", "at": "2032-04-05T13:00:00",
                                          "purpose": "问进度", "explicit_time": True}}}
    invalid = await chat.call("tasks.create", args, error="invalid_arguments")
    assert "first_checkpoint.at" in invalid["error"]["message"]
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("again", [False, True])
async def test_g28_feedback_reselection_changes_only_the_time_and_keeps_original_facts(chat, again):
    await chat.create("组会", "14:30", "15:30")
    quote = chat.turn("帮我安排明天10点到11点的材料，跟进进度，提前半小时提醒")
    task = await chat.call("tasks.create", {"title": "材料", "planning": plan("10:00", "11:00"),
        "source_quote": quote, "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"},
        "reminders": [{"kind": "before_scheduled", "offset_minutes": 30}]})
    task_id = task["task_refs"][0]["id"]
    facts = chat.turn("材料交了一半，改到三点，明早再问")
    original = chat.context.agentrun_id
    base = {"task_id": task_id, "expected_task_version": 1, "expected_followup_version": 1, "report": "updated"}
    pending = await chat.call("followups.feedback", {**base, "source_quote": facts,
        "scheduled_time": {"kind": "datetime", "value": at("15:00")}, "summary": "交了一半",
        "next_contact": {"at": at("09:00"), "purpose": "问进度"},
        "update_fields": ["summary", "scheduled_time", "next_contact"]}, error="calendar_conflict")
    card = pending["calendar_review"]
    await chat.show(card)
    alternative = "14:00" if again else "16:00"
    later = chat.turn(f"材料改到{alternative}")
    args = {**base, "source_quote": later, "scheduled_time": {"kind": "datetime", "value": at(alternative)},
        "update_fields": ["scheduled_time"], "request_id": card["request_id"],
        "expected_request_version": card["version"]}
    await chat.call("followups.feedback", {**args, "summary": "全部完成",
        "update_fields": ["scheduled_time", "summary"]}, error="forbidden")
    await chat.call("followups.feedback", {**args, "next_contact": None,
        "update_fields": ["scheduled_time", "next_contact"]}, error="forbidden")
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
    changed = await chat.call("followups.feedback", args, error="calendar_conflict" if again else None)
    if again:
        current = changed["calendar_review"]
        assert current["version"] > card["version"] and any(facts in s for s in current["impacts"])
        await chat.show(current)
        chat.turn("保留重叠")
        changed = await chat.call("calendar.resolve", decision(current))
        assert await chat.call("calendar.resolve", decision(current), replay=True) == changed
    else:
        assert await chat.call("followups.feedback", args, replay=True) == changed
    detail = changed["data"]["detail"]
    assert detail["progress"]["source"]["run_id"] == original
    assert detail["progress"]["quote"] == facts and detail["progress"]["summary"] == "交了一半"
    assert any(n["purpose"] == "问进度" for n in detail["arrangement"]["checkpoints"])
    assert changed["changes"][0]["action"] == "rescheduled" and changed["changes"][0]["version"] == 2
    assert changed["calendar_receipt"]["changes"][0]["after"]["start"] == at(alternative)
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM attention_inputs WHERE input_message_id=?",
                          (detail["progress"]["source"]["input_message_id"],)).fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("words,status", [
    ("撤销组会改期", "cancelled"), ("请取消组会的提醒", "cancelled"), ("把组会的跟进取消", "cancelled"),
    ("取消组会的安排时间", "cancelled"), ("跟进组会的完成进度", "completed"), ("安排在组会结束前提醒我", "completed"),
])
async def test_g19_g20_a_reference_to_a_task_is_not_authority_to_end_it(chat, words, status):
    quote = chat.turn("安排明天10点到11点的组会，提前半小时提醒，跟进进展")
    created = await chat.call("tasks.create", {"title": "组会", "source_quote": quote,
        "planning": plan("10:00", "11:00", event=True), "reminders": [{"kind": "before_event", "offset_minutes": 30}],
        "followup": {"agreement": "跟进进展", "source_quote": "跟进进展"}})
    task_id = created["task_refs"][0]["id"]
    chat.turn(words)
    await chat.call("tasks.status", {"task_id": task_id, "expected_version": 1, "status": status}, error="forbidden")
    task, reminders = await chat.tasks.get_detail(task_id)
    assert task.version == 1 and reminders[0].status == "active"
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT status FROM attentions WHERE task_id=?", (task_id,)).fetchone()[0] != "stopped"


@pytest.mark.asyncio
async def test_g05_weekly_updates_require_explicit_scope_and_preserve_other_days(chat):
    chat.turn("我的每周可排时间")
    initial = (await chat.call("calendar.preferences.get", {}))["data"]
    monday = {"weekday": 1, "start": "19:00", "end": "22:00", "mode": "block"}
    tuesday = {**monday, "weekday": 2}
    save = {"timezone": initial["timezone"], "expected_version": initial["version"], "windows": [monday]}
    saved = (await chat.call("calendar.preferences.set", {
        **save, "source_quote": chat.turn("把每周一19点到22点设为禁排时间")}))["data"]
    request = {**save, "expected_version": saved["version"]}
    addition = "新增每周二19点到22点，设为禁排时间"
    for phrase, changes in [
        ("我没有要求清空每周可排时间", []), ("清空每周二的禁排时间", []),
        ("想知道怎么清空每周可排时间", []), ("这次把每周一19点到22点改为可排时间", []),
        (addition, [tuesday]), (addition, [monday, {**tuesday, "mode": "allow"}]),
        (addition, [monday, {**tuesday, "weekday": 3}]), (addition, [monday, {**tuesday, "start": "10:00"}]),
    ]:
        await chat.call("calendar.preferences.set", {**request, "source_quote": chat.turn(phrase),
                        "windows": changes}, error="forbidden")
        assert (await chat.call("calendar.preferences.get", {}))["data"] == saved
    update = {**request, "windows": [monday, tuesday], "source_quote": chat.turn(addition)}
    result = await chat.call("calendar.preferences.set", update)
    assert result["data"]["windows"] == [monday, tuesday]
    assert await chat.call("calendar.preferences.set", update, replay=True) == result
    await chat.call("calendar.preferences.set", {**update, "source_quote": chat.turn(addition)}, error="version_conflict")
    adjusted = {**tuesday, "start": "20:00"}
    result = await chat.call("calendar.preferences.set", {**request, "windows": [monday, adjusted],
        "expected_version": result["data"]["version"], "source_quote": chat.turn("把每周二禁排时间改为20点到22点")})
    assert result["data"]["windows"] == [monday, adjusted]
    for phrase, windows in [
        ("删除每周二19点到22点的禁排时间", [monday]),
        ("删除每周三19点到22点的禁排时间", [monday, adjusted, {**tuesday, "weekday": 3}]),
    ]:
        await chat.call("calendar.preferences.set", {**request, "expected_version": result["data"]["version"],
            "source_quote": chat.turn(phrase), "windows": windows}, error="forbidden")
        assert (await chat.call("calendar.preferences.get", {}))["data"] == result["data"]
    removed = await chat.call("calendar.preferences.set", {**request, "expected_version": result["data"]["version"],
        "source_quote": chat.turn("删除每周二20点到22点的禁排时间"), "windows": [monday]})
    assert removed["data"]["windows"] == [monday]


@pytest.mark.asyncio
async def test_g05_cross_midnight_weekly_change_requires_both_days(chat):
    chat.turn("每周可排时间")
    before = (await chat.call("calendar.preferences.get", {}))["data"]
    value = {"timezone": before["timezone"], "expected_version": before["version"],
             "source_quote": chat.turn("把每周日23点到1点设为禁排时间")}
    late = {"weekday": 7, "start": "23:00", "end": "24:00", "mode": "block"}
    early = {"weekday": 1, "start": "00:00", "end": "01:00", "mode": "block"}
    await chat.call("calendar.preferences.set", {**value, "windows": [late]}, error="forbidden")
    saved = await chat.call("calendar.preferences.set", {**value, "windows": [late, early]})
    assert saved["data"]["windows"] == [late, early]
    remove = {**value, "expected_version": saved["data"]["version"],
              "source_quote": chat.turn("删除每周日23点到1点的禁排时间")}
    await chat.call("calendar.preferences.set", {**remove, "windows": [early]}, error="forbidden")
    removed = await chat.call("calendar.preferences.set", {**remove, "windows": []})
    assert removed["data"]["windows"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["那就四点去健身", "选第一个", "就这个时间吧"])
async def test_g02_displayed_candidate_accepts_only_its_own_subject_or_an_unambiguous_reference(chat, answer):
    chat.turn("明天下午健身有90分钟吗")
    result = await chat.call("calendar.freebusy", {"from": at("16:00"), "until": at("18:00"),
        "duration_minutes": 90, "subject": "健身"})
    await chat.show(result["calendar_suggestion"])
    choice = chat.turn(answer)
    saved = await chat.call("tasks.create", {"title": "健身", "planning": plan("16:00", "17:30"),
                                              "source_quote": choice})
    assert saved["calendar_receipt"]["changes"][0]["after"] == {"start": at("16:00"), "end": at("17:30")}


@pytest.mark.asyncio
async def test_g02_g09_another_activity_cannot_take_a_displayed_conflict_alternative(chat):
    await chat.create("会议", "14:30", "15:30")
    quote = chat.turn("明天15点安排面试一小时")
    response = await chat.call("tasks.create", {"title": "面试", "source_quote": quote,
        "planning": plan("15:00", "16:00", event=True)}, error="calendar_conflict")
    card = response["calendar_review"]
    await chat.show(card)
    alternative = {"title": "面试", "planning": plan("15:30", "16:30", event=True),
        "review_id": card["request_id"], "review_version": card["version"]}
    await chat.call("tasks.create", {**alternative, "source_quote": chat.turn("那就三点半去吃饭")},
                    error="needs_confirmation")
    assert len(await chat.tasks.list(None)) == 1
    await chat.call("tasks.create", {**alternative, "source_quote": chat.turn("那就改到三点半")})
    assert len(await chat.tasks.list(None)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "查一下明天健身的安排", "帮我查询明天安排了哪些健身活动", "让我看下明天健身的安排",
    "我想知道明天健身的安排", "取消健身", "健身已经完成", "把健身改到明天10点",
])
async def test_g06_a_request_to_read_or_change_something_does_not_authorize_a_new_task(chat, text):
    quote = chat.turn(text)
    await chat.call("tasks.create", {"title": "健身", "planning": plan("10:00", "11:00"),
                    "source_quote": quote}, error="needs_confirmation")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,first", [
    ("明天，请在18点后安排健身一小时", "18:00"),
    ("明天下午安排健身一小时", "13:00"),
    ("明天晚上安排健身一小时，提前半小时提醒", "19:00"),
])
async def test_g06_an_introductory_date_and_part_of_day_both_constrain_allocation(chat, text, first):
    quote = chat.turn(text)
    base = {"title": "健身", "source_quote": quote, "constraints": {"duration_minutes": 60}}
    await chat.call("tasks.create", {**base, "planning": plan("10:00", "11:00")}, error="invalid_time")
    assert not await chat.tasks.list(None)
    if "提醒" in quote:
        base["reminders"] = [{"kind": "before_scheduled", "offset_minutes": 30}]
    saved = await chat.call("tasks.create", {**base, "planning": {"kind": "task"}})
    assert saved["task_refs"][0]["planning"]["scheduled_time"]["value"] == at(first)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["外部日历", "公司日历", "Google Calendar"])
async def test_g21_external_check_cannot_be_dropped_when_assigning_time(chat, source):
    quote = chat.turn(f"先核对{source}再安排明天10点健身一小时")
    base = {"title": "健身", "source_quote": quote, "planning": plan("10:00", "11:00")}
    for constraint in ({}, {"sources": ["local"]}):
        error = await chat.call("tasks.create", {**base, "constraints": constraint}, error="needs_confirmation")
        assert "外部" in error["error"]["message"]
    await chat.call("tasks.create", {**base, "constraints": {"sources": ["work"]}}, error="invalid_time")
    assert not await chat.tasks.list(None)
    local = chat.turn("那就按本地日历安排明天10点健身一小时")
    await chat.call("tasks.create", {**base, "source_quote": local})
    assert len(await chat.tasks.list(None)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["把10点的面试改期", "把周二10点的面试改期到周三", "给10点面试改期"])
async def test_g31_an_old_clock_before_the_move_is_not_the_selected_time(chat, words):
    original = (await chat.create("面试", "10:00", "11:00", event=True))["task_refs"][0]
    proposal = await chat.call("tasks.update", {"task_id": original["id"], "expected_version": 1,
        "patch": {"planning": plan("10:00", "11:00", day=7, event=True)}, "source_quote": chat.turn(words)})
    assert proposal["calendar_review"]["decisions"] == ["accept_change", "abandon"]
    assert (await chat.tasks.get_detail(original["id"]))[0].version == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["reminder", "followup", "both"])
async def test_g32_declined_addons_are_not_authorized_by_words_in_the_negative_clause(chat, action):
    quote = chat.turn("安排明天10点到11点的面试，不提醒也不跟进")
    base = {"title": "面试", "source_quote": quote, "planning": plan("10:00", "11:00", event=True)}
    args = dict(base)
    if action != "followup":
        args["reminders"] = [{"kind": "before_event", "offset_minutes": 30}]
    if action != "reminder":
        args["followup"] = {"agreement": "跟进", "source_quote": "跟进"}
    await chat.call("tasks.create", args, error="forbidden")
    assert not await chat.tasks.list(None)
    result = await chat.call("tasks.create", base)
    assert not result["reminder_refs"] and result["data"] is None
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM attentions").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["提醒", "跟进时间", "截止时间"])
async def test_g20_only_changing_a_related_time_must_not_move_the_meeting(chat, field):
    item = (await chat.create("组会", "10:00", "11:00", event=True))["task_refs"][0]
    quote = chat.turn(f"把组会的{field}改到明天11点")
    args = {"task_id": item["id"], "expected_version": 1,
            "patch": {"planning": plan("11:00", "12:00", event=True)}}
    await chat.call("tasks.update", {**args, "source_quote": quote}, error="needs_confirmation")
    await chat.call("tasks.update", {**args, "source_quote": chat.turn("取消明天11点的组会")}, error="needs_confirmation")
    assert (await chat.tasks.get_detail(item["id"]))[0].version == 1
    moved = await chat.call("tasks.update", {**args, "source_quote": chat.turn("把组会改到明天11点")})
    assert moved["task_refs"][0]["version"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["把明天10点的面试改到11点", "把面试改到11点"])
async def test_g31_a_clock_only_move_cannot_pick_another_day_without_review(chat, text):
    item = (await chat.create("面试", "10:00", "11:00", event=True))["task_refs"][0]
    args = {"task_id": item["id"], "expected_version": 1, "source_quote": chat.turn(text),
            "patch": {"planning": plan("11:00", "12:00", day=7, event=True)}}
    proposal = await chat.call("tasks.update", args)
    assert proposal["calendar_review"]["decisions"] == ["accept_change", "abandon"]
    assert (await chat.tasks.get_detail(item["id"]))[0].version == 1
    await chat.show(proposal["calendar_review"])
    chat.turn("算了")
    await chat.call("calendar.resolve", decision(proposal["calendar_review"], "abandon"))
    moved = await chat.call("tasks.update", {**args, "source_quote": chat.turn("把面试改到后天11点")})
    assert moved["task_refs"][0]["planning"]["event_time"]["value"] == at("11:00", 7)


@pytest.mark.asyncio
async def test_g09_cancellation_cannot_be_reinterpreted_as_reselection(chat):
    await chat.create("会议", "14:30", "15:30")
    item = await chat.call("tasks.create", {"title": "面试", "source_quote": chat.turn("明天15点安排面试一小时"),
        "planning": plan("15:00", "16:00", event=True)}, error="calendar_conflict")
    card = item["calendar_review"]
    await chat.show(card)
    args = {"title": "面试", "review_id": card["request_id"], "review_version": card["version"],
            "planning": plan("16:00", "17:00", event=True)}
    for text in ("取消明天16点的面试", "把面试的提醒改到明天16点"):
        await chat.call("tasks.create", {**args, "source_quote": chat.turn(text)}, error="needs_confirmation")
        assert len(await chat.tasks.list(None)) == 1
    await chat.call("tasks.create", {**args, "source_quote": chat.turn("把面试改到明天16点")})
    assert len(await chat.tasks.list(None)) == 2


@pytest.mark.asyncio
async def test_g06_g09_spoken_deadline_survives_the_pending_request(chat):
    await chat.create("会议", "14:30", "15:30")
    item = await chat.call("tasks.create", {"title": "健身", "source_quote": chat.turn("周五前安排健身一小时"),
        "planning": plan("15:00", "16:00")}, error="calendar_conflict")
    card = item["calendar_review"]
    await chat.show(card)
    args = {"title": "健身", "review_id": card["request_id"], "review_version": card["version"], "constraints": {}}
    await chat.call("tasks.create", {**args, "source_quote": chat.turn("把健身改到16点"),
        "planning": plan("16:00", "17:00", day=10)}, error="invalid_time")
    assert len(await chat.tasks.list(None)) == 1
    await chat.call("tasks.create", {**args, "source_quote": chat.turn("把健身改到周四16点"),
        "planning": plan("16:00", "17:00", day=8)})
    assert len(await chat.tasks.list(None)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", ["before_reply", "before_commit"])
async def test_g02_displayed_slot_expired_before_save_cannot_be_backfilled(chat, delay):
    chat.now = chat.now.replace(hour=15, minute=49)
    chat.turn("今天16点到18点健身，有90分钟的空闲吗？")
    result = await chat.call("calendar.freebusy", {"from": at("16:00", 5), "until": at("18:00", 5),
        "duration_minutes": 90, "subject": "健身"})
    assert result["calendar_suggestion"]["alternatives"] == [{"start": at("16:00", 5), "end": at("17:30", 5)}]
    await chat.show(result["calendar_suggestion"])
    if delay == "before_reply":
        chat.now = chat.now.replace(hour=16, minute=9)
    quote = chat.turn("那就四点去")
    if delay == "before_commit":
        chat.now = chat.now.replace(hour=16, minute=0, second=0)
    args = {"title": "健身", "planning": plan("16:00", "17:30", day=5), "source_quote": quote}
    failed = await chat.call("tasks.create", args, error="invalid_time")
    assert await chat.call("tasks.create", args, error="invalid_time", replay=True) == failed
    assert not await chat.tasks.list(None) and not failed["receipt_id"]


@pytest.mark.asyncio
async def test_g21_transparent_event_requires_requested_calendar_coverage(chat):
    quote = chat.turn("先核对公司日历再安排明天14点到15点不占用时间的纪念日")
    args = {"title": "纪念日", "source_quote": quote, "planning": {**plan("14:00", "15:00", event=True), "busy": False}}
    failed = await chat.call("tasks.create", {**args, "constraints": {"sources": ["work"]}}, error="invalid_time")
    assert "外部" in failed["error"]["message"] and not await chat.tasks.list(None)
    args["source_quote"] = chat.turn("只按本地安排明天14点到15点不占用时间的纪念日")
    saved = await chat.call("tasks.create", args)
    assert not saved["task_refs"][0]["planning"]["busy"]


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["不可排", "不能排", "不允许安排"])
async def test_g05_negative_window_never_becomes_the_only_allowed_time(chat, word):
    quote = chat.turn(f"把每周一19点到22点设为{word}时间")
    current = (await chat.call("calendar.preferences.get", {}))["data"]
    args = {"timezone": current["timezone"], "expected_version": current["version"], "source_quote": quote}
    rule = {"weekday": 1, "start": "19:00", "end": "22:00", "mode": "block"}
    await chat.call("calendar.preferences.set", {**args, "windows": [{**rule, "mode": "allow"}]}, error="forbidden")
    assert (await chat.call("calendar.preferences.get", {}))["data"] == current
    saved = await chat.call("calendar.preferences.set", {**args, "windows": [rule]})
    assert saved["data"]["windows"] == [rule]


@pytest.mark.asyncio
async def test_g05_delete_last_window_by_its_actual_day_mode_and_hours(chat):
    quote = chat.turn("把每周一19点到22点设为禁排时间")
    current = (await chat.call("calendar.preferences.get", {}))["data"]
    rule = {"weekday": 1, "start": "19:00", "end": "22:00", "mode": "block"}
    first = (await chat.call("calendar.preferences.set", {"source_quote": quote, "timezone": current["timezone"],
        "expected_version": current["version"], "windows": [rule]}))["data"]
    remove = {"timezone": first["timezone"], "expected_version": first["version"], "windows": []}
    for phrase in ("删除每周一可排时间19点到22点", "删除每周一19点到21点的禁排时间", "删除每周二19点到22点的禁排时间"):
        await chat.call("calendar.preferences.set", {**remove, "source_quote": chat.turn(phrase)}, error="forbidden")
        assert (await chat.call("calendar.preferences.get", {}))["data"] == first
    saved = await chat.call("calendar.preferences.set", {**remove, "source_quote": chat.turn("删除每周一19点到22点的禁排时间")})
    assert saved["data"]["windows"] == [] and saved["data"]["version"] == first["version"] + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", ["clear", "postpone", "only_clear", "unasked_contact"])
async def test_g18_g20_feedback_cannot_relax_deadline_or_change_contact_by_rescheduling(chat, extra):
    quote = chat.turn("安排明天10点到11点的材料，15点截止，截止前半小时提醒，跟进进度")
    initial = await chat.call("tasks.create", {"title": "材料", "source_quote": quote,
        "planning": plan("10:00", "11:00"), "deadline": at("15:00"),
        "reminders": [{"kind": "before_deadline", "offset_minutes": 30}],
        "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
    task_id = initial["task_refs"][0]["id"]
    before = await chat.tasks.get_detail(task_id)
    args = {"task_id": task_id, "expected_task_version": 1, "expected_followup_version": 1,
            "report": "updated", "source_quote": chat.turn("材料改到明天16点"),
            "scheduled_time": {"kind": "datetime", "value": at("16:00")}, "update_fields": ["scheduled_time"]}
    if extra == "unasked_contact":
        args.update(source_quote=chat.turn("材料改到明天13点"), scheduled_time={"kind": "datetime", "value": at("13:00")},
                    next_contact={"at": at("18:00"), "purpose": "额外追问"}, update_fields=["scheduled_time", "next_contact"])
    else:
        args.update(deadline={"kind": "datetime", "value": at("19:00")} if extra == "postpone" else None,
                    update_fields=["deadline"] if extra == "only_clear" else ["scheduled_time", "deadline"])
    failure = await chat.call("followups.feedback", args, error="forbidden")
    assert not failure["receipt_id"] and await chat.tasks.get_detail(task_id) == before
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
        assert db.execute("SELECT version FROM attentions WHERE task_id=?", (task_id,)).fetchone()[0] == 1
    saved = await chat.call("followups.feedback", {**args, "source_quote": chat.turn("材料改到明天13点"),
        "scheduled_time": {"kind": "datetime", "value": at("13:00")}, "update_fields": ["scheduled_time"]})
    assert saved["receipt_id"] and not saved["changes"]
    after = await chat.tasks.get_detail(task_id)
    assert after[0].deadline == before[0].deadline and after[1] == before[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("mode", ["direct", "preview"])
async def test_g30_move_cannot_silently_remove_a_preparation_link(chat, closed, mode):
    exam = (await chat.create("考试", "14:00", "15:00", event=True))["task_refs"][0]
    linked = {**plan("10:00", "11:00"), "related_task_id": exam["id"]}
    item = (await chat.call("tasks.create", {"title": "复习", "planning": linked,
            "source_quote": chat.turn("请安排明天10点到11点的考试复习")}))["task_refs"][0]
    if closed:
        chat.turn("取消考试")
        await chat.call("tasks.status", {"task_id": exam["id"], "expected_version": 1, "status": "cancelled"})
    args = {"task_id": item["id"], "expected_version": 1,
            "patch": {"planning": {**plan("16:00", "17:00"), "related_task_id": None}}}
    await chat.call("tasks.update", {**args, "mode": mode, "source_quote": chat.turn("把复习改到明天16点")}, error="forbidden")
    current = (await chat.tasks.get_detail(item["id"]))[0]
    assert current.version == 1 and current.planning.related_task_id == exam["id"]
    assert not await chat.service.calendar.reviews("tool")
    saved = await chat.call("tasks.update", {**args, "source_quote": chat.turn("解除复习的关联，改到明天16点")})
    assert saved["task_refs"][0]["planning"]["related_task_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("text,actual", [
    ("记下明天的面试", {"kind": "event", "event_time": {"kind": "date", "value": "2032-04-06"}}),
    ("登记明天10点的面试", plan("10:00", event=True)),
])
async def test_g06_recorded_event_cannot_gain_an_invented_start_or_end(chat, text, actual):
    quote = chat.turn(text)
    args = {"title": "面试", "source_quote": quote}
    await chat.call("tasks.create", {**args, "planning": plan("10:00", "11:00", event=True)},
                    error="needs_confirmation")
    assert not await chat.tasks.list(None) and not await chat.service.calendar.reviews("tool")
    saved = await chat.call("tasks.create", {**args, "planning": actual})
    assert saved["task_refs"][0]["planning"]["event_time"] == actual["event_time"]
    assert saved["task_refs"][0]["planning"]["end_time"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("text,start,end,day", [
    ("明天14点到15点安排健身", "14:00", "15:00", 6),
    ("明天23点到后天1点安排健身", "23:00", "01:00", 7),
])
async def test_g06_match_both_dates_of_a_spoken_interval(chat, text, start, end, day):
    quote = chat.turn(text)
    args = {"title": "健身", "source_quote": quote, "planning": plan(start, end)}
    args["planning"]["end_time"]["value"] = at(end, day + 1)
    await chat.call("tasks.create", args, error="invalid_time")
    assert not await chat.tasks.list(None)
    args["planning"]["end_time"]["value"] = at(end, day)
    saved = await chat.call("tasks.create", args)
    assert saved["task_refs"][0]["planning"]["end_time"]["value"] == at(end, day)


@pytest.mark.asyncio
async def test_g09_a_reselection_keeps_the_presented_day_until_explicitly_changed(chat):
    await chat.create("组会", "14:30", "15:30")
    pending = await chat.call("tasks.create", {"title": "面试", "source_quote": chat.turn("明天15点安排面试一小时"),
        "planning": plan("15:00", "16:00", event=True)}, error="calendar_conflict")
    card = pending["calendar_review"]
    await chat.show(card)
    args = {"title": "面试", "review_id": card["request_id"], "review_version": card["version"],
            "planning": plan("16:00", "17:00", day=7, event=True)}
    await chat.call("tasks.create", {**args, "source_quote": chat.turn("面试改到16点")}, error="invalid_time")
    assert len(await chat.tasks.list(None)) == 1
    assert (await chat.service.calendar.reviews("tool"))[0].version == card["version"]
    saved = await chat.call("tasks.create", {**args, "source_quote": chat.turn("面试改到后天16点")})
    assert saved["task_refs"][0]["planning"]["event_time"]["value"] == at("16:00", 7)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["对方说面试改期了", "对方说面试改到明天了", "对方把10点的面试改期了"])
async def test_g19_report_requires_the_new_time_as_a_fact(chat, text):
    ref = (await chat.create("面试", "10:00", "11:00", event=True))["task_refs"][0]
    args = {"task_id": ref["id"], "expected_version": 1, "change_origin": "reported",
            "patch": {"planning": plan("16:00", "17:00", event=True)}}
    before = await chat.tasks.get_detail(ref["id"])
    await chat.call("tasks.update", {**args, "source_quote": chat.turn(text)}, error="needs_confirmation")
    assert await chat.tasks.get_detail(ref["id"]) == before
    assert not await chat.service.calendar.reviews("tool")
    saved = await chat.call("tasks.update", {**args, "source_quote": chat.turn("对方说面试改到明天16点了")})
    assert saved["task_refs"][0]["id"] == ref["id"] and saved["task_refs"][0]["version"] == 2


@pytest.mark.asyncio
async def test_g31_a_start_without_end_still_has_a_day_to_preserve(chat):
    saved = await chat.call("tasks.create", {"title": "面试", "source_quote": chat.turn("记下明天10点的面试"),
                            "planning": plan("10:00", event=True)})
    ref = saved["task_refs"][0]
    args = {"task_id": ref["id"], "expected_version": 1, "source_quote": chat.turn("把面试改到11点"),
            "patch": {"planning": plan("11:00", day=7, event=True)}}
    proposal = await chat.call("tasks.update", args)
    assert proposal["calendar_review"]["decisions"] == ["accept_change", "abandon"]
    assert (await chat.tasks.get_detail(ref["id"]))[0].version == 1
    await chat.show(proposal["calendar_review"])
    chat.turn("放弃本次请求")
    await chat.call("calendar.resolve", decision(proposal["calendar_review"], "abandon"))
    moved = await chat.call("tasks.update", {**args, "source_quote": chat.turn("把面试改到后天11点")})
    assert moved["task_refs"][0]["planning"]["event_time"]["value"] == at("11:00", 7)
    assert moved["task_refs"][0]["planning"]["end_time"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("when,day,hour", [("明天", 6, "09:00"), ("周三", 7, "09:00"), ("下周三下午", 14, "13:00")])
async def test_g06_auto_selection_uses_the_spoken_day_before_ranking(chat, when, day, hour):
    quote = chat.turn(f"帮我在{when}安排阅读一小时")
    result = await chat.call("tasks.create", {"title": "阅读", "source_quote": quote,
        "planning": {"kind": "task"}, "constraints": {"duration_minutes": 60}})
    assert result["task_refs"][0]["planning"]["scheduled_time"]["value"] == at(hour, day)
    assert not result["calendar_review"] and len(await chat.tasks.list(None)) == 1


@pytest.mark.asyncio
async def test_g06_a_fact_cannot_be_scheduled_as_a_task_to_invent_its_time(chat):
    await chat.call("tasks.create", {"title": "面试", "source_quote": chat.turn("记下明天的面试"),
                    "planning": plan("10:00", "11:00")}, error="needs_confirmation")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["kind", "unknown_end", "reported_end", "reported_day"])
async def test_g19_g20_move_keeps_the_existing_kind_and_unstated_event_precision(chat, change):
    quote = chat.turn("安排明天10点的面试，提前半小时提醒")
    result = await chat.call("tasks.create", {"title": "面试", "source_quote": quote,
        "planning": plan("10:00", event=True), "reminders": [{"kind": "before_event", "offset_minutes": 30}]})
    task_id = result["task_refs"][0]["id"]
    before = await chat.tasks.get_detail(task_id)
    reported = change.startswith("reported")
    quote = chat.turn(("对方通知" if reported else "把") + "面试改到16点")
    args = {"task_id": task_id, "expected_version": 1, "source_quote": quote, "patch": {"planning":
        plan("16:00", None if change == "reported_day" else "17:00", day=7 if change == "reported_day" else 6,
             event=change != "kind")}, "change_origin": "reported" if reported else "requested"}
    await chat.call("tasks.update", args, error="forbidden" if change == "kind" else "needs_confirmation")
    assert await chat.tasks.get_detail(task_id) == before and not await chat.service.calendar.reviews("tool")
    result = await chat.call("tasks.update", {**args, "patch": {"planning": plan("16:00", event=True)}})
    assert result["task_refs"][0]["planning"]["end_time"] is None
    assert (await chat.tasks.get_detail(task_id))[1][0].next_fire_at.isoformat() == at("15:30").replace("Z", "+00:00")


@pytest.mark.asyncio
async def test_g19_report_preview_keeps_new_time_uncertain_until_resolved(chat):
    task = (await chat.create("面试", "10:00", "11:00", event=True))["task_refs"][0]
    await chat.create("组会", "14:30", "15:30")
    args = {"task_id": task["id"], "expected_version": 1, "mode": "preview", "change_origin": "reported",
            "patch": {"planning": plan("15:00", "16:00", event=True)}}
    await chat.call("tasks.update", {**args, "source_quote": chat.turn("对方通知面试改期了")},
                    error="needs_confirmation")
    assert not await chat.service.calendar.reviews("tool")
    result = await chat.call("tasks.update", {**args,
        "source_quote": chat.turn("对方通知面试改到明天15点到16点")}, error="calendar_conflict")
    review = result["calendar_review"]
    assert (await chat.tasks.get_detail(task["id"]))[0].version == 1
    query = {"from": at("15:30"), "until": at("16:00"), "duration_minutes": 30}
    before = (await chat.call("calendar.freebusy", query))["data"]
    assert not before["free"] and not before["candidates"]
    await chat.show(review)
    chat.turn("放弃本次请求")
    await chat.call("calendar.resolve", decision(review, "abandon"))
    assert (await chat.call("calendar.freebusy", query))["data"]["free"]
    assert (await chat.tasks.get_detail(task["id"]))[0].version == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change,update", [
    ("把每周一可排时间改为20点到22点", {"start": "20:00"}),
    ("把每周一19点到22点的可排时间改为禁排", {"mode": "block"}),
])
async def test_g05_replacement_must_match_the_whole_result_not_just_an_added_row(chat, change, update):
    chat.turn("我的可排时间")
    initial = (await chat.call("calendar.preferences.get", {}))["data"]
    original = {"weekday": 1, "start": "19:00", "end": "22:00", "mode": "allow"}
    saved = (await chat.call("calendar.preferences.set", {"timezone": initial["timezone"],
        "expected_version": initial["version"], "windows": [original],
        "source_quote": chat.turn("把每周一19点到22点设为可排时间")}))["data"]
    new = {**original, **update}
    args = {"expected_version": saved["version"], "timezone": saved["timezone"], "source_quote": chat.turn(change)}
    for bad in ([original, new], [original], [new, new]):
        await chat.call("calendar.preferences.set", {**args, "windows": bad}, error="forbidden")
        assert (await chat.call("calendar.preferences.get", {}))["data"] == saved
    result = await chat.call("calendar.preferences.set", {**args, "windows": [new]})
    assert result["data"]["windows"] == [new] and result["data"]["version"] == saved["version"] + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase,start,end,wrong", [
    ("明天上午10点到11点安排阅读", "10:00", "11:00", "23:00"),
    ("明天下午2点到3点安排阅读", "14:00", "15:00", "03:00"),
    ("明天23点到后天1点安排阅读", "23:00", "01:00", "13:00"),
])
async def test_g06_interval_end_resolves_against_the_spoken_start(chat, phrase, start, end, wrong):
    args = {"title": "阅读", "source_quote": chat.turn(phrase)}
    for finish, error in ((wrong, "invalid_time"), (end, None)):
        timing = plan(start, finish)
        if finish < start or "后天" in phrase:
            timing["end_time"]["value"] = at(finish, day=7)
        await chat.call("tasks.create", {**args, "planning": timing}, error=error)
    task, = await chat.tasks.list(None)
    assert task.planning.end_time.value.isoformat() == at(end, day=7 if "后天" in phrase else 6).replace("Z", "+00:00")


@pytest.mark.asyncio
async def test_g06_one_all_day_fact_cannot_occupy_multiple_days(chat):
    args = {"title": "面试", "source_quote": chat.turn("记下明天全天面试")}
    dates = {"kind": "event", "event_time": {"kind": "date", "value": "2032-04-06"},
             "end_time": {"kind": "date", "value": "2032-04-08"}}
    await chat.call("tasks.create", {**args, "planning": dates}, error="invalid_time")
    assert not await chat.tasks.list(None)
    dates["end_time"]["value"] = "2032-04-07"
    result = await chat.call("tasks.create", {**args, "planning": dates})
    assert result["task_refs"][0]["planning"]["end_time"] == dates["end_time"]


@pytest.mark.asyncio
async def test_g09_pending_start_only_reselection_cannot_add_an_unstated_end(chat):
    await chat.create("组会", "14:30", "15:30")
    pending = await chat.call("tasks.create", {"title": "面试", "source_quote": chat.turn("记下明天15点的面试"),
        "planning": plan("15:00", event=True)}, error="calendar_uncertain")
    card = pending["calendar_review"]
    await chat.show(card)
    args = {"title": "面试", "review_id": card["request_id"], "review_version": card["version"],
            "source_quote": chat.turn("面试改到16点")}
    await chat.call("tasks.create", {**args, "planning": plan("16:00", "17:00", event=True)}, error="invalid_time")
    assert len(await chat.tasks.list(None)) == 1
    assert (await chat.service.calendar.reviews("tool"))[0].version == card["version"]
    result = await chat.call("tasks.create", {**args, "planning": plan("16:00", event=True)})
    assert result["task_refs"][0]["planning"]["end_time"] is None


@pytest.mark.asyncio
async def test_g31_moving_start_only_task_does_not_authorize_an_end(chat):
    saved = await chat.call("tasks.create", {"title": "复习", "source_quote": chat.turn("记下明天10点的复习"),
                                           "planning": plan("10:00")})
    ref = saved["task_refs"][0]
    args = {"task_id": ref["id"], "expected_version": 1, "source_quote": chat.turn("把复习改到明天11点")}
    await chat.call("tasks.update", {**args, "patch": {"planning": plan("11:00", "20:00")}}, error="needs_confirmation")
    assert (await chat.tasks.get_detail(ref["id"]))[0].version == 1
    moved = await chat.call("tasks.update", {**args, "patch": {"planning": plan("11:00")}})
    assert moved["task_refs"][0]["planning"]["end_time"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["feedback", "legacy", "ordinary_batch", "explicit"])
async def test_g18_g20_remove_deadline_alarm_is_not_permission_to_clear_deadline(chat, entry):
    quote = chat.turn("安排明天10点到11点的材料，15点截止，截止前半小时提醒，跟进进度")
    initial = await chat.call("tasks.create", {"title": "材料", "source_quote": quote,
        "planning": plan("10:00", "11:00"), "deadline": at("15:00"),
        "reminders": [{"kind": "before_deadline", "offset_minutes": 30}],
        "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
    task_id = initial["task_refs"][0]["id"]
    other = (await chat.create("阅读", "12:00", "13:00"))["task_refs"][0]
    before = await chat.tasks.get_detail(task_id)
    quote = chat.turn("材料改到明天16点并取消截止提醒")
    update = {"task_id": task_id, "expected_version": 1, "patch": {"deadline": None}}
    if entry == "feedback":
        args = {"task_id": task_id, "expected_task_version": 1, "expected_followup_version": 1,
                "report": "updated", "source_quote": quote, "deadline": None,
                "scheduled_time": {"kind": "datetime", "value": at("16:00")},
                "update_fields": ["scheduled_time", "deadline"]}
        await chat.call("followups.feedback", args, error="forbidden")
    elif entry == "ordinary_batch":
        prepared = await chat.call("batch.prepare", {"summary": "修改两项", "items": [
            {**update, "action": "update"}, {"action": "status", "task_id": other["id"],
             "expected_version": 1, "status": "completed"}]})
        proposal = prepared["data"]["request"]
        chat.turn("确认执行")
        await chat.call("batch.apply", {"request_id": proposal["id"], "expected_version": proposal["version"],
                        "proposal_hash": proposal["proposal_hash"]}, error="forbidden")
    else:
        if entry == "explicit":
            update["source_quote"] = quote
        await chat.call("tasks.update", update, error="forbidden")
    assert (await chat.tasks.get_detail(task_id)) == before
    assert (await chat.tasks.get_detail(other["id"]))[0].version == 1
    assert not await chat.service.calendar.reviews("tool")
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
        assert db.execute("SELECT version FROM attentions WHERE task_id=?", (task_id,)).fetchone()[0] == 1
    saved = await chat.call("tasks.update", {**update, "source_quote": chat.turn("取消材料的截止时间")})
    assert saved["task_refs"][0]["deadline"] is None and saved["task_refs"][0]["version"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["direct", "preview"])
async def test_g30_mentioning_the_preparation_title_does_not_rebind_the_event(chat, mode):
    first = (await chat.create("面试", "14:00", "15:00", event=True))["task_refs"][0]
    later = (await chat.create("面试", "18:00", "19:00", event=True))["task_refs"][0]
    linked = {**plan("10:00", "11:00"), "related_task_id": first["id"]}
    item = (await chat.call("tasks.create", {"title": "面试准备", "planning": linked,
        "source_quote": chat.turn("请安排明天10点到11点的面试准备，关联到明天14点的面试")}))["task_refs"][0]
    args = {"task_id": item["id"], "expected_version": 1, "mode": mode,
            "patch": {"planning": {**plan("16:00", "17:00"), "related_task_id": later["id"]}}}
    for words, error in [("把面试准备改到明天16点", "forbidden"),
                         ("把面试准备关联到面试，改到明天16点", "needs_confirmation"),
                         ("把面试准备关联到明天14点的面试，改到明天16点", "needs_confirmation")]:
        await chat.call("tasks.update", {**args, "source_quote": chat.turn(words)}, error=error)
        row = (await chat.tasks.get_detail(item["id"]))[0]
        assert row.version == 1 and row.planning.related_task_id == first["id"]
        assert not await chat.service.calendar.reviews("tool")
    words = chat.turn("把面试准备关联到明天18点的面试，改到明天16点")
    saved = await chat.call("tasks.update", {**args, "mode": "direct", "source_quote": words})
    assert saved["task_refs"][0]["planning"]["related_task_id"] == later["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["day", "period", "omitted", "changed_kind"])
async def test_g28_contact_uses_the_original_clause_and_displays_the_actual_instant(chat, bad):
    await chat.create("组会", "14:30", "15:30")
    created = await chat.call("tasks.create", {"title": "材料", "planning": plan("10:00", "11:00"),
        "source_quote": chat.turn("安排明天10点到11点的材料，跟进进度"),
        "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
    key = created["task_refs"][0]["id"]
    fields = ["summary", "scheduled_time"]
    args = {"task_id": key, "expected_task_version": 1, "expected_followup_version": 1, "report": "updated",
            "source_quote": chat.turn("材料交了一半，改到三点，明早再问"),
            "scheduled_time": {"kind": "datetime", "value": at("15:00")}, "summary": "交了一半"}
    invalid = {**args, "update_fields": fields}
    if bad in ("day", "period"):
        when = at("18:00") if bad == "period" else at("09:00", 7)
        invalid.update(update_fields=[*fields, "next_contact"], next_contact={"at": when, "purpose": "再问进度"})
    if bad == "changed_kind":
        invalid.update(update_fields=[*fields, "contact_after"], contact_after=at("09:00"))
    await chat.call("followups.feedback", invalid, error="forbidden")
    assert (await chat.tasks.get_detail(key))[0].version == 1 and not await chat.service.calendar.reviews("tool")
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
    valid = {**args, "update_fields": [*fields, "next_contact"], "next_contact": {"at": at("09:00"), "purpose": "再问进度"}}
    conflict = await chat.call("followups.feedback", valid, error="calendar_conflict")
    card = conflict["calendar_review"]
    assert any("2032-04-06T09:00" in line and "再问进度" in line for line in card["impacts"])
    await chat.show(card)
    # 跨过午夜后“明早”仍锚定首轮日期，不能按确认当天重新解释。
    chat.now += timedelta(hours=12)
    chat.turn("保留重叠")
    accepted = await chat.call("calendar.resolve", decision(card))
    assert await chat.call("calendar.resolve", decision(card), replay=True) == accepted
    nodes = accepted["data"]["detail"]["arrangement"]["checkpoints"]
    assert [n["at"] for n in nodes if n["purpose"] == "再问进度"] == [at("09:00")]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    [{"kind": "daily", "local_time": "05:00"}],
    [{"kind": "daily", "local_time": "09:00"}],
    [{"kind": "at", "at": at("09:00", day=7)}],
    [{"kind": "at", "at": at("21:00")}],
    [{"kind": "before_event", "offset_minutes": 60}],
    [],
])
async def test_g32_one_time_reminder_is_not_recurring_relative_missing_or_on_another_day(chat, bad):
    args = {"title": "面试", "source_quote": chat.turn("安排明天10点到11点的面试，明天9点提醒我"),
            "planning": plan("10:00", "11:00", event=True)}
    await chat.call("tasks.create", {**args, "reminders": bad}, error="forbidden")
    assert not await chat.tasks.list(None) and not await chat.service.calendar.reviews("tool")
    correct = {**args, "reminders": [{"kind": "at", "at": at("09:00")}]}
    saved = await chat.call("tasks.create", correct)
    assert await chat.call("tasks.create", correct, replay=True) == saved
    reminder, = (await chat.tasks.get_detail(saved["task_refs"][0]["id"]))[1]
    assert reminder.rule["kind"] == "at" and reminder.next_fire_at.isoformat() == at("09:00").replace("Z", "+00:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("clause,kind,wrong", [
    ("今天13点仍没消息才联系", "progress", "user_time"),
    ("今天13点一定联系", "user_time", "progress"),
])
async def test_g32_first_checkpoint_distinguishes_conditional_and_required_contact(chat, clause, kind, wrong):
    quote = chat.turn(f"安排明天10点到11点的面试，{clause}")
    checkpoint = {"kind": wrong, "at": at("13:00", 5), "purpose": clause, "explicit_time": True}
    args = {"title": "面试", "planning": plan("10:00", "11:00", event=True), "source_quote": quote,
            "followup": {"agreement": clause, "source_quote": clause, "first_checkpoint": checkpoint}}
    await chat.call("tasks.create", args, error="forbidden")
    assert not await chat.tasks.list(None) and not await chat.service.calendar.reviews("tool")
    checkpoint["kind"] = kind
    saved = await chat.call("tasks.create", args)
    assert await chat.call("tasks.create", args, replay=True) == saved
    nodes = saved["data"]["detail"]["arrangement"]["checkpoints"]
    node, = [n for n in nodes if n["purpose"] == clause]
    assert node["kind"] == kind and node["explicit_time"]
    assert datetime.fromisoformat(node["at"]) == datetime.fromisoformat(checkpoint["at"])


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["no_lead", "no_followup", "no_checkpoint", "other_time", "extra_interval", "downgrade"])
async def test_g32_every_requested_action_matches_its_own_time_in_the_original_message(chat, bad):
    args = {"title": "面试", "planning": plan("10:00", "11:00", event=True),
            "source_quote": chat.turn("安排明天10点到11点的面试，提前半小时提醒，今天13点跟进材料"),
            "reminders": [{"kind": "before_event", "offset_minutes": 30}],
            "followup": {"agreement": "跟进材料", "source_quote": "今天13点跟进材料", "first_checkpoint": {
                "kind": "user_time", "at": at("13:00", 5), "purpose": "核对材料", "explicit_time": True}}}
    wrong = {**args, "followup": {**args["followup"]}}
    if bad == "no_lead":
        del wrong["reminders"]
    if bad == "no_followup":
        del wrong["followup"]
    if bad == "no_checkpoint":
        del wrong["followup"]["first_checkpoint"]
    if bad == "other_time":
        wrong["followup"]["first_checkpoint"] = {**args["followup"]["first_checkpoint"], "at": at("15:00")}
    if bad == "downgrade":
        wrong["followup"]["first_checkpoint"] = {
            **args["followup"]["first_checkpoint"], "kind": "progress", "explicit_time": False}
    if bad == "extra_interval":
        wrong["followup"]["min_contact_interval_minutes"] = 480
    await chat.call("tasks.create", wrong, error="forbidden")
    assert not await chat.tasks.list(None) and not await chat.service.calendar.reviews("tool")
    result = await chat.call("tasks.create", args)
    assert len(result["reminder_refs"]) == 1
    assert any(n["purpose"] == "核对材料" for n in result["data"]["detail"]["arrangement"]["checkpoints"])


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase,rule", [
    ("每天9点提醒", {"kind": "daily"}),
    ("每周二9点提醒", {"kind": "weekly", "weekdays": [1]}),
    ("每月10日9点提醒", {"kind": "monthly", "day": 10}),
    ("每年5月10日9点提醒", {"kind": "yearly", "month": 5, "day": 10}),
])
async def test_g32_explicit_repeating_rule_keeps_its_calendar_and_clock(chat, phrase, rule):
    args = {"title": "核材料", "source_quote": chat.turn("安排明天10点到11点的核材料，" + phrase),
            "planning": plan("10:00", "11:00")}
    await chat.call("tasks.create", {**args, "reminders": [{**rule, "local_time": "09:30"}]}, error="forbidden")
    assert not await chat.tasks.list(None)
    correct = {**rule, "local_time": "09:00"}
    result = await chat.call("tasks.create", {**args, "reminders": [correct]})
    reminder, = (await chat.tasks.get_detail(result["task_refs"][0]["id"]))[1]
    assert reminder.rule == correct


@pytest.mark.asyncio
@pytest.mark.parametrize("first_title", ["面试", "笔试"])
async def test_g30_relink_only_preview_shows_the_new_event_time_and_requires_confirmation(chat, first_title):
    original = (await chat.create(first_title, "14:00", "15:00", event=True))["task_refs"][0]
    later = (await chat.create("面试", "18:00", "19:00", event=True))["task_refs"][0]
    linked = {**plan("10:00", "11:00"), "related_task_id": original["id"]}
    item = (await chat.call("tasks.create", {"title": "复习", "planning": linked,
        "source_quote": chat.turn(f"安排明天10点到11点复习，关联到明天14点的{first_title}")}))["task_refs"][0]
    args = {"task_id": item["id"], "expected_version": 1, "mode": "preview",
            "patch": {"planning": {"related_task_id": later["id"]}}}
    await chat.call("tasks.update", {**args, "source_quote": chat.turn("把复习关联到明天14点的面试")},
                    error="needs_confirmation")
    assert not await chat.service.calendar.reviews("tool")
    args["source_quote"] = chat.turn("把复习关联到明天18点的面试")
    draft = await chat.call("tasks.update", args)
    card = draft["calendar_review"]
    assert card and card["decisions"] == ["accept_change", "abandon"]
    assert any("面试" in line and "18:00" in line for line in card["impacts"])
    before = (await chat.tasks.get_detail(item["id"]))[0]
    assert before.version == 1 and before.planning.related_task_id == original["id"]
    await chat.show(card)
    chat.turn("确认执行")
    accepted = await chat.call("calendar.resolve", decision(card, "accept_change"))
    assert await chat.call("calendar.resolve", decision(card, "accept_change"), replay=True) == accepted
    after = (await chat.tasks.get_detail(item["id"]))[0]
    assert after.version == 2 and after.planning == replace(before.planning, related_task_id=later["id"])


@pytest.mark.asyncio
async def test_g05_moving_a_window_preserves_existing_rules_on_the_destination_day(chat):
    chat.turn("我的可排时间")
    initial = (await chat.call("calendar.preferences.get", {}))["data"]
    monday = {"weekday": 1, "start": "19:00", "end": "22:00", "mode": "block"}
    tuesday = {**monday, "weekday": 2}
    saved = (await chat.call("calendar.preferences.set", {
        "expected_version": initial["version"], "timezone": initial["timezone"], "windows": [monday, tuesday],
        "source_quote": chat.turn("每周一到周二19点到22点设为禁排时间")}))["data"]
    request = {"expected_version": saved["version"], "timezone": saved["timezone"],
               "source_quote": chat.turn("把每周一的禁排时间改到周二20点到22点")}
    moved = {**tuesday, "start": "20:00"}
    for bad in ([{**monday, "start": "20:00"}, moved], [moved]):
        await chat.call("calendar.preferences.set", {**request, "windows": bad}, error="forbidden")
        assert (await chat.call("calendar.preferences.get", {}))["data"] == saved
    update = {**request, "windows": [tuesday, moved]}
    result = await chat.call("calendar.preferences.set", update)
    assert result["data"]["windows"] == [tuesday, moved]
    assert result["data"]["version"] == saved["version"] + 1
    assert await chat.call("calendar.preferences.set", update, replay=True) == result


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["记下明天全天面试", "记下明天10点面试", "安排明天的面试"])
@pytest.mark.parametrize("shape", ["plain", "quoted", "empty"])
async def test_g06_omitting_planning_cannot_turn_a_dated_fact_into_an_unscheduled_task(chat, words, shape):
    quote = chat.turn(words)
    args = {"title": "面试"}
    if shape != "plain":
        args["source_quote"] = quote
    if shape == "empty":
        args["planning"] = {"kind": "task"}
    refused = await chat.call("tasks.create", args, error="needs_confirmation")
    assert not refused["receipt_id"] and not await chat.tasks.list(None)
    assert not await chat.service.calendar.reviews("tool")
    chat.turn("先记下待办面试")
    saved = await chat.call("tasks.create", {"title": "面试"})
    assert await chat.call("tasks.create", {"title": "面试"}, replay=True) == saved
    task, = await chat.tasks.list(None)
    assert task.title == "面试" and not task.planning.start


@pytest.mark.asyncio
@pytest.mark.parametrize("incorrect", [
    "clear", "omit", "replace", "wrong_time", "other_contact", "decline_clear", "refuse_clear",
])
async def test_g18_g28_progress_without_rescheduling_must_preserve_the_stated_contact_bound(chat, incorrect):
    created = await chat.call("tasks.create", {"title": "材料", "planning": plan("10:00", "11:00"),
        "source_quote": chat.turn("安排明天10点到11点的材料，跟进进度"),
        "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
    key = created["task_refs"][0]["id"]
    args = {"task_id": key, "expected_task_version": 1, "expected_followup_version": 1,
            "report": "updated", "update_fields": ["contact_after"],
            "source_quote": chat.turn("材料明天8点前别联系"), "contact_after": at("08:00")}
    first = (await chat.call("followups.feedback", args))["data"]["detail"]["arrangement"]
    assert first["contact_after"] == at("08:00")
    args.update(expected_followup_version=first["version"], summary="交了一半", contact_after=at("09:00"),
                update_fields=["summary", "contact_after"], source_quote=chat.turn("材料交了一半，明天9点前别联系"))
    wrong = dict(args)
    if incorrect == "clear":
        wrong["contact_after"] = None
    elif incorrect in ("decline_clear", "refuse_clear"):
        decline = "联系下限不解除" if incorrect == "decline_clear" else "我拒绝解除联系下限"
        wrong.update(source_quote=chat.turn("材料交了一半，" + decline), contact_after=None)
    elif incorrect == "omit":
        wrong["update_fields"] = ["summary"]
    elif incorrect == "replace":
        wrong.update(update_fields=["summary", "next_contact"], next_contact={"at": at("09:00"), "purpose": "进展"})
    elif incorrect == "wrong_time":
        wrong["contact_after"] = at("08:00")
    else:
        wrong.update(update_fields=["summary", "contact_after", "next_contact"], next_contact=None)
    denied = await chat.call("followups.feedback", wrong, error="forbidden")
    assert not denied["receipt_id"] and not await chat.service.calendar.reviews("tool")
    with sqlite3.connect(chat.service._db_path) as db:
        version, bound = db.execute("SELECT version,contact_after FROM attentions WHERE task_id=?", (key,)).fetchone()
        assert version == first["version"] and datetime.fromisoformat(bound) == datetime.fromisoformat(at("08:00"))
        assert db.execute("SELECT count(*) FROM task_progress WHERE task_id=?", (key,)).fetchone()[0] == 1
    if wrong["source_quote"] != args["source_quote"]:
        chat.turn(args["source_quote"])
    saved = await chat.call("followups.feedback", args)
    assert await chat.call("followups.feedback", args, replay=True) == saved
    current = saved["data"]["detail"]["arrangement"]
    assert current["contact_after"] == at("09:00") and current["version"] == first["version"] + 1
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress WHERE task_id=?", (key,)).fetchone()[0] == 2
    args.update(expected_followup_version=current["version"], source_quote=chat.turn("请解除材料的联系下限"),
                update_fields=["contact_after"], contact_after=None)
    cleared = await chat.call("followups.feedback", args)
    assert cleared["data"]["detail"]["arrangement"]["contact_after"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [at("18:00"), at("15:00", day=7), None])
async def test_g18_g32_initial_deadline_is_independent_of_the_reminder_offset(chat, bad):
    args = {"title": "材料", "planning": plan("10:00", "11:00"), "deadline": at("15:00"),
            "source_quote": chat.turn("安排明天10点到11点的材料，15点截止，截止前半小时提醒"),
            "reminders": [{"kind": "before_deadline", "offset_minutes": 30}]}
    refused = await chat.call("tasks.create", {**args, "deadline": bad}, error="forbidden")
    assert not refused["receipt_id"] and not await chat.tasks.list(None)
    assert not await chat.service.calendar.reviews("tool")
    saved = await chat.call("tasks.create", args)
    assert await chat.call("tasks.create", args, replay=True) == saved
    task, reminders = await chat.tasks.get_detail(saved["task_refs"][0]["id"])
    assert task.deadline.value == datetime.fromisoformat(at("15:00"))
    reminder, = reminders
    assert reminder.next_fire_at == datetime.fromisoformat(at("14:30"))


@pytest.mark.asyncio
async def test_g30_initial_preparation_cannot_choose_an_unmentioned_or_ambiguous_event(chat):
    original = (await chat.create("面试", "14:00", "15:00", event=True))["task_refs"][0]
    plan_for_prep = {**plan("10:00", "11:00"), "related_task_id": original["id"]}
    args = {"title": "复习", "planning": plan_for_prep}
    await chat.call("tasks.create", {**args, "source_quote": chat.turn("安排明天10点到11点复习")},
                    error="needs_confirmation")
    await chat.create("面试", "18:00", "19:00", event=True)
    for words in ("安排明天10点到11点面试复习", "安排明天10点到11点复习，关联到明天18点的面试"):
        denied = await chat.call("tasks.create", {**args, "source_quote": chat.turn(words)}, error="needs_confirmation")
        assert not denied["receipt_id"] and not await chat.service.calendar.reviews("tool")
        assert len(await chat.tasks.list(None)) == 2
    args["source_quote"] = chat.turn("安排明天10点到11点复习，关联到明天14点的面试")
    saved = await chat.call("tasks.create", args)
    assert await chat.call("tasks.create", args, replay=True) == saved
    assert saved["task_refs"][0]["planning"]["related_task_id"] == original["id"]
    assert saved["task_refs"][0]["planning"]["scheduled_time"]["value"] == at("10:00")


@pytest.mark.asyncio
async def test_g10_g30_initial_link_is_checked_again_if_event_renamed_after_tool_preflight(chat, monkeypatch):
    event = (await chat.create("面试", "14:00", "15:00", event=True))["task_refs"][0]
    service = PersonalTaskService(chat.tasks, timezone=ZoneInfo("UTC"), clock=lambda: chat.now)
    submit = chat.service.calendar.submit

    async def rename_before_submit(*args, **kwargs):
        await service.update(event["id"], title="复诊", expected_version=1, description="", deadline=None)
        return await submit(*args, **kwargs)

    monkeypatch.setattr(chat.service.calendar, "submit", rename_before_submit)
    refused = await chat.call("tasks.create", {"title": "复习", "source_quote": chat.turn("安排明天10点到11点面试复习"),
        "planning": {**plan("10:00", "11:00"), "related_task_id": event["id"]}}, error="needs_confirmation")
    assert not refused["receipt_id"] and not await chat.service.calendar.reviews("tool")
    original, = await chat.tasks.list(None)
    assert original.id == event["id"] and original.version == 2 and original.title == "复诊"


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_g09_g10_g30_reselect_creation_checks_the_original_event_version(chat, changed):
    interview = (await chat.create("面试", "14:00", "15:00", event=True))["task_refs"][0]
    await chat.create("组会", "10:00", "11:00")
    initial = {"title": "复习", "source_quote": chat.turn("安排明天10点到11点复习，关联到明天14点的面试"),
               "planning": {**plan("10:00", "11:00"), "related_task_id": interview["id"]},
               "reminders": []}
    blocked = await chat.call("tasks.create", initial, error="calendar_conflict")
    card = blocked["calendar_review"]
    await chat.show(card)
    if changed:
        service = PersonalTaskService(chat.tasks, timezone=ZoneInfo("UTC"), clock=lambda: chat.now)
        await service.update(interview["id"], title="复诊", expected_version=1, description="", deadline=None)
    args = {"title": "复习", "review_id": card["request_id"], "review_version": card["version"],
            "source_quote": chat.turn("复习改到明天11点"), "planning": plan("11:00", "12:00")}
    selected = await chat.call("tasks.create", args, error="review_changed" if changed else None)
    assert await chat.call("tasks.create", args, replay=True, error="review_changed" if changed else None) == selected
    if changed:
        revised = selected["calendar_review"]
        assert not selected["receipt_id"] and len(await chat.tasks.list(None)) == 2
        assert revised["version"] == card["version"] + 1 and any("复诊" in x for x in revised["impacts"])
        await chat.call("calendar.resolve", decision(card), error="request_conflict")
        await chat.call("calendar.resolve", decision(revised, "accept_change"), error="review_not_presented")
        await chat.show(revised)
        chat.turn("确认执行")
        selected = await chat.call("calendar.resolve", decision(revised, "accept_change"))
    assert selected["receipt_id"] and len(await chat.tasks.list(None)) == 3
    task, = selected["task_refs"]
    assert task["planning"]["related_task_id"] == interview["id"]
    assert task["planning"]["scheduled_time"]["value"] == at("11:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", [
    "别把联系下限改到明天9点", "联系下限不改到明天9点", "我没有要求把联系下限设为明天9点",
    "请不要解除联系下限", "明天9点后不要联系",
])
async def test_g18_g28_refusing_a_contact_change_does_not_set_or_remove_a_lower_bound(chat, phrase):
    created = await chat.call("tasks.create", {"title": "材料", "source_quote": chat.turn("安排明天10点到11点的材料，跟进进度"),
        "planning": plan("10:00", "11:00"), "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
    task_id = created["task_refs"][0]["id"]
    args = {"task_id": task_id, "expected_task_version": 1, "expected_followup_version": 1,
            "source_quote": chat.turn("材料交了一半，" + phrase), "report": "updated", "summary": "交了一半",
            "update_fields": ["summary", "contact_after"], "contact_after": None if "解除" in phrase else at("09:00")}
    refused = await chat.call("followups.feedback", args, error="forbidden")
    assert not refused["receipt_id"] and not await chat.service.calendar.reviews("tool")
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
        assert db.execute("SELECT version,contact_after FROM attentions WHERE task_id=?", (task_id,)).fetchone() == (1, None)
    args.update(source_quote=chat.turn("材料交了一半，明天9点前不要联系"), contact_after=at("09:00"))
    saved = await chat.call("followups.feedback", args)
    assert await chat.call("followups.feedback", args, replay=True) == saved
    current = saved["data"]["detail"]["arrangement"]
    assert current["version"] == 2 and current["contact_after"] == at("09:00")


@pytest.mark.asyncio
async def test_g18_g28_contact_bound_is_not_a_time_limit_on_the_rescheduled_task(chat):
    created = await chat.call("tasks.create", {"title": "材料", "source_quote": chat.turn("安排明天10点到11点的材料，跟进进度"),
        "planning": plan("10:00", "11:00"), "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
    task_id = created["task_refs"][0]["id"]
    args = {"task_id": task_id, "expected_task_version": 1, "expected_followup_version": 1,
            "source_quote": chat.turn("材料交了一半，改到明天15点，别把联系下限改到明天9点"),
            "report": "updated", "summary": "交了一半", "scheduled_time": {"kind": "datetime", "value": at("15:00")},
            "update_fields": ["summary", "scheduled_time", "contact_after"], "contact_after": at("09:00")}
    await chat.call("followups.feedback", args, error="forbidden")
    assert (await chat.tasks.get_detail(task_id))[0].version == 1
    args["source_quote"] = chat.turn("材料交了一半，改到明天15点，明天9点前别联系")
    result = await chat.call("followups.feedback", args)
    assert await chat.call("followups.feedback", args, replay=True) == result
    assert result["data"]["detail"]["arrangement"]["contact_after"] == at("09:00")
    task = (await chat.tasks.get_detail(task_id))[0]
    assert task.version == 2 and task.planning.start.value == datetime.fromisoformat(at("15:00"))


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [
    "请直接安排复习或写作", "请直接安排复习和写作", "请把复习、写作都排好", "请直接安排复习，写作完成了",
])
async def test_g12_g26_title_only_creates_cannot_split_a_scheduling_choice(chat, words):
    chat.turn(words)
    for title in ("复习", "写作"):
        result = await chat.call("tasks.create", {"title": title}, error="needs_preview")
        assert not result["receipt_id"] and not result["task_refs"]
        assert await chat.call("tasks.create", {"title": title}, error="needs_preview", replay=True) == result
    assert not await chat.tasks.list(None) and not await chat.service.calendar.reviews("tool")
    chat.turn("记下复习")
    saved = await chat.call("tasks.create", {"title": "复习"})
    assert await chat.call("tasks.create", {"title": "复习"}, replay=True) == saved
    task, = await chat.tasks.list(None)
    assert task.title == "复习" and task.version == 1 and not task.planning.start


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["rename", "move"])
async def test_g10_g30_relink_checks_the_event_inside_the_write_lock(chat, monkeypatch, change):
    first = (await chat.create("面试", "14:00", "15:00", event=True))["task_refs"][0]
    later = (await chat.create("面试", "18:00", "19:00", event=True))["task_refs"][0]
    item = (await chat.call("tasks.create", {"title": "面试准备",
        "planning": {**plan("10:00", "11:00"), "related_task_id": first["id"]},
        "source_quote": chat.turn("请安排明天10点到11点的面试准备，关联到明天14点的面试")}))["task_refs"][0]
    service = PersonalTaskService(chat.tasks, timezone=ZoneInfo("UTC"), clock=lambda: chat.now)
    submit = chat.service.calendar.submit
    title = "复诊" if change == "rename" else "面试"

    async def change_before_submit(*args, **kwargs):
        original = (await chat.tasks.get_detail(later["id"]))[0].planning
        shifted = replace(original, event_time=replace(original.start, value=datetime.fromisoformat(at("19:00"))),
                          end_time=replace(original.end_time, value=datetime.fromisoformat(at("20:00"))))
        await service.update(later["id"], expected_version=1, title=title, description="", deadline=None,
                             planning=shifted if change == "move" else original)
        return await submit(*args, **kwargs)

    args = {"task_id": item["id"], "expected_version": 1, "mode": "direct",
            "patch": {"planning": {**plan("16:00", "17:00"), "related_task_id": later["id"]}},
            "source_quote": chat.turn("把面试准备关联到明天18点的面试，改到明天16点")}
    with monkeypatch.context() as patch:
        patch.setattr(chat.service.calendar, "submit", change_before_submit)
        refused = await chat.call("tasks.update", args, error="forbidden" if change == "rename" else "needs_confirmation")
    assert not refused["receipt_id"] and not refused["task_refs"] and not await chat.service.calendar.reviews("tool")
    row = (await chat.tasks.get_detail(item["id"]))[0]
    assert row.version == 1 and row.planning.related_task_id == first["id"]
    assert row.planning.start.value == datetime.fromisoformat(at("10:00"))
    start = "19点" if change == "move" else "18点"
    args["source_quote"] = chat.turn(f"把面试准备关联到明天{start}的{title}，改到明天16点")
    saved = await chat.call("tasks.update", args)
    assert await chat.call("tasks.update", args, replay=True) == saved
    row = (await chat.tasks.get_detail(item["id"]))[0]
    assert row.version == 2 and row.planning.related_task_id == later["id"]
    assert row.planning.start.value == datetime.fromisoformat(at("16:00"))


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["请查一下复习的安排", "先别安排复习", "请先预览复习", "暂缓安排复习"])
async def test_g06_g12_title_only_cannot_turn_an_inquiry_or_hold_into_a_commit(chat, words):
    chat.turn(words)
    result = await chat.call("tasks.create", {"title": "复习"}, error="needs_confirmation")
    assert not result["receipt_id"] and not await chat.tasks.list(None)
    assert not await chat.service.calendar.reviews("tool")


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["before", "after", "quote", "summary", "reschedule", "hold"])
async def test_g18_g28_a_hold_applies_to_the_full_feedback_even_outside_the_excerpt(chat, where):
    created = await chat.call("tasks.create", {"title": "材料", "source_quote": chat.turn("安排明天10点到11点的材料，跟进进度"),
        "planning": plan("10:00", "11:00"), "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
    key = created["task_refs"][0]["id"]
    instruction = "材料交了一半"
    fields = ["summary"]
    args = {"task_id": key, "expected_task_version": 1, "expected_followup_version": 1, "report": "updated",
            "update_fields": fields, "summary": "交了一半"}
    if where == "reschedule":
        instruction += "，改到明天15点"
        fields.append("scheduled_time")
        args["scheduled_time"] = {"kind": "datetime", "value": at("15:00")}
    if where != "summary":
        instruction += "，把联系下限改到明天9点"
        fields.append("contact_after")
        args["contact_after"] = at("09:00")
    hold = "暂缓执行" if where == "hold" else "先别执行"
    words = chat.turn(hold + "，" + instruction if where == "before" else instruction + "，" + hold)
    args["source_quote"] = instruction if where == "quote" else words
    failed = await chat.call("followups.feedback", args, error="needs_confirmation")
    assert not failed["receipt_id"] and not await chat.service.calendar.reviews("tool")
    assert (await chat.tasks.get_detail(key))[0].version == 1
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT version,contact_after FROM attentions WHERE task_id=?", (key,)).fetchone() == (1, None)
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
    args["source_quote"] = chat.turn(instruction)
    saved = await chat.call("followups.feedback", args)
    assert await chat.call("followups.feedback", args, replay=True) == saved
    assert saved["data"]["detail"]["arrangement"]["contact_after"] == args.get("contact_after")
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_g06_g20_moving_a_dated_deadline_cannot_move_the_task(chat):
    created = await chat.call("tasks.create", {"title": "材料", "source_quote": chat.turn("安排明天10点到11点的材料，后天截止"),
        "planning": plan("10:00", "11:00"), "deadline": "2032-04-07"})
    key = created["task_refs"][0]["id"]
    args = {"task_id": key, "expected_version": 1, "source_quote": chat.turn("把材料的后天截止改到明天14点"),
            "patch": {"planning": plan("14:00", "15:00")}}
    denied = await chat.call("tasks.update", args, error="needs_confirmation")
    assert not denied["receipt_id"] and not await chat.service.calendar.reviews("tool")
    item = (await chat.tasks.get_detail(key))[0]
    assert item.version == 1 and item.planning.start.value == datetime.fromisoformat(at("10:00"))
    args.update(source_quote=chat.turn("把材料的截止改到明天14点"), patch={"deadline": at("14:00")})
    saved = await chat.call("tasks.update", args)
    assert await chat.call("tasks.update", args, replay=True) == saved
    item = (await chat.tasks.get_detail(key))[0]
    assert item.version == 2 and item.deadline.value == datetime.fromisoformat(at("14:00"))
    assert item.planning.start.value == datetime.fromisoformat(at("10:00"))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["direct", "preview"])
@pytest.mark.parametrize("has_due", [False, True])
async def test_g06_g20_moving_an_item_cannot_omit_the_requested_due_date(chat, mode, has_due):
    initial = {"title": "材料", "planning": plan("10:00", "11:00")}
    if has_due:
        initial["deadline"] = "2032-04-06"
    initial["source_quote"] = chat.turn("安排明天10点到11点的材料" + ("，明天截止" if has_due else ""))
    key = (await chat.call("tasks.create", initial))["task_refs"][0]["id"]
    before = await chat.tasks.get_detail(key)
    args = {"task_id": key, "expected_version": 1, "source_quote": chat.turn("把材料改到明天15点并后天截止"),
            "mode": mode, "patch": {"planning": plan("15:00", "16:00")}}
    failed = await chat.call("tasks.update", args, error="forbidden")
    assert not failed["receipt_id"] and await chat.tasks.get_detail(key) == before
    assert not await chat.service.calendar.reviews("tool")
    args.update(mode="direct", patch={**args["patch"], "deadline": "2032-04-07"})
    saved = await chat.call("tasks.update", args)
    assert await chat.call("tasks.update", args, replay=True) == saved
    row = (await chat.tasks.get_detail(key))[0]
    assert row.version == 2 and row.planning.start.value == datetime.fromisoformat(at("15:00"))
    assert row.deadline.value.isoformat() == "2032-04-07"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["direct", "preview", "create", "implicit", "retain", "omit"])
async def test_g30_link_requires_the_full_event_title_not_a_substring(chat, mode):
    week = (await chat.create("周会", "14:00", "15:00", event=True))["task_refs"][0]
    short = (await chat.create("面试", "18:00", "19:00", event=True))["task_refs"][0]
    exact = (await chat.create("技术面试", "19:00", "20:00", event=True))["task_refs"][0]
    proposed = {**plan("16:00", "17:00"), "related_task_id": short["id"]}
    if mode in ("create", "implicit"):
        method = "tasks.create"
        text = "安排明天16点到17点技术面试材料" if mode == "implicit" else "安排明天16点到17点材料，关联到技术面试"
        args = {"title": "材料", "planning": proposed, "source_quote": chat.turn(text)}
    else:
        method = "tasks.update"
        original = short if mode in ("retain", "omit") else week
        if mode == "omit":
            proposed.pop("related_task_id")
        task = await chat.call("tasks.create", {"title": "材料",
            "source_quote": chat.turn("安排明天10点到11点材料，关联到" + original["title"]),
            "planning": {**plan("10:00", "11:00"), "related_task_id": original["id"]}})
        args = {"task_id": task["task_refs"][0]["id"], "expected_version": 1,
                "mode": "preview" if mode == "preview" else "direct",
                "source_quote": chat.turn("把材料关联到技术面试，改到明天16点"), "patch": {"planning": proposed}}
    before = await chat.tasks.list(None)
    failed = await chat.call(method, args, error="needs_confirmation")
    assert not failed["receipt_id"] and await chat.tasks.list(None) == before
    assert not await chat.service.calendar.reviews("tool")
    proposed["related_task_id"] = exact["id"]
    if mode == "preview":
        args["mode"] = "direct"
    saved = await chat.call(method, args)
    assert await chat.call(method, args, replay=True) == saved
    item, = [row for row in await chat.tasks.list(None) if row.title == "材料"]
    assert item.planning.related_task_id == exact["id"] and item.version == (1 if method == "tasks.create" else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("move", [True, False])
async def test_g18_g28_feedback_cannot_drop_a_stated_due_date(chat, move):
    created = await chat.call("tasks.create", {"title": "材料", "source_quote": chat.turn("安排明天10点到11点的材料，跟进进度"),
        "planning": plan("10:00", "11:00"), "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
    key = created["task_refs"][0]["id"]
    quote = chat.turn("材料交了一半，" + ("改到明天15点并" if move else "") + "后天截止")
    fields = ["summary"]
    args = {"task_id": key, "expected_task_version": 1, "expected_followup_version": 1, "report": "updated",
            "update_fields": fields, "summary": "交了一半", "source_quote": quote}
    if move:
        fields.append("scheduled_time")
        args["scheduled_time"] = {"kind": "datetime", "value": at("15:00")}
    before = await chat.tasks.get_detail(key)
    denied = await chat.call("followups.feedback", args, error="forbidden")
    assert not denied["receipt_id"] and await chat.tasks.get_detail(key) == before
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
    fields.append("deadline")
    args["deadline"] = {"kind": "date", "value": "2032-04-07"}
    saved = await chat.call("followups.feedback", args)
    assert await chat.call("followups.feedback", args, replay=True) == saved
    task = (await chat.tasks.get_detail(key))[0]
    assert task.version == 2 and task.deadline.value.isoformat() == "2032-04-07"
    assert task.planning.start.value == datetime.fromisoformat(at("15:00" if move else "10:00"))
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["other", "omit", "masked", "other_scheduled"])
async def test_g18_g28_feedback_must_match_subject_and_requested_move(chat, bad):
    ids = {}
    for name, start, end in (("材料", "10:00", "11:00"), ("写作", "11:00", "12:00")):
        created = await chat.call("tasks.create", {"title": name, "planning": plan(start, end),
            "source_quote": chat.turn(f"安排明天{start}到{end}的{name}，跟进进度"),
            "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
        ids[name] = created["task_refs"][0]["id"]
    before = await chat.tasks.list(None)
    words = "材料交了一半，" + ("改到明天15点并" if bad != "other" else "") + "后天截止"
    args = {"task_id": ids["写作"] if bad.startswith("other") else ids["材料"],
            "expected_task_version": 1, "expected_followup_version": 1, "report": "updated",
            "update_fields": ["summary", "deadline"], "summary": "交了一半",
            "deadline": {"kind": "date", "value": "2032-04-07"}, "source_quote": chat.turn(words)}
    moved = {"kind": "datetime", "value": at("15:00")}
    if bad in ("masked", "other_scheduled"):
        args["scheduled_time"] = moved
    if bad == "other_scheduled":
        args["update_fields"].append("scheduled_time")
    denied = await chat.call("followups.feedback", args, error="forbidden")
    assert not denied["receipt_id"] and not denied["task_refs"] and not await chat.service.calendar.reviews("tool")
    assert await chat.tasks.list(None) == before
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
        assert db.execute("SELECT version FROM attentions").fetchall() == [(1,), (1,)]
    args["task_id"] = ids["材料"]
    if bad != "other":
        args.update(scheduled_time=moved, update_fields=["summary", "deadline", "scheduled_time"])
    saved = await chat.call("followups.feedback", args)
    assert await chat.call("followups.feedback", args, replay=True) == saved
    main, other = [(await chat.tasks.get_detail(ids[name]))[0] for name in ("材料", "写作")]
    assert main.version == 2 and main.deadline.value.isoformat() == "2032-04-07"
    assert main.planning.start.value == datetime.fromisoformat(at("10:00" if bad == "other" else "15:00"))
    assert other.version == 1 and not other.deadline
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous", [True, False])
async def test_g18_g28_feedback_separates_original_target_from_new_dates_and_null_moves(chat, ambiguous):
    slots = [(6, "10:00", "11:00"), (7, "11:00", "12:00")] if ambiguous else [(6, "10:00", None)]
    ids = []
    for day, start, end in slots:
        when = ("明天" if day == 6 else "后天") + start + ("到" + end if end else "")
        created = await chat.call("tasks.create", {"title": "材料", "planning": plan(start, end, day=day),
            "source_quote": chat.turn(f"安排{when}的材料，跟进进度"),
            "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
        ids.append(created["task_refs"][0]["id"])
    before = await chat.tasks.list(None)
    words = "材料交了一半，" + ("" if ambiguous else "改到明天15点并") + "后天截止"
    args = {"task_id": ids[-1], "expected_task_version": 1, "expected_followup_version": 1,
            "report": "updated", "source_quote": chat.turn(words), "update_fields": ["summary", "deadline"],
            "summary": "交了一半", "deadline": {"kind": "date", "value": "2032-04-07"}}
    if not ambiguous:
        args["update_fields"].append("scheduled_time")
        args["scheduled_time"] = None
    denied = await chat.call("followups.feedback", args, error="needs_confirmation" if ambiguous else "forbidden")
    assert not denied["receipt_id"] and not denied["task_refs"] and not await chat.service.calendar.reviews("tool")
    assert await chat.tasks.list(None) == before
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
        assert db.execute("SELECT version FROM attentions").fetchall() == [(1,)] * len(ids)
    if ambiguous:
        args.update(task_id=ids[0], source_quote=chat.turn("明天10点的" + words))
    else:
        args["scheduled_time"] = {"kind": "datetime", "value": at("15:00")}
    saved = await chat.call("followups.feedback", args)
    assert await chat.call("followups.feedback", args, replay=True) == saved
    task = (await chat.tasks.get_detail(ids[0]))[0]
    assert task.version == 2 and task.deadline.value.isoformat() == "2032-04-07"
    assert task.planning.start.value == datetime.fromisoformat(at("10:00" if ambiguous else "15:00"))
    if ambiguous:
        assert (await chat.tasks.get_detail(ids[1]))[0].version == 1
    else:
        assert task.planning.end_time is None
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_g04_g19_a_move_cannot_clear_a_start_only_task_without_explicit_release(chat):
    created = await chat.call("tasks.create", {"title": "材料", "planning": plan("10:00"),
        "source_quote": chat.turn("安排明天10点的材料")})
    key = created["task_refs"][0]["id"]
    args = {"task_id": key, "expected_version": 1, "patch": {"planning": {"scheduled_time": None}},
            "source_quote": chat.turn("把材料改到明天15点")}
    before = await chat.tasks.get_detail(key)
    denied = await chat.call("tasks.update", args, error="forbidden")
    assert not denied["receipt_id"] and await chat.tasks.get_detail(key) == before
    args["source_quote"] = chat.turn("清空材料的执行时间")
    saved = await chat.call("tasks.update", args)
    assert await chat.call("tasks.update", args, replay=True) == saved
    task = (await chat.tasks.get_detail(key))[0]
    assert task.version == 2 and task.planning.start is None


@pytest.mark.asyncio
@pytest.mark.parametrize("same_name", [True, False])
async def test_g18_g28_old_followup_request_cannot_override_an_explicit_original_time(chat, same_name):
    ids = []
    slots = [(6, "明天10点", "10:00")] if same_name else []
    for day, when, start in [*slots, (7, "后天11点", "11:00")]:
        created = await chat.call("tasks.create", {"title": "材料", "planning": plan(start, day=day),
            "source_quote": chat.turn(f"安排{when}的材料，跟进进度"),
            "followup": {"agreement": "跟进进度", "source_quote": "跟进进度"}})
        ids.append(created["task_refs"][0]["id"])
    chat.turn("后天11点的材料还要反馈")
    pending = (await chat.call("requests.save", {"kind": "followup", "summary": "材料待反馈", "source_refs": [],
        "payload": {"intent_args": {"action": "followup", "task_id": ids[-1]}, "missing_fields": ["进展"],
                    "selected_task_ids": [ids[-1]], "candidate_task_ids": [], "temporal_values": []}}))["data"]["request"]
    before = await chat.tasks.list(None)
    args = {"task_id": ids[-1], "expected_task_version": 1, "expected_followup_version": 1, "report": "updated",
            "source_quote": chat.turn("明天10点的材料交了一半，后天截止"), "summary": "交了一半",
            "update_fields": ["summary", "deadline"], "deadline": {"kind": "date", "value": "2032-04-07"}}
    binding = {"request_id": pending["id"], "expected_request_version": pending["version"]}
    denied = await chat.call("followups.feedback", {**args, **binding}, error="needs_confirmation")
    assert not denied["receipt_id"] and not denied["task_refs"] and await chat.tasks.list(None) == before
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
        assert db.execute("SELECT version FROM attentions").fetchall() == [(1,)] * len(ids)
    if same_name:
        correct = {**args, "task_id": ids[0]}
        saved = await chat.call("followups.feedback", correct)
        assert await chat.call("followups.feedback", correct, replay=True) == saved
        assert (await chat.tasks.get_detail(ids[0]))[0].version == 2
    assert (await chat.tasks.get_detail(ids[-1]))[0].version == 1
    assert (await chat.call("requests.get", {"id": pending["id"]}))["data"]["request"] == pending
    # 本轮没有另指对象时，仍能接续原询问，且重送不会重复结案或记进展。
    reply = {**args, **binding, "source_quote": chat.turn("材料交了一半，后天截止")}
    saved = await chat.call("followups.feedback", reply)
    assert await chat.call("followups.feedback", reply, replay=True) == saved
    resolved = (await chat.call("requests.get", {"id": pending["id"]}))["data"]["request"]
    assert (resolved["status"], resolved["version"], resolved["result_refs"]) == ("resolved", 2, [ids[-1]])
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM task_progress").fetchone()[0] == len(ids)
        assert db.execute("SELECT version FROM attentions").fetchall() == [(2,)] * len(ids)
