"""J15 固定账例。价格、时间、用量和旁库全部来自临时目录。"""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path

import pytest

from dotclaw.operations.pricing import PriceSnapshot
from dotclaw.operations.usage import UsageLedger
from dotclaw.operations.usage_context import UsageScope


NOW = datetime(2026, 1, 1, 15, 59, tzinfo=UTC)
PRICE = {
    "provider": "provider", "model": "actual", "version": "v1", "match_by": "response",
    "effective_from": NOW.isoformat(), "currency": "CNY",
    "input_per_million": "10", "cached_per_million": "2", "output_per_million": "30",
}


def _prices(path: Path, *rows: dict) -> None:
    path.write_text(json.dumps({"prices": rows}), encoding="utf-8")


def test_locked_snapshot_coverage_currency_visibility_and_cursor(tmp_path: Path) -> None:
    path = tmp_path / "operations-prices.json"
    database = tmp_path / "business.sqlite3"
    ledger = UsageLedger(database, path)
    _prices(path, PRICE)
    root = UsageScope("session", "user", "root", "root")
    child = UsageScope("session", "delegation", "child", "root")
    hidden = UsageScope("assistant", "assistant_followup", "hidden", "hidden", "sensitive")
    for i, scope in enumerate((root, root, root, child, child, hidden)):
        start = NOW + timedelta(minutes=i)
        identifier = str(i)
        call_id = "first" if i < 2 else identifier
        attempt = ledger.start_attempt(
            attempt_id=identifier, call_id=call_id, ordinal=i + 1, purpose=scope.purpose("chat"),
            provider="provider", requested_model="alias", routed_model="wire" if i != 5 else "private-model",
            started_at=start, scope=scope,
        )
        if i == 0:
            # 结果到达之前改价，已出站的失败尝试仍按旧版本结算。
            _prices(path, {**PRICE, "version": "v2", "currency": "USD", "input_per_million": "20"})
        kwargs = dict(
            outcome="failed" if i == 0 else "success", ended_at=start + timedelta(seconds=1),
            response_model="other" if i in (1, 2) else "actual", usage_source="provider",
            input_tokens=None if i == 2 else 0 if i == 3 else 1000,
            cached_input_tokens=0 if i == 3 else 400, output_tokens=0 if i == 3 else 200,
        )
        ledger.settle_attempt(attempt, **kwargs)
        ledger.settle_attempt(attempt, **kwargs)
        if i != 0:
            ledger.record_call(call_id=call_id, purpose=scope.purpose("chat"), route_scope="fallback:chat",
                               scope=scope, started_at=NOW if i == 1 else start, finished_at=kwargs["ended_at"],
                               outcome="available", reason_code="success")
    assert ledger.path == tmp_path / "business.sqlite3.operations.sqlite3"
    assert not database.exists()
    assert not ledger.partial
    first = ledger.attempts(run_id="root")[-1]
    assert first["amount"] == "0.0128" and first["price_version"] == "v1"
    assert first["unit_rates"]["input_per_million"] == "10"
    assert first["requested_model"] == "alias" and first["routed_model"] == "wire"
    assert first["response_model"] == "actual" and first["outcome"] == "failed"
    assert ledger.attempts(run_id="child")[-1]["amount"] == "0"

    def visible(row: dict) -> bool:
        return row["run_id"] != "hidden"

    result = ledger.query(visible=visible, limit=2, group_by="date", timezone="Asia/Shanghai")
    assert result["totals"] == {
        "attempts": 5, "calls": 4, "usage_complete": 4, "priced": 3, "missing_usage": 1,
        "missing_price": 2, "unpriced": 2, "amounts": {"CNY": "0.0128", "USD": "0.0188"},
        "input_tokens": 3000, "output_tokens": 800,
    }
    assert [(g["key"], g["calls"], g["attempts"]) for g in result["groups"]] == [
        ("2026-01-01", 1, 1), ("2026-01-02", 3, 4),
    ]
    assert "hidden" not in json.dumps(result) and "private-model" not in json.dumps(result)
    assert ledger.query(visible=visible, group_by="model")["groups"][0]["calls"] == 4
    assert ledger.query(run_id="root")["totals"]["attempts"] == 3
    assert ledger.query(root_run_id="root")["totals"] == result["totals"]
    assert ledger.query(run_id="child")["totals"]["calls"] == 2
    assert ledger.query(end=NOW + timedelta(minutes=1))["totals"]["attempts"] == 1
    assert ledger.query(start=NOW + timedelta(minutes=1), visible=visible)["totals"]["calls"] == 3
    assert ledger.query(model="wire", start=NOW + timedelta(minutes=1))["totals"]["calls"] == 4
    assert ledger.query(model="alias")["totals"]["attempts"] == 0
    assert ledger.query(provider="provider", visible=visible)["totals"]["calls"] == 4
    assert ledger.query(purpose="followup", visible=visible)["groups"] == []
    assert ledger.query(visible=lambda row: False)["totals"]["amounts"] == {}
    # 分页锚点属于刚撤权的子运行时，旧游标必须失效；首屏只保留仍可见的根运行。
    scoped = ledger.query(root_run_id="root", group_by="run_id", limit=1, visible=visible)
    assert scoped["attempts"][0]["run_id"] == "child" and scoped["next_cursor"]

    def root_only(row: dict) -> bool:
        return row["run_id"] == "root"

    with pytest.raises(ValueError, match="用量游标已失效"):
        ledger.query(root_run_id="root", group_by="run_id", limit=1, visible=root_only,
                     cursor=scoped["next_cursor"])
    restricted = ledger.query(root_run_id="root", group_by="run_id", visible=root_only)
    assert [group["key"] for group in restricted["groups"]] == ["root"]
    assert restricted["totals"]["calls"] == 2 and restricted["totals"]["attempts"] == 3
    assert "child" not in json.dumps(restricted)
    with pytest.raises(ValueError):
        ledger.query(cursor=result["next_cursor"], provider="provider")
    ids = []
    page = result
    while True:
        assert page["totals"] == result["totals"]
        ids.extend(row["attempt_id"] for row in page["attempts"])
        if page["next_cursor"] is None:
            break
        page = ledger.query(visible=visible, limit=2, group_by="date", timezone="Asia/Shanghai",
                            cursor=page["next_cursor"])
    assert ids == ["4", "3", "2", "1", "0"]
    ledger.close()
    reopened = UsageLedger(database, path)
    assert reopened.enabled_at == ledger.enabled_at and not reopened.partial
    assert reopened.query(visible=visible)["totals"] == result["totals"]
    reopened.settle_attempt(attempt, **{**kwargs, "input_tokens": 9000})
    assert reopened.gaps()[-1]["reason_code"] == "settlement_conflict"
    assert reopened.attempts(run_id="hidden")[0]["input_tokens"] == 1000
    reopened.close()


