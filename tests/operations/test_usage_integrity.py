"""用实际写入者生成样本，再直接破坏临时 SQLite 行，校验全库与授权读两条路径。"""

from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
from unittest.mock import Mock

import pytest

from dotclaw.operations import usage
from dotclaw.operations.access import ReadScope
from dotclaw.operations.usage_context import UsageScope
from tests.operations.test_pricing import NOW, PRICE, _prices


@pytest.fixture
def priced(tmp_path: Path) -> usage.UsageLedger:
    ledger = usage.UsageLedger(tmp_path / "business", tmp_path / "prices")
    _prices(ledger.prices_path, PRICE)
    for name in ("allowed", "revoked"):
        scope = UsageScope("session", "user", name, name)
        request = ledger.start_attempt(attempt_id=name, call_id=name, ordinal=1, purpose="workbench",
                                       provider="provider", routed_model="wire", started_at=NOW, scope=scope)
        ledger.settle_attempt(request, ended_at=NOW, outcome="failed", http_status=503,
                              response_model="actual", usage_source="provider",
                              input_tokens=1000, output_tokens=200, cached_input_tokens=400)
        ledger.record_call(call_id=name, purpose="workbench", route_scope="fallback:chat", started_at=NOW,
                           finished_at=NOW, outcome="unavailable", reason_code="candidates_exhausted", scope=scope)
    # 历史数据只能按已锁定的单价复核。
    _prices(ledger.prices_path, {**PRICE, "input_per_million": "9999"})
    return ledger


@pytest.mark.parametrize(("column", "corrupt"), [
    ("unit_rates", "{private-broken"), ("unit_rates", "[]"), ("unit_rates", "{}"),
    ("unit_rates", '{"input_per_million":"10","input_per_million":"10","output_per_million":"30",'
                   '"cached_per_million":"2"}'),
    ("unit_rates", '{"input_per_million":"10","output_per_million":"30","cached_per_million":"2","x":0}'),
    ("unit_rates", '{"input_per_million":10,"output_per_million":"30","cached_per_million":"2"}'),
    ("unit_rates", '{"input_per_million":"NaN","output_per_million":"30"}'),
    ("unit_rates", None), ("price_version", " "), ("currency", "cny"),
    ("amount", None), ("amount", "0.0129"), ("amount", "-1"), ("amount", "NaN"),
    ("amount", "Infinity"), ("amount", "1.28e-2"), ("amount", b"0.0128"),
    ("input_tokens", None), ("input_tokens", -1), ("output_tokens", 0.5),
    ("cached_input_tokens", 1001), ("cached_input_tokens", None), ("usage_source", "raw"),
    ("missing_reason", "no_usage"), ("unpriced_reason", "usage_missing"), ("http_status", 700),
    ("started_at", "not-a-time"), ("ended_at", "2025-01-01T00:00:00.000000Z"),
    ("ordinal", 0), ("outcome", "running"),
])
def test_corrupt_attempt_is_rejected_only_after_authorization(
    priced: usage.UsageLedger, column: str, corrupt: object,
) -> None:
    with closing(sqlite3.connect(priced.path)) as db:
        db.execute(f"UPDATE attempts SET {column}=? WHERE attempt_id='revoked'", (corrupt,))
        db.commit()
        visible = priced.query(visible=lambda row: row["run_id"] == "allowed")
        assert visible["totals"]["amounts"] == {"CNY": "0.0128"}
        assert len(priced.attempts(run_id="allowed")) == 1 and "revoked" not in json.dumps(visible)
        with pytest.raises(sqlite3.IntegrityError) as failure:
            priced.query(group_by="date")
        assert "private-" not in str(failure.value)
        with pytest.raises(sqlite3.IntegrityError):
            priced.attempts(run_id="revoked")
        with pytest.raises(sqlite3.IntegrityError):
            usage.validate_usage_rows(db)


