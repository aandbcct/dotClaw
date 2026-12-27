"""多项安排、重排、冲突与普通批量回归。"""

from hashlib import sha256
import json
import sqlite3

import pytest

from dotclaw.assistant.calendar_access import FOREGROUND
from dotclaw.assistant.models import AssistantProposal
from dotclaw.assistant.schemas import BatchApplyInput
from dotclaw.runtime.domain.facts import ToolCall
from dotclaw.runtime.domain.tool_recovery import ToolCallKind, ToolCallLedger, ToolCallRecord, ToolCallState
from dotclaw.tools.decorator import ToolPolicy
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.policy import PolicyDecision, PolicyEngine, default_policy_scope

from .calendar_support import at, chat, decision, plan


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
                                          ("把复习直接排进本周", False),
                                          ("把复习、写作和练琴直接排进本周", False),
                                          ("把练琴、复习和写作都直接排进本周", False),
                                          ("把复习和写作这三项直接排进本周", False)])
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
        for answer in ("为什么要执行？", "确认收到邮件", "我同意撤销", "同意另一个计划", "确认复习", "只确认写作"):
            chat.turn(answer)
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
    assert any("锁定" in message and "锻炼" in message for message in card["impacts"])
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
    assert any("锁定" in risk and "晚课" in risk and "19:00" in risk and "20:00" in risk
               for risk in later["calendar_review"]["impacts"])
    await chat.show(later["calendar_review"])
    quote = chat.turn("同意")
    await chat.call("plans.apply", apply_args(later), error="request_conflict")
    reduced = {**revised, **apply_args(later), "items": revised["items"][:1], "source_quote": quote}
    await chat.call("plans.save", reduced, error="forbidden")
    reduced["source_quote"] = chat.turn("只办可排的复习")
    final = await chat.call("plans.save", reduced)
    assert any("本版不办理" in r and "写作" in r and "练琴" in r for r in final["calendar_review"]["impacts"])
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
    await chat.call("batch.apply", apply_args(revised), approve=True, error="approval_required")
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
    for text in ("不要撤销刚才两项安排", "撤销刚才的复习", "撤销刚才三项安排"):
        await chat.call("batch.prepare", batch_args(chat.turn(text), items,
                        undo_of=created["receipt_id"]), error="forbidden")
    assert not await chat.service.calendar.reviews("tool")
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


@pytest.mark.asyncio
async def test_g10_g27_batch_new_conflict_reverts_and_rebuilds_only_after_recheck(chat):
    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("锻炼", "11:00", "12:00"))["task_refs"][0]
    quote = chat.turn("请重新安排阅读和锻炼")
    items = [move(first, "14:00", "15:00"), move(second, "15:00", "16:00")]
    result = await chat.call("batch.prepare", batch_args(quote, items))
    await chat.show(result["calendar_review"])
    meeting = (await chat.create("组会", "14:00", "15:00"))["task_refs"][0]
    chat.turn("确认执行")
    args = apply_args(result)
    run = chat.context.agentrun_id
    record = ToolCallRecord(run_id=run, call=ToolCall(call_id=f"call-{chat.calls + 1}",
        name="builtin.assistant.batch.apply", arguments=args), source_message_id="reply", ordinal=0,
        kind=ToolCallKind.ORDINARY, state=ToolCallState.PENDING)
    chat.runs.ledgers[run] = ToolCallLedger(scope=FOREGROUND, run_id=run, revision=1, calls=(record,))
    conflict = await chat.call("batch.apply", args, error="review_changed")
    card = conflict["calendar_review"]
    assert card["version"] == 2 and "accept_overlap" in card["decisions"]
    request = await chat.service._repository.get_request("personal", args["request_id"])
    assert request.status == "awaiting_input" and request.proposal is None
    await chat.show(card)
    chat.turn("取消组会")
    await chat.call("tasks.status", {"task_id": meeting["id"], "expected_version": 1, "status": "cancelled"})
    chat.turn("保留重叠")
    changed = await chat.call("calendar.resolve", decision(card), error="review_changed")
    assert changed["operation"] == "calendar.resolve"
    next_review = changed["calendar_review"]
    assert next_review["version"] == 3 and "accept_change" in next_review["decisions"]
    await chat.show(next_review)
    request = await chat.service._repository.get_request("personal", args["request_id"])
    assert request.status == "awaiting_confirmation" and request.proposal_hash
    chat.turn("接受新版")
    await chat.call("batch.apply", args, error="request_conflict")
    saved = await chat.call("batch.apply", {"request_id": request.id, "expected_version": 3, "proposal_hash": request.proposal_hash})
    assert len(saved["task_refs"]) == 2


@pytest.mark.asyncio
async def test_g29_twenty_sources_including_acceptance_no_partial_on_twenty_first(chat):
    saved = await chat.call("plans.save", plan_args(chat.turn("准备复习和写作计划")))
    for number in range(2, 21):
        await chat.show(saved["calendar_review"])
        quote = chat.turn(f"请修订这两项的说明，第{number}版")
        saved = await chat.call("plans.save", {**plan_args(quote), **apply_args(saved)})
    assert len(saved["data"]["request"]["source_refs"]) == 20
    card = saved["calendar_review"]
    await chat.show(card)
    chat.turn("确认执行")
    await chat.call("plans.apply", apply_args(saved), error="review_too_large")
    assert not await chat.tasks.list(None)
    request = await chat.service._repository.get_request("personal", card["request_id"])
    assert request.version == 20 and request.status == "awaiting_input"
    chat.turn("放弃")
    await chat.call("calendar.resolve", decision(card, "abandon"))
    assert (await chat.service._repository.get_request("personal", card["request_id"])).status == "abandoned"


@pytest.mark.asyncio
async def test_g31_swapped_target_times_do_not_authorize_direct_moves(chat):
    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("锻炼", "11:00", "12:00"))["task_refs"][0]
    quote = chat.turn("把阅读改到明天15点，锻炼改到明天14点")
    proposal = await chat.call("batch.prepare", batch_args(quote, [
        move(first, "14:00", "15:00"), move(second, "15:00", "16:00")], direct=True))
    assert proposal["calendar_review"] is not None
    await chat.call("batch.apply", apply_args(proposal), error="review_not_presented")
    assert (await chat.tasks.get_detail(first["id"]))[0].version == 1


@pytest.mark.asyncio
async def test_g12_no_single_item_bypass_of_a_pending_plan_and_no_unrelated_review(chat):
    draft = await chat.call("plans.save", plan_args(chat.turn("给我一份复习和写作的计划")))
    quote = chat.turn("把复习和写作直接排好")
    create = {"title": "复习", "source_quote": quote, "planning": plan("10:00", "11:00")}
    await chat.call("tasks.create", create, error="request_conflict")
    await chat.show(draft["calendar_review"])
    request = draft["data"]["request"]
    await chat.call("tasks.create", {**create, "review_id": request["id"], "review_version": request["version"]},
                    error="forbidden")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", [True, False])
async def test_g20_g27_original_tool_handles_separate_approval_for_exact_review(chat, rejected):
    await chat.create("组会", "14:30", "15:30")
    task = (await chat.create("面试", "10:00", "11:00", event=True))["task_refs"][0]
    quote = chat.turn("面试改到明天15点")
    edit = {"task_id": task["id"], "expected_version": 1, "source_quote": quote,
            "patch": {"planning": plan("15:00", event=True)}}
    review = (await chat.call("tasks.update", edit, error="calendar_conflict"))["calendar_review"]
    await chat.show(review)
    quote = chat.turn("保留重叠")
    policy = default_policy_scope()
    policy.global_rules[ToolPolicy.ASSISTANT_WRITE.value] = PolicyDecision.ASK
    policy.agent_rules[ToolPolicy.ASSISTANT_WRITE.value] = PolicyDecision.ALLOW
    executor = ToolExecutor(chat.registry, policy_engine=PolicyEngine(policy))
    chat.service.calendar_tools.executor = executor
    await chat.call("calendar.resolve", decision(review), approve=True, error="approval_required")
    command = {**edit, "source_quote": quote, "review_id": review["request_id"],
               "review_version": review["version"], "decision": "accept_overlap"}
    await chat.call("tasks.update", {**command, "patch": {"planning": plan("16:00", event=True)}}, error="forbidden")
    name = "builtin.assistant.tasks.update"
    chat.context.tool_call_id, chat.context.idempotency_key = "separate", "approve-orig"
    prompt = await executor.execute_for_runtime(name, command, chat.context, approved=False)
    assert prompt.approval_required and (await chat.tasks.get_detail(task["id"]))[0].version == 1
    if rejected:
        run = chat.context.agentrun_id
        call = ToolCall(call_id="separate", name=name, arguments=command)
        record = ToolCallRecord(run_id=run, call=call, source_message_id="reply", ordinal=0,
            kind=ToolCallKind.ORDINARY, state=ToolCallState.PENDING, approval_id="a", approval_decision=False)
        chat.runs.ledgers[run] = ToolCallLedger(scope=FOREGROUND, run_id=run, revision=1, calls=(record,))
        await chat.service.reconcile_controls("personal")
        chat.turn("确认保留重叠")
        await chat.call("tasks.update", command, error="request_conflict")
        assert (await chat.tasks.get_detail(task["id"]))[0].version == 1
    else:
        missing = await executor.execute_for_runtime(name, command, chat.context, approved=True)
        assert missing.is_error and json.loads(missing.output)["error"]["code"] == "policy_denied"
        assert (await chat.tasks.get_detail(task["id"]))[0].version == 1
        chat.context.approved = True
        chat.context.approval_operation_keys = prompt.approval_operation_keys
        done = await executor.execute_for_runtime(name, command, chat.context, approved=True)
        assert not done.is_error and not done.approval_required, done.output
        again = await executor.execute_for_runtime(name, command, chat.context, approved=True)
        assert done.output == again.output
        assert (await chat.tasks.get_detail(task["id"]))[0].version == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["accepted", "hidden", "more", "different", "multiple"])
