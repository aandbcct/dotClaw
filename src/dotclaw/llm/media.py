"""只读媒体调用，锁定模型，共享路由状态，不记录材料和响应。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import httpx

from dotclaw.config.settings import RouterConfig

from .drivers import OpenAIChatCompletionsClient
from .model_router import CircuitUnavailableError, ModelRouter
from .rate_limiter import RateLimitTimeout


class MediaError(Exception):
    """只向上层传递可公开的固定错误。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def transcription_model(config: RouterConfig) -> str | None:
    purpose = config.purposes.get("transcription")
    if purpose is None:
        return None
    for item in sorted(purpose.priority, key=lambda entry: entry.priority):
        model = config.models[item.model]
        if model.status == "active" and "transcription" in model.capabilities:
            return item.model
    return None


async def call_media(
    router: ModelRouter, purpose: str, model: str,
    send: Callable[[OpenAIChatCompletionsClient], Awaitable[str | None]],
) -> str:
    # 不传 forced_model，避免路由将用途链之外的模型加入候选。
    if model not in router.select(purpose):
        raise MediaError(503, "model_unavailable", "所选模型暂不可用，请稍后重试。")
    client = router.get_client(model)
    if not isinstance(client, OpenAIChatCompletionsClient):
        raise MediaError(409, "unsupported_driver", "所选模型协议不支持媒体请求。")
    try:
        state = router.begin_call(model)
    except CircuitUnavailableError:
        raise MediaError(503, "model_unavailable", "所选模型暂不可用，请稍后重试。") from None

    try:
        await router.try_acquire(router.get_provider_name(model), timeout=0.1)
        async with asyncio.timeout(60):
            result = await send(client)
        if result:
            # JSON 允许解出孤立代理码位，必须在保存或返回结果前按模型错误处理。
            result.encode("utf-8")
    except RateLimitTimeout:
        router.cancel_call(model, state)
        raise MediaError(429, "rate_limited", "请求过于频繁，请稍后重试。") from None
    except asyncio.CancelledError:
        router.cancel_call(model, state)
        raise
    except (TimeoutError, httpx.TimeoutException):
        router.report_failure(model)
        raise MediaError(504, "media_timeout", "模型请求超时，请稍后重试。") from None
    except httpx.HTTPStatusError as error:
        # 材料被拒不应导致同一供应商的普通聊天熔断。
        if error.response.status_code in (400, 413, 415, 422):
            router.report_success(model)
            raise MediaError(502, "media_rejected", "模型服务拒绝处理该材料。") from None
        router.report_failure(model)
        raise MediaError(502, "media_failed", "模型服务未能处理材料，请稍后重试。") from None
    except (httpx.RequestError, httpx.InvalidURL, ValueError):
        router.report_failure(model)
        raise MediaError(502, "media_failed", "模型服务未能处理材料，请稍后重试。") from None

    if result == "":
        router.report_failure(model)
        raise MediaError(502, "empty_result", "模型未返回完整有效的内容，请检查材料。")
    router.report_success(model)
    if result is None:
        raise MediaError(502, "media_rejected", "模型拒绝处理该材料。")
    return result
