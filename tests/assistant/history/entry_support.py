"""阶段二受控运行替身；仅编写测试，未运行。"""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from dotclaw.assistant.entry_service import AssistantEntryService
from dotclaw.assistant.history.context import AssistantHistoryContext
from dotclaw.runtime.application.dto import ConversationMessage, RunResult
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, AgentRun, MessageRole
from dotclaw.runtime.domain.scope import RunProfile
from dotclaw.runtime.domain.state import AgentRunState, Created, Ended, RunOutcome


class EntryRuntime:
    """持有可恢复运行事实的受控协调器与仓储。"""

    def __init__(self):
        self.runs = {}
        self.requests = {}
        self.prepares = []
        self.starts = []
        self.scheduled = []
        self.prepare_error = False

    async def find_run(self, run_id):
        return self.runs.get(run_id)

    async def list_active_runs(self, scope):
        return tuple(run for run in self.runs.values() if run.scope == scope and not run.state.is_ended())

    async def prepare_run(self, request):
        self.prepares.append(request)
        if self.prepare_error:
            raise OSError("注入prepare写入故障")
        self.requests[request.run_id] = request
        self.runs[request.run_id] = AgentRun(
            request.run_id, request.scope, request.agent_id, AgentRunState(Created()), request.user_message.created_at,
            AgentPolicySnapshot(request.agent_id, "test", request.model_id, 5), request.user_message.message_id,
        )
        return request.run_id

    async def start_prepared(self, run_id, output_port=None):
        self.starts.append((run_id, output_port))
        self.finish(run_id)
        return await self.get_run_result(run_id)

    def finish(self, run_id, *, outcome=RunOutcome.COMPLETED, ended_at="2026-12-08T01:01:00.000000Z"):
        self.runs[run_id] = replace(self.runs[run_id], state=AgentRunState(Ended(outcome)), ended_at=ended_at)

    def schedule_prepared(self, run_id, output_port=None):
        if run_id not in self.scheduled:
            self.scheduled.append(run_id)

    async def get_run_result(self, run_id):
        run = self.runs[run_id]
        message = ConversationMessage("answer", MessageRole.ASSISTANT, "已收到", run.ended_at) if run.state.is_ended() else None
        return RunResult(run_id, run.scope, run.state, final_message=message)

    async def recover_success_commit(self, run_id):
        self.finish(run_id)
        self.runs[run_id] = replace(self.runs[run_id], success_commit_intent=None)


def entry_case(history):
    """真实历史SQLite与受控运行组合，不创建任何旧会话文件。"""
    runtime = EntryRuntime()
    clock = SimpleNamespace(now=datetime(2026, 12, 8, 1, tzinfo=UTC))
    reader = SimpleNamespace(read=AsyncMock(return_value='{"schema_version":1}'))
    notifications = SimpleNamespace(get=AsyncMock(), bind_input_link_in_connection=lambda *args, **kwargs: None)
    service = AssistantEntryService(
        history_repository=history, coordinator=runtime, run_repository=runtime,
        assistant_service=SimpleNamespace(reconcile_controls=AsyncMock()),
        history_context=AssistantHistoryContext(history), context_reader=reader,
        work_refs=SimpleNamespace(extract=AsyncMock(return_value=[])), notification_service=notifications,
        agent_id="personal-assistant", profile=RunProfile(("conversation", "assistant_context"), "测试", 5, False),
        model_ids=("test", "other"), preferred_model="test", model_settings=lambda model: ("cl100k_base", 32000),
        timezone=ZoneInfo("Asia/Shanghai"), tools=lambda: (), clock=lambda: clock.now,
    )
    return SimpleNamespace(entry=service, runtime=runtime, clock=clock, reader=reader, notifications=notifications)
