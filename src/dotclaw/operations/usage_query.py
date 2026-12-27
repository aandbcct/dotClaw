"""用量只读统计。传入的集合必须已经通过业务可见性过滤。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from hashlib import sha256
import json
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .pricing import Price

type Row = dict[str, Any]
type Time = datetime | str
type Visible = Callable[[Row], bool]


def stamp(value: Time) -> str:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("时间必须带时区")
    return parsed.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def window(field: str, start: Time | None, end: Time | None) -> tuple[list[str], list[str]]:
    terms, args = [], []
    if start is not None:
        terms.append(f"{field}>=?")
        args.append(stamp(start))
    if end is not None:
        terms.append(f"{field}<?")
        args.append(stamp(end))
    if len(args) == 2 and args[0] >= args[1]:
        raise ValueError("起始时间必须早于结束时间")
    return terms, args


def usage_missing_reason(embedding: bool, inputs: int | None, outputs: int | None, source: str) -> str | None:
    """显式零是已报告的用量。向量化没有输出计数也可以完整。"""
    if inputs is None or (not embedding and outputs is None):
        return "no_usage" if source == "unknown" else "incomplete_usage"
    return None


def _require(valid: bool) -> None:
    if not valid:
        raise sqlite3.IntegrityError("计量记录无效")


def _require_text(*values: object) -> None:
    _require(all(isinstance(value, str) and value.strip() for value in values))


def decode_business_ref(row: Row) -> str | list[tuple[str, int]] | None:
    """鉴权和账本复核共用归属约束。异常只标记计量损坏，不携带引用原文。"""
    ref = row["business_ref"]
    origin = row["origin"]
    if row["run_id"] is not None:
        _require_text(row["run_id"])
    if row["embedding_kind"] != "history_index":
        # 运行携带批次、检查或执行号。整理冻结前的向量检索只有批次，尚无运行。
        if origin in ("assistant_history", "assistant_followup", "scheduled"):
            _require_text(ref)
            # 不能把错标成检索的索引集合当作一个批次号转交业务库。
            _require(not ref.lstrip().startswith(("[", "{")))
            _require(row["scope_kind"] == ("background" if origin == "scheduled" else "assistant"))
            if row["run_id"] is None:
                _require(origin == "assistant_history" and row["root_run_id"] is None
                         and row["purpose"] == "embedding" and row["embedding_kind"] == "history_search")
        else:
            _require(ref is None)
        return ref

    # 索引由独立任务提交，一批只含各话题的一个当前概要版本。
    _require(row["run_id"] is None and row["root_run_id"] is None and row["scope_kind"] == "assistant"
             and origin == "assistant_history" and row["purpose"] == "embedding")
    _require_text(ref)
    try:
        pairs = json.loads(ref)
        _require(isinstance(pairs, list) and 1 <= len(pairs) <= 16)
        topics: dict[str, int] = {}
        for pair in pairs:
            _require(isinstance(pair, list) and len(pair) == 2)
            topic, version = pair
            _require_text(topic)
            # SQLite 不接受孤立的 Unicode 代理项或超出有符号 64 位范围的版本号。
            topic.encode("utf-8")
            _require(topic not in topics and type(version) is int and 1 <= version < 2**63)
            topics[topic] = version
        return list(topics.items())
    except (ValueError, RecursionError):
        raise sqlite3.IntegrityError("计量记录无效") from None


def _unique_rates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    rates = dict(pairs)
    _require(len(rates) == len(pairs))
    return rates


def _interval(start: str, end: str | None) -> None:
    # 表内按文本排序和筛选，必须是写入者生成的固定精度 UTC 时间。
    _require(stamp(start) == start)
    if end is not None:
        _require(stamp(end) == end and start <= end)


def _validate_attempt(row: Row) -> None:
    _require_text(row["attempt_id"], row["provider"], row["routed_model"])
    _require(row["ordinal"] >= 1)
    _require(row["http_status"] is None or 100 <= row["http_status"] <= 599)
    _require(row["usage_source"] in ("unknown", "provider"))
    inputs, outputs, cached = row["input_tokens"], row["output_tokens"], row["cached_input_tokens"]
    _require(cached is None or inputs is None or cached <= inputs)
    _interval(row["started_at"], row["ended_at"])
    outcome = row["outcome"]
    if outcome in ("running", "interrupted"):
        # 未结算或重启时中断，不允许出现单价、金额或伪造用量。
        _require(all(row[key] is None for key in (
            "ended_at", "http_status", "response_model", "input_tokens", "output_tokens", "cached_input_tokens",
            "price_version", "currency", "unit_rates", "amount",
        )))
        _require(row["usage_source"] == "unknown")
        expected = (None, "pending", "pending") if outcome == "running" else (
            "interrupted", "interrupted", "usage_missing",
        )
        _require((row["error_code"], row["missing_reason"], row["unpriced_reason"]) == expected)
        return
    _require(outcome in ("success", "succeeded", "failed", "cancelled") and row["ended_at"] is not None)
    embedding = row["purpose"] == "embedding"
    _require(row["missing_reason"] == usage_missing_reason(embedding, inputs, outputs, row["usage_source"]))
    if row["unit_rates"] is None:
        _require(row["price_version"] is None and row["currency"] is None and row["amount"] is None)
        _require(row["unpriced_reason"] in (
            "prices_not_configured", "prices_unreadable", "invalid_prices", "unsupported_prices",
            "price_conflict", "price_missing", "invalid_response_model",
        ))
        return
    rates = json.loads(row["unit_rates"], object_pairs_hook=_unique_rates)
    price = Price.parse(row["price_version"], row["currency"], rates)
    amount, reason = price.calculate(embedding=embedding, input_tokens=inputs, output_tokens=outputs,
                                     cached_input_tokens=cached)
    _require((row["amount"], row["unpriced_reason"]) == (amount, reason))
    row["unit_rates"] = price.rates


_INTEGER_FIELDS = frozenset({"id", "ordinal", "batch_index", "http_status", "input_tokens",
                             "output_tokens", "cached_input_tokens"})


def validate_row(row: Row) -> None:
    """全库复核与已授权查询共用。只解码当前行，不能用行内容构造对外异常。"""
    try:
        for key, value in row.items():
            if value is not None:
                if key in _INTEGER_FIELDS:
                    _require(type(value) is int and value >= 0)
                else:
                    _require(isinstance(value, str))
        if "enabled_at" in row:
            _require(row["id"] == 1)
            _interval(row["enabled_at"], row["unchecked_since"])
        elif "call_id" not in row:
            _require_text(row["reason_code"])
            _interval(row["started_at"], row["ended_at"])
        else:
            _require_text(row["call_id"], row["purpose"])
            decode_business_ref(row)
            if "attempt_id" in row:
                _validate_attempt(row)
            else:
                _require_text(row["route_scope"], row["reason_code"])
                _require(row["finished_at"] is not None)
                _require(row["outcome"] in ("available", "degraded", "unavailable", "cancelled", "error", "unknown"))
                _interval(row["started_at"], row["finished_at"])
    except (ValueError, TypeError, ArithmeticError, RecursionError):
        raise sqlite3.IntegrityError("计量记录无效") from None


def _totals(attempts: list[Row], calls: list[Row]) -> Row:
    amounts: dict[str, Decimal] = {}
    priced = missing_usage = missing_price = 0
    total_input = total_output = None
    for row in attempts:
        if row["input_tokens"] is not None:
            total_input = (total_input or 0) + row["input_tokens"]
        if row["output_tokens"] is not None:
            total_output = (total_output or 0) + row["output_tokens"]
        missing_usage += row["missing_reason"] is not None
        missing_price += row["price_version"] is None or row["unpriced_reason"] == "output_price_missing"
        if row["amount"] is not None:
            priced += 1
            currency = row["currency"]
            amount = Decimal(row["amount"])
            previous = amounts.get(currency, Decimal(0))
            # 单价允许不同精度，求和时不能先按显示精度舍入。
            with localcontext() as context:
                context.prec = max(previous.adjusted(), amount.adjusted()) - min(
                    previous.as_tuple().exponent, amount.as_tuple().exponent
                ) + 2
                amounts[currency] = previous + amount
    return {
        "calls": len({row["call_id"] for row in calls}), "attempts": len(attempts),
        "usage_complete": len(attempts) - missing_usage, "priced": priced,
        "missing_usage": missing_usage, "missing_price": missing_price, "unpriced": len(attempts) - priced,
        "input_tokens": total_input, "output_tokens": total_output,
        "amounts": {currency: format(value, "f") for currency, value in amounts.items()},
    }


def aggregate(
    attempts: list[Row], calls: list[Row], filters: list[str | None], group_by: str,
    timezone: str, cursor: str | None, limit: int, *, by_attempt: bool,
) -> Row:
    if group_by not in {"purpose", "provider", "model", "date", "run_id"} or not 1 <= limit <= 100:
        raise ValueError("分组或分页大小无效")
    try:
        zone = ZoneInfo(timezone)
    except ZoneInfoNotFoundError as error:
        raise ValueError("无效时区") from error

    def key(row: Row) -> str | None:
        if group_by == "date":
            return datetime.fromisoformat(row["started_at"]).astimezone(zone).date().isoformat()
        return row["routed_model" if group_by == "model" else group_by]

    # 供应商和实际模型是尝试事实。按它们筛选或分组时，对发生过匹配尝试的请求去重。
    if by_attempt:
        calls = attempts
    grouped_calls: dict[str | None, list[Row]] = defaultdict(list)
    grouped_attempts: dict[str | None, list[Row]] = defaultdict(list)
    for row in attempts:
        grouped_attempts[key(row)].append(row)
    for row in attempts if group_by in ("provider", "model") else calls:
        grouped_calls[key(row)].append(row)
    groups = [
        {"key": value, **_totals(grouped_attempts[value], grouped_calls[value])}
        for value in sorted(grouped_attempts.keys() | grouped_calls.keys(), key=lambda v: v or "")
    ]

    def position(row: Row) -> str:
        # 当前可见结果中重新定位锚点，游标不携带业务标识，也不能跨筛选条件使用。
        return sha256(json.dumps([filters, row["started_at"], row["attempt_id"]]).encode()).hexdigest()

    offset = 0
    if cursor is not None:
        offset = next((i + 1 for i, row in enumerate(attempts) if position(row) == cursor), 0)
        if not offset:
            raise ValueError("用量游标已失效")
    page = attempts[offset:offset + limit]
    return {
        "totals": _totals(attempts, calls), "groups": groups, "attempts": page,
        "next_cursor": position(page[-1]) if offset + limit < len(attempts) else None,
    }
