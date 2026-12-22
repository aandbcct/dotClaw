"""以共享契约的请求和回执验证真实客户端编解码。"""

import asyncio
import json

import httpx
import pytest

from dotclaw.shared_memory.port import (
    Disputed, History, HubError, NoCurrent, ReadRequest, RecallRequest, SourceRequest, WriteRequest,
)


async def test_concurrent_reads_and_reconnection(fake_hub, hub_examples):
    client, responses, calls = fake_hub
    query = RecallRequest(**hub_examples["query"])
    responses.extend([hub_examples["recall"]] * 5)
    batches = await asyncio.gather(*(client.recall(query) for _ in range(5)))
    assert len(calls) == 6
    assert all(json.loads(c.content) == hub_examples["query"] for c in calls[1:])
    assert batches[0].memories.normal[0].evidence[0].span == (2, 9)
    responses.extend([httpx.ReadTimeout("synthetic"), hub_examples["hops"]])
    with pytest.raises(HubError, match="unavailable"):
        await client.recall(query)
    links = (await client.recall(RecallRequest(**hub_examples["hops_query"]))).links
    assert links[0].to == links[1].from_id
    assert [r.url.path for r in calls[6:]] == ["/v1/hub/recall", "/v1/hub/identity", "/v1/hub/recall"]


@pytest.mark.parametrize("patch,code", [
    ({"instance_id": "other"}, "identity_mismatch"),
    ({"scope": {"app_id": "default", "user_id": "", "agent_id": ""}}, "identity_mismatch"),
    ({"scope": {}}, "protocol_error"),
    ({"capabilities": []}, "unsupported"),
])
async def test_reject_before_body(fake_hub, hub_identity, patch, code):
    client, _, calls = fake_hub
    hub_identity.update(patch)
    for _ in range(2):
        with pytest.raises(HubError, match=code):
            await client.recall(RecallRequest(query="不应发送"))
    assert len(calls) == 1 and not calls[0].content


@pytest.mark.parametrize("status,code", [
    (401, "unauthorized"), (403, "unauthorized"), (404, "not_found"),
    (409, "conflict"), (422, "invalid_request"), (503, "unavailable"), (302, "protocol_error"),
])
async def test_http_failure(fake_hub, status, code):
    client, responses, calls = fake_hub
    responses.append(httpx.Response(status, text="不得泄露"))
    with pytest.raises(HubError, match=code) as error:
        await client.receipt("desk-1")
    assert error.value.retryable == (status == 503)
    assert "不得泄露" not in str(error.value)
    assert len(calls) == 2


@pytest.mark.parametrize("request_name,reply", [
    ("auto", "saved"), ("remember", "reused"), ("correct", "conflict"),
])
async def test_write_and_receipt(fake_hub, hub_examples, request_name, reply):
    client, responses, calls = fake_hub
    body = hub_examples[request_name]
    responses.extend([hub_examples[reply]] * 2)
    receipt = await client.submit(WriteRequest(**body))
    assert json.loads(calls[1].content) == {"wait": False, **body}
    assert len(calls) == 2
    assert receipt == await client.receipt(receipt.request_id)
    assert calls[-1].url.path == "/v1/hub/writes/" + body["request_id"]
    assert receipt.result.model_dump(exclude_unset=True, mode="json") == hub_examples[reply]["result"]


async def test_incomplete_receipts(fake_hub, hub_examples):
    client, responses, _ = fake_hub
    pending = dict(hub_examples["saved"], status="pending", result=None)
    failed = dict(pending, status="failed", error="offline", retryable=True)
    responses.extend([pending, dict(pending, status="running"), failed])
    for status in ("pending", "running", "failed"):
        assert (await client.receipt("desk-1")).status == status
    del failed["retryable"]
    for response in (failed, dict(pending, status="done"), dict(pending, request_id="other")):
        responses.append(response)
        with pytest.raises(HubError, match="protocol_error"):
            await client.receipt("desk-1")


async def test_response_contract(fake_hub, hub_examples):
    client, responses, _ = fake_hub
    response = hub_examples["recall"]
    item = response["memories"]["normal"][0]
    item.update(memory_at=None, future="扩展")
    response["memories"]["procedures"].append(dict(item, kind="procedure", memory_id="P1"))
    responses.append(response)
    query = RecallRequest(query="测试")
    assert (await client.recall(query)).memories.procedures[0].memory_at is None
    del item["memory_id"]
    hops = hub_examples["hops"]
    hops["memories"]["normal"].pop()
    for value in (hops, response, httpx.Response(200, content=b"{")):
        responses.append(value)
        with pytest.raises(HubError, match="protocol_error"):
            await client.recall(query)


async def test_detail_and_sources(fake_hub, hub_examples):
    client, responses, calls = fake_hub
    item = hub_examples["recall"]["memories"]["normal"][0]
    responses.extend([
        item, {"state": "no_current"}, {"state": "disputed", "items": [item]},
        {"items": [item], "truncated": False, "next_cursor": None},
        hub_examples["conversation"], hub_examples["file"],
    ])
    assert (await client.read(ReadRequest(memory_id="V1"))).fact_id == "V1"
    for cls in (NoCurrent, Disputed):
        assert isinstance(await client.read(ReadRequest(memory_id="V1", view="current")), cls)
    assert isinstance(await client.read(ReadRequest(memory_id="V1", view="history", purpose="history")), History)
    source = await client.source(SourceRequest(source_id="R1", purpose="history", context_turns=0, start=2, end=9))
    assert source.conversations[0].is_anchor
    assert calls[-1].url.path == "/v1/hub/conversations/R1"
    passage = await client.source(SourceRequest(file_version="F2", purpose="explicit", page=2, start=0, end=8))
    assert passage.items[0].memory_ids == ["V8"]
    assert calls[-1].url.path == "/v1/hub/files/F2/passages"
    assert dict(calls[-1].url.params) == {"page": "2", "start": "0", "end": "8", "purpose": "explicit"}


async def test_missing_identity_is_not_a_missing_receipt():
    from dotclaw.config.settings import SharedMemoryConfig
    from dotclaw.shared_memory.hub import HubClient

    config = SharedMemoryConfig("http://hub.test/v1/hub", "test", "default", "default", "desk", "TOKEN")
    calls = []

    def old_hub(request):
        calls.append(request)
        return httpx.Response(404)

    client = HubClient(config, token="synthetic", transport=httpx.MockTransport(old_hub))
    try:
        with pytest.raises(HubError, match="unsupported"):
            await client.receipt("desk-1")
        assert [call.url.path for call in calls] == ["/v1/hub/identity"]
    finally:
        await client.close()
