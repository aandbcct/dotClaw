"""多项安排、重排、冲突与普通批量回归。"""

import pytest

from dotclaw.assistant.calendar_access import FOREGROUND
from dotclaw.runtime.domain.facts import ToolCall
from dotclaw.runtime.domain.tool_recovery import ToolCallKind, ToolCallLedger, ToolCallRecord, ToolCallState
from dotclaw.tools.decorator import ToolPolicy
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.policy import PolicyDecision, PolicyEngine, default_policy_scope

from .test_calendar_tools import at, chat, decision, plan


def plan_args(quote, *, mode="preview"):
    return {"stage": "proposed", "summary": "两项安排", "source_quote": quote, "mode": mode,
            "items": [{"title": "复习", "planning": plan("10:00", "11:00")},
                      {"title": "写作", "planning": plan("11:00", "12:00")}]}


def apply_args(result):
    request = result["data"]["request"]
    args = {"request_id": request["id"], "expected_version": request["version"]}
    if request["proposal_hash"]:
        args["proposal_hash"] = request["proposal_hash"]
    return args


def move(task, start, end):
    return {"action": "update", "task_id": task["id"], "expected_version": task["version"],
            "patch": {"planning": plan(start, end)}}


def batch_args(quote, items, *, direct=False, **options):
    return {"summary": "更新安排", "mode": "calendar", "items": items, "direct": direct,
            "source_quote": quote, **options}


@pytest.mark.asyncio
async def test_g11_plan_edit_old_version_invalid_and_failed_reminder_rolls_back(chat):
    draft = await chat.call("plans.save", plan_args(chat.turn("给我一份复习和写作的计划")))
    await chat.show(draft["calendar_review"])
    quote = chat.turn("写作加一个今天上午的提醒")
    args = {**plan_args(quote), **apply_args(draft)}
    args["items"][1]["reminders"] = [{"kind": "at", "at": at("10:00", 5)}]
    revised = await chat.call("plans.save", args)
    await chat.show(revised["calendar_review"])
    chat.turn("确认执行")
    await chat.call("plans.apply", apply_args(draft), error="request_conflict")
    await chat.call("plans.apply", apply_args(revised), error="invalid_time")
    assert not await chat.tasks.list(None)
    assert (await chat.service._repository.get_operation(chat.context.idempotency_key)).result.outcome == "failed"
    quote = chat.turn("取消那个提醒")
    repaired = await chat.call("plans.save", {**plan_args(quote), **apply_args(revised)})
    await chat.show(repaired["calendar_review"])
    chat.turn("确认按方案办")
    applied = await chat.call("plans.apply", apply_args(repaired))
    assert await chat.call("plans.apply", apply_args(repaired), replay=True) == applied
    assert len(applied["task_refs"]) == len(await chat.tasks.list(None)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("text,direct", [("把复习和写作直接排进本周", True),
                                          ("仅规划复习和写作，不要执行", False),
                                          ("把复习直接排进本周", False)])
async def test_g12_g26_full_utterance_limits_direct_group(chat, text, direct):
    draft = await chat.call("plans.save", plan_args(chat.turn(text), mode="direct"))
    if direct:
        assert draft["calendar_review"] is None
        applied = await chat.call("plans.apply", apply_args(draft))
        assert len(applied["task_refs"]) == 2
    else:
        assert draft["calendar_review"] is not None
        await chat.call("plans.apply", apply_args(draft), error="review_not_presented")
        chat.turn("好的")
        await chat.show(draft["calendar_review"])
        await chat.call("plans.apply", apply_args(draft), error="forbidden")
        chat.turn("为什么要执行？")
        await chat.call("plans.apply", apply_args(draft), error="forbidden")
        assert not await chat.tasks.list(None)


@pytest.mark.asyncio
async def test_g13_g31_swap_specified_times_atomic_or_stale(chat):
    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("锻炼", "11:00", "12:00"))["task_refs"][0]
    quote = chat.turn("把阅读改到明天11点，锻炼改到明天10点")
    items = [move(first, "11:00", "12:00"), move(second, "10:00", "11:00")]
    await chat.call("batch.prepare", {"summary": "交换", "items": items}, error="invalid_arguments")
    saved = await chat.call("batch.prepare", batch_args(quote, items, direct=True))
    assert saved["calendar_review"] is None
    assert saved["data"]["request"]["status"] == "awaiting_confirmation"
    result = await chat.call("batch.apply", apply_args(saved))
    assert [ref["version"] for ref in result["task_refs"]] == [2, 2]
    assert [c["after"]["start"] for c in result["calendar_receipt"]["changes"]] == [at("11:00"), at("10:00")]
    first, second = result["task_refs"]
    quote = chat.turn("把阅读和锻炼重新排好")
    saved = await chat.call("batch.prepare", batch_args(quote, [
        move(first, "13:00", "14:00"), move(second, "14:00", "15:00")]))
    await chat.show(saved["calendar_review"])
    chat.turn("锻炼改个标题")
    await chat.call("tasks.update", {"task_id": second["id"], "expected_version": 2, "patch": {"title": "健身"}})
    chat.turn("确认")
    await chat.call("batch.apply", apply_args(saved), error="version_conflict")
    assert (await chat.tasks.get_detail(first["id"]))[0].version == 2


