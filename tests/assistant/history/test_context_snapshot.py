"""近期原文连续性、当前输入和冻结字段；仅编写，未运行。"""

import json
import pytest

from dotclaw.assistant.history.context import AssistantHistoryContext
from dotclaw.runtime.application.dto import run_request_from_dict
from .entry_support import entry_case


@pytest.mark.asyncio
async def test_snapshot_keeps_roles_and_business_until_runtime(history, ended):
    context = await AssistantHistoryContext(history).build("personal", ended.episode_id, user_text="接着讨论", business_context='{"known":"接受前的状态"}',
        tokenizer_encoding="cl100k_base", context_window=32000, system_instructions="规则")
    assert [message.content for message in context.snapshot.messages] == [ended.user_text, ended.assistant_text]
    assert [message.role.value for message in context.snapshot.messages] == ["user", "assistant"]
    assert context.manifest.turns[0].raw_revision == 2
    assert json.loads(context.snapshot.assistant_context_text)["business"]["known"] == "接受前的状态"


@pytest.mark.asyncio
async def test_too_long_recent_turn_is_omitted_as_whole_with_read_target(history, ended):
    context = await AssistantHistoryContext(history).build("personal", ended.episode_id, user_text="接着讨论", business_context='{}',
        tokenizer_encoding="cl100k_base", context_window=200, system_instructions="规则")
    assert context.snapshot.messages == ()
    assert context.manifest.omitted_turns == 1
    assert json.loads(context.snapshot.assistant_context_text)["omitted_recent"]["read_target"] == {"kind": "turn", "id": ended.id}


@pytest.mark.asyncio
async def test_large_current_input_is_saved_intact_for_runtime_budget_rejection(history):
    case = entry_case(history)
    case.entry._model_settings = lambda model: ("cl100k_base", 128)
    content = "这条超长输入必须完整保留。" * 1000
    accepted = await case.entry.accept(content, "long")
    turn = await history.find_turn("personal", run_id=accepted.run_id)
    assert turn.user_text == content
    request = case.runtime.requests[accepted.run_id]
    assert run_request_from_dict(request.to_dict()).user_message.content == content
    assert request.input_snapshot.assistant_context_text


@pytest.mark.asyncio
async def test_notification_reply_reaches_model_as_frozen_input_after_source_changes(tmp_path):
    """真实宿主接入通知回复，仅模型端口受控，直接取证实际输入消息。"""
    import asyncio
    import hashlib
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from dotclaw.runtime.domain.facts import MessageRole, RunMessage, RunMessageKind
    from dotclaw.personal_tasks.followup_models import (
        FollowupCheckpointInput, FollowupNodeKind, FollowupSetInput, FollowupSource, FollowupSourceKind,
    )
    from tests.personal_tasks.test_proactive_attention_checks import _run_check
    from .process_recovery_support import boot

    root = tmp_path / "notification-frozen-model-input"
    host = await boot(root)
    try:
        # 独立测试显式驱动，关闭定时唤醒以固定接受与首轮模型输入之间的顺序。
        for name in ("_assistant_tick_task", "_assistant_history_tick_task"):
            task = getattr(host, name)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            setattr(host, name, None)
        entry = host.assistant_entry_service
        history = host.assistant_history_service.repository
        task = (await host.personal_task_service.create(title="接受前的季度报告")).task
        # 有事务反馈语义的通知须来自真实进度检查，历史空引用只能回看原文。
        now = datetime(2030, 1, 2, 10, tzinfo=UTC)
        await host.followup_service.set(FollowupSetInput(
            task_id=task.id, expected_task_version=task.version, expected_followup_version=None,
            agreement="季度报告", source_quote="请跟进", first_checkpoint=FollowupCheckpointInput(
                kind=FollowupNodeKind.PROGRESS, at=now-timedelta(minutes=1), purpose="确认结果", explicit_time=False)),
            FollowupSource(FollowupSourceKind.WEB_INPUT, now, input_message_id="source"), "set")
        check = await host.followup_service.prepare_check(task.id, now)
        notification_id = (await _run_check(host.followup_service, check, now, contact=True)).notification_id
        before = await host.notification_service.get(notification_id)
        entry._notifications.get = AsyncMock(wraps=entry._notifications.get)
        entry._reader.read = AsyncMock(wraps=entry._reader.read)
        accepted = await entry.accept("这件事已经完成，不用再跟进了。", "frozen-notification-reply", notification_id)
        entry._notifications.get.assert_awaited_once_with(notification_id)
        entry._reader.read.assert_awaited_once()
        with history.connection_scope(write=True) as connection:
            connection.execute("UPDATE notifications SET title='接受后通知',body='接受后正文' WHERE id=?", (notification_id,))
            connection.execute("UPDATE personal_tasks SET title='接受后事务',version=version+1 WHERE id=?", (task.id,))
        entry._notifications.get.side_effect = AssertionError("重复接受不得重新读取源通知")
        entry._reader.read.side_effect = AssertionError("驱动或重复接受不得重建已冻结业务资料")
        duplicate = await entry.accept("这件事已经完成，不用再跟进了。", "frozen-notification-reply", notification_id)
        assert duplicate.duplicate and duplicate.run_id == accepted.run_id
        captured = []

        async def complete(context, execution, output_port=None):
            # 读取实际进入LLM端口的消息，不能由最终业务结果反推输入。
            payloads = [json.loads(message.content) for message in context.messages if message.content.startswith('{"notice":')]
            assert len(payloads) == 1
            payload = payloads[0]
            notification = payload["business"]["input_notification"]
            linked = payload["business"]["followups"]["items"]
            assert notification["id"] == notification_id and notification["task_ids"] == [task.id]
            assert notification["title"] == before.title and notification["body"] == before.body
            assert len(linked) == 1
            assert linked[0]["task_id"] == task.id and linked[0]["title"] == task.title and linked[0]["task_version"] == task.version
            assert linked[0]["status"] == "pending"
            captured.append({"notification": notification, "linked_tasks": linked, "actual_message_sha256": hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()})
            return RunMessage("controlled-notification-answer", 1, RunMessageKind.LLM_RESPONSE, MessageRole.ASSISTANT, "受控端口已核对冻结输入")

        model = AsyncMock(side_effect=complete)
        host._runtime_services.engine._llm_port = SimpleNamespace(complete=model)
        await entry.drive(accepted.run_id)
        repeated = await entry.accept("这件事已经完成，不用再跟进了。", "frozen-notification-reply", notification_id)
        await entry.drive(repeated.run_id)
        model.assert_awaited_once()
        with history.connection_scope() as connection:
            assert connection.execute("SELECT COUNT(*) FROM assistant_turns").fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM assistant_input_links WHERE notification_id=?", (notification_id,)).fetchone()[0] == 1
            assert connection.execute("SELECT title,version FROM personal_tasks WHERE id=?", (task.id,)).fetchone()[:] == ("接受后事务", task.version + 1)
        assert not (root / "model-calls.jsonl").exists()
        print(json.dumps({"scenario": "M11_controlled_actual_model_input", "real_provider_calls": 0, "actual_model_port_calls": model.await_count, "notification_reads": entry._notifications.get.await_count, "business_context_reads": entry._reader.read.await_count, "captured": captured}, ensure_ascii=False))
    finally:
        await host.shutdown()
