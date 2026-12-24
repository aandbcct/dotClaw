"""本人直接对话的来源和上一轮可见引用。"""

from ..config.settings import SharedMemoryConfig
from ..runtime.application.dto import InputSnapshot
from ..runtime.application.ports import RunRepository
from ..runtime.domain.facts import JSONMap, MessageRole
from ..runtime.domain.scope import RunScope
from ..runtime.domain.state import RunOutcome
from .delivery import target_for
from .use import _results, displayed, visible_memory


async def direct_input(
    config: SharedMemoryConfig, runs: RunRepository | None, scope: RunScope, session: str,
    snapshot: InputSnapshot, previous_run_id: str | None, *, at: int | None = None,
    redactions: list[list[int]] | None = None,
) -> JSONMap:
    """只承接同一聊天中、仍有原文的相邻答复，不能从压缩摘要或更早的轮次推算。"""
    target = target_for(config)
    data: JSONMap = {"target": target, "session": session, "auto": True}
    if redactions is not None:
        data["redactions"] = redactions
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
        # 终态调度可能晚于下一轮接收。先从已落账的待确认工具取得引用，再由本地结果覆盖。
        receipts = {}
        for value in _results(messages):
            if "request_id" in value and "ref" in value and value["status"] != "done":
                receipts[value["request_id"]] = value
            elif "request_id" in value:
                receipts.pop(value["request_id"], None)
        for item in previous.memory.get("delivery", ()):
            if item["mode"] != "auto":
                receipts[item["request_id"]] = item
        if receipts:
            data["receipts"] = [
                {k: value[k] for k in ("ref", "request_id", "status", "outcome", "retryable", "mode") if k in value}
                for value in receipts.values()
            ]
        visible, _ = await visible_memory(runs, previous, messages)
        references = displayed(visible, answer.content)
        if references:
            data["previous"] = references
    return data
