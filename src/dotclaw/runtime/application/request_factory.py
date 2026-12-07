"""从既有会话快照创建带可信执行策略的冻结运行请求。"""

from __future__ import annotations

import uuid
from typing import Protocol

from ..domain.facts import HistoryCompressionSnapshot, MessageRole, utc_now_iso
from ..domain.scope import ExecutionBinding, RunProfile, RunScope, RunScopeKind
from .dto import ConversationMessage, InputSnapshot, RunRequest


class ConversationSource(Protocol):
    conversation_id: str
    user_query: str
    final_answer: str
    created_at: str


class HistoryCompressionSnapshotSource(Protocol):
    version: int
    covered_through_conversation_id: str
    content: str
    content_hash: str


class SessionSnapshotSource(Protocol):
    id: str
    conversation_version: int
    model: str
    conversations: list[ConversationSource]

    def active_history_compression(self) -> HistoryCompressionSnapshotSource | None: ...


def create_run_request(
    session: SessionSnapshotSource,
    agent_id: str,
    user_message: str,
    profile: RunProfile,
    execution_binding: ExecutionBinding | None = None,
    scope: RunScope | None = None,
) -> RunRequest:
    """复制既有会话历史，并冻结可信入口提供的 profile/binding。"""
    compressed_history = _active_compression_snapshot(session)
    history: list[ConversationMessage] = []
    for conversation in _uncovered_conversations(session.conversations, compressed_history):
        history.extend((
            ConversationMessage(conversation.conversation_id, MessageRole.USER, conversation.user_query, conversation.created_at),
            ConversationMessage(f"{conversation.conversation_id}:assistant", MessageRole.ASSISTANT,
                                conversation.final_answer, conversation.created_at),
        ))
    return create_run_request_from_snapshot(
        scope or RunScope(RunScopeKind.SESSION, session.id, session.id), session.id, agent_id, user_message,
        InputSnapshot(tuple(history), session.conversation_version, compressed_history), profile,
        execution_binding, session.model,
    )


def create_run_request_from_snapshot(
    scope: RunScope,
    projection_session_id: str | None,
    agent_id: str,
    user_message: str,
    input_snapshot: InputSnapshot,
    profile: RunProfile,
    execution_binding: ExecutionBinding | None = None,
    model_id: str = "",
) -> RunRequest:
    """基于不可变输入与受信执行策略创建单次运行请求。"""
    return RunRequest(
        scope=scope,
        lease_id=f"lease-{uuid.uuid4().hex}",
        agent_id=agent_id,
        user_message=ConversationMessage(f"input-{uuid.uuid4().hex}", MessageRole.USER, user_message, utc_now_iso()),
        input_snapshot=input_snapshot,
        profile=profile,
        projection_session_id=projection_session_id,
        execution_binding=execution_binding,
        model_id=model_id,
    )


def _active_compression_snapshot(session: SessionSnapshotSource) -> HistoryCompressionSnapshot | None:
    compression = session.active_history_compression()
    if compression is None:
        return None
    return HistoryCompressionSnapshot(compression.version, compression.covered_through_conversation_id,
                                     compression.content, compression.content_hash)


def _uncovered_conversations(
    conversations: list[ConversationSource],
    compressed_history: HistoryCompressionSnapshot | None,
) -> tuple[ConversationSource, ...]:
    if compressed_history is None:
        return tuple(conversations)
    boundary_index = next((index for index, conversation in enumerate(conversations)
                           if conversation.conversation_id == compressed_history.covered_through_conversation_id), None)
    if boundary_index is None:
        raise ValueError("活动历史压缩边界不属于当前 Session")
    return tuple(conversations[boundary_index + 1:])
