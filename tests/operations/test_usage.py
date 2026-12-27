"""旁库的生命周期、旧事件口径与只读查询边界。"""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Literal

import pytest

from dotclaw.operations import usage
from dotclaw.operations.inventory import MaintenanceError, control
from dotclaw.operations.usage import UsageLedger, mark_usage_restored
from dotclaw.operations.usage_query import stamp
from dotclaw.runtime.domain.events import RunEvent, RunEventType
from tests.runtime_v2.pa5_test_support import runtime_scope


def test_interrupted_attempt_conflict_reopen_and_installation_isolation(tmp_path: Path) -> None:
    db = tmp_path / "first.sqlite3"
    other = tmp_path / "second.sqlite3"
    prices = tmp_path / "operations-prices.json"
    ledger = UsageLedger(db, prices)
    now = datetime.now(UTC)
    ledger.start_attempt(attempt_id="pending", call_id="call", ordinal=1, purpose="workbench",
                         provider="p", routed_model="m", started_at=now)
    assert ledger.attempts()[0]["outcome"] == "running"
    # 模拟进程异常退出，未执行 close，不重发 SDK 调用或编造终态。
    reopened = UsageLedger(db, prices)
    interrupted, = reopened.attempts()
    assert interrupted["outcome"] == "interrupted"
    assert interrupted["missing_reason"] == "interrupted"
    assert interrupted["ended_at"] is None and interrupted["input_tokens"] is None
    assert reopened.partial and reopened.gaps()[0]["reason_code"] == "unclean_shutdown"
    assert not reopened.query(end=now - timedelta(days=1))["partial"]
    assert reopened.logical_calls() == []
    assert UsageLedger(other, prices).attempts() == []
    kwargs = dict(call_id="a", purpose="history", started_at=now, finished_at=now,
                  outcome="available", reason_code="success", route_scope="frozen:A")
    reopened.record_call(**kwargs)
    reopened.record_call(**{**kwargs, "outcome": "unavailable"})
    assert reopened.logical_calls()[0]["outcome"] == "available"
    assert "call_conflict" in {g["reason_code"] for g in reopened.gaps()}
    reopened.close()
    clean = UsageLedger(db, prices)
    assert len(clean.gaps()) == 2
    assert clean.enabled_at == ledger.enabled_at
    clean.close()


def test_gap_receipt_survives_rollback_and_is_consumed_once(tmp_path: Path) -> None:
    database, prices = tmp_path / "business", tmp_path / "prices"
    ledger = UsageLedger(database, prices)
    ledger.close()
    marker = control(database) / "usage-unverified.json"
    with closing(sqlite3.connect(ledger.path)) as db:
        db.execute("BEGIN EXCLUSIVE")
        busy = UsageLedger(database, prices)
        receipt = marker.read_bytes()
        db.rollback()
        # 模拟补缺口、插入请求之后，提交覆盖水位时仍不可写。
        db.execute("""CREATE TRIGGER reject_update BEFORE UPDATE ON usage_meta
                      BEGIN SELECT RAISE(ABORT, 'blocked'); END""")
        now = datetime.now(UTC)
        params = dict(purpose="workbench", route_scope="fallback:chat", started_at=now,
                      finished_at=now, outcome="available", reason_code="success")
        busy.record_call(call_id="lost", **params)
        assert busy.enabled_at is None and marker.read_bytes() == receipt
        assert db.execute("SELECT * FROM usage_gaps").fetchall() == []
        assert db.execute("SELECT * FROM logical_calls").fetchall() == []
        db.execute("DROP TRIGGER reject_update")
    busy.record_call(call_id="new", **params)
    assert not marker.exists() and [r["call_id"] for r in busy.logical_calls()] == ["new"]
    gap, = busy.gaps()
    busy.close()
    # 模拟数据库已提交但清理凭据前退出。重复读取旧凭据不能再次补记。
    marker.write_bytes(receipt)
    reopened = UsageLedger(database, prices)
    assert reopened.gaps() == [gap] and not marker.exists()
    reopened.close()