async def test_g12_g26_only_the_single_displayed_set_can_be_scheduled_by_reference(chat, scenario):
    tasks = []
    for title in ["复习", "写作", "阅读"]:
        chat.turn("记下" + title)
        tasks.append((await chat.call("tasks.create", {"title": title}))["task_refs"][0])
    first, second, other = tasks
    items = [move(first, "10:00", "11:00"), move(second, "11:00", "12:00")]
    chat.turn("看看复习和写作这两项怎么排")
    preview = await chat.call("calendar.check", {"changes": items})
    suggestion = preview["calendar_suggestion"]
    assert len(suggestion["changes"]) == 2 and not suggestion["decisions"]
    if scenario != "hidden":
        await chat.show(suggestion)
    if scenario == "multiple":
        other_items = [items[0], move(other, "11:00", "12:00")]
        second_card = (await chat.call("calendar.check", {"changes": other_items}))["calendar_suggestion"]
        await chat.show(second_card)
    assert not await chat.service.calendar.reviews("tool")
    if scenario == "more":
        items.append(move(other, "12:00", "13:00"))
    if scenario == "different":
        items[1] = move(other, "11:00", "12:00")
    quote = chat.turn("直接排好这两项")
    result = await chat.call("batch.prepare", batch_args(quote, items, direct=True))
    if scenario == "accepted":
        assert result["calendar_review"] is None
        applied = await chat.call("batch.apply", apply_args(result))
        assert [task["id"] for task in applied["task_refs"]] == [first["id"], second["id"]]
    else:
        assert result["calendar_review"]
        await chat.call("batch.apply", apply_args(result), error="review_not_presented")
        assert all(t.version == 1 for t in await chat.tasks.list(None))


@pytest.mark.asyncio
async def test_g20_g22_legacy_plan_requires_new_display_before_application(chat):
    import sqlite3

    draft = await chat.call("plans.save", plan_args(chat.turn("给我一份复习和写作的计划")))
    request = draft["data"]["request"]
    with sqlite3.connect(chat.service._db_path) as db:
        db.execute("""UPDATE assistant_requests SET payload_json=json_remove(payload_json, '$.calendar_review')
                      WHERE id=?""", (request["id"],))
    chat.turn("同意之前的安排")
    changed = await chat.call("plans.apply", apply_args(draft), error="review_changed")
    card = changed["calendar_review"]
    assert card["version"] == 2 and not await chat.tasks.list(None)
    args = {"request_id": request["id"], "expected_version": card["version"]}
    await chat.call("plans.apply", args, error="review_not_presented")
    await chat.show(card)
    chat.turn("同意这份计划")
    assert len((await chat.call("plans.apply", args))["task_refs"]) == 2


@pytest.mark.asyncio
async def test_g26_new_group_cannot_repackage_an_open_plan_for_direct_apply(chat):
    first = await chat.call("plans.save", plan_args(chat.turn("请规划复习和写作")))
    await chat.show(first["calendar_review"])
    quote = chat.turn("把复习和写作直接排好")
    await chat.call("plans.save", plan_args(quote, mode="direct"), error="request_conflict")
    assert not await chat.tasks.list(None)
    chat.turn("确认原计划")
    assert len((await chat.call("plans.apply", apply_args(first)))["task_refs"]) == 2


@pytest.mark.asyncio
async def test_g31_conflict_does_not_remove_single_preview_protection(chat):
    task = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    await chat.create("组会", "15:00", "16:00")
    args = {"task_id": task["id"], "expected_version": 1,
            "patch": {"planning": plan("15:00", "16:00")}}
    saved = await chat.call("tasks.update", {**args, "mode": "preview",
        "source_quote": chat.turn("把阅读重新排好")}, error="calendar_conflict")
    card = saved["calendar_review"]
    await chat.show(card)
    quote = chat.turn("把阅读改到明天16:00")
    direct = {**args, "patch": {"planning": plan("16:00", "17:00")}, "source_quote": quote}
    await chat.call("tasks.update", direct, error="request_conflict")
    revision = {"review_id": card["request_id"], "review_version": card["version"]}
    await chat.call("tasks.update", {**direct, **revision}, error="request_conflict")
    updated = await chat.call("tasks.update", {**direct, **revision, "mode": "preview"})
    assert updated["calendar_review"]["decisions"] == ["accept_change", "abandon"]
    assert (await chat.tasks.get_detail(task["id"]))[0].version == 1


@pytest.mark.asyncio
async def test_g18_legacy_ordinary_batch_with_a_move_stops_before_the_first_write(chat):
    first = (await chat.create("资料", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("练习", "14:00", "15:00"))["task_refs"][0]
    chat.turn("整理资料和练习")
    prepared = await chat.call("batch.prepare", {"summary": "旧提案", "items": [
        {"action": "update", "task_id": first["id"], "expected_version": 1, "patch": {"title": "新资料"}},
        {"action": "update", "task_id": second["id"], "expected_version": 1, "patch": {"title": "新练习"}},
    ]})
    request_id = prepared["request_id"]
    # 还原 v11 允许的普通提案，第二项用五个原字段改到第一项所在时段。
    with sqlite3.connect(chat.service._db_path) as db:
        stored, body = db.execute("SELECT proposal_json,payload_json FROM assistant_requests WHERE id=?",
                                  (request_id,)).fetchone()
        proposal, payload = json.loads(stored), json.loads(body)
        item = proposal["items"][1]
        planning = {**plan("10:00"), "event_time": None, "time_text": "", "related_task_id": None}
        item["command"]["patch"] = {"planning": planning}
        item["after"]["planning"] = planning
        item["after"]["title"] = second["title"]
        payload["intent_args"]["items"][1] = item["command"]
        stored = AssistantProposal.model_validate(proposal).canonical_json()
        digest = sha256(stored.encode()).hexdigest()
        db.execute("UPDATE assistant_requests SET proposal_json=?,proposal_hash=?,payload_json=? WHERE id=?",
                   (stored, digest, json.dumps(payload), request_id))
    chat.turn("应用旧批量")
    args = {**apply_args(prepared), "proposal_hash": digest}
    failure = await chat.call("batch.apply", args, error="request_conflict")
    assert "mode=calendar" in failure["error"]["message"]
    assert (await chat.tasks.get_detail(first["id"]))[0].version == 1
    assert (await chat.tasks.get_detail(second["id"]))[0].version == 1
    assert (await chat.call("batch.apply", args, error="request_conflict", replay=True)) == failure


@pytest.mark.asyncio
async def test_g27_release_only_ordinary_batch_resumes_after_first_child_commit(chat, monkeypatch):
    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("锻炼", "11:00", "12:00"))["task_refs"][0]
    chat.turn("两项都完成了")
    prepared = await chat.call("batch.prepare", {"summary": "全部完成", "items": [
        {"action": "status", "task_id": row["id"], "expected_version": 1, "status": "completed"}
        for row in (first, second)]})
    service = chat.service
    original = service._execute_batch_command
    calls = []

    async def interrupted(command, tasks, reminders):
        calls.append(command.task_id)
        if len(calls) == 2:
            raise RuntimeError("模拟第二项执行前中断")
        return await original(command, tasks, reminders)

    monkeypatch.setattr(service, "_execute_batch_command", interrupted)
    args = apply_args(prepared)
    with pytest.raises(RuntimeError, match="第二项"):
        await service.apply_batch(BatchApplyInput(**args), chat.begin("确认执行"))
    assert (await chat.tasks.get_detail(first["id"]))[0].version == 2
    assert (await chat.tasks.get_detail(second["id"]))[0].version == 1
    chat.turn("继续刚才的两项")
    result = await chat.call("batch.apply", args)
    assert [item["outcome"] for item in result["items"]] == ["succeeded", "succeeded"]
    assert calls == [first["id"], second["id"], second["id"]]
    assert (await chat.tasks.get_detail(first["id"]))[0].version == 2
    assert (await chat.tasks.get_detail(second["id"]))[0].version == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", ["day", "cancel", "duration"])
