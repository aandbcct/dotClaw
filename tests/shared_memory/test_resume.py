"""运行已结束后的补交不再进入工具执行器，原会话与原目标仍是必要条件。"""

import asyncio
from dataclasses import replace
from shutil import copytree
import time

import httpx
import pytest

from dotclaw.config.settings import LLMClientConfig
from dotclaw.llm.base import EmptyModelResponseError
from dotclaw.runtime.domain.state import RunOutcome
from tests.shared_memory.live import CHANGE
from tests.shared_memory.test_live_turn import Interrupted, REMEMBER, TEXT


async def test_projected_but_not_registered(live, monkeypatch):
    secret = "synthetic-before-registration"
    live.config.llm.clients["sample"] = LLMClientConfig(api_key=secret)
    live.model.steps.extend(["工作台回复" + secret, "助理回复" + secret])
    async with live.open() as host:
        monkeypatch.setattr(host._memory_dispatch, "wake", lambda run: None)
        desk = host.session_interaction
        first = await desk.submit(await desk.create_session(), "工作台原话" + secret)
        second = await live.assistant(host, "助理原话" + secret)
        assert first.final_message and second.final_message
        assert not live.automatic
    live.config.llm.clients["sample"] = LLMClientConfig(api_key="synthetic-after-registration")
    async with live.open() as host:
        await host._memory_dispatch.drain()
        assert sorted(item["messages"][0]["content"] for item in live.automatic) == sorted([
            "工作台原话[redacted]", "助理原话[redacted]",
        ])
        assert secret not in str(live.automatic)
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
    secret = "synthetic-previous-credential"
    live.config.llm.clients["sample"] = LLMClientConfig(api_key=secret)
    instruction = "请记住青禾周五试用。"
    rest = "设备采购也完成了。"
    live.config.tools.approval_commands = [CHANGE]
    live.model.steps.extend([
        (CHANGE, dict(mode="remember", instruction=instruction, statement="青禾周五试用。")),
        "这项写入没有执行。" + secret,
    ])
    live.auto_responses.append(503)
    async with live.open() as host:
        desk = host.session_interaction
        result = await desk.submit(await desk.create_session(), f"🌱fixture-token。{secret}。{secret}。" + instruction + rest)
        assert result.approval_id
        assert not live.automatic
        assert (await desk.resolve_approval(result.approval_id, False)).final_message
        await host._memory_dispatch.drain()
        first, = live.automatic
        user = first["messages"][0]
        (start, end), = user["denied_spans"]
        assert "fixture-token" not in user["content"]
        assert secret not in str(first)
        assert secret not in str((await host.run_repository.find_run(result.run_id)).memory)
        assert user["content"][start:end] == instruction
        assert user["content"][end:] == rest
    live.config.llm.clients["sample"] = LLMClientConfig(api_key="synthetic-replacement")
    live.responses.append(404)
    async with live.open() as host:
        await host._memory_dispatch.drain()
        assert [p for p, _ in live.calls] == ["identity", "writes", "identity", "writes/" + first["request_id"], "writes"]
        assert live.automatic == [first, first]


@pytest.mark.parametrize("newly_sensitive", [False, True])
async def test_offline_first_submission_uses_original_redaction(live, newly_sensitive):
    secret = "synthetic-old-offline"
    live.config.llm.clients["sample"] = LLMClientConfig(api_key=secret)
    live.online = False
    live.model.steps.append("原答复" + secret)
    async with live.open() as host:
        result = await live.assistant(host, "原输入" + secret)
        await host._memory_dispatch.drain()
        assert not live.automatic
    live.online = True
    live.config.llm.clients["sample"] = LLMClientConfig(api_key="原输入" if newly_sensitive else "synthetic-new")
    async with live.open() as host:
        await host._memory_dispatch.drain()
        if newly_sensitive:
            assert not live.automatic
            entry, = (await host.run_repository.find_run(result.run_id)).memory["delivery"]
            assert entry["status"] == "stopped" and entry["reason"] == "redaction_changed"
        else:
            auto, = live.automatic
            assert [m["content"] for m in auto["messages"]] == ["原输入[redacted]", "原答复[redacted]"]


async def test_rotation_after_explicit_post_before_tool_commit(live, hub_examples):
    def interrupt(_):
        raise Interrupted()

    secret = "synthetic-in-flight"
    live.config.llm.clients["sample"] = LLMClientConfig(api_key=secret)
    live.responses.append(interrupt)
    live.model.steps.extend([REMEMBER, "收到。"])
    async with live.open() as host:
        desk = host.session_interaction
        with pytest.raises(Interrupted):
            await desk.submit(await desk.create_session(), secret + "。" + TEXT)
        first = live.foreground[-1][1]
        run_id = first["source"]["message"].split(":")[0]
        # 正常关闭会取消运行，保留中断时的原账本供重启。
        snapshot = live.root / "interrupted"
        copytree(live.config.runtime.directory, snapshot)
    live.config.runtime.directory = str(snapshot)
    live.config.llm.clients["sample"] = LLMClientConfig(api_key="synthetic-new-flight")
    live.responses.extend([404, hub_examples["reused"]])
    async with live.open() as host:
        assert (await host.session_interaction.resume_run(run_id)).final_message
        await host._memory_dispatch.drain()
        assert live.foreground[-2:] == [("writes/" + first["request_id"], None), ("writes", first)]
        assert secret not in str(live.calls)


@pytest.mark.parametrize("access", ["revoked", "ask", "approved", "allowed"])
async def test_explicit_repost_requires_current_access_and_original_approval(live, hub_examples, access):
    secret = "synthetic-old-tool"
    live.config.llm.clients["sample"] = LLMClientConfig(api_key=secret)
    if access == "approved":
        live.config.tools.approval_commands = [CHANGE]
    text = "记住蓝桥周五试用。"
    live.model.steps.extend([(CHANGE, dict(mode="remember", instruction=text, statement=text[2:])), "仍在确认。"])
    live.responses.append({**hub_examples["saved"], "status": "pending", "result": None})
    live.auto_responses.append(503)
    async with live.open() as host:
        desk = host.session_interaction
        result = await desk.submit(await desk.create_session(), secret + "。" + text)
        if access == "approved":
            assert result.approval_id
            await desk.resolve_approval(result.approval_id, True)
        await host._memory_dispatch.drain()
        first = live.foreground[1][1]
        assert secret not in str(first) and first["content"][slice(*first["span"])] == text[2:]
        assert "redactions" not in str(live.model.inputs[-1][0][-1].content)
        auto, = live.automatic
    live.config.llm.clients["sample"] = LLMClientConfig(api_key="synthetic-replaced-tool")
    if access == "revoked":
        live.config.tools.disabled_tools = [CHANGE]
    if access == "ask":
        live.config.tools.approval_commands = [CHANGE]
    allowed = access in ("approved", "allowed")
    live.responses.append(404)
    if allowed:
        live.responses.append(hub_examples["reused"])
    live.responses.append(404)
    async with live.open() as host:
        await host._memory_dispatch.drain()
        assert ("writes/" + first["request_id"], None) in live.foreground
        assert [b for p, b in live.foreground if p == "writes"] == ([first, first] if allowed else [first])
        assert live.automatic == [auto, auto]
        explicit, _ = (await host.run_repository.find_run(result.run_id)).memory["delivery"]
        if allowed:
            assert explicit["status"] == "done"
        else:
            assert explicit["status"] == "stopped"
            assert explicit["reason"] == ("unauthorized" if access == "revoked" else "approval_required")
