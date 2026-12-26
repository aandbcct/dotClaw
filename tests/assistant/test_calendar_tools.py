"""前台对话的可追溯来源、注册工具、展示记录与真实 SQLite 写入。"""

from dataclasses import replace
from datetime import timedelta
import json
import sqlite3

import pytest
import pytest_asyncio

from dotclaw.assistant.calendar_access import FOREGROUND
from dotclaw.assistant.calendar_inputs import CalendarPresentedInput
from dotclaw.assistant.calendar_service import CalendarCaller
from dotclaw.tools.assistant_tools import register_assistant_tools
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.registry import ToolRegistry

from .test_service import NOW, add_user_run, make_context, make_service


def at(clock: str, day=6) -> str:
    return f"2032-04-{day:02}T{clock}:00Z"


def plan(start: str, end: str | None = None, *, event=False, day=6):
    result = {"kind": "event" if event else "task",
              "event_time" if event else "scheduled_time": {"kind": "datetime", "value": at(start, day)}}
    if end is not None:
        result["end_time"] = {"kind": "datetime", "value": at(end, day)}
    return result


def decision(review, choice="accept_overlap"):
    return {"request_id": review["request_id"], "expected_version": review["version"], "decision": choice}


class Conversation:
    """用真实工具和事务库，只替换时钟、消息和运行账本。"""

    def __init__(self, service, tasks, runs):
        self.service = service
        self.tasks = tasks
        self.runs = runs
        self.registry = ToolRegistry()
        register_assistant_tools(self.registry, service)
        self.executor = ToolExecutor(self.registry)
        service.calendar_tools.executor = self.executor
        self.now = NOW
        self.number = 0
        self.calls = 0
        service._clock = lambda: self.now

    def turn(self, text):
        self.number += 1
        self.now += timedelta(minutes=1)
        run_id, message_id = f"chat-{self.number}", f"input-{self.number}"
        add_user_run(self.runs, run_id=run_id, message_id=message_id)
        self.runs.runs[run_id].scope = FOREGROUND
        self.runs.runs[run_id].parent_run_id = None
        message = self.runs.messages[run_id][0]
        self.runs.messages[run_id] = (replace(message, content=text, metadata={"created_at": self.now.isoformat()}),)
        with sqlite3.connect(self.service._db_path) as db:
            db.execute("""INSERT OR IGNORE INTO assistant_episodes
                (id,assistant_id,title,title_kind,started_at,revision) VALUES('e','personal','日程','fallback',?,1)""",
                (NOW.isoformat(),))
            db.execute("""UPDATE assistant_turns SET phase='ended',outcome='completed',finished_at=?
                WHERE phase='active'""", (self.now.isoformat(),))
            db.execute("""INSERT INTO assistant_turns
                (id,assistant_id,episode_id,client_request_id,request_hash,user_message_id,run_id,user_text,
                accepted_at,phase,raw_revision,tokenizer_encoding,fragment_state,context_manifest_json)
                VALUES(?,'personal','e',?,'hash',?,?,?,?,'active',1,'test','pending','{}')""",
                (run_id, run_id, message_id, run_id, text, self.now.isoformat()))
        self.text = text
        self.context = make_context(run_id=run_id, message_id=message_id)
        self.context.scope = FOREGROUND
        self.context.input_created_at = self.now.isoformat()
        self.context.available_tool_names = tuple(self.registry.all_names())
        return text

    async def call(self, operation, arguments, *, error=None, replay=False):
        if not replay:
            self.calls += 1
            self.context.tool_call_id = f"call-{self.calls}"
            self.context.idempotency_key = f"key-chat-{self.calls}"
        output = await self.registry.get("builtin.assistant." + operation).execute(arguments, self.context)
        result = json.loads(output.output)
        assert output.is_error == (error is not None), output.output
        if error is not None:
            assert result["error"]["code"] == error, output.output
        return result

    async def show(self, review):
        self.now += timedelta(seconds=1)
        result = await self.service.calendar.presented(
            CalendarPresentedInput(**{k: review[k] for k in ("request_id", "version", "display_digest")}),
            CalendarCaller.web("show-" + str(self.now)))
        assert result.outcome == "succeeded", result

    async def create(self, title, start, end, *, event=False, **extra):
        quote = self.turn(f"帮我安排明天{start}到{end}的{title}")
        return await self.call("tasks.create", {"title": title, "planning": plan(start, end, event=event),
            "source_quote": quote, **extra})


@pytest_asyncio.fixture
async def chat(tmp_path):
    return Conversation(*await make_service(tmp_path / "chat.sqlite3"))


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
    chat.turn("为什么不保留重叠？")
    await chat.call("calendar.resolve", confirm, error="forbidden")
    chat.turn("保留重叠")
    chat.context.available_tool_names = ("builtin.assistant.calendar.resolve",)
    await chat.call("calendar.resolve", confirm, error="forbidden")
    assert len(await chat.tasks.list(None)) == 1
    chat.turn("保留重叠")
    result = await chat.call("calendar.resolve", confirm)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["expired", "missing", "disabled", None])
async def test_g32_initial_followup_and_reminder_share_original_id_and_source(chat, monkeypatch, failure):
    await chat.create("组会", "14:30", "15:30")
    quote = chat.turn("安排明天15:00到16:00的面试，提前30分钟提醒，并跟进准备进展，今天13点再问")
    captured = []
    preflight = chat.executor.preflight_for_runtime

    async def observe(name, args, context, *, approved):
        assert not approved
        captured.append((name, args))
        return await preflight(name, args, context, approved=approved)

    monkeypatch.setattr(chat.executor, "preflight_for_runtime", observe)
    args = {"title": "面试", "planning": plan("15:00", "16:00", event=True), "source_quote": quote,
            "reminders": [{"kind": "before_event", "offset_minutes": 30}],
            "followup": {"agreement": "跟进准备进展", "source_quote": "跟进准备进展，今天13点再问",
                         "first_checkpoint": {"kind": "user_time", "at": at("13:00", 5),
                                              "purpose": "问准备进展", "explicit_time": True}}}
    original = chat.context.agentrun_id
    result = await chat.call("tasks.create", args, error="calendar_conflict")
    card = result["calendar_review"]
    await chat.show(card)
    task_id = card["changes"][0]["task_id"]
    assert {name for name, _ in captured} == {"builtin.assistant.reminders.create", "builtin.assistant.followups.set"}
    assert all(a["task_id"] == task_id and a["expected_task_version"] == 1 for _, a in captured)
    if failure == "expired":
        chat.now += timedelta(hours=2)
    if failure == "missing":
        del chat.runs.messages[original]
    chat.turn("保留重叠")
    if failure == "disabled":
        chat.context.available_tool_names = tuple(n for n in chat.context.available_tool_names if not n.endswith("followups.set"))
    if failure:
        await chat.call("calendar.resolve", decision(card), error="invalid_arguments" if failure == "expired" else "forbidden")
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
async def test_g28_original_feedback_mask_and_source_survive_new_decision(chat):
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
    chat.turn("保留重叠")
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