async def test_g13_g31_each_direct_action_must_match_its_own_clause(chat, extra):
    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("跑步", "11:00", "12:00"))["task_refs"][0]
    quote = chat.turn("请取消阅读，把跑步改到明天14点")
    cancel = {"action": "status", "task_id": first["id"], "expected_version": 1, "status": "cancelled"}
    other = move(second, "14:00", "15:00")
    if extra == "day":
        other["patch"]["planning"] = plan("14:00", "15:00", day=7)
    elif extra == "cancel":
        other = {**cancel, "task_id": second["id"]}
    else:
        other["patch"]["planning"] = plan("14:00", "17:00")
    result = await chat.call("batch.prepare", batch_args(quote, [cancel, other], direct=True))
    assert result["calendar_review"] is not None
    await chat.call("batch.apply", apply_args(result), error="review_not_presented")
    assert all(t.version == 1 for t in await chat.tasks.list(None))


@pytest.mark.asyncio
async def test_g13_update_and_cancel_failure_restores_original_intervals_and_reminders(chat, monkeypatch):
    from dotclaw.personal_tasks.models import PersonalTaskStatus
    from dotclaw.personal_tasks.service import InvalidPersonalTaskTransition, PersonalTaskService

    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("跑步", "11:00", "12:00"))["task_refs"][0]
    chat.turn("阅读提前半小时提醒")
    await chat.call("reminders.create", {"task_id": first["id"], "expected_task_version": 1,
        "rule": {"kind": "before_scheduled", "offset_minutes": 30}})
    originals = [await chat.tasks.get_detail(t["id"]) for t in (first, second)]
    quote = chat.turn("请把阅读改到明天11点，取消跑步")
    items = [move(first, "11:00", "12:00"), {"action": "status", "task_id": second["id"],
             "expected_version": second["version"], "status": "cancelled"}]
    saved = await chat.call("batch.prepare", batch_args(quote, items, direct=True))
    assert saved["calendar_review"] is None

    async def reject(self, task_id, **kwargs):
        assert task_id == second["id"]
        raise InvalidPersonalTaskTransition(task_id, PersonalTaskStatus.PENDING, kwargs["status"])

    monkeypatch.setattr(PersonalTaskService, "change_status", reject)
    await chat.call("batch.apply", apply_args(saved), error="invalid_transition")
    assert originals == [await chat.tasks.get_detail(t["id"]) for t in (first, second)]


@pytest.mark.asyncio
async def test_g12_plan_overlap_and_earlier_exam_never_apply_old_draft(chat):
    exam = (await chat.create("考试", "15:00", "16:00", event=True))["task_refs"][0]
    args = {**plan_args(chat.turn("帮我规划考试复习和写作")), "event_ids": [exam["id"]]}
    for item in args["items"]:
        item["planning"]["related_task_id"] = exam["id"]
    args["items"][1]["planning"] = {**plan("10:30", "11:30"), "related_task_id": exam["id"]}
    overlap = await chat.call("plans.save", args, error="calendar_conflict")
    await chat.show(overlap["calendar_review"])
    chat.turn("确认")
    await chat.call("plans.apply", apply_args(overlap), error="request_conflict")
    args["items"][1]["planning"] = {**plan("11:00", "12:00"), "related_task_id": exam["id"]}
    args.update(**apply_args(overlap), source_quote=chat.turn("写作改为11点开始"))
    clean = await chat.call("plans.save", args)
    for title in ("复习", "写作"):
        assert any(title in line and "考试" in line for line in clean["calendar_review"]["impacts"])
    await chat.show(clean["calendar_review"])
    quote = chat.turn("考试提前到明天11:30")
    await chat.call("tasks.update", {"task_id": exam["id"], "expected_version": 1, "source_quote": quote,
        "patch": {"planning": plan("11:30", "12:30", event=True)}})
    chat.turn("接受计划")
    changed = await chat.call("plans.apply", apply_args(clean), error="review_changed")
    assert any("准备" in risk for risk in changed["calendar_review"]["risks"])
    assert len(await chat.tasks.list(None)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("text,direct", [
    ("请直接安排复习明天10点，写作明天11点", True),
    ("请直接安排复习明天11点，写作明天10点", False),
    ("请直接安排复习后天10点，写作明天11点", False),
    ("请直接安排复习两小时，写作一小时", False),
])
async def test_g12_first_schedule_binds_each_explicit_time_to_its_item(chat, text, direct):
    draft = await chat.call("plans.save", plan_args(chat.turn(text), mode="direct"))
    if direct:
        assert draft["calendar_review"] is None
        result = await chat.call("plans.apply", apply_args(draft))
        assert len(result["task_refs"]) == 2
    else:
        assert draft["calendar_review"] is not None
        await chat.call("plans.apply", apply_args(draft), error="review_not_presented")
        assert not await chat.tasks.list(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("start,end", [("15:00", "16:00"), ("11:00", "13:00")])
async def test_g27_ordinary_batch_cannot_move_or_extend_a_transparent_item(chat, start, end):
    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("锻炼", "11:00", "12:00"))["task_refs"][0]
    chat.turn("把阅读改名，调整锻炼并标为不占用")
    items = [{"action": "update", "task_id": first["id"], "expected_version": 1, "patch": {"title": "新阅读"}},
             {"action": "update", "task_id": second["id"], "expected_version": 1,
              "patch": {"planning": {**plan(start, end), "busy": False}}}]
    result = await chat.call("batch.prepare", {"summary": "更新两项", "items": items}, error="invalid_arguments")
    assert "mode=calendar" in result["error"]["message"]
    assert all(t.version == 1 for t in await chat.tasks.list(None))


@pytest.mark.asyncio
@pytest.mark.parametrize("child", ["tasks.update", "tasks.status"])
async def test_g27_pure_release_checks_every_pending_action_before_the_first_write(chat, child):
    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("锻炼", "11:00", "12:00"))["task_refs"][0]
    chat.turn("完成阅读，把锻炼标为不占用")
    items = [{"action": "status", "task_id": first["id"], "expected_version": 1, "status": "completed"},
             {"action": "update", "task_id": second["id"], "expected_version": 1,
              "patch": {"planning": {**plan("11:00", "12:00"), "busy": False}}}]
    result = await chat.call("batch.prepare", {"summary": "释放时间", "items": items})
    args = apply_args(result)
    chat.turn("确认执行")
    chat.context.available_tool_names = tuple(n for n in chat.context.available_tool_names if not n.endswith(child))
    await chat.call("batch.apply", args, error="forbidden")
    assert all(t.version == 1 for t in await chat.tasks.list(None))
    chat.turn("确认执行")
    done = await chat.call("batch.apply", args)
    assert [row["outcome"] for row in done["items"]] == ["succeeded", "succeeded"]
    assert (await chat.tasks.get_detail(first["id"]))[0].status == "completed"
    assert not (await chat.tasks.get_detail(second["id"]))[0].planning.busy


@pytest.mark.asyncio
async def test_g06_g12_single_row_plan_keeps_spoken_limits_and_complete_scope(chat):
    quote = chat.turn("明天18点后直接安排复习一小时")
    args = plan_args(quote, mode="direct")
    args["items"] = args["items"][:1]
    outside = await chat.call("plans.save", args)
    preview = outside["calendar_review"]
    assert preview and preview["decisions"] == ["abandon"]
    await chat.show(preview)
    chat.turn("放弃")
    await chat.call("calendar.resolve", decision(preview, "abandon"))
    args["source_quote"] = chat.turn("把复习、写作和练琴都直接排进本周")
    split = await chat.call("plans.save", args)
    assert split["calendar_review"] is not None
    await chat.call("plans.apply", apply_args(split), error="review_not_presented")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