@pytest.mark.parametrize("prior_days", [None, 1, 3])
def test_restore_receipt_keeps_earliest_start_until_first_writable_open(
    tmp_path: Path, prior_days: int | None,
) -> None:
    database, prices = tmp_path / "business", tmp_path / "prices"
    ledger = UsageLedger(database, prices)
    ledger.close()
    reviewed = ledger.path.read_bytes()
    marker = control(database) / "usage-unverified.json"
    now = datetime.now(UTC)
    lost = stamp(now - timedelta(days=2))
    earliest = lost
    if prior_days is not None:
        prior = stamp(now - timedelta(days=prior_days))
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(json.dumps({"started_at": prior}), encoding="utf-8")
        earliest = min(prior, lost)

    mark_usage_restored(database, lost)
    receipt = marker.read_bytes()
    assert json.loads(receipt) == {"started_at": earliest, "reason_code": "restore_gap"}
    mark_usage_restored(database, lost)
    mark_usage_restored(database, stamp(now))
    assert marker.read_bytes() == receipt and ledger.path.read_bytes() == reviewed

    with closing(sqlite3.connect(ledger.path)) as blocker:
        blocker.execute("BEGIN EXCLUSIVE")
        busy = UsageLedger(database, prices)
        assert busy.enabled_at is None and marker.read_bytes() == receipt
        assert busy.gaps() == [{"started_at": earliest, "ended_at": None, "reason_code": "restore_gap"}]
        busy.close()
    reopened = UsageLedger(database, prices)
    gap, = reopened.gaps()
    assert gap["reason_code"] == "restore_gap" and gap["started_at"] == earliest
    assert gap["ended_at"] >= stamp(now) and not marker.exists()
    assert reopened.query(start=lost)["partial"] and not reopened.query(end=earliest)["partial"]
    reopened.close()
    # 模拟缺口事务已提交、删除凭据前中断。下一次开账不重复追加或改写区间。
    marker.write_bytes(receipt)
    again = UsageLedger(database, prices)
    assert again.gaps() == [gap] and not marker.exists()
    again.close()


@pytest.mark.parametrize("corrupt", [
    b"\xff", b'{"started_at":null}', b'{"started_at":"not-a-time"}',
    b'{"started_at":"9999-01-01T00:00:00Z"}',
    b'{"started_at":"2020-01-01T00:00:00Z","reason_code":"unknown"}',
    b'{"started_at":"2020-01-01T00:00:00Z","extra":true}',
])
def test_restore_rejects_corrupt_receipt_without_overwriting_it(tmp_path: Path, corrupt: bytes) -> None:
    database = tmp_path / "business"
    marker = control(database) / "usage-unverified.json"
    marker.parent.mkdir()
    marker.write_bytes(corrupt)
    with pytest.raises(MaintenanceError):
        mark_usage_restored(database, "2021-01-01T00:00:00Z")
    assert marker.read_bytes() == corrupt and not (tmp_path / "business.operations.sqlite3").exists()


def test_restore_receipt_write_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = tmp_path / "business"
    usage.mark_usage_missing(database)
    marker = control(database) / "usage-unverified.json"
    prior = marker.read_bytes()

    def fail_write(path: Path, data: dict) -> None:
        assert path == marker and data["reason_code"] == "restore_gap"
        raise PermissionError

    monkeypatch.setattr(usage, "write_record", fail_write)
    with pytest.raises(PermissionError):
        mark_usage_restored(database, "2021-01-01T00:00:00Z")
    assert marker.read_bytes() == prior and not (tmp_path / "business.operations.sqlite3").exists()


def test_corrupt_gap_receipt_preserves_uncertainty(tmp_path: Path) -> None:
    database, prices = tmp_path / "business", tmp_path / "prices"
    ledger = UsageLedger(database, prices)
    ledger.close()
    marker = control(database) / "usage-unverified.json"
    marker.parent.mkdir(exist_ok=True)
    marker.write_bytes(b'{"started_at":null}')
    reopened = UsageLedger(database, prices)
    result = reopened.query()
    gap, = result["gaps"]
    assert result["partial"] and gap["reason_code"] == "coverage_unknown"
    assert gap["started_at"] == ledger.enabled_at and gap["ended_at"] is not None
    assert marker.read_bytes() == b'{"started_at":null}'
    reopened.close()
    # 坏凭据尚未修复又遇启动占用，不能把新缺口误当成已补记的旧区间。
    with closing(sqlite3.connect(ledger.path)) as blocker:
        blocker.execute("BEGIN EXCLUSIVE")
        busy = UsageLedger(database, prices)
        missed = datetime.now(UTC)
        busy.record_call(call_id="lost", purpose="workbench", route_scope="fallback:chat",
                         started_at=missed, finished_at=missed, outcome="available", reason_code="success")
    busy.close()
    assert busy.query(start=missed)["partial"] and len(busy.gaps()) == 1