@pytest.mark.asyncio
async def test_g31_lock_one_retires_batch_and_needs_new_single_presentation(chat):
    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("锻炼", "11:00", "12:00"))["task_refs"][0]
    quote = chat.turn("把阅读和锻炼直接重新排好")
    items = [move(first, "14:00", "15:00"), move(second, "15:00", "16:00")]
    saved = await chat.call("batch.prepare", batch_args(quote, items, direct=True))
    old = saved["calendar_review"]
    assert old and len(old["changes"]) == 2
    await chat.call("batch.apply", apply_args(saved), error="review_not_presented")
    await chat.show(old)
    quote = chat.turn("锁定锻炼，阅读重新排")
    args = {k: v for k, v in items[0].items() if k != "action"}
    preview = await chat.call("tasks.update", {**args, "mode": "preview", "source_quote": quote,
        "locked_task_ids": [second["id"]], "review_id": old["request_id"], "review_version": old["version"]})
    card = preview["calendar_review"]
    assert card["request_id"] != old["request_id"] and card["version"] == 1
    assert any("锁定" in message and "锻炼" in message for message in card["risks"])
    assert (await chat.service._repository.get_request("personal", old["request_id"])).status == "abandoned"
    await chat.call("batch.apply", apply_args(saved), error="request_conflict")
    await chat.show(card)
    chat.turn("确认按新方案办")
    result = await chat.call("calendar.resolve", decision(card, "accept_change"))
    assert result["task_refs"][0]["id"] == first["id"]
    assert (await chat.tasks.get_detail(second["id"]))[0].version == 1


@pytest.mark.asyncio
async def test_g25_priority_lock_and_separate_acceptance_of_reduced_scope(chat):
    locked = (await chat.create("晚课", "19:00", "20:00"))["task_refs"][0]
    quote = chat.turn("规划复习和写作，写作优先，还要连续两小时练琴，锁定晚课")
    args = {"stage": "proposed", "summary": "晚间计划", "source_quote": quote,
            "locked_task_ids": [locked["id"]], "constraints": {"from": at("18:00"), "until": at("21:00")},
            "items": [{"title": name, "planning": {"scheduled_time": None}, "priority": priority,
                       "constraints": {"duration_minutes": duration}} for name, priority, duration in (
                ("复习", "low", 60), ("写作", "high", 60), ("练琴", "normal", 120))]}
    result = await chat.call("plans.save", args)
    card = result["calendar_review"]
    assert [c["after"]["start"] if c["after"] else None for c in card["changes"]] == [at("20:00"), at("18:00"), None]
    assert any("练琴" in risk and "连续" in risk for risk in card["risks"])
    assert card["decisions"] == ["abandon"]
    await chat.show(card)
    quote = chat.turn("把写作延长为两小时")
    revised = {**args, **apply_args(result), "source_quote": quote}
    revised["items"][1]["constraints"]["duration_minutes"] = 120
    revised.pop("locked_task_ids")
    revised.pop("constraints")
    later = await chat.call("plans.save", revised)
    assert any("锁定" in risk for risk in later["calendar_review"]["risks"])
    await chat.show(later["calendar_review"])
    quote = chat.turn("同意")
    await chat.call("plans.apply", apply_args(later), error="request_conflict")
    reduced = {**revised, **apply_args(later), "items": revised["items"][:1], "source_quote": quote}
    await chat.call("plans.save", reduced, error="forbidden")
    reduced["source_quote"] = chat.turn("只办可排的复习")
    final = await chat.call("plans.save", reduced)
    assert any("本版不办理" in r and "写作" in r and "练琴" in r for r in final["calendar_review"]["risks"])
    await chat.show(final["calendar_review"])
    await chat.call("plans.apply", apply_args(final), error="forbidden")
    assert len(await chat.tasks.list(None)) == 1
    chat.turn("接受新版")
    saved = await chat.call("plans.apply", apply_args(final))
    assert [task["title"] for task in saved["task_refs"]] == ["复习"]
    assert (await chat.tasks.get_detail(locked["id"]))[0].version == 1


