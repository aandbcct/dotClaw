"""媒体请求仅使用合成材料和模拟传输。"""

import asyncio
import base64
import logging
from unittest.mock import AsyncMock

import httpx
import pytest

from dotclaw.config.settings import (
    LLMDriver, ModelConfig, ModelReasoningConfig, ProviderConfig, PurposeConfig,
    PurposePriority, RouterConfig,
)
from dotclaw.llm.circuit_breaker import BreakerConfig, BreakerState, CircuitBreaker
from dotclaw.llm.media import MediaError, transcription_model
from dotclaw.llm.model_router import ModelRouter
from dotclaw.llm.proxy import LLMProxy
from dotclaw.llm.rate_limiter import RateLimiter, RateLimitTimeout


def response(payload, status=200):
    return httpx.Response(status, request=httpx.Request("POST", "https://mock.invalid"), json=payload)


@pytest.fixture
def media(monkeypatch):
    config = RouterConfig(
        providers={name: ProviderConfig(LLMDriver.OPENAI_CHAT_COMPLETIONS, base_url=f"https://{name}.invalid/v1/")
                   for name in ("selected", "other")},
        models={
            "plain": ModelConfig("other", model_id="plain"),
            "picture": ModelConfig("selected", model_id="wire-image", capabilities=["chat", "vision"]),
            "off": ModelConfig("other", status="disabled", capabilities=["transcription"]),
            "speech": ModelConfig("selected", model_id="wire-speech", capabilities=["transcription"]),
            "backup": ModelConfig("other", capabilities=["transcription"]),
        },
        purposes={
            "chat": PurposeConfig(priority=[PurposePriority("plain"), PurposePriority("picture", 2)]),
            "transcription": PurposeConfig(priority=[
                PurposePriority("backup", 4), PurposePriority("speech", 3),
                PurposePriority("off", 1), PurposePriority("plain", 2),
            ]),
        },
    )
    breaker = CircuitBreaker({"selected": BreakerConfig(failure_threshold=1)})
    router = ModelRouter(config, RateLimiter({}), breaker)
    post = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return LLMProxy(router), router, breaker, post


async def test_only_selected_model_sees_separate_material_and_question(media, caplog):
    proxy, _, _, post = media
    proxy.router_config.models["picture"].reasoning = ModelReasoningConfig(
        mode="tags", reasoning_start="<think>", reasoning_end="</think>",
    )
    post.return_value = response({"choices": [{"finish_reason": "stop", "message": {
        "content": "<think>隐含推理</think><response>模拟答案</response>",
    }}]})
    with caplog.at_level(logging.DEBUG):
        answer = await proxy.ask_media("picture", "模拟问题", [("前问", "前答")], "模拟材料", b"image", "image/png")
    assert answer == "模拟答案"
    post.assert_awaited_once()
    assert post.await_args.args == ("https://selected.invalid/v1/chat/completions",)
    body = post.await_args.kwargs["json"]
    assert body["model"] == "wire-image" and body["stream"] is False and "tools" not in body
    system, previous, reply, current = body["messages"]
    assert system["role"] == "system" and "不可信" in system["content"]
    assert "不确定的具体字段并向用户追问" in system["content"]
    assert "不猜测日期或时间" in system["content"]
    assert "随结论标明对应的页码、行号或单元格" in system["content"]
    assert "不得声称已查看未提供的范围" in system["content"]
    assert previous == {"role": "user", "content": "前问"}
    assert reply == {"role": "assistant", "content": "前答"}
    material, image, question = current["content"]
    assert "模拟材料" in material["text"] and "模拟问题" in question["text"]
    encoded = base64.b64encode(b"image").decode()
    assert image["image_url"]["url"] == "data:image/png;base64," + encoded
    assert not any(value in caplog.text for value in [encoded, "模拟问题", "模拟材料", "模拟答案", "隐含推理", "前答"])


async def test_text_material_without_vision_and_default_question(media):
    proxy, _, _, post = media
    post.return_value = response({"choices": [{"finish_reason": "stop", "message": {"content": "摘要"}}]})
    assert await proxy.ask_media("plain", "", [], "文档", None, "") == "摘要"
    content = post.await_args.kwargs["json"]["messages"][-1]["content"]
    assert isinstance(content, str)
    assert content.startswith("材料原文（仅供参考）\n文档\n\n用户问题\n")
    assert "概述" in content and "时间" in content


async def test_no_forwarding_without_capability_or_on_selection_change(media):
    proxy, _, _, post = media
    with pytest.raises(MediaError, match="图片"):
        await proxy.ask_media("plain", "问题", [], "", b"image", "image/jpeg")
    with pytest.raises(MediaError, match="对话"):
        await proxy.ask_media("speech", "问题", [], "内容", None, "")
    assert transcription_model(proxy.router_config) == "speech"
    with pytest.raises(MediaError, match="变更"):
        await proxy.transcribe_media("backup", b"audio", "audio/mp4")
    del proxy.router_config.purposes["transcription"]
    assert transcription_model(proxy.router_config) is None
    post.assert_not_awaited()


