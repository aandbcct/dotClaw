"""阶段三隔离召回夹具；只编写，未运行。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid5

from dotclaw.assistant.history.service import AssistantHistoryService
from dotclaw.runtime.domain.facts import MessageRole, RunMessageKind
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.tools.base import ToolExecutionContext


async def publish(history, batch_case):
    batch, proposal = batch_case
    await history.claim_batch(batch)
    await history.commit_batch("personal", batch.id, proposal, now="2026-12-08T01:02:00Z")
    return str(uuid5(UUID(batch.id), "n1"))


async def active_service(history, make_turn, episode_id, *, content="更正预算为八千元"):
    turn, episode = make_turn(episode_id=episode_id, content=content, accepted_at="2026-12-08T01:03:00Z")
    await history.accept_turn(turn, episode)
    await history.mark_prepared("personal", turn.run_id)
    scope = RunScope(RunScopeKind.ASSISTANT, "personal", "foreground")
    run = SimpleNamespace(run_id=turn.run_id, scope=scope, agent_id="another-authorized-agent", input_message_id=turn.user_message_id)
    message = SimpleNamespace(message_id=turn.user_message_id, role=MessageRole.USER, kind=RunMessageKind.USER_INPUT, content=turn.user_text)
    runs = SimpleNamespace(find_run=AsyncMock(return_value=run), load_messages=AsyncMock(return_value=[message]))
    service = AssistantHistoryService(history, run_repository=runs)
    context = ToolExecutionContext(agentrun_id=turn.run_id, scope=scope, agent_id=run.agent_id, tool_call_id="call", idempotency_key="history-key", input_message_id=turn.user_message_id)
    return service, turn, context