def test_query_reads_attempts_calls_and_gaps_from_one_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = UsageLedger(tmp_path / "db", tmp_path / "prices")
    with closing(sqlite3.connect(ledger.path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    now = datetime.now(UTC)

    def publish(name: str) -> None:
        attempt = ledger.start_attempt(attempt_id=name, call_id=name, ordinal=1, purpose="workbench",
                                       provider="p", routed_model="m", started_at=now)
        ledger.settle_attempt(attempt, ended_at=now, outcome="success", input_tokens=1, output_tokens=2)
        ledger.record_call(call_id=name, purpose="workbench", route_scope="fallback:chat",
                           started_at=now, finished_at=now, outcome="available", reason_code="success")

    publish("first")
    connect = ledger._connect
    readers: list[sqlite3.Connection] = []
    published = False

    def interleave(sql: str) -> None:
        nonlocal published
        # 在尝试已读、逻辑终态将读时提交第二次调用和一条结算冲突。
        if "FROM logical_calls" in sql and not published:
            publish("second")
            ledger.record_call(call_id="second", purpose="workbench", route_scope="fallback:chat",
                               started_at=now, finished_at=now, outcome="error", reason_code="invalid_request")
            published = True

    @contextmanager
    def traced(mode: Literal["ro", "rw", "rwc"]) -> Iterator[sqlite3.Connection]:
        with connect(mode) as db:
            if mode == "ro":
                readers.append(db)
                db.set_trace_callback(interleave)
            yield db

    monkeypatch.setattr(ledger, "_connect", traced)
    first = ledger.query()
    assert published and len(readers) == 1
    assert first["totals"]["attempts"] == first["totals"]["calls"] == 1
    assert first["totals"]["input_tokens"] == 1 and not first["gaps"] and not first["partial"]
    second = ledger.query()
    assert second["totals"]["attempts"] == second["totals"]["calls"] == 2
    assert second["totals"]["input_tokens"] == 2 and second["partial"]
    assert [gap["reason_code"] for gap in second["gaps"]] == ["call_conflict"]
    ledger.close()


def test_legacy_zero_cancellation_and_cutover(tmp_path: Path) -> None:
    ledger = UsageLedger(tmp_path / "synthetic", tmp_path / "prices")
    cutoff = datetime.fromisoformat(ledger.enabled_at)
    before = (cutoff - timedelta(seconds=1)).isoformat()
    run = SimpleNamespace(run_id="old", started_at=before, ended_at=before)

    def event(seq: int, **data) -> RunEvent:
        return RunEvent("old", runtime_scope("old"), seq, RunEventType.LLM_COMPLETED, before, data=data)

    zero = event(1, input_tokens=0, output_tokens=0, usage_complete=True)
    events = [zero, zero, event(2, input_tokens=5), event(3, completion_kind="cancelled"),
              event(4, input_tokens=7, output_tokens=1, usage_complete=True)]
    result = ledger.legacy_usage(run, events)
    assert not result["partial"]
    assert [(r["sequence"], r["input_tokens"], r["output_tokens"], r["usage_complete"])
            for r in result["legacy"]] == [(1, 0, 0, False), (2, 5, None, False), (4, 7, 1, True)]
    run.ended_at = ledger.enabled_at
    assert ledger.legacy_usage(run, events) == {"legacy": [], "partial": True}
    run.started_at = ledger.enabled_at
    assert ledger.legacy_usage(run, events) == {"legacy": [], "partial": False}
    assert ledger.query()["totals"]["attempts"] == 0 and ledger.logical_calls() == []


def test_no_query_recreates_missing_database(tmp_path: Path) -> None:
    ledger = UsageLedger(tmp_path / "synthetic", tmp_path / "prices")
    ledger.path.unlink()
    with pytest.raises(sqlite3.Error):
        ledger.query()
    ledger.close()
    assert ledger.partial and not ledger.path.exists()


@pytest.mark.parametrize("params", [
    {"group_by": "arbitrary"}, {"timezone": "Invalid/Timezone"}, {"limit": 0}, {"limit": 101},
    {"run_id": "one", "root_run_id": "two"}, {"start": "2025-01-01"}, {"cursor": "arbitrary"},
    {"start": "2026-01-01T01:00:00+01:00", "end": "2026-01-01T00:00:00Z"},
])
def test_invalid_usage_filters_are_rejected(tmp_path: Path, params: dict) -> None:
    ledger = UsageLedger(tmp_path / "synthetic", tmp_path / "prices")
    with pytest.raises(ValueError):
        ledger.query(**params)