async def test_g12_split_single_creation_cannot_omit_other_named_tasks(chat):
    quote = chat.turn("把复习、写作和练琴都直接排进本周")
    await chat.call("tasks.create", {"title": "复习", "source_quote": quote, "planning": plan("10:00", "11:00")},
                    error="needs_preview")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
async def test_g27_ordinary_release_batch_cannot_cancel_scheduled_items_for_a_query(chat):
    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("锻炼", "11:00", "12:00"))["task_refs"][0]
    chat.turn("想查一下阅读和锻炼有没有冲突")
    draft = await chat.call("batch.prepare", {"summary": "取消时间", "items": [
        {"action": "status", "task_id": row["id"], "expected_version": 1, "status": "cancelled"}
        for row in (first, second)]})
    for text in ("不执行", "确认阅读", "我只想查一下时间"):
        chat.turn(text)
        await chat.call("batch.apply", apply_args(draft), error="forbidden")
    assert all(item.version == 1 for item in await chat.tasks.list(None))


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["group", "row"])
async def test_g25_explicit_empty_revision_keeps_original_hard_window(chat, scope):
    args = plan_args(chat.turn("安排复习和写作的方案，须在明天10点到12点内"))
    limits = {"from": at("10:00"), "until": at("12:00")}
    if scope == "group":
        args["constraints"] = limits
    else:
        args["items"][0]["constraints"] = limits
    original = await chat.call("plans.save", args)
    await chat.show(original["calendar_review"])
    revision = plan_args(chat.turn("给复习换个时间，写作不动"))
    revision["constraints"] = {}
    revision["items"][0].update(planning=plan("14:00", "15:00"), constraints={})
    updated = await chat.call("plans.save", {**revision, **apply_args(original)})
    assert updated["calendar_review"]["decisions"] == ["abandon"]
    assert any("超出委托范围" in risk for risk in updated["calendar_review"]["risks"])
    await chat.show(updated["calendar_review"])
    chat.turn("同意")
    await chat.call("plans.apply", apply_args(updated), error="request_conflict")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["status", "update"])
@pytest.mark.parametrize("match", ["disabled", "ask"])
async def test_g27_reminder_only_batch_checks_original_policy_before_every_write(chat, change, match):
    items = []
    for name, start, end in [("阅读", "10:00", "11:00"), ("跑步", "11:00", "12:00")]:
        task = await chat.create(name, start, end)
        task_id = task["task_refs"][0]["id"]
        chat.turn(f"{name}提前半小时提醒")
        saved = await chat.call("reminders.create", {"task_id": task_id, "expected_task_version": 1,
                                                     "rule": {"kind": "before_scheduled", "offset_minutes": 30}})
        item = {"task_id": task_id, "reminder_id": saved["reminder_refs"][0]["id"],
                "expected_task_version": 1, "expected_version": 1}
        if change == "status":
            item.update(action="change_reminder_status", status="cancel")
        else:
            item.update(action="reminder_update", rule={"kind": "before_scheduled", "offset_minutes": 15})
        items.append(item)
    chat.turn("取消阅读和跑步的提醒" if change == "status" else "阅读和跑步都提前15分钟提醒")
    args = apply_args(await chat.call("batch.prepare", {"summary": "修改提醒", "items": items}))
    chat.turn("确认执行")
    if match == "ask":
        policy = default_policy_scope()
        policy.global_rules[ToolPolicy.ASSISTANT_WRITE.value] = PolicyDecision.ASK
        policy.agent_rules[ToolPolicy.ASSISTANT_WRITE.value] = PolicyDecision.ALLOW
        chat.service.calendar_tools.executor = ToolExecutor(chat.registry, policy_engine=PolicyEngine(policy))
    else:
        chat.context.available_tool_names = tuple(
            name for name in chat.context.available_tool_names if not name.endswith("reminders." + change))
    await chat.call("batch.apply", args, approve=match == "ask",
                    error="approval_required" if match == "ask" else "forbidden")
    for item in items:
        task, reminders = await chat.tasks.get_detail(item["task_id"])
        assert task.version == reminders[0].version == 1 and reminders[0].status == "active"
    chat.service.calendar_tools.executor = chat.executor
    chat.turn("确认执行")
    done = await chat.call("batch.apply", args)
    assert [r["outcome"] for r in done["items"]] == ["succeeded", "succeeded"]
    for item in items:
        task, reminders = await chat.tasks.get_detail(item["task_id"])
        assert task.version == 1 and reminders[0].version == 2


@pytest.mark.asyncio
async def test_g33_undo_cannot_be_split_into_an_ordinary_cancel_batch(chat):
    saved = await chat.call("plans.save", plan_args(chat.turn("把复习和写作都直接排进本周"), mode="direct"))
    group = await chat.call("plans.apply", apply_args(saved))
    first, second = group["task_refs"]
    chat.turn("把刚才两项安排都撤销")
    proposal = await chat.call("batch.prepare", {"summary": "撤销两项", "items": [
        {"action": "status", "task_id": item["id"], "expected_version": 1, "status": "cancelled"}
        for item in (first, second)]})
    chat.turn("写作加一个提醒")
    await chat.call("reminders.create", {"task_id": second["id"], "expected_task_version": 1,
        "rule": {"kind": "before_scheduled", "offset_minutes": 30}})
    chat.turn("确认执行")
    await chat.call("batch.apply", apply_args(proposal), error="forbidden")
    assert [(t.version, t.status.value) for t in await chat.tasks.list(None)] == [(1, "pending"), (1, "pending")]
    assert (await chat.tasks.get_detail(second["id"]))[1][0].status == "active"


@pytest.mark.asyncio
async def test_g26_an_hour_is_not_an_acceptance_of_every_change_in_the_group(chat):
    draft = await chat.call("plans.save", plan_args(chat.turn("给我复习和写作的计划")))
    await chat.show(draft["calendar_review"])
    for words in ("确认10点", "我确认11点", "确认明天10点的方案", "确认复习和写作10点"):
        chat.turn(words)
        await chat.call("plans.apply", apply_args(draft), error="forbidden")
        assert not await chat.tasks.list(None)
    chat.turn("确认复习和写作")
    all_items = await chat.call("plans.apply", apply_args(draft))
    assert [ref["title"] for ref in all_items["task_refs"]] == ["复习", "写作"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "请直接安排复习明天10点，写作明天11点",
    "请直接安排复习明天10点；写作明天11点",
    "请把复习明天10点和写作明天11点都排好",
    "安排复习明天10点，写作也要排进本周",
])
async def test_g12_separate_clauses_do_not_authorize_one_row_from_a_list(chat, text):
    quote = chat.turn(text)
    await chat.call("tasks.create", {"title": "复习", "source_quote": quote,
                    "planning": plan("10:00", "11:00")}, error="needs_preview")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
async def test_g21_group_or_slot_lookup_cannot_ignore_external_scope(chat):
    quote = chat.turn("先核对外部日历，再把复习和写作都直接排进本周")
    await chat.call("plans.save", plan_args(quote, mode="direct"), error="needs_confirmation")
    chat.turn("核对外部日历，明天健身什么时候有空")
    await chat.call("calendar.freebusy", {"from": at("10:00"), "until": at("12:00"),
                    "duration_minutes": 60, "subject": "健身"}, error="needs_confirmation")
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT count(*) FROM assistant_requests").fetchone()[0] == 0
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [0, 45])
async def test_g25_first_slot_at_workday_start_remains_executable_in_same_turn(chat, second):
    chat.now = chat.now.replace(hour=8, minute=59, second=second)
    args = plan_args(chat.turn("把复习和写作直接排进本周"), mode="direct")
    for item in args["items"]:
        item.update(planning={"scheduled_time": None}, constraints={"duration_minutes": 60})
    saved = await chat.call("plans.save", args)
    assert saved["calendar_review"] is None
    result = await chat.call("plans.apply", apply_args(saved))
    changes = result["calendar_receipt"]["changes"]
    assert [c["after"] for c in changes] == [
        {"start": at("09:01", 5), "end": at("10:01", 5)}, {"start": at("10:01", 5), "end": at("11:01", 5)}]
    assert await chat.call("plans.apply", apply_args(saved), replay=True) == result
    assert len(await chat.tasks.list(None)) == 2


