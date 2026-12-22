"""两端从运行和投影取消息，轮末投递与用户可见写入互不替代。"""

import asyncio
from datetime import datetime
import json
import time

import pytest

from tests.shared_memory.live import CHANGE, LOOKUP


TEXT = "记住青禾周五试用。设备采购也完成了。"
REMEMBER = (CHANGE, dict(mode="remember", instruction="记住青禾周五试用。", statement="青禾周五试用。"))


@pytest.mark.parametrize("assistant", [False, True])
async def test_one_turn_same_source_after_redaction(live, hub_examples, assistant):
    release = asyncio.Event()
    received = asyncio.Event()

    async def delay_auto(body):
        received.set()
        await release.wait()
        return hub_examples["saved"]

    live.responses.append(hub_examples["reused"])
    live.auto_responses.append(delay_auto)
    reply = "建议试用时也检查网络。"
    live.model.steps.extend([REMEMBER, reply])
    text = "讨论 token，测试凭据 fixture-token。" + TEXT
    async with live.open() as host:
        desk = host.session_interaction
        try:
            async with asyncio.timeout(15):
                if assistant:
                    result = await live.assistant(host, text)
                else:
                    result = await desk.submit(await desk.create_session(), text)
                assert result.final_message.content == reply
                await received.wait()
                # 网络尚未完成时，已能读取落盘运行，重复唤醒不能二次发起。
                run = await host.run_repository.find_run(result.run_id)
                host._memory_dispatch.wake(run)
                assert run.memory["delivery"] and "青禾" not in json.dumps(run.memory["delivery"], ensure_ascii=False)
        finally:
            release.set()
        await host._memory_dispatch.drain()
        assert [path for path, _ in live.calls] == ["identity", "writes", "writes"]
        explicit, auto = [body for path, body in live.calls if path == "writes"]
        assert explicit["wait"] and not auto["wait"]
        assert explicit["request_id"] != auto["request_id"]
        assert "fixture-token" not in str(live.calls) and "讨论 token" in explicit["content"]
        start, end = explicit["span"]
        assert explicit["content"][start:end] == "青禾周五试用。"
        user, answer = auto["messages"]
        assert "denied_spans" not in user
        assert user["content"] == explicit["content"] and user["content"].endswith(TEXT)
        assert {**auto["source"], **{k: user[k] for k in ("role", "message", "at")}} == explicit["source"]
        assert user["message"] == f"{run.run_id}:{run.input_message_id}"
        assert answer["message"] == f"{run.run_id}:{run.final_message_id}"
        assert answer["content"] == reply and answer["role"] == "assistant" and answer["actor"] == run.agent_id
        if assistant:
            turn = await host.assistant_entry_service._require_turn(run.run_id)
            start_at, end_at = turn.accepted_at, turn.finished_at
        else:
            start_at, end_at = run.started_at, run.ended_at
        assert [user["at"], answer["at"]] == [int(datetime.fromisoformat(t).timestamp()) for t in (start_at, end_at)]
        saved = await host.run_repository.find_run(run.run_id)
        assert saved.memory["delivery"] == [{"mode": "auto", "status": "done"}]


async def test_lookup_receipt_after_delivery_is_local(live, hub_examples):
    live.responses.append({**hub_examples["saved"], "status": "pending", "result": None})
    live.model.steps.extend([REMEMBER, "正在确认。", (LOOKUP, {"ref": "R1", "view": "receipt"}), "原提交已完成。"])
    async with live.open() as host:
        desk = host.session_interaction
        session = await desk.create_session()
        first = await desk.submit(session, TEXT)
        assert first.final_message
        dispatch = host._memory_dispatch
        await dispatch.drain()
        request_id = live.foreground[1][1]["request_id"]
        live.responses.append({**hub_examples["reused"], "request_id": request_id})
        dispatch.tick(now=time.time() + 20)
        await dispatch.drain()
        assert (await desk.submit(session, "刚才那项记住了吗？")).final_message
        await dispatch.drain()
        assert "saved" in live.model.inputs[-1][0][-1].content
        assert [path for path, _ in live.foreground] == ["identity", "writes", "writes/" + request_id]
        assert len(live.automatic) == 2


async def test_quiet_paraphrase_carries_restriction_without_display_ref(live, hub_examples):
    found = hub_examples["recall"]
    found["memories"]["normal"][0]["use"] = "quiet"
    live.responses.extend([found, hub_examples["conversation"]])
    text = "请看青禾试用的原话。"
    live.model.steps.extend([
        (LOOKUP, {"query": "青禾试用", "named": "青禾试用"}),
        (LOOKUP, {"view": "source", "ref": "M1", "named": "青禾试用"}),
        "原定在本周最后一个工作日。",
        "仅按当前对话回答。",
    ])
    async with live.open() as host:
        desk = host.session_interaction
        session = await desk.create_session()
        assert (await desk.submit(session, text)).final_message
        await host._memory_dispatch.drain()
        assert [path for path, _ in live.foreground] == ["identity", "recall", "conversations/R1"]
        assert live.foreground[1][1]["purpose"] == "explicit"
        assert live.automatic[0]["messages"][1]["references"] == [{"memory_id": "V1"}]
        second = await desk.submit(session, "不查记忆，直接回答。")
        run = await host.run_repository.find_run(second.run_id)
        assert not run.memory.get("previous")
        await host._memory_dispatch.drain()
        assert [path for path, _ in live.foreground] == ["identity", "recall", "conversations/R1"]
