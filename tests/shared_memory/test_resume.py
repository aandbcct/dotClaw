"""运行已结束后的补交不再进入工具执行器，原会话与原目标仍是必要条件。"""

import asyncio
from dataclasses import replace
import time

import httpx
import pytest

from dotclaw.llm.base import EmptyModelResponseError
from dotclaw.runtime.domain.state import RunOutcome
from tests.shared_memory.live import CHANGE


async def test_projected_but_not_registered(live, monkeypatch):
    live.model.steps.extend(["工作台回复", "助理回复"])
    async with live.open() as host:
        monkeypatch.setattr(host._memory_dispatch, "wake", lambda run: None)
        desk = host.session_interaction
        first = await desk.submit(await desk.create_session(), "工作台原话")
        second = await live.assistant(host, "助理原话")
        assert first.final_message and second.final_message
        assert not live.automatic
    async with live.open() as host:
        await host._memory_dispatch.drain()
        assert sorted(item["messages"][0]["content"] for item in live.automatic) == sorted(["工作台原话", "助理原话"])
        await host._memory_dispatch.recover()
        await host._memory_dispatch.drain()
        assert len(live.automatic) == 2


@pytest.mark.parametrize("stage", ["missing", "done", "changed", "deleted"])
async def test_resume_auto_after_lost_response(live, stage, hub_examples):
    def lost(_):
        raise httpx.ReadTimeout("模拟已发送但未收到响应")

    live.auto_responses.append(lost)
    live.model.steps.append("建议尝试另外一条线路。")
    async with live.open() as host:
        desk = host.session_interaction
        session = await desk.create_session()
        result = await desk.submit(session, "青禾在切换线路。")
        assert result.final_message
        await host._memory_dispatch.drain()
        first, = live.automatic
        if stage == "deleted":
            await desk.delete_session(session.id)
    if stage == "changed":
        live.identity["instance_id"] = "second"
        live.config.shared_memory = replace(live.config.shared_memory, instance_id="second")
    if stage in ("missing", "done"):
        live.responses.append(404 if stage == "missing" else {**hub_examples["saved"], "request_id": first["request_id"]})
    async with live.open() as host:
        await host._memory_dispatch.drain()
        expected = ["identity", "writes", "identity"]
        if stage in ("missing", "done"):
            expected.append("writes/" + first["request_id"])
        if stage == "missing":
            expected.append("writes")
            assert live.automatic == [first, first]
        assert [path for path, _ in live.calls] == expected


async def test_offline_turn_reconnect(live):
    live.online = False
    live.model.steps.append("独立业务可以继续。")
    async with live.open() as host:
        assert (await live.assistant(host, "青禾今天开始采购。")).final_message
        dispatch = host._memory_dispatch
        await dispatch.drain()
        assert all(path == "identity" for path, _ in live.calls)
        live.online = True
        await dispatch.reconnect()
        await dispatch.drain()
        assert live.automatic[0]["messages"][0]["content"] == "青禾今天开始采购。"
        assert len(live.automatic) == 1


@pytest.mark.parametrize("cancel", [False, True])
async def test_unfinished_dialogue_only_recovers_explicit_write(live, hub_examples, cancel):
    entered = asyncio.Event()

    async def no_answer():
        entered.set()
        if cancel:
            await asyncio.Event().wait()
        raise EmptyModelResponseError()

    text = "记住青禾今天开始采购。"
    live.model.steps.extend([(CHANGE, dict(mode="remember", instruction=text, statement=text[2:])), no_answer])
    live.responses.append({**hub_examples["saved"], "status": "pending", "result": None})
    async with live.open() as host:
        desk = host.session_interaction
        session = await desk.create_session()
        async with asyncio.timeout(20):
            submit = asyncio.create_task(desk.submit(session, text))
            await entered.wait()
            request_id = live.calls[1][1]["request_id"]
            live.responses.append(404 if cancel else {**hub_examples["saved"], "request_id": request_id})
            if cancel:
                run = await desk.get_run(session.id)
                await desk.cancel(run.run_id, "本人取消")
            result = await submit
            if cancel:
                jobs = tuple(host._runtime_services.coordinator._cancellation_jobs.values())
                await asyncio.gather(*jobs)
        dispatch = host._memory_dispatch
        await dispatch.drain()
        dispatch.tick(now=time.time() + 20)
        await dispatch.drain()
        run = await host.run_repository.find_run(result.run_id)
        assert run.state.outcome() == (RunOutcome.CANCELLED if cancel else RunOutcome.FAILED)
        assert not run.final_message_id
        assert [path for path, _ in live.calls] == ["identity", "writes", "writes/" + request_id]
        assert not live.automatic


