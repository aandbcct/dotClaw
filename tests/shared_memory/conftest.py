"""仅使用合成身份和进程内 HTTP 传输。"""

import json
from pathlib import Path

import httpx
import pytest

from dotclaw.config.settings import SharedMemoryConfig
from dotclaw.shared_memory.hub import HubClient


@pytest.fixture
def hub_examples():
    examples = json.loads((Path(__file__).parent / "fixtures/examples.json").read_text("utf-8"))
    # 规格简写省略了队列公共字段。
    for key in ("saved", "conflict", "reused"):
        examples[key].update(
            attempts=1, raw_only=False, error=None, created_at=1797800000, updated_at=1797800005,
        )
    return examples


@pytest.fixture
def hub_identity():
    return {
        "instance_id": "test", "sdk_version": "1",
        "scope": {"app_id": "default", "user_id": "default", "agent_id": ""},
        "capabilities": ["shared_memory"],
    }


@pytest.fixture
async def fake_hub(hub_identity):
    responses = []
    calls = []

    async def dispatch(request):
        assert request.headers["Authorization"] == "Bearer synthetic"
        calls.append(request)
        if request.url.path == "/v1/hub/identity":
            return httpx.Response(200, json=hub_identity)
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(200, json=response)

    config = SharedMemoryConfig(
        base_url="http://hub.test/v1/hub", instance_id="test", app_id="default",
        user_id="default", client_id="desk", token_env="SYNTHETIC",
    )
    client = HubClient(config, token="synthetic", transport=httpx.MockTransport(dispatch))
    try:
        yield client, responses, calls
    finally:
        await client.close()


@pytest.fixture
def live(tmp_path, monkeypatch, hub_identity):
    from tests.shared_memory.live import Live

    return Live(tmp_path, monkeypatch, hub_identity)