def test_invalid_utf8_cost_is_not_decoded_before_visibility(priced: usage.UsageLedger) -> None:
    with closing(sqlite3.connect(priced.path)) as db:
        db.execute("UPDATE attempts SET unit_rates=CAST(X'ff' AS TEXT) WHERE attempt_id='revoked'")
        db.commit()
        result = priced.query(visible=lambda row: row["run_id"] == "allowed")
        assert result["totals"]["priced"] == 1
        with pytest.raises(sqlite3.IntegrityError):
            priced.query()
        with pytest.raises(sqlite3.IntegrityError):
            usage.validate_usage_rows(db)
        assert db.text_factory is str


@pytest.fixture
def indexed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[usage.UsageLedger, ReadScope]:
    ledger = usage.UsageLedger(tmp_path / "business", tmp_path / "prices")
    source = UsageScope("assistant", "assistant_history", business_ref='[["private-a",1],["private-b",2]]',
                        embedding_kind="history_index")
    request = ledger.start_attempt(attempt_id="index", call_id="index", ordinal=1, purpose="embedding",
                                   provider="provider", routed_model="vector", started_at=NOW, scope=source)
    ledger.settle_attempt(request, ended_at=NOW, outcome="success", usage_source="provider", input_tokens=9)
    ledger.record_call(call_id="index", purpose="embedding", route_scope="frozen:vector", started_at=NOW,
                       finished_at=NOW, outcome="available", reason_code="success", scope=source)
    access = ReadScope(Mock(), Mock(), Mock(), Mock())
    monkeypatch.setattr(access, "_topic", lambda topic, version: (topic, version) in {
        ("private-a", 1), ("private-b", 2),
    })
    return ledger, access


def test_history_index_authorizes_every_topic_and_redacts_only_the_projection(
    indexed: tuple[usage.UsageLedger, ReadScope],
) -> None:
    ledger, access = indexed
    visible = ledger.query(visible=access.metering)
    assert visible["totals"]["calls"] == visible["totals"]["attempts"] == 1
    assert visible["totals"]["input_tokens"] == 9
    assert visible["attempts"][0]["business_ref"] is None and "private-" not in json.dumps(visible)
    assert ledger.logical_calls(visible=access.metering)[0]["business_ref"] is None
    with closing(sqlite3.connect(ledger.path)) as db:
        usage.validate_usage_rows(db)
        # 第二个话题版本不可见。合法引用只要有一个失权，整笔用量和其他损坏字段都不可见。
        for table in ("logical_calls", "attempts"):
            db.execute(f"UPDATE {table} SET business_ref=?", ('[["private-a",1],["private-b",3]]',))
        usage.validate_usage_rows(db)
        db.execute("UPDATE attempts SET amount=CAST(X'ff' AS TEXT)")
        db.execute("UPDATE logical_calls SET outcome='invalid'")
        db.commit()
        hidden = ledger.query(visible=access.metering)
        assert hidden["totals"]["calls"] == hidden["totals"]["attempts"] == 0
        assert not hidden["groups"] and not hidden["attempts"] and "private-" not in json.dumps(hidden)
        assert not ledger.logical_calls(visible=access.metering)
        with pytest.raises(sqlite3.IntegrityError):
            usage.validate_usage_rows(db)


