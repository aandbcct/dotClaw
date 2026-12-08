"""助理冻结资料在编码、压缩和恢复边界的契约。"""

from dataclasses import replace
from typing import cast

import pytest

from dotclaw.runtime.application.dto import ConversationMessage, InputSnapshot, run_request_from_dict
from dotclaw.runtime.application.engine import (
    _input_snapshot_from_context_version,
    _request_with_compressed_history,
)
from dotclaw.runtime.application.history_compaction import ConversationBatch
from dotclaw.runtime.application.ports import LLMOutputPort
from dotclaw.runtime.domain.context import (
    ContextContributionKind, ContextOwner, ContextPersistenceMode,
    ContextSlotSnapshot, ContextSlotStatus, ContextVersion, TextSlotContent,
)
from dotclaw.runtime.domain.facts import MessageRole, RunOrigin, RunOriginKind
from tests.runtime_v2.test_assistant_context_regression import _execution
from tests.runtime_v2.test_delegation_lifecycle import _node, _stack


def test_optional_assistant_material_preserves_legacy_encoding_and_roundtrips() -> None:
    """缺省不改变旧编码，有资料时冻结请求恢复保留原文。"""
    snapshot = InputSnapshot((), 0)
    assert snapshot.to_dict() == {"messages": [], "version": 0, "compressed_history": None}
    request = replace(_node("snapshot"), input_snapshot=snapshot)
    assert run_request_from_dict(request.to_dict()) == request
    frozen = replace(request, input_snapshot=replace(snapshot, assistant_context_text="本轮冻结资料"))
    assert run_request_from_dict(frozen.to_dict()) == frozen


def test_compression_keeps_frozen_assistant_material() -> None:
    """压缩普通历史时不得丢弃本轮独立资料。"""
    request = _execution().request
    request = replace(request, input_snapshot=replace(request.input_snapshot, messages=(
        ConversationMessage("history-1", MessageRole.USER, "之前的问题", "2026-12-08T00:00:00Z"),
        *request.input_snapshot.messages,
    )))
    batches = (ConversationBatch("history-1", request.input_snapshot.messages, 1),)
    compressed = _request_with_compressed_history(request, batches, "历史摘要", 1)
    assert compressed.input_snapshot.assistant_context_text == request.input_snapshot.assistant_context_text


def test_resume_without_conversation_slot_keeps_frozen_assistant_material() -> None:
    """审批和委派恢复共用的重建函数保留资料，即使历史为空。"""
    slot = ContextSlotSnapshot(
        "assistant_context", ContextOwner.RUN, ContextContributionKind.SYSTEM_CONTENT,
        ContextPersistenceMode.SNAPSHOT, ContextSlotStatus.INCLUDED, 65,
        TextSlotContent("冻结业务资料"),
    )
    version = ContextVersion(1, "2026-12-08T00:00:00Z", (slot,), "content", "tools")
    assert _input_snapshot_from_context_version(version).assistant_context_text == "冻结业务资料"


def test_assistant_history_origin_requires_batch_and_roundtrips() -> None:
    """整理来源显式关联批次并沿用现有来源编解码。"""
    origin = RunOrigin(RunOriginKind.ASSISTANT_HISTORY, "batch-1")
    assert RunOrigin.from_value(origin.to_dict()) == origin
    request = replace(_node("history-origin"), origin=origin)
    assert run_request_from_dict(request.to_dict()).origin == origin
    with pytest.raises(ValueError, match="batch_id"):
        RunOrigin(RunOriginKind.ASSISTANT_HISTORY)


@pytest.mark.asyncio
async def test_prepared_driver_forwards_only_first_output_port(tmp_path, monkeypatch) -> None:
    """重复订阅复用唯一驱动，首次启动的输出端口传入引擎。"""
    engine, _, coordinator, _, _ = _stack(tmp_path)
    request = _node("prepared-output")
    await coordinator.prepare_run(request)
    first_port, duplicate_port = cast(LLMOutputPort, object()), cast(LLMOutputPort, object())
    observed = []
    original = engine.start_prepared

    async def capture(run_id, output_port=None):
        observed.append(output_port)
        return await original(run_id)

    monkeypatch.setattr(engine, "start_prepared", capture)
    coordinator.schedule_prepared(request.run_id, first_port)
    await coordinator.start_prepared(request.run_id, duplicate_port)
    assert observed == [first_port]