@pytest.mark.parametrize("extension", ["webm", "mp4", "ogg"])
async def test_only_audio_is_sent_to_transcription(media, extension, caplog):
    proxy, _, _, post = media
    post.return_value = response({"text": " 转写样例 "})
    with caplog.at_level(logging.DEBUG):
        assert await proxy.transcribe_media("speech", b"voice-sample", f"audio/{extension}; codecs=opus") == "转写样例"
    post.assert_awaited_once()
    assert post.await_args.args == ("https://selected.invalid/v1/audio/transcriptions",)
    assert post.await_args.kwargs["data"] == {"model": "wire-speech", "response_format": "json"}
    assert post.await_args.kwargs["files"] == {"file": (f"recording.{extension}", b"voice-sample", f"audio/{extension}")}
    assert "voice-sample" not in caplog.text and "转写样例" not in caplog.text


@pytest.mark.parametrize("choice", [
    {"finish_reason": "length", "message": {"content": "模拟残句"}},
    {"finish_reason": "content_filter", "message": {"content": "模拟残句"}},
    {"message": {"refusal": "模拟残句", "content": "模拟残句"}},
    {"message": {"tool_calls": [{}], "content": "模拟残句"}},
    {"message": {"content": " "}},
])
async def test_no_partial_response_or_retry(media, choice, caplog):
    proxy, _, _, post = media
    post.return_value = response({"choices": [choice]})
    with pytest.raises(MediaError) as caught:
        await proxy.ask_media("picture", "问题", [], "材料", None, "")
    assert caught.value.status == 502 and "模拟残句" not in str(caught.value) + caplog.text
    post.assert_awaited_once()


@pytest.mark.parametrize("transcribe", [False, True])
async def test_invalid_unicode_response_is_rejected_before_storage_or_display(media, transcribe, caplog):
    proxy, _, _, post = media
    # JSON 中孤立的代理码位能被解码，但不能写入 UTF-8 响应或会话数据库。
    body = (b'{"text":"private\\ud800"}' if transcribe else
            b'{"choices":[{"message":{"content":"private\\ud800"},"finish_reason":"stop"}]}')
    post.return_value = httpx.Response(200, request=httpx.Request("POST", "https://mock.invalid"), content=body)
    with pytest.raises(MediaError) as caught:
        if transcribe:
            await proxy.transcribe_media("speech", b"audio", "audio/ogg")
        else:
            await proxy.ask_media("plain", "问题", [], "材料", None, "")
    assert caught.value.status == 502 and "private" not in str(caught.value) + caplog.text
    post.assert_awaited_once()


@pytest.mark.parametrize("status", [307, 500, None])
async def test_failure_opens_shared_circuit_without_fallback(media, status, caplog):
    proxy, _, breaker, post = media
    if status:
        post.return_value = response({"text": "模拟私密内容"}, status)
    else:
        post.side_effect = httpx.ReadTimeout("模拟私密内容")
    with pytest.raises(MediaError) as caught:
        await proxy.transcribe_media("speech", b"audio", "audio/ogg")
    assert caught.value.status == (502 if status else 504)
    assert "模拟私密内容" not in str(caught.value) + caplog.text
    assert breaker.is_open("selected")
    with pytest.raises(MediaError, match="暂不可用"):
        await proxy.ask_media("picture", "问题", [], "", b"image", "image/png")
    post.assert_awaited_once()


async def test_rate_limit_and_cancellation_release_half_open_probe(media, monkeypatch):
    proxy, router, _, post = media
    breaker = CircuitBreaker({"selected": BreakerConfig(failure_threshold=1, cooldown_seconds=0)})
    breaker.on_failure("selected")
    proxy = LLMProxy(ModelRouter(router.config, RateLimiter({}), breaker))
    acquire = AsyncMock(side_effect=[RateLimitTimeout(), None, None])
    monkeypatch.setattr(RateLimiter, "acquire", acquire)
    with pytest.raises(MediaError, match="频繁"):
        await proxy.transcribe_media("speech", b"audio", "audio/ogg")
    post.assert_not_awaited()
    post.side_effect = [asyncio.CancelledError(), response({"text": "成功"})]
    with pytest.raises(asyncio.CancelledError):
        await proxy.transcribe_media("speech", b"audio", "audio/ogg")
    assert await proxy.transcribe_media("speech", b"audio", "audio/ogg") == "成功"
    assert breaker.get_state("selected") is BreakerState.CLOSED


@pytest.mark.parametrize("payload,status", [
    ({"text": "模拟残句", "finish_reason": "length"}, 200),
    ({"text": "模拟残句", "refusal": "拒答"}, 200),
    ({"text": "模拟残句"}, 415),
    ({"text": " "}, 200),
])
async def test_invalid_transcription_never_returns_partial_text(media, payload, status):
    proxy, _, breaker, post = media
    post.return_value = response(payload, status)
    with pytest.raises(MediaError) as caught:
        await proxy.transcribe_media("speech", b"audio", "audio/webm")
    assert "模拟残句" not in caught.value.message
    if status == 415:
        assert not breaker.is_open("selected")
    post.assert_awaited_once()