def test_history_search_and_run_references_remain_batch_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = usage.UsageLedger(tmp_path / "business", tmp_path / "prices")
    access = ReadScope(Mock(), Mock(), Mock(), Mock())
    history = Mock(return_value=True)
    monkeypatch.setattr(access, "_history", history)
    run = Mock(root_run_id="run")
    run.scope.kind, run.origin.kind, run.origin.reference_id = "assistant", "assistant_history", "batch"
    access.runs["run"] = run
    for key, scope in (
        ("search", UsageScope("assistant", "assistant_history", business_ref="batch", embedding_kind="history_search")),
        ("organize", UsageScope("assistant", "assistant_history", "run", "run", "batch")),
        ("unrelated", UsageScope("assistant", "assistant_history", "run", "run", "other-batch")),
    ):
        ledger.record_call(call_id=key, purpose="embedding" if key == "search" else "history",
                           route_scope="frozen:model", started_at=NOW, finished_at=NOW,
                           outcome="available", reason_code="success", scope=scope)
    rows = ledger.logical_calls(visible=access.metering)
    assert {(row["call_id"], row["business_ref"]) for row in rows} == {
        ("search", "batch"), ("organize", "batch"),
    }
    history.assert_called_once_with("batch", None)
    ledger.close()


@pytest.mark.parametrize(("field", "value"), [
    ("business_ref", None), ("business_ref", "{private-broken"), ("business_ref", b"\xff"),
    ("business_ref", "[]"), ("business_ref", "[1]"), ("business_ref", '{"private-a":1}'),
    ("business_ref", '[["private-a"]]'), ("business_ref", '[["private-a",1,2]]'),
    ("business_ref", '[[1,1]]'), ("business_ref", '[[" ",1]]'), ("business_ref", r'[["\ud800",1]]'),
    ("business_ref", '[["private-a",true]]'), ("business_ref", '[["private-a",0]]'),
    ("business_ref", '[["private-a",1.0]]'), ("business_ref", '[["private-a","1"]]'),
    ("business_ref", '[["private-a",9223372036854775808]]'),
    ("business_ref", '[["private-a",1],["private-a",2]]'),
    ("business_ref", json.dumps([[str(i), 1] for i in range(17)])),
    ("scope_kind", "session"), ("origin", "user"), ("purpose", "history"),
    ("run_id", "run"), ("root_run_id", "root"),
    ("embedding_kind", "knowledge_index"), ("embedding_kind", "history_search"),
])
def test_invalid_history_index_is_a_usage_integrity_error(
    indexed: tuple[usage.UsageLedger, ReadScope], field: str, value: object,
) -> None:
    ledger, access = indexed
    with closing(sqlite3.connect(ledger.path)) as db:
        # 用真实 TEXT 列注入非法 UTF-8，覆盖巡检仅取逻辑终态的路径。
        db.execute(f"UPDATE logical_calls SET {field}=CAST(? AS TEXT)", (value,))
        db.commit()
        if field == "run_id":
            # 独立索引不应带运行号。旧号不可见时不泄露坏行，获准后和离线整库复核都要报错。
            access.runs["run"] = None
            assert ledger.logical_calls(visible=access.metering) == []
            access.runs["run"] = Mock()
        with pytest.raises(sqlite3.IntegrityError) as failure:
            ledger.logical_calls(visible=access.metering)
        assert "private-" not in str(failure.value)
        with pytest.raises(sqlite3.IntegrityError):
            usage.validate_usage_rows(db)
        db.execute("DELETE FROM logical_calls")
        db.execute(f"UPDATE attempts SET {field}=CAST(? AS TEXT)", (value,))
        db.commit()
        if field == "run_id":
            access.runs["run"] = None
            assert ledger.query(visible=access.metering)["totals"]["attempts"] == 0
            access.runs["run"] = Mock()
        with pytest.raises(sqlite3.IntegrityError):
            ledger.query(visible=access.metering)
        with pytest.raises(sqlite3.IntegrityError):
            usage.validate_usage_rows(db)


