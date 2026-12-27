"""读取本机 operations-prices.json。示例仅说明格式，不提供内置价格。

{"prices": [{"version":"v1", "provider":"demo", "model":"sample",
 "match_by":"response", "effective_from":"2026-01-01T00:00:00Z",
 "currency":"CNY", "input_per_million":"10", "output_per_million":"30",
 "cached_per_million":"2"}]}

match_by 取 response 或 routed。可选 effective_to 为不含在有效期内的上界。
每次出站前读取当时有效的条目，结算只在这个快照里匹配响应模型。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from pathlib import Path

RATE_FIELDS = frozenset({"input_per_million", "output_per_million", "cached_per_million"})
PRICE_FIELDS = RATE_FIELDS | {"version", "provider", "model", "match_by", "effective_from", "effective_to", "currency"}


def _time(value: object) -> datetime:
    if not isinstance(value, str) or (parsed := datetime.fromisoformat(value)).tzinfo is None:
        raise ValueError("价格生效时间必须有时区")
    return parsed


def _rate(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError("单价必须是非负十进制字符串")
    return value


@dataclass(frozen=True)
class Price:
    version: str
    currency: str
    rates: dict[str, str]

    @classmethod
    def parse(cls, version: object, currency: object, rates: object) -> Price:
        """配置和已落盘单价遵循同一字段约束。"""
        if (not isinstance(version, str) or not version.strip()
                or not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency)
                or not isinstance(rates, dict) or "input_per_million" not in rates or rates.keys() - RATE_FIELDS):
            raise ValueError("单价快照无效")
        return cls(version, currency, {name: _rate(value) for name, value in rates.items()})

    def calculate(
        self, *, embedding: bool, input_tokens: int | None, output_tokens: int | None,
        cached_input_tokens: int | None,
    ) -> tuple[str | None, str | None]:
        """仅使用已锁定的单价。写入结算和历史复核不允许使用不同算法。"""
        rates = self.rates
        if not embedding and "output_per_million" not in rates:
            return None, "output_price_missing"
        if input_tokens is None or (not embedding and output_tokens is None):
            return None, "usage_missing"
        # 每项最多是一个 SQLite 非负整数与固定小数的乘积；累加后只移动小数点。
        with localcontext() as context:
            context.prec = sum(map(len, rates.values())) + 22
            ordinary = input_tokens
            total = Decimal(0)
            if ("cached_per_million" in rates
                    and Decimal(rates["cached_per_million"]) != Decimal(rates["input_per_million"])):
                if cached_input_tokens is None or cached_input_tokens > input_tokens:
                    return None, "cache_usage_missing"
                ordinary -= cached_input_tokens
                total += Decimal(rates["cached_per_million"]) * cached_input_tokens
            total += Decimal(rates["input_per_million"]) * ordinary
            if not embedding and output_tokens is not None:
                total += Decimal(rates["output_per_million"]) * output_tokens
            return format(total / 1_000_000, "f"), None


@dataclass(frozen=True)
class PriceSnapshot:
    """单次出站时该供应商的候选单价，无需保存其余模型的价格。"""

    entries: tuple[dict[str, object], ...] = ()
    reason: str | None = None

    @classmethod
    def load(cls, path: Path, provider: str, started_at: datetime) -> PriceSnapshot:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(document, dict) or not isinstance(document.get("prices"), list):
                return cls(reason="invalid_prices")
            active: list[dict[str, object]] = []
            for row in document["prices"]:
                if not isinstance(row, dict):
                    return cls(reason="invalid_prices")
                if row["provider"] != provider:
                    continue
                start = _time(row["effective_from"])
                end = _time(row["effective_to"]) if row.get("effective_to") is not None else None
                if end is not None and end <= start:
                    return cls(reason="invalid_prices")
                if started_at < start or (end is not None and started_at >= end):
                    continue
                if (row["match_by"] not in ("response", "routed")
                        or not isinstance(row["model"], str) or not row["model"].strip()):
                    return cls(reason="invalid_prices")
                active.append(row)
            return cls(tuple(active))
        except FileNotFoundError:
            return cls(reason="prices_not_configured")
        except OSError:
            return cls(reason="prices_unreadable")
        except (ValueError, KeyError, RecursionError):
            return cls(reason="invalid_prices")

    def estimate(
        self, *, routed_model: str, response_model: str | None, embedding: bool,
        input_tokens: int | None, output_tokens: int | None, cached_input_tokens: int | None,
    ) -> tuple[Price | None, str | None, str | None]:
        """返回适用价格、精确金额和未计价原因。缺用量与缺价格独立统计。"""
        if self.reason:
            return None, None, self.reason
        match_by = "response" if response_model else "routed"
        matches = [p for p in self.entries
                   if p["match_by"] == match_by and p["model"] == (response_model or routed_model)]
        if len(matches) != 1:
            return None, None, "price_conflict" if matches else "price_missing"
        row = matches[0]
        # 同一供应商可以有订阅模型和按量模型，单独判定命中的条目。
        if row.keys() - PRICE_FIELDS:
            return None, None, "unsupported_prices"
        try:
            price = Price.parse(row.get("version"), row.get("currency"),
                                {key: row[key] for key in RATE_FIELDS if key in row})
        except ValueError:
            return None, None, "invalid_prices"
        amount, reason = price.calculate(embedding=embedding, input_tokens=input_tokens,
                                         output_tokens=output_tokens, cached_input_tokens=cached_input_tokens)
        return price, amount, reason
