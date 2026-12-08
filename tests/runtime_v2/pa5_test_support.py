"""PA5 Runtime 迁移测试共用的精确值对象构造。"""

from __future__ import annotations

from dotclaw.runtime.domain.scope import RunScope, RunScopeKind


def session_scope(session_id: str) -> RunScope:
    """按真实测试会话构造工作台归属。"""
    return RunScope(RunScopeKind.SESSION, session_id, session_id)


def assistant_chat_scope(session_id: str) -> RunScope:
    """按真实助理聊天会话构造助理归属。"""
    return RunScope(RunScopeKind.ASSISTANT, "personal", f"chat:{session_id}")


def runtime_scope(session_id: str) -> RunScope:
    """为工作台会话或固定助理会话返回其准确运行归属。"""
    if session_id == "personal-assistant":
        return assistant_chat_scope(session_id)
    return session_scope(session_id)


def followup_scope(check_id: str) -> RunScope:
    """按跟进检查标识构造无会话投影的隔离归属。"""
    return RunScope(RunScopeKind.ASSISTANT, "personal", f"followup:{check_id}")