def test_inconsistent_cache_report_is_not_priced_as_zero(tmp_path: Path) -> None:
    ledger = usage.UsageLedger(tmp_path / "business", tmp_path / "prices")
    _prices(ledger.prices_path, PRICE)
    request = ledger.start_attempt(attempt_id="one", call_id="one", ordinal=1, purpose="workbench",
                                   provider="provider", routed_model="wire", started_at=NOW)
    ledger.settle_attempt(request, ended_at=NOW, outcome="success", response_model="actual",
                          usage_source="provider", input_tokens=1, output_tokens=0, cached_input_tokens=2)
    row, = ledger.attempts()
    assert row["input_tokens"] == 1 and row["output_tokens"] == 0
    assert row["cached_input_tokens"] is None and row["amount"] is None
    assert row["unpriced_reason"] == "cache_usage_missing" and ledger.query()["totals"]["amounts"] == {}
    with closing(sqlite3.connect(ledger.path)) as db:
        usage.validate_usage_rows(db)
    ledger.close()


@pytest.mark.parametrize("mutation", [
    "UPDATE usage_meta SET enabled_at='invalid'",
    "UPDATE usage_meta SET unchecked_since='missing-timezone'",
    "UPDATE logical_calls SET finished_at='2024-01-01T00:00:00.000000Z' WHERE call_id='revoked'",
    "UPDATE logical_calls SET outcome='broken' WHERE call_id='revoked'",
    "INSERT INTO usage_gaps VALUES ('2026-01-01T00:00:00.000000Z','invalid','storage_unavailable')",
])
def test_invalid_coverage_and_call_rows_are_not_aggregated(priced: usage.UsageLedger, mutation: str) -> None:
    with closing(sqlite3.connect(priced.path)) as db:
        db.execute(mutation)
        db.commit()
        if "logical_calls" in mutation:
            assert len(priced.logical_calls(visible=lambda row: row["run_id"] == "allowed")) == 1
            with pytest.raises(sqlite3.IntegrityError):
                priced.logical_calls()
        with pytest.raises(sqlite3.IntegrityError):
            priced.query()
        with pytest.raises(sqlite3.IntegrityError):
            usage.validate_usage_rows(db)


def test_verify_partial_pending_interrupted_embedding_and_zero(tmp_path: Path) -> None:
    ledger = usage.UsageLedger(tmp_path / "business", tmp_path / "prices")
    _prices(ledger.prices_path, PRICE)

    def begin(name: str, purpose: str = "workbench") -> usage.PendingAttempt:
        return ledger.start_attempt(attempt_id=name, call_id=name, ordinal=1, purpose=purpose,
                                    provider="provider", routed_model="wire", started_at=NOW)

    ledger.settle_attempt(begin("zero"), ended_at=NOW, outcome="success", response_model="actual",
                          usage_source="provider", input_tokens=0, output_tokens=0, cached_input_tokens=0)
    ledger.settle_attempt(begin("partial"), ended_at=NOW, outcome="failed", response_model="actual",
                          usage_source="provider", output_tokens=1, cached_input_tokens=0)
    ledger.settle_attempt(begin("vector", "embedding"), ended_at=NOW, outcome="success", response_model="actual",
                          usage_source="provider", input_tokens=5, cached_input_tokens=0)
    ledger.settle_attempt(begin("unpriced"), ended_at=NOW, outcome="cancelled")
    begin("pending")
    with closing(sqlite3.connect(ledger.path)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        usage.validate_usage_rows(db)
        assert db.in_transaction and db.row_factory is None and db.total_changes == 0
    totals = ledger.query()["totals"]
    assert totals["usage_complete"] == totals["priced"] == 2
    assert totals["input_tokens"] == 5 and totals["output_tokens"] == 1
    reopened = usage.UsageLedger(tmp_path / "business", ledger.prices_path)
    assert reopened.query()["totals"] == totals
    with closing(sqlite3.connect(ledger.path)) as db:
        db.row_factory = sqlite3.Row
        usage.validate_usage_rows(db)
        db.execute("UPDATE attempts SET input_tokens=0 WHERE attempt_id='partial'")
        db.commit()
        with pytest.raises(sqlite3.IntegrityError):
            usage.validate_usage_rows(db)
        with pytest.raises(sqlite3.IntegrityError):
            reopened.query(end=NOW + timedelta(days=1))
    reopened.close()
