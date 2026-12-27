"""前台对话的可追溯来源、注册工具、展示记录与真实 SQLite 写入。"""

from dataclasses import replace
from datetime import timedelta
import json
import sqlite3

import pytest_asyncio

from dotclaw.assistant.calendar_access import FOREGROUND
from dotclaw.assistant.calendar_inputs import CalendarPresentedInput
from dotclaw.assistant.calendar_service import CalendarCaller
from dotclaw.tools.assistant_tools import register_assistant_tools
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.registry import ToolRegistry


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
        from .test_service import NOW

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
        from .test_service import NOW, add_user_run, make_context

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
        self.context = make_context(run_id=run_id, message_id=message_id, key=f"turn-{self.number}")
        self.context.scope = FOREGROUND
        self.context.input_created_at = self.now.isoformat()
        self.context.available_tool_names = tuple(self.registry.all_names())
        return text

    def begin(self, text):
        self.turn(text)
        return self.context

    async def call(self, operation, arguments, *, error=None, replay=False, approve=False):
        if not replay:
            self.calls += 1
            self.context.tool_call_id = f"call-{self.calls}"
            self.context.idempotency_key = f"key-chat-{self.calls}"
        name = "builtin.assistant." + operation
        context = self.context
        executor = self.executor
        if approve:
            # 仅批准本次预检的父操作，不把审批依据传给后续调用。
            executor = self.service.calendar_tools.executor
            prompt = await executor.preflight_for_runtime(name, arguments, context)
            assert prompt.approval_required and prompt.approval_operation_keys
            context = replace(context, approved=True, approval_operation_keys=prompt.approval_operation_keys)
        output = await executor.execute_for_runtime(name, arguments, context, approved=context.approved)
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
    from .test_service import make_service

    return Conversation(*await make_service(tmp_path / "chat.sqlite3"))
