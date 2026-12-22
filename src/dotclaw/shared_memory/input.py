"""本人直接对话的来源和上一轮可见引用。"""

from ..config.settings import SharedMemoryConfig
from ..runtime.application.dto import InputSnapshot
from ..runtime.application.ports import RunRepository
from ..runtime.domain.facts import JSONMap, MessageRole
from ..runtime.domain.scope import RunScope
from ..runtime.domain.state import RunOutcome
from .delivery import target_for
from .use import displayed


async def direct_input(
    config: SharedMemoryConfig, runs: RunRepository | None, scope: RunScope, session: str,
    snapshot: InputSnapshot, previous_run_id: str | None, *, at: int | None = None,
) -> JSONMap:
    """只承接同一聊天中、仍有原文的相邻答复，不能从压缩摘要或更早的轮次推算。"""
    target = target_for(config)
    data: JSONMap = {"target": target, "session": session, "auto": True}
    if at is not None:
        data["at"] = at
    if not previous_run_id or runs is None or not snapshot.messages:
        return data
    answer = snapshot.messages[-1]
    if answer.role is not MessageRole.ASSISTANT:
        return data
    previous = await runs.load_run(scope, previous_run_id)
    if (previous is None or previous.state.outcome() is not RunOutcome.COMPLETED
            or not previous.memory or previous.memory.get("target") != target
            or previous.memory.get("session") != session):
        return data
    messages = await runs.load_messages(scope, previous_run_id)
    # 投影后的历史可能被更正。只承接与该次实际答复完全一致的引用。
    if any(m.message_id == previous.final_message_id and m.content == answer.content for m in messages):
        references = displayed(messages, answer.content)
        if references:
            data["previous"] = references
    return data