@pytest.mark.asyncio
async def test_g25_repeated_plan_title_does_not_collapse_distinct_time_limits(chat):
    quote = chat.turn("上午下午各规划一小时复习")
    args = plan_args(quote)
    args["items"] = [{"title": "复习", "planning": {"scheduled_time": None},
                      "constraints": {"duration_minutes": 60, "from": at(start), "until": at(end)}}
                     for start, end in (("10:00", "11:00"), ("15:00", "16:00"))]
    first = await chat.call("plans.save", args)
    card = first["calendar_review"]
    await chat.show(card)
    changed = {**args, **apply_args(first), "source_quote": chat.turn("两段复习各缩短十分钟")}
    for row in changed["items"]:
        row["constraints"] = {"duration_minutes": 50}
    later = await chat.call("plans.save", changed)
    assert [c["after"] for c in later["calendar_review"]["changes"]] == [
        {"start": at("10:00"), "end": at("10:50")}, {"start": at("15:00"), "end": at("15:50")}]
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["single", "group", "concurrent"])
async def test_g12_schedule_existing_tasks_in_place_without_creating_duplicates(chat, operation):
    from zoneinfo import ZoneInfo

    from dotclaw.personal_tasks.service import PersonalTaskService

    service = PersonalTaskService(chat.tasks, timezone=ZoneInfo("UTC"), clock=lambda: chat.now)
    if operation == "concurrent":
        draft = await chat.call("plans.save", plan_args(chat.turn("把复习和写作直接排进本周"), mode="direct"))
        assert not draft["calendar_review"]
    originals = [(await service.create(title=title)).task for title in ("复习", "写作")]
    if operation == "concurrent":
        await chat.call("plans.apply", apply_args(draft), error="needs_confirmation")
        await chat.show((await chat.service.calendar.reviews("tool"))[0].model_dump(mode="json"))
        chat.turn("放弃")
        await chat.call("calendar.resolve", {**apply_args(draft), "decision": "abandon"})
    elif operation == "group":
        quote = chat.turn("把已记下的复习和写作直接排进本周")
        await chat.call("plans.save", plan_args(quote, mode="direct"), error="needs_confirmation")
    else:
        quote = chat.turn("把已记下的复习直接安排在明天10点到11点")
        await chat.call("tasks.create", {"title": "复习", "source_quote": quote,
                        "planning": plan("10:00", "11:00")}, error="needs_confirmation")
    assert not await chat.service.calendar.reviews("tool")
    assert set(t.id for t in await chat.tasks.list(None)) == set(t.id for t in originals)
    assert all(t.version == 1 and not t.planning.start for t in await chat.tasks.list(None))
    items = [move({"id": t.id, "version": 1}, start, end)
             for t, start, end in zip(originals, ("10:00", "11:00"), ("11:00", "12:00"), strict=True)]
    quote = chat.turn("把已记下的复习和写作直接排进本周")
    saved = await chat.call("batch.prepare", batch_args(quote, items, direct=True))
    applied = await chat.call("batch.apply", apply_args(saved))
    assert [t["id"] for t in applied["task_refs"]] == [t.id for t in originals]
    assert len(await chat.tasks.list(None)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["new", "existing", "auto"])
async def test_g12_group_window_applies_to_each_item_and_to_slot_selection(chat, operation):
    rows = []
    if operation == "existing":
        for title in ("复习", "写作"):
            chat.turn("记下" + title)
            rows.append((await chat.call("tasks.create", {"title": title}))["task_refs"][0])
    quote = chat.turn("把复习和写作直接安排在明天下午")
    if operation == "existing":
        items = [move(rows[0], "10:00", "11:00"), move(rows[1], "14:00", "15:00")]
        draft = await chat.call("batch.prepare", batch_args(quote, items, direct=True))
    else:
        args = plan_args(quote, mode="direct")
        if operation == "auto":
            for row in args["items"]:
                row.update(planning={"scheduled_time": None}, constraints={"duration_minutes": 60})
        draft = await chat.call("plans.save", args)
    if operation == "auto":
        assert draft["calendar_review"] is None
        applied = await chat.call("plans.apply", apply_args(draft))
        times = [t["planning"] for t in applied["task_refs"]]
        assert all(at("13:00") <= p["scheduled_time"]["value"] < p["end_time"]["value"] <= at("18:00") for p in times)
        return
    card = draft["calendar_review"]
    assert card and card["decisions"] == ["abandon"]
    assert any("超出委托范围" in r for r in card["risks"])
    await chat.show(card)
    chat.turn("确认这版方案")
    blocked = apply_args(draft)
    if rows:
        assert not draft["data"]["request"]["proposal_hash"]
        blocked["proposal_hash"] = "0" * 64
    await chat.call("batch.apply" if rows else "plans.apply", blocked, error="request_conflict")
    assert len(await chat.tasks.list(None)) == len(rows)
    assert all(t.version == 1 and not t.planning.start for t in await chat.tasks.list(None))


@pytest.mark.asyncio
@pytest.mark.parametrize("last_day", [6, 12])
async def test_g26_group_reference_must_fit_the_week_in_the_reply(chat, last_day):
    args = plan_args(chat.turn("给我一版复习和写作的安排"))
    args["items"][1]["planning"] = plan("11:00", "12:00", day=last_day)
    draft = await chat.call("plans.save", args)
    await chat.show(draft["calendar_review"])
    chat.turn("那就把这两项直接排进本周")
    if last_day == 12:
        await chat.call("plans.apply", apply_args(draft), error="forbidden")
        assert not await chat.tasks.list(None)
        chat.turn("确认复习和写作")
    applied = await chat.call("plans.apply", apply_args(draft))
    assert len(applied["task_refs"]) == 2
    assert applied["task_refs"][1]["planning"]["scheduled_time"]["value"] == at("11:00", last_day)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["写作明天11点并提前半小时提醒", "写作明天11点并跟进结果", "写作也要安排，记得提醒"])
async def test_g12_reminder_language_cannot_hide_another_row_from_a_single_write(chat, words):
    quote = chat.turn("请直接安排复习明天10点，" + words)
    await chat.call("tasks.create", {"title": "复习", "source_quote": quote, "planning": plan("10:00", "11:00")},
                    error="needs_preview")
    assert not await chat.tasks.list(None)
    assert not await chat.service.calendar.reviews("tool")


@pytest.mark.asyncio
@pytest.mark.parametrize("join", ["，然后", "，", "然后"])
async def test_g13_g20_mixed_request_cannot_cancel_first_or_stop_any_linked_actions(chat, join):
    quote = chat.turn("安排明天10点到11点的组会，提前半小时提醒，跟进结果")
    result = await chat.call("tasks.create", {"title": "组会", "source_quote": quote,
        "planning": plan("10:00", "11:00"), "reminders": [{"kind": "before_scheduled", "offset_minutes": 30}],
        "followup": {"agreement": "跟进结果", "source_quote": "跟进结果"}})
    task_id = result["task_refs"][0]["id"]
    before = await chat.tasks.get_detail(task_id)
    chat.turn(f"请取消组会{join}安排明天10点面试")
    args = {"task_id": task_id, "expected_version": 1, "status": "cancelled"}
    result = await chat.call("tasks.status", args, error="needs_preview")
    assert not result["receipt_id"] and await chat.tasks.get_detail(task_id) == before
    with sqlite3.connect(chat.service._db_path) as db:
        assert db.execute("SELECT version FROM attentions WHERE task_id=?", (task_id,)).fetchone()[0] == 1
    chat.turn("请取消组会")
    saved = await chat.call("tasks.status", args)
    assert saved["task_refs"][0]["status"] == "cancelled"
    assert (await chat.tasks.get_detail(task_id))[1][0].status == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["preview", "direct"])
