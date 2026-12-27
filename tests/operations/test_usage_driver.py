"""J08/J09 通过正式代理、驱动和运行适配器，只替换 SDK 的响应，不访问网络。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from dotclaw.assistant.history.models import HistorySearchQuery, TopicSummary
from dotclaw.assistant.history.service import AssistantHistoryService
from dotclaw.config.settings import ModelConfig, PurposeConfig, PurposePriority
from dotclaw.context import ContextDependencies, build_context_provider
from dotclaw.eval.environment import _ContextComposite, _LLMComposite, _PolicyComposite
from dotclaw.llm.base import EmptyModelResponseError, Message, TokenUsage
from dotclaw.llm.circuit_breaker import BreakerConfig, CircuitBreaker
from dotclaw.llm.drivers.openai_chat_completions import OpenAIChatCompletionsClient
from dotclaw.llm.model_router import CircuitUnavailableError, ModelRouter
from dotclaw.llm.proxy import LLMProxy, NonRetryableStreamError
from dotclaw.llm.rate_limiter import RateLimiter, RateLimitTimeout
from dotclaw.memory.chunker import TextChunker
from dotclaw.memory.embedding import EmbeddingCache
from dotclaw.memory.manager import KnowledgeBase
from dotclaw.memory.storage import MemoryStorage
from dotclaw.operations.alerts import Evidence
from dotclaw.operations.health import Report, models
from dotclaw.operations.inventory import Installation, control
from dotclaw.operations.service import open_usage
from dotclaw.operations.usage import UsageLedger
from dotclaw.operations.usage_context import UsageScope, current_usage, usage_scope
from dotclaw.runtime.adapters.llm_context_compactor import LLMContextCompactor
from dotclaw.runtime.adapters.llm_proxy_adapter import LLMProxyAdapter
from dotclaw.runtime.application.context_budget import ContextBudgetPlanner, TokenCountErrorCode, TokenCountResult
from dotclaw.runtime.application.request_factory import create_run_request
from dotclaw.runtime.domain.facts import RunErrorCode, RunOrigin, RunOriginKind
from dotclaw.runtime.domain.scope import RunProfile, RunScope, RunScopeKind
from dotclaw.runtime.domain.state import RunOutcome
from dotclaw.session.session import Session
from tests.llm.test_model_router_contract import _make_minimal_router_config
from tests.runtime_v2.pa5_test_support import runtime_scope
from tests.runtime_v2.test_history_compression_session_loop import CompressionPolicy, SessionLoopCounter
from tests.runtime_v2.test_llm_proxy_adapter import _make_context, _make_execution
from tests.runtime_v2.test_runtime_engine import _engine, _request


def _chunk(content: str | None, inputs: int | None, outputs: int | None, *, cached: int | None = None) -> SimpleNamespace:
    usage = SimpleNamespace(prompt_tokens=inputs, completion_tokens=outputs,
                            prompt_tokens_details=SimpleNamespace(cached_tokens=cached))
    delta = SimpleNamespace(content=content, tool_calls=None)
    choices = [] if content is None else [SimpleNamespace(delta=delta, finish_reason=None)]
    return SimpleNamespace(choices=choices, usage=usage, model="response-model")


async def _stream(*items: SimpleNamespace | BaseException) -> AsyncIterator[SimpleNamespace]:
    for item in items:
        if isinstance(item, BaseException):
            raise item
        yield item


@pytest.fixture
def ledger(tmp_path: Path) -> UsageLedger:
    return UsageLedger(tmp_path / "business.sqlite3", tmp_path / "operations-prices.json")


def _proxy(ledger: UsageLedger, chat: AsyncMock, embed: AsyncMock | None = None) -> tuple[LLMProxy, Mock]:
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=chat)),
                          embeddings=SimpleNamespace(create=embed))

    def driver(alias: str) -> OpenAIChatCompletionsClient:
        client = OpenAIChatCompletionsClient(model=f"wire-{alias}")
        client._get_client = Mock(return_value=sdk)
        return client

    router = Mock()
    router.get_client.side_effect = driver
    router.get_provider_name.side_effect = lambda name: f"provider-{name}"
    router.try_acquire = AsyncMock()
    router.select.return_value = ["A", "B"]
    router.is_model_disabled.return_value = False
    router.is_purpose_disabled.return_value = False
    router.preferred_model.side_effect = lambda purpose: {"chat": "A", "context_compaction": "summary",
                                                        "embedding": "vector"}[purpose]
    router._get_retry_config.return_value = 1
    router._get_backoff_config.return_value = 0
    proxy = LLMProxy(router)
    proxy.bind_usage(ledger)
    return proxy, router


async def test_filtered_primary_is_degraded_without_attempt_on_open_provider(
    ledger: UsageLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _make_minimal_router_config(
        models={"A": ModelConfig(provider="blocked", model_id="wire-A"),
                "B": ModelConfig(provider="qwen", model_id="wire-B")},
        priorities=[PurposePriority(model="A", priority=1), PurposePriority(model="B", priority=2)],
    )
    config.providers["blocked"] = config.providers["qwen"]
    breaker = CircuitBreaker({"blocked": BreakerConfig(failure_threshold=1)})
    breaker.on_failure("blocked")
    router = ModelRouter(config, RateLimiter({}), breaker)
    assert router.select("chat") == ["B"]
    chat = AsyncMock(return_value=_stream(_chunk("ok", 8, 1)))
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=chat)))
    monkeypatch.setattr(OpenAIChatCompletionsClient, "_get_client", lambda self: sdk)
    proxy = LLMProxy(router)
    proxy.bind_usage(ledger)
    _ = [v async for v in proxy.chat([])]
    assert ledger.logical_calls()[0]["outcome"] == "degraded"
    attempt, = ledger.attempts()
    assert attempt["routed_model"] == "wire-B" and attempt["provider"] == "qwen"
    assert chat.await_count == 1


async def test_disabled_frozen_routes_do_not_fail_or_recover_availability(
    ledger: UsageLedger, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Clock(datetime):
        minute = 0

        @classmethod
        def now(cls, tz=None) -> datetime:
            return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=cls.minute)

    monkeypatch.setattr("dotclaw.llm.metering.datetime", Clock)
    config = _make_minimal_router_config(
        models={"off": ModelConfig(provider="qwen", status="disabled"), "on": ModelConfig(provider="qwen")},
        priorities=[PurposePriority("off"), PurposePriority("on", 2)],
    )
    config.purposes["embedding"] = config.purposes["chat"]
    limiter = RateLimiter({})
    breaker = CircuitBreaker({"qwen": BreakerConfig(failure_threshold=1)})
    router = ModelRouter(config, limiter, breaker)
    client = Mock(side_effect=AssertionError("零出站路由不应创建客户端"))
    monkeypatch.setattr(router, "get_client", client)
    proxy = LLMProxy(router)
    proxy.bind_usage(ledger)

    # 真实选择器仍会给出备用模型，冻结调用不得借备用模型发出请求。
    for minute in (0, 3, 6):
        Clock.minute = minute
        with pytest.raises(RuntimeError, match="没有可调用模型"):
            _ = [v async for v in proxy.chat([], model="off", allow_fallback=False)]
    with pytest.raises(RuntimeError, match="embedding"):
        await proxy.embed(["sample"], model="off")
    calls = ledger.logical_calls()
    assert len(calls) == 4
    assert {(r["outcome"], r["reason_code"], r["route_scope"]) for r in calls} == {
        ("error", "model_disabled", "frozen:off")
    }
    report = Report()
    models(report, calls, ledger.gaps(), Clock.now())
    assert {item.result for item in report.observations} == {Evidence.STOP}

    with pytest.raises(RuntimeError):
        _ = [v async for v in proxy.chat([], model="missing", allow_fallback=False)]
    with monkeypatch.context() as patch:
        patch.setattr(limiter, "check", lambda provider: False)
        with pytest.raises(RuntimeError):
            _ = [v async for v in proxy.chat([], model="on", allow_fallback=False)]
    breaker.on_failure("qwen")
    with pytest.raises(RuntimeError):
        _ = [v async for v in proxy.chat([], model="on", allow_fallback=False)]
    with pytest.raises(RuntimeError):
        await proxy.embed(["sample"], model="off")
    technical = [r for r in ledger.logical_calls() if r["route_scope"] != "frozen:off"]
    assert len(technical) == 3 and all(r["outcome"] == "unavailable" for r in technical)
    assert all(r["reason_code"] == "model_disabled" for r in ledger.logical_calls()
               if r["route_scope"] == "frozen:off")
    client.assert_not_called()
    assert ledger.attempts() == []


async def test_disabled_fallback_queue_is_not_a_technical_failure(
    ledger: UsageLedger, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _make_minimal_router_config(
        models={"off": ModelConfig(status="disabled"), "off2": ModelConfig(status="disabled"),
                "active": ModelConfig()},
        priorities=[PurposePriority("active")],
    )
    disabled = PurposeConfig(priority=[PurposePriority("off"), PurposePriority("off2", 2)])
    config.purposes.update(embedding=disabled, context_compaction=disabled, empty=PurposeConfig())
    limiter = RateLimiter({})
    breaker = CircuitBreaker({"qwen": BreakerConfig(failure_threshold=1)})
    router = ModelRouter(config, limiter, breaker)
    client = Mock(side_effect=AssertionError("无候选时不得创建客户端"))
    monkeypatch.setattr(router, "get_client", client)
    proxy = LLMProxy(router)
    proxy.bind_usage(ledger)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="embedding"):
            await proxy.embed(["sample"])
    with pytest.raises(RuntimeError, match="没有可调用模型"):
        _ = [chunk async for chunk in proxy.chat([], purpose="context_compaction")]
    stopped = ledger.logical_calls()
    assert len(stopped) == 4
    assert {row["route_scope"] for row in stopped} == {"fallback:embedding", "fallback:context_compaction"}
    assert {(row["outcome"], row["reason_code"]) for row in stopped} == {("error", "model_disabled")}
    report = Report()
    models(report, stopped, ledger.gaps(), datetime.now(UTC))
    assert [item.result for item in report.observations] == [Evidence.STOP, Evidence.STOP]

    # 空队列、缺失用途与真正的技术不可用均非停用。首选允许扩展到队列外的模型或供应商。
    for purpose in ("empty", "unknown"):
        with pytest.raises(RuntimeError):
            await proxy.embed(["sample"], purpose=purpose)
    with monkeypatch.context() as patch:
        patch.setattr(limiter, "check", lambda provider: False)
        for preferred in ("active", "qwen"):
            with pytest.raises(RuntimeError):
                _ = [chunk async for chunk in proxy.chat([], model=preferred, purpose="context_compaction")]
        config.purposes["embedding"] = PurposeConfig(priority=[PurposePriority("off"), PurposePriority("active")])
        with pytest.raises(RuntimeError):
            await proxy.embed(["sample"])
    breaker.on_failure("qwen")
    with pytest.raises(RuntimeError):
        await proxy.embed(["sample"])
    technical = [row for row in ledger.logical_calls() if row not in stopped]
    assert len(technical) == 6 and {row["outcome"] for row in technical} == {"unavailable"}
    client.assert_not_called()
    assert ledger.attempts() == []


async def test_three_retries_are_one_degraded_terminal(ledger: UsageLedger) -> None:
    create = AsyncMock(side_effect=[TimeoutError(), TimeoutError(), TimeoutError(),
                                    _stream(_chunk("ok", 3, 1), _chunk(None, 9, 2, cached=3))])
    proxy, router = _proxy(ledger, create)
    router._get_retry_config.return_value = 3
    chunks = [v async for v in proxy.chat([Message("user", "secret-text")], model="A")]
    assert chunks[-1].usage == TokenUsage(9, 2)
    calls = ledger.logical_calls()
    assert len(calls) == 1 and calls[0]["outcome"] == "degraded"
    rows = sorted(ledger.attempts(), key=lambda r: r["ordinal"])
    assert {r["call_id"] for r in rows} == {calls[0]["call_id"]}
    assert [r["outcome"] for r in rows] == ["failed"] * 3 + ["success"]
    assert [r["routed_model"] for r in rows] == ["wire-A"] * 3 + ["wire-B"]
    assert rows[-1]["requested_model"] == "A" and rows[-1]["response_model"] == "response-model"
    assert rows[-1]["cached_input_tokens"] == 3
    assert all(r["input_tokens"] is None for r in rows[:-1])
    assert ledger.query()["totals"]["input_tokens"] == 9
    assert ledger.query()["totals"]["usage_complete"] == 1
    assert [group["calls"] for group in ledger.query(group_by="provider")["groups"]] == [1, 1]
    assert b"secret-text" not in ledger.path.read_bytes()


async def test_zero_outbound_replay_and_frozen_route(tmp_path: Path, ledger: UsageLedger,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    class Clock(datetime):
        minute = 0

        @classmethod
        def now(cls, tz=None) -> datetime:
            return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=cls.minute)

    monkeypatch.setattr("dotclaw.llm.metering.datetime", Clock)
    proxy, router = _proxy(ledger, AsyncMock())
    for minute in (0, 3, 6):
        Clock.minute = minute
        router.select.return_value = [] if minute == 0 else ["A"]
        if minute == 3:
            router.try_acquire.side_effect = RateLimitTimeout()
        if minute == 6:
            router.begin_call.side_effect = CircuitUnavailableError()
        with pytest.raises(RuntimeError):
            _ = [v async for v in proxy.chat([], model="A", allow_fallback=False)]
        if minute == 3:
            last = ledger.logical_calls()[-1]
            ledger.close()
            ledger = UsageLedger(tmp_path / "business.sqlite3", ledger.prices_path)
            proxy.bind_usage(ledger)
            ledger.record_call(**{key: last[key] for key in (
                "call_id", "purpose", "started_at", "finished_at", "outcome", "reason_code", "route_scope"
            )})
    assert not ledger.partial
    calls = ledger.logical_calls()
    assert [c["reason_code"] for c in calls] == ["no_candidates", "rate_limited", "circuit_open"]
    assert {c["outcome"] for c in calls} == {"unavailable"}
    assert {c["route_scope"] for c in calls} == {"frozen:A"}
    assert ledger.logical_calls(calls[1]["finished_at"], calls[2]["finished_at"]) == [calls[1]]
    assert ledger.attempts() == []
    assert ledger.query()["totals"]["calls"] == 3
    assert ledger.query()["totals"]["amounts"] == {}
    proxy, _ = _proxy(ledger, AsyncMock(return_value=_stream(_chunk("ok", 0, 0))))
    _ = [v async for v in proxy.chat([])]
    assert {c["route_scope"] for c in ledger.logical_calls() if c["outcome"] == "available"} == {"fallback:chat"}


async def test_runtime_compression_child_and_independent_batches(tmp_path: Path, ledger: UsageLedger) -> None:
    """一次真实上下文压缩、根运行降级、委派子运行和独立 17 条向量。"""
    summary = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="摘要"), finish_reason="stop")],
        model="summary", usage=SimpleNamespace(prompt_tokens=12, completion_tokens=3),
    )
    chat = AsyncMock(side_effect=[summary, TimeoutError(), _stream(_chunk("答复", 2, 1)), _stream(_chunk("子", 0, 0))])

    async def vectors(*, input: list[str], **kwargs) -> SimpleNamespace:
        return SimpleNamespace(data=[SimpleNamespace(embedding=[1.0]) for _ in input],
                               model="vector", usage=SimpleNamespace(prompt_tokens=len(input)))

    embed = AsyncMock(side_effect=vectors)
    proxy, router = _proxy(ledger, chat, embed)
    router.select.side_effect = lambda purpose, model: {
        "chat": [model, "backup"], "context_compaction": ["summary"], "embedding": ["vector"]
    }[purpose]
    engine = _engine(tmp_path)
    engine._context_port = build_context_provider(ContextDependencies())
    engine._policy_port = CompressionPolicy()
    engine._token_counter = SessionLoopCounter()
    engine._budget_planner = ContextBudgetPlanner(engine._token_counter)
    engine._history_compactor = LLMContextCompactor(proxy)
    engine._llm_port = LLMProxyAdapter(proxy)
    session = Session(id="synthetic")
    for i in range(3):
        session.add_conversation("历史问题", "历史回答", [f"old-{i}"])
    profile = RunProfile(("conversation", "run_messages", "history_compressions"), "", 4, True)
    result = await engine.execute(create_run_request(session, "agent", "新问题", profile))
    assert result.state.outcome() is RunOutcome.COMPLETED
    execution = replace(_make_execution("child", runtime_scope("child-scope")), root_run_id=result.run_id,
                        origin=RunOrigin(RunOriginKind.DELEGATION, "internal-tool-id"))
    await engine._llm_port.complete(_make_context(), execution)
    assert current_usage.get() == UsageScope()
    assert await proxy.embed(["独立批次"] * 17, dimensions=1) == [[1.0]] * 17
    assert [len(c.kwargs["input"]) for c in embed.await_args_list] == [16, 1]
    assert [c.kwargs["stream"] for c in chat.await_args_list] == [False, True, True, True]
    roots = ledger.attempts(root_run_id=result.run_id)
    assert len(roots) == 4
    assert len(ledger.attempts(run_id=result.run_id)) == 3
    assert {r["purpose"] for r in roots} == {"workbench", "context_compaction"}
    assert [r["input_tokens"] for r in ledger.attempts(run_id="child")] == [0]
    assert all(r["business_ref"] is None for r in roots)
    batches = sorted(ledger.attempts(purpose="embedding"), key=lambda r: r["batch_index"])
    assert [(r["run_id"], r["batch_index"], r["input_tokens"]) for r in batches] == [(None, 0, 16), (None, 1, 1)]
    assert all(r["missing_reason"] is None and r["output_tokens"] is None for r in batches)
    assert ledger.query()["totals"]["calls"] == 4
    assert ledger.query()["totals"]["attempts"] == 6
    assert ledger.query()["totals"]["usage_complete"] == 5
    assert ledger.query()["totals"]["missing_price"] == 6
    assert ledger.query()["totals"]["unpriced"] == 6
    assert ledger.query()["totals"]["amounts"] == {}
    # 同一套运行入口在预算拒绝时尚未进入代理。
    rejecting = _engine(tmp_path)
    rejecting._llm_port = LLMProxyAdapter(proxy)
    rejecting._token_counter.count = AsyncMock(return_value=TokenCountResult(0, TokenCountErrorCode.INVALID_REQUEST))
    rejected = await rejecting.execute(_request("budget"))
    assert rejected.error.code == RunErrorCode.CONTEXT_BUDGET
    assert len(ledger.logical_calls()) == 4 and len(ledger.attempts()) == 6


async def test_empty_stream_failure_and_cancellation_preserve_raw_usage(ledger: UsageLedger) -> None:
    chat = AsyncMock(side_effect=[
        _stream(_chunk(None, 4, 0)), _stream(_chunk("开始", 7, None), RuntimeError("hidden")),
        _stream(_chunk("未结束", 6, 1)), _stream(_chunk("答复", None, 1)),
    ])
    proxy, _ = _proxy(ledger, chat)
    with pytest.raises(EmptyModelResponseError):
        _ = [v async for v in proxy.chat([])]
    with pytest.raises(NonRetryableStreamError):
        _ = [v async for v in proxy.chat([])]
    chunks = proxy.chat([])
    await anext(chunks)
    assert len(ledger.logical_calls()) == 2
    assert ledger.attempts()[0]["outcome"] == "running"
    await chunks.aclose()
    _ = [v async for v in proxy.chat([])]
    assert [c["outcome"] for c in ledger.logical_calls()] == ["error", "unavailable", "cancelled", "available"]
    rows = list(reversed(ledger.attempts()))
    assert [(r["outcome"], r["input_tokens"], r["output_tokens"]) for r in rows] == [
        ("failed", 4, 0), ("failed", 7, None), ("cancelled", 6, 1), ("success", None, 1),
    ]
    assert ledger.query()["totals"]["usage_complete"] == 2
    assert "hidden" not in json.dumps(rows)


async def test_interleaved_run_scope_and_pending_cancel(ledger: UsageLedger) -> None:
    entering = asyncio.Event()

    async def create(**kwargs) -> AsyncIterator[SimpleNamespace]:
        if kwargs["model"] == "wire-A":
            entering.set()
            await asyncio.Event().wait()
        return _stream(_chunk("ok", 5, 2))

    proxy, router = _proxy(ledger, AsyncMock(side_effect=create))
    router.select.side_effect = lambda purpose, model: [model]
    adapter = LLMProxyAdapter(proxy)
    history = _make_execution("history-run", RunScope(RunScopeKind.ASSISTANT, "personal", "history-organizer"))
    background = _make_execution("background-run", RunScope(RunScopeKind.BACKGROUND, "job", "execution"))
    history = replace(history, origin=RunOrigin(RunOriginKind.ASSISTANT_HISTORY, "batch"),
                      policy=replace(history.policy, model_id="A"))
    background = replace(background, origin=RunOrigin(RunOriginKind.SCHEDULED, "execution"),
                         policy=replace(background.policy, model_id="B"))
    task = asyncio.create_task(adapter.complete(_make_context(), history))
    await asyncio.wait_for(entering.wait(), 2)
    await adapter.complete(_make_context(), background)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert current_usage.get() == UsageScope()
    assert {(r["purpose"], r["business_ref"], r["outcome"]) for r in ledger.attempts()} == {
        ("background", "execution", "success"), ("history", "batch", "cancelled"),
    }
    assert len(ledger.logical_calls()) == 2


async def test_busy_and_broken_sidecar_never_change_model_result(tmp_path: Path, ledger: UsageLedger) -> None:
    chat = AsyncMock(side_effect=[_stream(_chunk("ok", 1, 2)) for _ in range(3)])
    proxy, _ = _proxy(ledger, chat)
    with closing(sqlite3.connect(ledger.path)) as blocker:
        blocker.execute("BEGIN EXCLUSIVE")
        assert [v async for v in proxy.chat([])][0].text_deltas[0].content == "ok"
    assert ledger.partial and ledger.gaps()[0]["ended_at"] is None
    _ = [v async for v in proxy.chat([])]
    assert ledger.gaps()[0]["reason_code"] == "storage_write_failed"
    assert ledger.gaps()[0]["ended_at"] is not None
    assert len(ledger.attempts()) == len(ledger.logical_calls()) == 1
    ledger.close()
    assert UsageLedger(tmp_path / "business.sqlite3", ledger.prices_path).partial
    broken = UsageLedger(tmp_path / "missing" / "db", ledger.prices_path)
    assert broken.enabled_at is None and broken.partial
    proxy.bind_usage(broken)
    assert [v async for v in proxy.chat([])][0].text_deltas[0].content == "ok"
    with pytest.raises(sqlite3.Error):
        broken.query()
    assert chat.await_count == 3


@pytest.mark.parametrize("restart", [False, True])
async def test_clean_shutdown_then_busy_start_preserves_gap(
    tmp_path: Path, ledger: UsageLedger, restart: bool,
) -> None:
    database = tmp_path / "business.sqlite3"
    ledger.close()
    state = control(database)
    state.mkdir(exist_ok=True)
    enabled = state / "usage-enabled"
    identity = json.dumps({"enabled_at": ledger.enabled_at})
    enabled.write_text(identity, encoding="utf-8")
    chat = AsyncMock(side_effect=[_stream(_chunk("ok", 1, 2)) for _ in range(2)])
    with closing(sqlite3.connect(ledger.path)) as blocker:
        blocker.execute("BEGIN EXCLUSIVE")
        busy = UsageLedger(database, ledger.prices_path)
        assert busy.enabled_at is None and busy.partial
        pending, = busy.gaps()
        proxy, _ = _proxy(busy, chat)
        assert [v async for v in proxy.chat([])][0].text_deltas[0].content == "ok"
        if restart:
            busy.close()
            # 连续两次被占也要记住最早一次未核实时间，不能从第二次开始算。
            busy = UsageLedger(database, ledger.prices_path)
            assert busy.gaps() == [pending]
            busy.close()
    if restart:
        busy = UsageLedger(database, ledger.prices_path)
        proxy.bind_usage(busy)
    assert [v async for v in proxy.chat([])][0].text_deltas[0].content == "ok"
    assert busy.enabled_at == ledger.enabled_at
    assert chat.await_count == 2 and len(busy.attempts()) == len(busy.logical_calls()) == 1
    busy.close()
    reopened = UsageLedger(database, ledger.prices_path)
    gap, = reopened.gaps()
    assert gap["reason_code"] == "storage_unavailable" and gap["started_at"] == pending["started_at"]
    assert gap["ended_at"] >= gap["started_at"]
    assert reopened.query()["partial"] and reopened.query()["totals"]["input_tokens"] == 1
    assert enabled.read_text(encoding="utf-8") == identity
    assert list(state.iterdir()) == [enabled]
    reopened.close()


async def test_missing_enabled_sidecar_preserves_first_gap_across_lifecycles(installation: Installation) -> None:
    installation.database.parent.mkdir(parents=True, exist_ok=True)
    first = open_usage(installation)
    assert first is not None and first.enabled_at
    first.prices_path.write_text(json.dumps({"prices": [{
        "provider": "provider-A", "model": "response-model", "match_by": "response", "version": "test",
        "effective_from": "2020-01-01T00:00:00Z", "currency": "CNY",
        "input_per_million": "10", "output_per_million": "30",
    }]}), encoding="utf-8")
    chat = AsyncMock(side_effect=[_stream(_chunk("ok", 1, 2)) for _ in range(3)])
    proxy, _ = _proxy(first, chat)
    _ = [chunk async for chunk in proxy.chat([])]
    first.close()
    marker = installation.state / "usage-unverified.json"
    enabled = (installation.state / "usage-enabled").read_bytes()
    original = installation.usage.rename(installation.root / "saved.sqlite3")
    missing = open_usage(installation)
    assert missing is None
    start = json.loads(marker.read_text(encoding="utf-8"))["started_at"]
    proxy.bind_usage(missing)
    assert [chunk async for chunk in proxy.chat([])][0].text_deltas[0].content == "ok"
    # 缺库期间宿主没有可关闭的账本，再次检查也不能刷新起点或建空库。
    assert open_usage(installation) is None
    direct = UsageLedger(installation.database, first.prices_path)
    assert direct.enabled_at is None and direct.partial
    direct.close()
    assert not installation.usage.exists()
    assert json.loads(marker.read_text(encoding="utf-8"))["started_at"] == start
    assert (installation.state / "usage-enabled").read_bytes() == enabled
    original.rename(installation.usage)
    recovered = open_usage(installation)
    assert recovered is not None and recovered.enabled_at == first.enabled_at
    proxy.bind_usage(recovered)
    _ = [chunk async for chunk in proxy.chat([])]
    gap, = recovered.gaps()
    assert gap["reason_code"] == "storage_unavailable" and gap["started_at"] == start
    assert gap["ended_at"] >= start and not marker.exists()
    result = recovered.query()
    assert result["partial"] and result["totals"]["calls"] == result["totals"]["attempts"] == 2
    assert chat.await_count == 3 and result["totals"]["input_tokens"] == 2
    assert result["totals"]["priced"] == 2 and result["totals"]["amounts"] == {"CNY": "0.00014"}
    recovered.close()


async def test_rejected_before_sdk_and_half_finished_vector_batch(ledger: UsageLedger) -> None:
    class Rejected(RuntimeError):
        status_code = 413

    batch = SimpleNamespace(data=[SimpleNamespace(embedding=[1.0])] * 16,
                            usage=SimpleNamespace(prompt_tokens=27))
    error = Rejected("sensitive-error")
    chat = AsyncMock()
    proxy, router = _proxy(ledger, chat, AsyncMock(side_effect=[batch, error]))
    router.select.return_value = ["A"]
    with pytest.raises(RuntimeError):
        _ = [v async for v in proxy.chat([], timeout_seconds=0)]
    chat.assert_not_awaited()
    assert ledger.attempts() == []
    with pytest.raises(RuntimeError, match="sensitive-error"):
        await proxy.embed(["合成向量"] * 17)
    assert [c["outcome"] for c in ledger.logical_calls()] == ["error", "error"]
    rows = sorted(ledger.attempts(), key=lambda r: r["ordinal"])
    assert [(r["outcome"], r["http_status"], r["input_tokens"]) for r in rows] == [
        ("success", None, 27), ("failed", 413, None),
    ]
    assert b"sensitive-error" not in ledger.path.read_bytes()


async def test_sdk_prices_last_snapshot_refusal_and_vector_input(ledger: UsageLedger) -> None:
    common = {"provider": "provider-A", "version": "v1", "effective_from": "2020-01-01T00:00:00Z",
              "currency": "CNY", "input_per_million": "10"}
    ledger.prices_path.write_text(json.dumps({"prices": [
        {**common, "model": "response-model", "match_by": "response",
         "output_per_million": "30", "cached_per_million": "2"},
        {**common, "model": "wire-A", "match_by": "routed"},
    ]}), encoding="utf-8")
    chat = AsyncMock(side_effect=[
        _stream(_chunk("ok", 900, 10, cached=300), _chunk(None, 1000, 200, cached=400)),
        _stream(_chunk(None, 100, 0, cached=0)),
    ])
    embed = AsyncMock(return_value=SimpleNamespace(data=[SimpleNamespace(embedding=[1.0])],
                                                  usage=SimpleNamespace(prompt_tokens=20)))
    proxy, _ = _proxy(ledger, chat, embed)
    _ = [v async for v in proxy.chat([])]
    with pytest.raises(EmptyModelResponseError):
        _ = [v async for v in proxy.chat([])]
    await proxy.embed(["向量输入"], model="A")
    rows = ledger.attempts()
    assert {(r["purpose"], r["outcome"], r["amount"]) for r in rows} == {
        ("unassigned", "success", "0.0128"), ("unassigned", "failed", "0.001"),
        ("embedding", "success", "0.0002"),
    }
    assert ledger.query()["totals"]["amounts"] == {"CNY": "0.0140"}


async def test_invalid_response_model_and_missing_counter_do_not_fabricate_price(ledger: UsageLedger) -> None:
    ledger.prices_path.write_text(json.dumps({"prices": [{
        "provider": "provider-A", "model": "wire-A", "match_by": "routed", "version": "test",
        "effective_from": "2020-01-01T00:00:00Z", "currency": "USD",
        "input_per_million": "10", "output_per_million": "20",
    }]}), encoding="utf-8")
    invalid = _chunk("ok", 15, 0)
    invalid.model = "untrusted model with spaces"
    missing = _chunk("ok", 4, 0)
    del missing.model, missing.usage.completion_tokens
    proxy, _ = _proxy(ledger, AsyncMock(side_effect=[_stream(invalid), _stream(missing)]))
    for _ in range(2):
        chunks = [v async for v in proxy.chat([])]
        assert chunks[-1].usage.output_tokens == 0
    rows = ledger.attempts()
    assert {r["unpriced_reason"] for r in rows} == {"invalid_response_model", "usage_missing"}
    assert all(r["amount"] is None for r in rows)
    assert ledger.query()["totals"]["usage_complete"] == 1
    assert b"untrusted model" not in ledger.path.read_bytes()


async def test_history_and_knowledge_lookup_index_and_cache(tmp_path: Path, ledger: UsageLedger) -> None:
    response = SimpleNamespace(data=[SimpleNamespace(embedding=[1.0, 0.0])], usage=SimpleNamespace(prompt_tokens=4))
    embed = AsyncMock(return_value=response)
    proxy, router = _proxy(ledger, AsyncMock(), embed)
    router.select.return_value = ["vector"]
    router.models_for_purpose.return_value = ("vector",)
    router.config.models = {"model-x": SimpleNamespace(tokenizer_encoding="synthetic")}
    run = _make_execution("initiator", runtime_scope("session"))
    runs = SimpleNamespace(find_run=AsyncMock(return_value=run))
    repository = AsyncMock()
    repository._run.side_effect = [([], False), ([], False)]
    repository.list_embeddings.return_value = [SimpleNamespace(topic_id="t", summary_version=1)]
    repository.get_summary.return_value = TopicSummary(goal=None, confirmed=[], proposals=[], open_questions=[], related_work=[])
    repository.get_topic.return_value = SimpleNamespace(summary_version=1)
    repository.save_embedding.return_value = 1
    history = AssistantHistoryService(repository, llm=proxy, embedding_dimensions=2, run_repository=runs)
    await history.search(HistorySearchQuery(query="合成历史检索"), SimpleNamespace(agentrun_id="initiator"))
    await history.embed("合成历史检索", "vector")
    assert (await history.index_pending())["ready"] == 1
    folder = tmp_path / "skills" / "knowledge"
    folder.mkdir(parents=True)
    (folder / "guide.md").write_text("合成静态知识", encoding="utf-8")
    knowledge = KnowledgeBase(tmp_path, MemoryStorage(tmp_path / "knowledge.sqlite3"), TextChunker(),
                              proxy, EmbeddingCache(), embedding_dimensions=2)
    try:
        with usage_scope(UsageScope("session", "user", "reader", "root")):
            await knowledge.search("资料")
            await knowledge.search("资料")
    finally:
        knowledge.close()
    assert embed.await_count == 4
    assert {(r["embedding_kind"], r["run_id"], r["root_run_id"]) for r in ledger.attempts()} == {
        ("history_search", "initiator", "initiator"), ("history_index", None, None),
        ("knowledge_index", "reader", "root"), ("knowledge_search", "reader", "root"),
    }
    assert all(r["purpose"] == "embedding" for r in ledger.logical_calls())


async def test_eval_and_benchmark_dont_bill_personal_account(
    tmp_path: Path, ledger: UsageLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dotclaw import benchmark_runner

    chat = AsyncMock(side_effect=[_stream(_chunk("ok", 1, 2)) for _ in range(3)])
    embed = AsyncMock(return_value=SimpleNamespace(data=[SimpleNamespace(embedding=[1.0])]))
    proxy, _ = _proxy(ledger, chat, embed)
    execution = _make_execution("eval", runtime_scope("synthetic"))
    llm = _LLMComposite(None, LLMProxyAdapter(proxy), True)
    assert (await llm.complete(_make_context(), execution)).content == "ok"

    async def lookup(*args) -> list[list[float]]:
        return await proxy.embed(["合成查询"])

    context = _ContextComposite(None, SimpleNamespace(build=lookup), True)
    policy = _PolicyComposite(None, SimpleNamespace(resolve=lookup), True)
    assert await context.build(None, None) == await policy.resolve(None) == [[1.0]]
    assert llm.real_served == context.real_served == policy.real_served == 1

    async def submit(session, prompt: str) -> SimpleNamespace:
        _ = [v async for v in proxy.chat([Message("user", prompt)])]
        return SimpleNamespace(to_dict=lambda: {}, state=SimpleNamespace(outcome=lambda: RunOutcome.COMPLETED))

    host = SimpleNamespace(initialize=AsyncMock(), shutdown=AsyncMock(), session_interaction=SimpleNamespace(submit=submit))
    monkeypatch.setattr(benchmark_runner, "ApplicationHost", Mock(return_value=host))
    monkeypatch.setattr(benchmark_runner, "_write_isolated_profile", Mock(return_value=(tmp_path, None)))
    monkeypatch.setattr(benchmark_runner, "_load_or_create_session", AsyncMock())
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("合成测评", encoding="utf-8")
    args = SimpleNamespace(sandbox=tmp_path, workspace=tmp_path, prompt_file=prompt, model="A", session_id="case")
    assert await benchmark_runner._run(args) == 0
    host.shutdown.assert_awaited_once()
    assert ledger.logical_calls() == [] and ledger.attempts() == []
    _ = [v async for v in proxy.chat([])]
    assert len(ledger.logical_calls()) == len(ledger.attempts()) == 1
