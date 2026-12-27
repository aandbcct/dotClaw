"""代理持有逻辑请求，协议驱动只在实际 SDK 调用前开启尝试并读取原始用量。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
import re
from typing import TYPE_CHECKING
from uuid import uuid4

from ..operations.usage_context import current_usage, usage_suspended
from .base import EmptyModelResponseError

if TYPE_CHECKING:
    from ..operations.usage import PendingAttempt, UsageLedger


def _count(value: object) -> int | None:
    # SDK 的可空字段、布尔值及越界数字都不能当成可核实的用量。
    return value if type(value) is int and 0 <= value < 2**63 else None


def _field(value: object, name: str) -> object:
    """兼容模型 SDK 的属性和媒体驱动的 JSON 字典，只读取固定计量字段。"""
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def invalid_request(error: BaseException | None) -> bool:
    """本地请求校验及供应商明确的参数、长度拒绝不证明服务持续不可用。"""
    return isinstance(error, ValueError) or getattr(error, "status_code", None) in (400, 413, 422)


@dataclass
class Observation:
    """单次请求的最后一份原始快照。没有 usage 的结束帧不覆盖先前的证据。"""

    attempt: PendingAttempt
    response_model: str | None = None
    invalid_model: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None
    usage_source: str = "unknown"
    http_status: int | None = None

    def observe(self, response: object) -> None:
        model = _field(response, "model")
        if model is not None and not self.invalid_model:
            if (isinstance(model, str) and re.fullmatch(r"[\w./:@+-]{1,256}", model)
                    and self.response_model in (None, model)):
                self.response_model = model
            else:
                # 已声明但不可信或同一流标识冲突，禁止退回路由价，也不落原文。
                self.invalid_model = True
                self.response_model = None
        usage = _field(response, "usage")
        if usage is None:
            return
        self.usage_source = "provider"
        if isinstance(usage, dict) and usage.get("type") == "tokens":
            # 转写按输入、输出总数记录，不重复加音频与文字分项，也不把时长换算为用量。
            self.input_tokens = _count(usage.get("input_tokens"))
            self.output_tokens = _count(usage.get("output_tokens"))
            return
        self.input_tokens = _count(_field(usage, "prompt_tokens"))
        if not self.attempt.embedding:
            self.output_tokens = _count(_field(usage, "completion_tokens"))
        details = _field(usage, "prompt_tokens_details")
        self.cached_input_tokens = _count(_field(details, "cached_tokens"))


class ModelCall:
    """一次代理调用内的多次尝试共享调用标识，重试时不复用任何回复字段。"""

    def __init__(self, ledger: UsageLedger | None, route: str, model: str | None, fallback: bool) -> None:
        self.ledger = None if usage_suspended.get() else ledger
        self.scope = current_usage.get()
        self.purpose = self.scope.purpose(route)
        self.route_scope = f"fallback:{route}" if fallback else f"frozen:{model}"
        self.requested_model = model
        self.call_id = uuid4().hex
        self.started_at = datetime.now(UTC)
        self.ordinal = 0
        self.active: Observation | None = None
        self.outcome, self.reason = "unknown", "unknown"

    @contextmanager
    def sending(self, provider: str) -> Iterator[None]:
        # 仅绑定驱动启动区间；流式 yield 回到消费者时不能把本次请求泄露给其他调用。
        token = _sending.set((self, provider) if self.ledger is not None else None)
        try:
            yield
        finally:
            _sending.reset(token)

    def settle(self, error: BaseException | None = None) -> None:
        current = self.active
        if current is None or self.ledger is None:
            return
        self.active = None
        outcome = "success"
        code = None
        status = current.http_status
        if isinstance(error, (asyncio.CancelledError, GeneratorExit)):
            outcome, code = "cancelled", "cancelled"
        elif error is not None:
            outcome = "failed"
            code = "empty_response" if isinstance(error, EmptyModelResponseError) else "request_failed"
            cause: BaseException | None = error
            for _ in range(4):
                if cause is None:
                    break
                value = getattr(cause, "status_code", None)
                if type(value) is int and 100 <= value <= 599:
                    status = value
                    break
                cause = cause.__cause__
        self.ledger.settle_attempt(
            current.attempt, ended_at=datetime.now(UTC), outcome=outcome, error_code=code, http_status=status,
            response_model=current.response_model, invalid_model=current.invalid_model, input_tokens=current.input_tokens,
            output_tokens=current.output_tokens, cached_input_tokens=current.cached_input_tokens,
            usage_source=current.usage_source,
        )

    def finish(self) -> None:
        if self.ledger is not None:
            self.ledger.record_call(
                call_id=self.call_id, started_at=self.started_at, finished_at=datetime.now(UTC),
                purpose=self.purpose, route_scope=self.route_scope, scope=self.scope,
                outcome=self.outcome, reason_code=self.reason,
            )


_sending: ContextVar[tuple[ModelCall, str] | None] = ContextVar("sending_model_call", default=None)


def begin_attempt(routed_model: str, batch_index: int | None = None) -> Observation | None:
    binding = _sending.get()
    if binding is None:
        return None
    call, provider = binding
    call.ordinal += 1
    assert call.ledger is not None
    call.active = Observation(call.ledger.start_attempt(
        attempt_id=uuid4().hex, call_id=call.call_id, ordinal=call.ordinal, scope=call.scope,
        purpose=call.purpose, provider=provider, requested_model=call.requested_model,
        routed_model=routed_model, batch_index=batch_index, started_at=datetime.now(UTC),
    ))
    return call.active


@contextmanager
def embedding_attempt(model: str, batch_index: int) -> Iterator[Observation | None]:
    """向量每一批独立结算，后续批次失败不抹掉前面的实际用量。"""
    binding = _sending.get()
    if binding is None:
        yield None
        return
    call, _ = binding
    try:
        yield begin_attempt(model, batch_index)
    except BaseException as error:
        call.settle(error)
        if invalid_request(error):
            call.outcome, call.reason = "error", "invalid_request"
        raise
    else:
        call.settle()