@pytest.mark.parametrize("wrong", ["target", "minutes"])
async def test_g12_g32_reminder_belongs_to_its_own_row_and_offset(chat, mode, wrong):
    quote = chat.turn("请直接安排复习明天10点并提前半小时提醒，写作明天11点")
    args = plan_args(quote, mode=mode)
    args["items"][1 if wrong == "target" else 0]["reminders"] = [
        {"kind": "before_scheduled", "offset_minutes": 30 if wrong == "target" else 90}]
    await chat.call("plans.save", args, error="forbidden")
    assert not await chat.service.calendar.reviews("tool") and not await chat.tasks.list(None)
    args = plan_args(quote, mode=mode)
    args["items"][0]["reminders"] = [{"kind": "before_scheduled", "offset_minutes": 30}]
    draft = await chat.call("plans.save", args)
    if mode == "preview":
        await chat.show(draft["calendar_review"])
        chat.turn("确认执行")
    else:
        assert not draft["calendar_review"]
    saved = await chat.call("plans.apply", apply_args(draft))
    assert await chat.call("plans.apply", apply_args(draft), replay=True) == saved
    first, second = saved["task_refs"]
    reminders = (await chat.tasks.get_detail(first["id"]))[1]
    assert len(reminders) == 1 and reminders[0].next_fire_at.isoformat() == at("09:30").replace("Z", "+00:00")
    assert not (await chat.tasks.get_detail(second["id"]))[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("words,allowed", [("阅读和锻炼都完成了", True), ("锻炼、阅读都完成了", True),
                                             ("阅读和锻炼和写作都完成了", False), ("阅读和锻炼的提醒都完成了", False),
                                             ("阅读和锻炼都完成了，安排明天10点面试", False)])
async def test_g27_named_ordinary_batch_completes_only_the_entire_stated_list(chat, words, allowed):
    first = (await chat.create("阅读", "10:00", "11:00"))["task_refs"][0]
    second = (await chat.create("锻炼", "11:00", "12:00"))["task_refs"][0]
    chat.turn(words)
    prepared = await chat.call("batch.prepare", {"summary": "全部完成", "items": [
        {"action": "status", "task_id": row["id"], "expected_version": 1, "status": "completed"}
        for row in (first, second)]})
    chat.turn("确认执行")
    saved = await chat.call("batch.apply", apply_args(prepared), error=None if allowed else "forbidden")
    if allowed:
        assert [item["outcome"] for item in saved["items"]] == ["succeeded", "succeeded"]
    for row in (first, second):
        current = (await chat.tasks.get_detail(row["id"]))[0]
        assert (current.version, current.status.value) == ((2, "completed") if allowed else (1, "pending"))


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [9, 19])
async def test_g05_g12_whole_day_auto_plan_uses_daytime_unless_a_long_term_window_is_given(chat, start):
    if start == 19:
        quote = chat.turn("把每周二19点到22点设为可排时间")
        current = (await chat.call("calendar.preferences.get", {}))["data"]
        await chat.call("calendar.preferences.set", {"source_quote": quote, "timezone": current["timezone"],
            "expected_version": current["version"],
            "windows": [{"weekday": 2, "start": "19:00", "end": "22:00", "mode": "allow"}]})
    args = plan_args(chat.turn("把复习和写作直接安排在明天"), mode="direct")
    for row in args["items"]:
        row.update(planning={"scheduled_time": None}, constraints={"duration_minutes": 60})
    draft = await chat.call("plans.save", args)
    saved = await chat.call("plans.apply", apply_args(draft))
    assert [r["planning"]["scheduled_time"]["value"] for r in saved["task_refs"]] == [
        at(f"{hour:02}:00") for hour in (start, start + 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("row", ["第二项", "第2项"])
async def test_g11_g32_ordinal_reminder_cannot_be_transferred_to_a_different_item(chat, row):
    quote = chat.turn(f"规划两项工作，{row}提前半小时提醒")
    bad = plan_args(quote)
    bad["items"][0]["reminders"] = [{"kind": "before_scheduled", "offset_minutes": 30}]
    await chat.call("plans.save", bad, error="forbidden")
    assert not await chat.service.calendar.reviews("tool")
    args = plan_args(quote)
    args["items"][1]["reminders"] = bad["items"][0]["reminders"]
    draft = await chat.call("plans.save", args)
    await chat.show(draft["calendar_review"])
    chat.turn("同意按计划办")
    first, second = (await chat.call("plans.apply", apply_args(draft)))["task_refs"]
    assert not (await chat.tasks.get_detail(first["id"]))[1]
    reminders = (await chat.tasks.get_detail(second["id"]))[1]
    assert len(reminders) == 1 and reminders[0].next_fire_at.isoformat() == at("10:30").replace("Z", "+00:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "auto", "existing"])
async def test_g12_group_distinct_windows_bind_each_named_row_before_slot_selection(chat, mode):
    rows = []
    if mode == "existing":
        for title in ("复习", "写作"):
            chat.turn("记下" + title)
            rows.append((await chat.call("tasks.create", {"title": title}))["task_refs"][0])
    quote = chat.turn("请直接安排复习明天上午，写作明天下午")
    if rows:
        changes = [move(rows[0], "10:00", "11:00"), move(rows[1], "11:00", "12:00")]
        draft = await chat.call("batch.prepare", batch_args(quote, changes, direct=True))
    else:
        args = plan_args(quote, mode="direct")
        if mode == "auto":
            for item in args["items"]:
                item.update(planning={"scheduled_time": None}, constraints={"duration_minutes": 60})
        draft = await chat.call("plans.save", args)
    if mode == "auto":
        assert not draft["calendar_review"]
        saved = await chat.call("plans.apply", apply_args(draft))
        assert [r["planning"]["scheduled_time"]["value"] for r in saved["task_refs"]] == [at("09:00"), at("13:00")]
    else:
        card = draft["calendar_review"]
        assert card and card["decisions"] == ["abandon"]
        assert any("超出委托范围" in risk for risk in card["risks"])
        assert len(await chat.tasks.list(None)) == len(rows)
        assert all(task.version == 1 and not task.planning.start for task in await chat.tasks.list(None))


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["请直接安排复习，写作不排", "请直接安排复习，写作先放一放", "请直接安排复习，写作暂缓"])
async def test_g12_g26_excluded_item_never_gets_same_turn_group_authority(chat, words):
    draft = await chat.call("plans.save", plan_args(chat.turn(words), mode="direct"))
    assert draft["calendar_review"]
    await chat.call("plans.apply", apply_args(draft), error="review_not_presented")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("join", ["及", "以及", "还有", "跟"])
async def test_g12_a_list_cannot_turn_into_one_direct_write(chat, join):
    quote = chat.turn(f"请把复习{join}写作直接排进本周")
    await chat.call("tasks.create", {"title": "复习", "source_quote": quote,
                    "planning": plan("10:00", "11:00")}, error="needs_preview")
    assert not await chat.tasks.list(None)


@pytest.mark.asyncio
async def test_g12_an_existing_unplaced_task_is_not_a_new_event_with_the_same_name(chat):
    chat.turn("记下面试")
    original = (await chat.call("tasks.create", {"title": "面试"}))["task_refs"][0]
    quote = chat.turn("把已记下的面试安排在明天10点到11点")
    await chat.call("tasks.create", {"title": "面试", "source_quote": quote,
                    "planning": plan("10:00", "11:00", event=True)}, error="needs_confirmation")
    assert [(row.id, row.version) for row in await chat.tasks.list(None)] == [(original["id"], 1)]
    saved = await chat.call("tasks.update", {"task_id": original["id"], "expected_version": 1,
        "patch": {"planning": plan("10:00", "11:00")}, "source_quote": quote})
    assert saved["task_refs"][0]["id"] == original["id"] and saved["task_refs"][0]["version"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("unplaced_first", [False, True])
async def test_g13_g27_ordinary_batch_checks_unplaced_target_before_releasing_either_task(chat, unplaced_first):
    result = await chat.call("tasks.create", {"title": "组会",
        "source_quote": chat.turn("安排明天10点到11点的组会，提前半小时提醒，跟进结果"),
        "planning": plan("10:00", "11:00"), "reminders": [{"kind": "before_scheduled", "offset_minutes": 30}],
        "followup": {"agreement": "跟进结果", "source_quote": "跟进结果"}})
    meeting = result["task_refs"][0]["id"]
    chat.turn("记下面试")
    interview = (await chat.call("tasks.create", {"title": "面试"}))["task_refs"][0]["id"]
    ids = [interview, meeting] if unplaced_first else [meeting, interview]
    before = [await chat.tasks.get_detail(key) for key in ids]
    items = [{"action": "status", "task_id": key, "expected_version": 1, "status": "cancelled"} for key in ids]
    for text, allowed in (("请取消组会，然后安排明天10点面试", False), ("请取消组会和面试", True)):
        chat.turn(text)
        prepared = await chat.call("batch.prepare", {"summary": "取消两项", "items": items})
        chat.turn("确认执行")
        result = await chat.call("batch.apply", apply_args(prepared), error=None if allowed else "forbidden")
        if not allowed:
            assert [await chat.tasks.get_detail(key) for key in ids] == before
            with sqlite3.connect(chat.service._db_path) as db:
                assert db.execute("SELECT version FROM attentions WHERE task_id=?", (meeting,)).fetchone()[0] == 1
        else:
            assert [r["outcome"] for r in result["items"]] == ["succeeded", "succeeded"]
            assert all(t.status == "cancelled" and t.version == 2 for t in await chat.tasks.list(None))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["batch", "plan"])
@pytest.mark.parametrize("words", [
    "请直接安排复习，取消写作",
    "请直接安排复习，写作已完成",
    "请直接安排复习，写作完成了",
    "请直接安排复习，写作已经做完了",
    "请直接安排复习，写作另议",
    "请直接安排复习或写作",
    "请直接安排复习或者写作",
    "请直接安排复习/写作",
    "请把复习跟写作跟运动直接排进本周",
    "请把复习跟写作直接排进本周",
])
async def test_g12_g26_direct_scope_includes_all_names_and_the_requested_action_for_each(chat, mode, words):
    if mode == "batch":
        originals = []
        for title in ("复习", "写作"):
            chat.turn("记下" + title)
            originals.append((await chat.call("tasks.create", {"title": title}))["task_refs"][0])
        draft_args = batch_args(chat.turn(words), [
            move(originals[0], "10:00", "11:00"), move(originals[1], "11:00", "12:00")], direct=True)
        prepare, apply = "batch.prepare", "batch.apply"
    else:
        draft_args = plan_args(chat.turn(words), mode="direct")
        prepare, apply = "plans.save", "plans.apply"
    before = await chat.tasks.list(None)
    draft = await chat.call(prepare, draft_args)
    if words == "请把复习跟写作直接排进本周":
        assert not draft["calendar_review"]
        saved = await chat.call(apply, apply_args(draft))
        assert await chat.call(apply, apply_args(draft), replay=True) == saved
        assert len(saved["task_refs"]) == len(await chat.tasks.list(None)) == 2
    else:
        assert draft["calendar_review"] and not draft["receipt_id"]
        denied = await chat.call(apply, apply_args(draft), error="review_not_presented")
        assert not denied["receipt_id"] and await chat.tasks.list(None) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["direct", "preview"])
@pytest.mark.parametrize("words", [
    "请直接安排复习、写作都提前半小时提醒",
    "请直接安排复习、写作，两项都提前半小时提醒",
])
async def test_g12_g32_a_shared_reminder_applies_once_to_every_named_row(chat, mode, words):
    args = plan_args(chat.turn(words), mode=mode)
    rule = {"kind": "before_scheduled", "offset_minutes": 30}
    args["items"][1]["reminders"] = [rule]
    rejected = await chat.call("plans.save", args, error="forbidden")
    assert not rejected["receipt_id"] and not await chat.service.calendar.reviews("tool")
    assert not await chat.tasks.list(None)
    args["items"][0]["reminders"] = [rule]
    draft = await chat.call("plans.save", args)
    if mode == "preview":
        await chat.show(draft["calendar_review"])
        chat.turn("确认执行")
    else:
        assert not draft["calendar_review"]
    saved = await chat.call("plans.apply", apply_args(draft))
    assert await chat.call("plans.apply", apply_args(draft), replay=True) == saved
    for ref, fire in zip(saved["task_refs"], ("09:30", "10:30"), strict=True):
        reminder, = (await chat.tasks.get_detail(ref["id"]))[1]
        assert reminder.next_fire_at.isoformat() == at(fire).replace("Z", "+00:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1, 2])
async def test_g12_g32_only_a_visible_proposal_can_add_an_unrequested_deadline(chat, size):
    words = "请直接安排复习" if size == 1 else "请把复习和写作直接排进本周"
    args = plan_args(chat.turn(words), mode="direct")
    args["items"] = args["items"][:size]
    args["items"][-1]["deadline"] = at("18:00")
    draft = await chat.call("plans.save", args)
    card = draft["calendar_review"]
    assert card and any(args["items"][-1]["title"] in line and "2032-04-06T18:00" in line for line in card["impacts"])
    await chat.call("plans.apply", apply_args(draft), error="review_not_presented")
    assert not await chat.tasks.list(None)
    await chat.show(card)
    chat.turn("确认执行")
    result = await chat.call("plans.apply", apply_args(draft))
    assert await chat.call("plans.apply", apply_args(draft), replay=True) == result
    assert result["task_refs"][-1]["deadline"] == {"kind": "datetime", "value": at("18:00")}


@pytest.mark.asyncio
async def test_g12_g32_one_row_plan_respects_an_explicit_deadline_in_direct_mode(chat):
    args = plan_args(chat.turn("请直接安排复习明天10点，15点截止"), mode="direct")
    args["items"] = args["items"][:1]
    args["items"][0]["deadline"] = at("18:00")
    await chat.call("plans.save", args, error="forbidden")
    assert not await chat.tasks.list(None) and not await chat.service.calendar.reviews("tool")
    args["items"][0]["deadline"] = at("15:00")
    draft = await chat.call("plans.save", args)
    assert not draft["calendar_review"]
    saved = await chat.call("plans.apply", apply_args(draft))
    assert saved["task_refs"][0]["deadline"] == {"kind": "datetime", "value": at("15:00")}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["hour", "extended", "compound", "exact"])
async def test_g06_g12_every_all_day_fact_keeps_its_date_and_next_day_boundary(chat, mode):
    first = "调研和测试" if mode == "compound" else "休假"
    quote = chat.turn(f"请直接记下明天全天{first}、后天全天出差")
    args = plan_args(quote, mode="direct")
    for day, row, title in zip((6, 7), args["items"], (first, "出差"), strict=True):
        row["title"] = title
        if mode == "hour" or mode == "compound" and day == 6:
            row["planning"] = plan("10:00", "11:00", day=day)
        else:
            end = day + (2 if mode == "extended" and day == 7 else 1)
            row["planning"] = {"kind": "task", "scheduled_time": {"kind": "date", "value": f"2032-04-{day:02}"},
                               "end_time": {"kind": "date", "value": f"2032-04-{end:02}"}}
    if mode != "exact":
        refused = await chat.call("plans.save", args, error="invalid_time")
        assert not refused["receipt_id"] and not await chat.tasks.list(None) and not await chat.service.calendar.reviews("tool")
        return
    draft = await chat.call("plans.save", args)
    assert not draft["calendar_review"]
    result = await chat.call("plans.apply", apply_args(draft))
    assert await chat.call("plans.apply", apply_args(draft), replay=True) == result
    for row, created in zip(args["items"], result["task_refs"], strict=True):
        assert created["planning"]["scheduled_time"] == row["planning"]["scheduled_time"]
        assert created["planning"]["end_time"] == row["planning"]["end_time"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["omitted", "wrong_day", "swapped"])
async def test_g06_g12_inline_deadline_stays_with_its_original_row(chat, bad):
    args = plan_args(chat.turn("请直接安排复习并明天截止，写作后天"), mode="direct")
    first, second = args["items"]
    second["planning"] = plan("11:00", "12:00", day=7)
    if bad == "wrong_day":
        first["deadline"] = "2032-04-07"
    if bad == "swapped":
        second["deadline"] = "2032-04-07"
    failed = await chat.call("plans.save", args, error="forbidden")
    assert not failed["receipt_id"] and not await chat.tasks.list(None)
    assert not await chat.service.calendar.reviews("tool")
    first["deadline"] = "2032-04-06"
    second.pop("deadline", None)
    draft = await chat.call("plans.save", args)
    assert not draft["calendar_review"]
    saved = await chat.call("plans.apply", apply_args(draft))
    assert await chat.call("plans.apply", apply_args(draft), replay=True) == saved
    first, second = saved["task_refs"]
    assert first["deadline"] == {"kind": "date", "value": "2032-04-06"}
    assert second["deadline"] is None and second["planning"]["scheduled_time"]["value"] == at("11:00", 7)


@pytest.mark.asyncio
async def test_g12_inline_deadline_cannot_disappear_on_existing_task_batch(chat):
    originals = []
    for title in ("复习", "写作"):
        chat.turn("记下" + title)
        originals.append((await chat.call("tasks.create", {"title": title}))["task_refs"][0])
    changes = [move(originals[0], "10:00", "11:00"), move(originals[1], "11:00", "12:00")]
    changes[1]["patch"]["planning"] = plan("11:00", "12:00", day=7)
    quote = chat.turn("请直接安排复习并明天截止，写作后天")
    failed = await chat.call("batch.prepare", batch_args(quote, changes, direct=True), error="forbidden")
    assert not failed["receipt_id"] and not await chat.service.calendar.reviews("tool")
    assert all(t.version == 1 and not t.planning.start and not t.deadline for t in await chat.tasks.list(None))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["preview", "direct"])
