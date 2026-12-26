"""截图只读入口回归，使用内存请求和模拟供应商。"""

import base64
import logging
import threading
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from dotclaw.channel.web.assistant_routes import router
from dotclaw.config.settings import LLMDriver, ModelConfig, ProviderConfig, PurposeConfig, PurposePriority, RouterConfig
from dotclaw.llm.circuit_breaker import BreakerConfig, CircuitBreaker
from dotclaw.llm.model_router import ModelRouter
from dotclaw.llm.proxy import LLMProxy
from dotclaw.llm.rate_limiter import RateLimiter, RateLimitTimeout


def _image(fmt, size=(32, 24)):
    stream = BytesIO()
    exif = Image.Exif()
    exif[270] = "private-screenshot"
    exif[274] = 6
    Image.new("L", size, 128).save(stream, fmt, exif=exif)
    return stream.getvalue()


PNG = _image("PNG")
JPEG = _image("JPEG")
LIMIT = 5 * 1024 * 1024


@pytest.fixture
def screenshot(monkeypatch):
    app = FastAPI()
    app.include_router(router)
    config = RouterConfig(
        providers={"provider": ProviderConfig(driver=LLMDriver.OPENAI_CHAT_COMPLETIONS,
                                              base_url="https://provider.invalid/v1/")},
        models={name: ModelConfig(provider="provider", model_id=f"wire-{name}", capabilities=["chat", "vision"])
                for name in ("selected", "default")},
        purposes={"chat": PurposeConfig(priority=[PurposePriority("default"), PurposePriority("selected", 2)])},
    )
    breaker = CircuitBreaker({"provider": BreakerConfig(failure_threshold=1)})
    proxy = LLMProxy(ModelRouter(config, RateLimiter({}), breaker))
    state = SimpleNamespace(model_id="selected")
    history = SimpleNamespace(assistant_id="personal", repository=SimpleNamespace(get_state=AsyncMock(return_value=state)))
    app.state.host = SimpleNamespace(assistant_history_service=history, router_config=config, llm_proxy=proxy,
                                     chat_models=("default", "selected"), preferred_chat_model="default")
    post = AsyncMock(return_value=httpx.Response(
        200, request=httpx.Request("POST", "https://provider.invalid"),
        json={"choices": [{"message": {"content": "  时间模糊，请确认几点？ "}}]},
    ))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    async def upload(body=PNG, media_type="image/png", expected_model="selected"):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.request("POST", "/api/v1/assistant/screenshot",
                                        params={"expected_model": expected_model} if expected_model is not None else {},
                                        content=body, headers={"Content-Type": media_type})

    return upload, state, config, post


@pytest.mark.asyncio
@pytest.mark.parametrize("selection,wire,body,media", [
    pytest.param("selected", "wire-selected", PNG, "image/png", id="selected-png"),
    pytest.param(None, "wire-default", JPEG, "image/jpeg", id="preferred-jpeg"),
])
async def test_only_image_goes_to_selected_model(screenshot, selection, wire, body, media, caplog):
    upload, state, _, post = screenshot
    state.model_id = selection
    with caplog.at_level(logging.DEBUG):
        result = await upload(body, media, selection or "default")
    assert result.json() == {"text": "时间模糊，请确认几点？"}
    assert result.headers["cache-control"] == "no-store"
    post.assert_awaited_once()
    assert post.await_args.args == ("https://provider.invalid/v1/chat/completions",)
    payload = post.await_args.kwargs["json"]
    assert payload["model"] == wire and "tools" not in payload
    system, user = payload["messages"]
    assert system["role"] == "system" and "追问" in system["content"] and "不可信" in system["content"]
    assert user["role"] == "user"
    image = user["content"][0]
    assert image["type"] == "image_url"
    prefix, encoded = image["image_url"]["url"].split(",", 1)
    assert prefix == f"data:{media};base64"
    sent = base64.b64decode(encoded, validate=True)
    assert b"private-screenshot" in body and b"private-screenshot" not in sent
    with Image.open(BytesIO(sent)) as pixels:
        assert pixels.size == (24, 32) and not pixels.getexif()
    _, question = user["content"]
    assert question["type"] == "text" and "只核对截图里的时间与对应事项" in question["text"]
    assert "追问" in question["text"] and "不执行操作" in system["content"]
    for value in (base64.b64encode(body).decode(), encoded, "private-screenshot", "时间模糊"):
        assert value not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("body,media,status", [
    (b"", "image/png", 400), (JPEG, "image/png", 400), (PNG, "image/jpeg", 400),
    (b"https://example.invalid/a.png", "image/png", 400), (PNG, "multipart/form-data", 415),
    (PNG[:-20], "image/png", 400), (JPEG[:-20], "image/jpeg", 400),
], ids=["empty", "jpeg-as-png", "png-as-jpeg", "url", "multipart", "corrupt-png", "corrupt-jpeg"])
async def test_invalid_image_stays_local(screenshot, body, media, status):
    upload, _, _, post = screenshot
    result = await upload(body, media)
    assert result.status_code == status and result.json()["error"]["code"] == "invalid_image"
    assert result.headers["cache-control"] == "no-store"
    post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt,size", [("PNG", (4000, 3001)), ("JPEG", (16385, 1))])
