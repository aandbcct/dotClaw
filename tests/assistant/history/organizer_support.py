"""阶段四可控Runtime事实与固定时钟；仅编写，未运行。"""

from dataclasses import replace
from datetime import UTC, datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dotclaw.assistant.history.organizer import AssistantHistoryOrganizer
from dotclaw.assistant.history.service import AssistantHistoryService
from dotclaw.runtime.application.dto import ConversationMessage, RunResult
from dotclaw.runtime.domain.facts import AgentPolicySnapshot, AgentRun, MessageRole, RunStatistics
from dotclaw.runtime.domain.state import AgentRunState, Created, Ended, Running, RunOutcome, RunStage


class OrganizerRuntime:
    """只改受控事实，不运行模型或创建实际异步驱动。"""

    def __init__(self):
        self.runs = {}
        self.requests = {}
        self.outputs = {}
        self.driving = set()
        self.scheduled = []
        self.prepared = []
        self.abandoned = []
        self.pending_success = set()
        self.recovered = []
        self.prepare_error = False
        self.partial_prepare_error = False

    async def find_run(self, run_id):
        return self.runs.get(run_id)

    async def list_active_runs(self, scope):
        return tuple(r for r in self.runs.values() if r.scope == scope and (not r.state.is_ended() or r.run_id in self.pending_success))

    async def has_pending_success_commit(self, scope, run_id):
        return run_id in self.pending_success

    async def load_messages(self, scope, run_id):
        request = self.requests[run_id]
        return (request.user_message,)

    async def prepare_run(self, request):
        self.prepared.append(request.run_id)
        if self.prepare_error:
            raise OSError("prepare前故障")
        self.requests[request.run_id] = request
        self.runs.setdefault(request.run_id, AgentRun(request.run_id, request.scope, request.agent_id, AgentRunState(Created()), request.user_message.created_at,
            AgentPolicySnapshot(request.agent_id, "fixture", request.model_id, 1), request.user_message.message_id,
            profile=request.profile, execution_binding=request.execution_binding, origin=request.origin))
        if self.partial_prepare_error:
            raise OSError("Created落盘后故障")
        return request.run_id

    def is_run_driving(self, run_id):
        return run_id in self.driving

    def schedule_prepared(self, run_id):
        if run_id in self.driving:
            return
        self.scheduled.append(run_id)
        self.driving.add(run_id)
        self.runs[run_id] = replace(self.runs[run_id], state=AgentRunState(Running(RunStage.CALLING_LLM)), statistics=RunStatistics(llm_call_count=1))

    def finish(self, run_id, content, *, outcome=RunOutcome.COMPLETED):
        self.driving.discard(run_id)
        self.outputs[run_id] = content
        self.runs[run_id] = replace(self.runs[run_id], state=AgentRunState(Ended(outcome)), ended_at="2026-12-08T01:04:00Z")

    async def get_run_result(self, run_id):
        run = self.runs.get(run_id)
        if run is None:
            return None
        content = self.outputs.get(run_id)
        return RunResult(run_id, run.scope, run.state, final_message=ConversationMessage("final", MessageRole.ASSISTANT, content, run.ended_at) if content is not None else None)

    async def recover_success_commit(self, run_id):
        self.pending_success.discard(run_id)
        self.recovered.append(run_id)
        return await self.get_run_result(run_id)

    async def abandon_run(self, run_id):
        assert run_id not in self.driving
        self.abandoned.append(run_id)
        self.finish(run_id, None, outcome=RunOutcome.ABANDONED)
        return await self.get_run_result(run_id)


def organizer_case(history, *, window=32000):
    runtime = OrganizerRuntime()
    service = AssistantHistoryService(history)
    service.index_pending = AsyncMock(return_value={"ready": 0, "failed": 0, "obsolete": 0})
    clock = SimpleNamespace(now=datetime(2026, 12, 8, 1, 3, tzinfo=UTC))
    organizer = AssistantHistoryOrganizer(history, service, coordinator=runtime, run_repository=runtime, agent_id="personal-assistant", preferred_model="test",
        model_settings=lambda model: ("cl100k_base", window), clock=lambda: clock.now)
    return SimpleNamespace(organizer=organizer, runtime=runtime, service=service, clock=clock)


def unassigned(batch):
    return json.dumps({"topics": [], "unassigned_source_ids": [s.id for s in batch.frozen_input.sources], "deferred_sources": [],
        "episode_titles": [{"episode_id": e.id, **({"expected_revision": e.revision} if batch.frozen_input.schema_version == 1 else {}), "title": "讨论历史事项"} for e in batch.frozen_input.episodes]}, ensure_ascii=False)
