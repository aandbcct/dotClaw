"""真实运行摘要、隔离传输和受控时钟下的轮末投递。"""

import asyncio
import time

import pytest


async def test_pending_running_backoff_and_single_sender(live, hub_examples):
    live.model.steps.append("答复")
    pending = {**hub_examples["saved"], "status": "pending", "result": None}
    live.auto_responses.append(pending)
    async with live.open() as host:
        dispatch = host._memory_dispatch
        desk = host.session_interaction
        run_id = (await desk.submit(await desk.create_session(), "原始输入")).run_id
        await dispatch.drain()
        original, = live.automatic
        run = await host.run_repository.find_run(run_id)
        item, = run.memory["delivery"]
        assert item["sent"] and item["status"] == "pending"
        assert "原始输入" not in str(run.memory)
        dispatch.tick(now=item["retry_at"] - 1)
        await dispatch.drain()
        assert len(live.calls) == 2
        live.responses.append({**pending, "status": "running", "request_id": original["request_id"]})
        for _ in range(3):
            dispatch.tick(now=item["retry_at"])
        await dispatch.drain()
        running, = (await host.run_repository.find_run(run_id)).memory["delivery"]
        assert running["status"] == "running" and running["retry_at"] >= time.time() + 28
        live.responses.append({**hub_examples["saved"], "request_id": original["request_id"]})
        dispatch.tick(now=running["retry_at"])
        await dispatch.drain()
        assert (await host.run_repository.find_run(run_id)).memory["delivery"] == [{"mode": "auto", "status": "done"}]
        assert [p for p, _ in live.calls] == ["identity", "writes"] + ["writes/" + original["request_id"]] * 2


@pytest.mark.parametrize("state", ["permanent", "exhausted", "resolved"])
async def test_exhausted_only_requeues_once_on_reconnect(live, hub_examples, state):
    failed = {**hub_examples["saved"], "status": "failed", "result": None,
              "retryable": state != "permanent", "error": "synthetic"}
    live.model.steps.append("答复")
    live.auto_responses.append(failed)
    async with live.open() as host:
        dispatch = host._memory_dispatch
        await live.assistant(host, "合成原话")
        await dispatch.drain()
        original, = live.automatic
        dispatch.tick(now=time.time() + 600)
        await dispatch.drain()
        assert len(live.calls) == 2
        result = hub_examples["saved"] if state == "resolved" else failed
        live.responses.append({**result, "request_id": original["request_id"]})
        live.auto_responses.append(failed)
        await dispatch.reconnect()
        await dispatch.drain()
        dispatch.tick(now=time.time() + 600)
        await dispatch.drain()
        assert len(live.calls) == {"permanent": 2, "exhausted": 4, "resolved": 3}[state]
        if state == "exhausted":
            assert live.automatic == [original, original]


async def test_delete_while_checking_missing_receipt_prevents_post(live, hub_examples):
    live.model.steps.append("答复")
    live.auto_responses.append({**hub_examples["saved"], "status": "pending", "result": None})
    entered, release = asyncio.Event(), asyncio.Event()

    async def missing(_):
        entered.set()
        await release.wait()
        return 404

    async with live.open() as host:
        dispatch = host._memory_dispatch
        desk = host.session_interaction
        session = await desk.create_session()
        await desk.submit(session, "合成输入")
        await dispatch.drain()
        live.responses.append(missing)
        dispatch.tick(now=time.time() + 20)
        try:
            async with asyncio.timeout(5):
                await entered.wait()
                await desk.delete_session(session.id)
        finally:
            release.set()
        await dispatch.drain()
        assert len(live.automatic) == 1