@pytest.mark.parametrize(("changes", "response", "cached", "reason"), [
    ({"match_by": "routed"}, "actual", 400, "price_missing"),
    ({}, None, 400, "price_missing"),
    ({"effective_to": NOW.isoformat(), "effective_from": "2025-01-01T00:00:00Z"}, "actual", 400, "price_missing"),
    ({"input_per_million": "-1"}, "actual", 400, "invalid_prices"),
    ({"input_per_million": "NaN"}, "actual", 400, "invalid_prices"),
    ({"input_per_million": 1.5}, "actual", 400, "invalid_prices"),
    ({"tiers": []}, "actual", 400, "unsupported_prices"),
    ({}, "actual", None, "cache_usage_missing"),
    ({}, "actual", 1001, "cache_usage_missing"),
])
def test_unpriced_preserves_explicit_reason(tmp_path: Path, changes: dict, response: str | None,
                                            cached: int | None, reason: str) -> None:
    path = tmp_path / "prices.json"
    _prices(path, {**PRICE, **changes})
    snapshot = PriceSnapshot.load(path, "provider", NOW)
    _, amount, missing = snapshot.estimate(
        routed_model="actual", response_model=response, embedding=False,
        input_tokens=1000, output_tokens=200, cached_input_tokens=cached,
    )
    assert amount is None and missing == reason


def test_match_by_routed_input_only_and_no_double_count(tmp_path: Path) -> None:
    path = tmp_path / "prices.json"
    assert PriceSnapshot.load(path, "provider", NOW).reason == "prices_not_configured"
    path.write_text("{invalid", encoding="utf-8")
    assert PriceSnapshot.load(path, "provider", NOW).reason == "invalid_prices"
    row = {k: v for k, v in PRICE.items() if k not in ("cached_per_million", "output_per_million")}
    row["match_by"] = "routed"
    _prices(path, row)
    snapshot = PriceSnapshot.load(path, "provider", NOW)
    args = dict(routed_model="actual", response_model=None, input_tokens=1000,
                output_tokens=None, cached_input_tokens=400)
    assert snapshot.estimate(embedding=True, **args)[1:] == ("0.01", None)
    assert snapshot.estimate(embedding=False, **args)[2] == "output_price_missing"
    _prices(path, row, row)
    conflict = PriceSnapshot.load(path, "provider", NOW)
    assert conflict.estimate(embedding=True, **args)[2] == "price_conflict"
    _prices(path, {**row, "output_per_million": "30"})
    snapshot = PriceSnapshot.load(path, "provider", NOW)
    assert snapshot.estimate(embedding=False, **{**args, "output_tokens": 200})[1:] == ("0.016", None)
    assert snapshot.estimate(embedding=False, **args)[2] == "usage_missing"


def test_unrelated_subscription_and_equal_cache_rate(tmp_path: Path) -> None:
    path = tmp_path / "prices.json"
    _prices(path, {**PRICE, "model": "subscription", "billing": "subscription"},
            {**PRICE, "cached_per_million": "10.00"})
    snapshot = PriceSnapshot.load(path, "provider", NOW)
    _, amount, reason = snapshot.estimate(
        routed_model="wire", response_model="actual", embedding=False, input_tokens=1000,
        output_tokens=200, cached_input_tokens=None,
    )
    assert amount == "0.016" and reason is None