@pytest.mark.asyncio
async def test_g27_other_run_denial_invalidates_digest_and_child_approval_is_independent(chat):
    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("锻炼", "11:00", "12:00"))["task_refs"][0]
    quote = chat.turn("请重新安排阅读和锻炼")
    items = [move(first, "14:00", "15:00"), move(second, "15:00", "16:00")]
    saved = await chat.call("batch.prepare", batch_args(quote, items))
    await chat.show(saved["calendar_review"])
    args = apply_args(saved)
    chat.turn("确认执行")
    run = chat.context.agentrun_id
    call = ToolCall(call_id="approval", name="builtin.assistant.batch.apply", arguments=args)
    record = ToolCallRecord(run_id=run, call=call, source_message_id="reply", ordinal=0, kind=ToolCallKind.ORDINARY,
        state=ToolCallState.WAITING_APPROVAL, approval_id="a")
    chat.runs.ledgers[run] = ToolCallLedger(scope=FOREGROUND, run_id=run, revision=1, calls=(record,))
    await chat.call("batch.apply", args, error="request_conflict")
    rejected = ToolCallRecord(run_id=run, call=call, source_message_id="reply", ordinal=0, kind=ToolCallKind.ORDINARY,
        state=ToolCallState.PENDING, approval_id="a", approval_decision=False)
    chat.runs.ledgers[run] = ToolCallLedger(scope=FOREGROUND, run_id=run, revision=2, calls=(rejected,))
    await chat.service.reconcile_controls("personal")
    await chat.service.reconcile_controls("personal")
    draft = await chat.service._repository.get_request("personal", args["request_id"])
    assert draft.status == "awaiting_input" and draft.version == 2
    assert draft.proposal_hash is None and draft.payload.calendar_review.reason == "rejected"
    quote = chat.turn("阅读改到17点，锻炼照原草案")
    items[0] = move(first, "17:00", "18:00")
    revised = await chat.call("batch.prepare", batch_args(quote, items, request_id=draft.id, expected_request_version=2))
    assert apply_args(revised)["proposal_hash"] != args["proposal_hash"]
    await chat.show(revised["calendar_review"])
    chat.turn("确认执行")
    await chat.call("batch.apply", args, error="request_conflict")
    policy = default_policy_scope()
    policy.global_rules[ToolPolicy.ASSISTANT_WRITE.value] = PolicyDecision.ASK
    policy.agent_rules[ToolPolicy.ASSISTANT_WRITE.value] = PolicyDecision.ALLOW
    chat.service.calendar_tools.executor = ToolExecutor(chat.registry, policy_engine=PolicyEngine(policy))
    chat.context.approved = True
    await chat.call("batch.apply", apply_args(revised), error="approval_required")
    chat.service.calendar_tools.executor = chat.executor
    chat.context.available_tool_names = tuple(n for n in chat.context.available_tool_names if not n.endswith("tasks.update"))
    await chat.call("batch.apply", apply_args(revised), error="forbidden")
    assert (await chat.tasks.get_detail(second["id"]))[0].version == 1
    chat.turn("确认执行")
    await chat.call("batch.apply", apply_args(revised))
    assert (await chat.tasks.get_detail(second["id"]))[0].version == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("modified", [True, False])
async def test_g33_undo_entire_creation_rechecks_every_write_guard(chat, modified):
    result = await chat.call("plans.save", plan_args(chat.turn("把复习和写作都直接排进本周"), mode="direct"))
    created = await chat.call("plans.apply", apply_args(result))
    items = [{"action": "status", "status": "cancelled", "task_id": task["id"], "expected_version": 1}
             for task in created["task_refs"]]
    quote = chat.turn("撤销刚才两项安排")
    undo = await chat.call("batch.prepare", batch_args(quote, items, undo_of=created["receipt_id"]))
    await chat.show(undo["calendar_review"])
    if modified:
        chat.turn("修改写作标题")
        await chat.call("tasks.update", {"task_id": items[1]["task_id"], "expected_version": 1,
                                  "patch": {"title": "写作练习"}})
    chat.turn("同意撤销")
    await chat.call("batch.apply", apply_args(undo), error="version_conflict" if modified else None)
    for item in items:
        assert (await chat.tasks.get_detail(item["task_id"]))[0].status == ("pending" if modified else "cancelled")