async def test_delete_during_explicit_receipt_lookup_prevents_resubmit(live, hub_examples):
    text = "记住青禾试用。"
    live.model.steps.extend([(CHANGE, dict(mode="remember", instruction=text, statement=text[2:])), "还在处理。"])
    live.responses.append({**hub_examples["saved"], "status": "pending", "result": None})
    async with live.open() as host:
        desk = host.session_interaction
        session = await desk.create_session()
        result = await desk.submit(session, text)
        assert result.final_message
        dispatch = host._memory_dispatch
        await dispatch.drain()
        request_id = live.foreground[1][1]["request_id"]

        async def delete_then_missing(_):
            # 原会话删除和查回执发生在同一时间，不得在删除后重建维护请求。
            await desk.delete_session(session.id)
            return 404

        live.responses.append(delete_then_missing)
        dispatch.tick(now=time.time() + 20)
        async with asyncio.timeout(10):
            await dispatch.drain()
        assert [path for path, _ in live.foreground] == ["identity", "writes", "writes/" + request_id]
        assert await host.run_repository.find_run(result.run_id) is None


async def test_explicit_response_lost_while_full_turn_commits(live, hub_examples):
    def lost(_):
        raise httpx.ReadTimeout("明确写回执丢失")

    text = "记住青禾周五试用。设备采购也完成了。"
    live.model.steps.extend([
        (CHANGE, dict(mode="remember", instruction="记住青禾周五试用。", statement="青禾周五试用。")),
        "明确提交还需要确认。",
    ])
    live.responses.extend([lost, 404, hub_examples["reused"]])
    async with live.open() as host:
        desk = host.session_interaction
        result = await desk.submit(await desk.create_session(), text)
        assert result.final_message
        await host._memory_dispatch.drain()
        explicit, retry = [body for path, body in live.foreground if path == "writes"]
        assert explicit == retry
        assert [path for path, _ in live.foreground] == [
            "identity", "writes", "identity", "writes/" + explicit["request_id"], "writes",
        ]
        auto, = live.automatic
        assert auto["request_id"] != explicit["request_id"]
        assert auto["messages"][0]["message"] == explicit["source"]["message"]
        assert auto["messages"][0]["content"] == text
        run = await host.run_repository.find_run(result.run_id)
        assert all(item["status"] == "done" for item in run.memory["delivery"])


async def test_denied_span_survives_redaction_and_lost_auto_response(live):
    instruction = "请记住青禾周五试用。"
    rest = "设备采购也完成了。"
    live.config.tools.approval_commands = [CHANGE]
    live.model.steps.extend([
        (CHANGE, dict(mode="remember", instruction=instruction, statement="青禾周五试用。")),
        "这项写入没有执行。",
    ])
    live.auto_responses.append(503)
    async with live.open() as host:
        desk = host.session_interaction
        result = await desk.submit(await desk.create_session(), "🌱fixture-token。" + instruction + rest)
        assert result.approval_id
        assert not live.automatic
        assert (await desk.resolve_approval(result.approval_id, False)).final_message
        await host._memory_dispatch.drain()
        first, = live.automatic
        user = first["messages"][0]
        (start, end), = user["denied_spans"]
        assert "fixture-token" not in user["content"]
        assert user["content"][start:end] == instruction
        assert user["content"][end:] == rest
    live.responses.append(404)
    async with live.open() as host:
        await host._memory_dispatch.drain()
        assert [p for p, _ in live.calls] == ["identity", "writes", "identity", "writes/" + first["request_id"], "writes"]
        assert live.automatic == [first, first]