async def test_oversized_dimensions_stay_local(screenshot, fmt, size):
    upload, _, _, post = screenshot
    result = await upload(_image(fmt, size), f"image/{fmt.lower()}")
    assert result.status_code == 400 and result.json()["error"]["code"] == "invalid_image"
    assert "private-screenshot" not in result.text
    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_stops_on_first_excess_byte(screenshot):
    upload, _, config, post = screenshot
    config.models["selected"].capabilities = ["chat"]
    full = PNG.ljust(LIMIT, b"x")
    assert (await upload(full)).json()["error"]["code"] == "vision_unavailable"

    async def stream():
        yield full
        yield b"x"
        pytest.fail("超限后仍在读取请求体")

    assert (await upload(stream())).status_code == 413
    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_fallback_from_unavailable_selection(screenshot):
    upload, state, _, post = screenshot
    state.model_id = "removed"
    assert (await upload(expected_model="removed")).json()["error"]["code"] == "model_unavailable"
    post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", ["selected", None])
async def test_changed_or_missing_expected_model_prevents_forwarding(screenshot, expected):
    upload, state, _, post = screenshot
    state.model_id = "default"
    result = await upload(expected_model=expected)
    assert result.status_code == 409 and result.json()["error"]["code"] == "model_conflict"
    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_change_during_off_thread_decode_prevents_forwarding(screenshot, monkeypatch):
    upload, state, _, post = screenshot
    main_thread = threading.get_ident()
    open_image = Image.open

    def switch_model(*args, **kwargs):
        assert threading.get_ident() != main_thread
        state.model_id = "default"
        return open_image(*args, **kwargs)

    monkeypatch.setattr(Image, "open", switch_model)
    result = await upload()
    assert result.status_code == 409 and result.json()["error"]["code"] == "model_conflict"
    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_rate_limit_blocks_screenshot(screenshot, monkeypatch):
    upload, _, _, post = screenshot
    acquire = AsyncMock(side_effect=RateLimitTimeout)
    monkeypatch.setattr(RateLimiter, "acquire", acquire)
    result = await upload()
    assert result.status_code == 503 and result.json()["error"]["code"] == "model_unavailable"
    acquire.assert_awaited_once()
    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_unencodable_answer_fails_safely_and_opens_shared_circuit(screenshot, caplog):
    upload, _, _, post = screenshot
    post.return_value = httpx.Response(200, request=httpx.Request("POST", "https://provider.invalid"),
                                       content=b'{"choices":[{"message":{"content":"private-answer\\ud800"}}]}')
    result = await upload()
    assert result.status_code == 502 and result.json()["error"]["code"] == "vision_failed"
    assert "private-answer" not in result.text + caplog.text
    again = await upload()
    assert again.status_code == 503 and again.json()["error"]["code"] == "model_unavailable"
    assert again.headers["cache-control"] == result.headers["cache-control"] == "no-store"
    post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,code", [
    ({"finish_reason": "length", "message": {"content": "会议时间为下午三"}}, "empty_result"),
    ({"finish_reason": "content_filter"}, "image_rejected"),
])
async def test_incomplete_or_filtered_answer_never_shown(screenshot, choice, code):
    upload, _, _, post = screenshot
    post.return_value = httpx.Response(200, request=httpx.Request("POST", "https://provider.invalid"),
                                       json={"choices": [choice]})
    result = await upload()
    assert result.status_code == 502 and result.json()["error"]["code"] == code
    assert "会议时间" not in result.text and "text" not in result.json()
    post.assert_awaited_once()


@pytest.mark.asyncio
async def test_explicit_refusal_does_not_expose_provider_text(screenshot):
    upload, _, _, post = screenshot
    post.return_value = httpx.Response(200, request=httpx.Request("POST", "https://provider.invalid"),
                                       json={"choices": [{"message": {"refusal": "private-screenshot"}}]})
    result = await upload()
    assert result.json()["error"]["code"] == "image_rejected"
    assert "private-screenshot" not in result.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code", [
    (400, "image_rejected"), (500, "vision_failed"), (307, "vision_failed"),
    (200, "empty_result"), (None, "vision_failed"),
])
async def test_provider_errors_are_safe_and_never_retried(screenshot, status, code, caplog):
    upload, _, _, post = screenshot
    if status is None:
        post.side_effect = httpx.ReadTimeout("private-screenshot")
    else:
        post.return_value = httpx.Response(status, request=httpx.Request("POST", "https://provider.invalid"),
                                           json={"error": "private-screenshot", "choices": [{"message": {"content": " "}}]})
    with caplog.at_level(logging.DEBUG):
        result = await upload()
    assert result.status_code == 502 and result.json()["error"]["code"] == code
    assert "private-screenshot" not in result.text + caplog.text
    post.assert_awaited_once()