@pytest.mark.parametrize("fact", ["deadline", "all_day"])
async def test_g06_g12_conflict_does_not_replace_an_explicit_date_or_deadline_check(chat, mode, fact):
    await chat.create("组会", "10:00", "11:00")
    words = "请直接安排复习并明天截止，写作后天" if fact == "deadline" else "请直接记下明天全天复习、后天全天写作"
    args = plan_args(chat.turn(words), mode=mode)
    args["items"][1]["planning"] = plan("10:00", "11:00", day=7)
    result = await chat.call("plans.save", args, error="forbidden" if fact == "deadline" else "invalid_time")
    assert not result["receipt_id"] and not await chat.service.calendar.reviews("tool")
    existing, = await chat.tasks.list(None)
    assert existing.version == 1 and existing.title == "组会"


@pytest.mark.asyncio
async def test_g12_g32_existing_task_batch_cannot_silently_drop_a_shared_reminder(chat):
    originals = []
    for title in ("复习", "写作"):
        chat.turn("记下" + title)
        originals.append((await chat.call("tasks.create", {"title": title}))["task_refs"][0])
    changes = [move(originals[0], "10:00", "11:00"), move(originals[1], "11:00", "12:00")]
    quote = chat.turn("请直接安排复习、写作都提前半小时提醒")
    draft = await chat.call("batch.prepare", batch_args(quote, changes, direct=True))
    assert draft["calendar_review"] and not draft["receipt_id"]
    await chat.call("batch.apply", apply_args(draft), error="review_not_presented")
    assert all(t.version == 1 and not t.planning.start for t in await chat.tasks.list(None))


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [
    "请直接安排复习和写作都明天截止",
    "请直接安排复习、写作均在明天截止",
    "请直接安排复习、写作，两项都明天截止",
])
@pytest.mark.parametrize("mode", ["direct", "preview"])
async def test_g06_g12_shared_deadline_binds_every_named_item(chat, words, mode):
    args = plan_args(chat.turn(words), mode=mode)
    first, last = args["items"]
    last["deadline"] = "2032-04-06"
    for bad in (None, "2032-04-07"):
        if bad:
            first["deadline"] = bad
        failed = await chat.call("plans.save", args, error="forbidden")
        assert not failed["receipt_id"] and not await chat.tasks.list(None)
        assert not await chat.service.calendar.reviews("tool")
    first["deadline"] = last["deadline"]
    draft = await chat.call("plans.save", args)
    if mode == "direct":
        assert not draft["calendar_review"]
    else:
        await chat.show(draft["calendar_review"])
        chat.turn("确认执行")
    saved = await chat.call("plans.apply", apply_args(draft))
    assert await chat.call("plans.apply", apply_args(draft), replay=True) == saved
    assert len(saved["task_refs"]) == len(await chat.tasks.list(None)) == 2
    assert all(row["deadline"] == {"kind": "date", "value": last["deadline"]} for row in saved["task_refs"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["direct", "preview"])
@pytest.mark.parametrize("error", ["extra_end", "missing_end", "wrong_start", "wrong_end"])
async def test_g04_g06_g12_mixed_record_preserves_each_known_bound(chat, mode, error):
    has_end = error in ("missing_end", "wrong_end")
    words = "请直接记下明天全天休假、后天10点" + ("到11点" if has_end else "") + "写作"
    args = plan_args(chat.turn(words), mode=mode)
    first, second = args["items"]
    first.update(title="休假", planning={"kind": "task", "scheduled_time": {"kind": "date", "value": "2032-04-06"},
                                      "end_time": {"kind": "date", "value": "2032-04-07"}})
    invalid = {
        "extra_end": plan("10:00", "11:00", day=7), "missing_end": plan("10:00", day=7),
        "wrong_start": plan("11:00", day=7), "wrong_end": plan("10:00", "12:00", day=7),
    }
    second["planning"] = invalid[error]
    code = "invalid_time" if error.startswith("wrong_") else "needs_confirmation"
    failed = await chat.call("plans.save", args, error=code)
    assert not failed["receipt_id"] and not await chat.tasks.list(None)
    assert not await chat.service.calendar.reviews("tool")
    second["planning"] = plan("10:00", "11:00" if has_end else None, day=7)
    draft = await chat.call("plans.save", args)
    if mode == "direct":
        assert not draft["calendar_review"]
    else:
        await chat.show(draft["calendar_review"])
        chat.turn("确认执行")
    saved = await chat.call("plans.apply", apply_args(draft))
    assert await chat.call("plans.apply", apply_args(draft), replay=True) == saved
    assert len(await chat.tasks.list(None)) == 2
    for original, row in zip(args["items"], saved["task_refs"], strict=True):
        assert row["planning"]["scheduled_time"] == original["planning"]["scheduled_time"]
        assert row["planning"]["end_time"] == original["planning"].get("end_time")
        assert not row["planning"]["estimated"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["plan", "batch"])
async def test_g06_g12_a_shared_due_date_does_not_prevent_an_earlier_slot(chat, mode):
    titles = ["复习", "写作"]
    originals = []
    if mode == "batch":
        for title in titles:
            chat.turn(f"记下{title}，明天截止")
            task = await chat.call("tasks.create", {"title": title, "deadline": "2032-04-06"})
            originals.append(task["task_refs"][0])
    quote = chat.turn("请直接安排复习和写作都明天截止")
    if mode == "batch":
        args = batch_args(quote, [move(originals[0], "14:00", "15:00"), move(originals[1], "15:00", "16:00")], direct=True)
        prepare, apply = "batch.prepare", "batch.apply"
    else:
        args = plan_args(quote, mode="direct")
        prepare, apply = "plans.save", "plans.apply"
    for hour, row in enumerate(args["items"], start=14):
        fields = row["patch"] if mode == "batch" else row
        if mode == "plan":
            fields["deadline"] = "2032-04-06"
        fields["planning"] = plan(f"{hour}:00", f"{hour + 1}:00", day=5)
    draft = await chat.call(prepare, args)
    assert not draft["calendar_review"]
    saved = await chat.call(apply, apply_args(draft))
    assert await chat.call(apply, apply_args(draft), replay=True) == saved
    tasks = await chat.tasks.list(None)
    assert len(tasks) == 2
    for task in tasks:
        assert task.planning.start.value.date().isoformat() == "2032-04-05"
        assert task.deadline.value.isoformat() == "2032-04-06"


@pytest.mark.asyncio
async def test_g06_g12_unscoped_deadline_after_two_titles_needs_clarification(chat):
    args = plan_args(chat.turn("请直接安排复习和写作明天截止"), mode="direct")
    args["items"][-1]["deadline"] = "2032-04-06"
    refused = await chat.call("plans.save", args, error="needs_confirmation")
    assert not refused["receipt_id"] and not await chat.tasks.list(None)
    assert not await chat.service.calendar.reviews("tool")


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", ["。", "，"])
async def test_g06_g12_joint_deadline_only_covers_the_named_subset(chat, separator):
    quote = chat.turn("请直接安排复习和写作都明天截止" + separator + "请今天14点到15点安排运动")
    args = plan_args(quote, mode="direct")
    for item in args["items"]:
        item["deadline"] = "2032-04-06"
    args["items"].append({"title": "运动", "planning": plan("14:00", "15:00", day=5), "deadline": "2032-04-06"})
    draft = await chat.call("plans.save", args)
    assert draft["calendar_review"] and not draft["receipt_id"]
    denied = await chat.call("plans.apply", apply_args(draft), error="review_not_presented")
    assert not denied["receipt_id"] and not await chat.tasks.list(None)
    await chat.show(draft["calendar_review"])
    chat.turn("放弃本次请求")
    await chat.call("calendar.resolve", decision(draft["calendar_review"], "abandon"))
    args["source_quote"] = chat.turn(quote)
    args["items"][-1].pop("deadline")
    proper = await chat.call("plans.save", args)
    assert not proper["calendar_review"]
    saved = await chat.call("plans.apply", apply_args(proper))
    assert await chat.call("plans.apply", apply_args(proper), replay=True) == saved
    tasks = await chat.tasks.list(None)
    assert len(tasks) == 3
    assert {t.title: t.deadline and t.deadline.value.isoformat() for t in tasks} == {
        "复习": "2032-04-06", "写作": "2032-04-06", "运动": None}
