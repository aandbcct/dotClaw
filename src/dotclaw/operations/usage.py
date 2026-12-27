"""本机模型用量旁库。由宿主持锁后创建 UsageLedger(database, prices_path)，
调用 proxy.bind_usage(ledger)，停止全部写入后调用 ledger.close()。

消费接口均为同步纯读。时间接受带时区 datetime 或 ISO 字符串，区间左闭右开。
* logical_calls(start=None, end=None, *, visible=None) 按 finished_at, call_id 升序。
  outcome 为 available/degraded/unavailable/cancelled/error/unknown。巡检须结合 gaps()。
* attempts(*, start, end, run_id, root_run_id, purpose, provider, model, visible)
  按 started_at, attempt_id 降序，所有参数可选，model 对应 routed_model。
* query(*, 同 attempts, group_by="purpose", timezone="UTC", cursor=None, limit=30)
  返回 totals, groups, attempts, next_cursor, enabled_at, partial, gaps。
  group_by 取 purpose/provider/model/date/run_id，groups 每组包含 key 和同口径 totals 字段。
  totals 含 calls, attempts, usage_complete, priced, missing_usage, missing_price,
  unpriced, input_tokens, output_tokens, amounts（按币种分别保存十进制字符串）。
  visible(row) 在分组、计数、分页前判断，省略时仅供可信的内部巡检使用。
* validate_usage_rows(db) 在结构检查后只读复核全库，不接管事务。明细查询仅复核已授权行。
  坏行统一抛 sqlite3.IntegrityError，不将坏金额、用量或时间当作空记录。
* mark_usage_restored(database, started_at) 在恢复首开核对通过后只写安装凭据，正常开账时补记缺口。
* legacy_usage(run, events) 仅供已鉴权的运行详情读取，旧事件与新明细不叠加。
* path 为旁库路径，enabled_at 是安装首次启用时间，partial 标识存在覆盖缺口。
  读库失败抛 sqlite3.Error，筛选非法抛 ValueError，写失败只记缺口。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .backup import USAGE_MARKER, read_record, write_record
from .inventory import MaintenanceError, control, trusted_path
from .pricing import PriceSnapshot
from .usage_context import UsageScope
from .usage_query import Row, Time, Visible, aggregate, stamp, usage_missing_reason, validate_row, window

if TYPE_CHECKING:
    from ..runtime.domain.events import RunEvent
    from ..runtime.domain.facts import AgentRun


logger = logging.getLogger(__name__)
_UNVERIFIED = "usage-unverified.json"
_SCHEMA = """
CREATE TABLE usage_meta (
    id INTEGER PRIMARY KEY CHECK(id = 1), enabled_at TEXT NOT NULL, unchecked_since TEXT
);
CREATE TABLE usage_gaps (
    started_at TEXT NOT NULL, ended_at TEXT, reason_code TEXT NOT NULL
);
CREATE TABLE logical_calls (
    call_id TEXT PRIMARY KEY NOT NULL, purpose TEXT NOT NULL, route_scope TEXT NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT NOT NULL, outcome TEXT NOT NULL, reason_code TEXT NOT NULL,
    scope_kind TEXT, origin TEXT, run_id TEXT, root_run_id TEXT, business_ref TEXT, embedding_kind TEXT
);
CREATE INDEX calls_finished ON logical_calls(finished_at, call_id);
CREATE INDEX calls_started ON logical_calls(started_at);
CREATE TABLE attempts (
    attempt_id TEXT PRIMARY KEY NOT NULL, call_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
    purpose TEXT NOT NULL, scope_kind TEXT, origin TEXT, run_id TEXT, root_run_id TEXT,
    business_ref TEXT, embedding_kind TEXT, batch_index INTEGER,
    started_at TEXT NOT NULL, ended_at TEXT, outcome TEXT NOT NULL DEFAULT 'running',
    error_code TEXT, http_status INTEGER, provider TEXT NOT NULL, requested_model TEXT,
    routed_model TEXT NOT NULL, response_model TEXT, input_tokens INTEGER, output_tokens INTEGER,
    cached_input_tokens INTEGER, usage_source TEXT NOT NULL DEFAULT 'unknown',
    missing_reason TEXT DEFAULT 'pending', price_version TEXT, currency TEXT, unit_rates TEXT,
    amount TEXT, unpriced_reason TEXT DEFAULT 'pending', UNIQUE(call_id, ordinal)
);
CREATE INDEX attempts_started ON attempts(started_at, attempt_id);
CREATE INDEX attempts_run ON attempts(run_id);
CREATE INDEX attempts_root ON attempts(root_run_id);
PRAGMA user_version=1;
"""


def _read_text(raw: bytes) -> str | bytes:
    """坏文本暂保留为字节，授权后按类型拒绝，避免不可见行在 SQLite 取数时暴露。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


def _read_meta(db: sqlite3.Connection | sqlite3.Cursor) -> Row:
    rows = db.execute("SELECT * FROM usage_meta LIMIT 2").fetchall()
    if len(rows) != 1:
        raise sqlite3.IntegrityError("计量元数据无效")
    meta = dict(rows[0])
    validate_row(meta)
    return meta


def verify_usage_binding(database: Path, enabled_at: str) -> None:
    """在写入前与本机登记比对，拒绝误放的其他安装账本。"""
    marker = trusted_path(control(database) / USAGE_MARKER)
    if marker.exists() and read_record(marker) != {"enabled_at": enabled_at}:
        raise MaintenanceError("usage_mismatch")


_DEFINITIONS = "SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL"


@cache
def _usage_schema() -> frozenset[tuple[str, str]]:
    """直接从写入者的建库语句取得本版本所需的表列与索引。"""
    with closing(sqlite3.connect(":memory:")) as expected:
        expected.executescript(_SCHEMA)
        return frozenset(expected.execute(_DEFINITIONS))


def validate_usage_schema(db: sqlite3.Connection) -> None:
    """在解码行和按业务授权前检查结构，缺列归入计量故障。"""
    if (db.execute("PRAGMA user_version").fetchone()[0] != 1
            or not _usage_schema().issubset(map(tuple, db.execute(_DEFINITIONS)))):
        raise sqlite3.IntegrityError("计量库结构不完整")


def validate_usage_rows(db: sqlite3.Connection) -> None:
    """供本机完整性巡检、备份校验使用。逐行读取，不改变调用方的行工厂或事务。"""
    original = db.text_factory
    try:
        db.text_factory = _read_text
        with closing(db.cursor()) as cursor:
            cursor.row_factory = sqlite3.Row
            _read_meta(cursor)
            for table in ("usage_gaps", "logical_calls", "attempts"):
                for item in cursor.execute(f"SELECT * FROM {table}"):
                    validate_row(dict(item))
    finally:
        db.text_factory = original


def mark_usage_missing(database: Path) -> None:
    """宿主发现已登记的旁库丢失时，只保留最早的未核实起点，不打开或重建数据库。"""
    marker = trusted_path(control(database) / _UNVERIFIED)
    if not marker.exists():
        write_record(marker, {"started_at": stamp(datetime.now(UTC))})


def _read_unverified(marker: Path, now: str) -> tuple[str, str]:
    """旧版凭据仅有起点。未知字段、损坏的时间或原因不能在恢复时被覆盖。"""
    try:
        record = read_record(marker)
        start = stamp(record["started_at"])
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise MaintenanceError("invalid_record") from None
    reason = record.get("reason_code", "storage_unavailable")
    if (start > now or set(record) - {"started_at", "reason_code"}
            or reason not in ("storage_unavailable", "restore_gap")):
        raise MaintenanceError("invalid_record")
    return start, reason


def mark_usage_restored(database: Path, started_at: str) -> None:
    """首开核对仍可能重试，只合并安装凭据，不改变待核验的账本字节。"""
    marker = trusted_path(control(database) / _UNVERIFIED)
    now = stamp(datetime.now(UTC))
    start = stamp(started_at)
    if start > now:
        raise MaintenanceError("invalid_record")
    try:
        previous, reason = _read_unverified(marker, now)
    except FileNotFoundError:
        pass
    else:
        if reason == "restore_gap" and previous <= start:
            return
        start = min(previous, start)
    write_record(marker, {"started_at": start, "reason_code": "restore_gap"})


@dataclass(frozen=True)
class PendingAttempt:
    """只在一次 SDK 调用期间保存候选价格，结算后仅保留命中的单价。"""

    attempt_id: str
    routed_model: str
    embedding: bool
    prices: PriceSnapshot


class UsageLedger:
    """单个安装的计量写入者。调用方持有宿主排他锁，查询连接按次只读打开。"""

    def __init__(self, database: Path, prices_path: Path) -> None:
        database = database.resolve()
        self._database = database
        self.path = database.with_name(database.name + ".operations.sqlite3")
        self.prices_path = prices_path
        self.enabled_at: str | None = None
        self._pending: Row | None = None
        self._marker: Path | None = None
        self.partial = False
        now = stamp(datetime.now(UTC))
        # 旁库无法启动时，只有安装目录中的独立凭据能跨过一次干净关闭。
        try:
            self._marker = control(database) / _UNVERIFIED
            start, reason = _read_unverified(self._marker, now)
        except FileNotFoundError:
            pass
        except (OSError, MaintenanceError):
            # 保留不可核实的凭据，绝不覆盖或沿着重定向路径删除。
            self._marker = None
            self._failed(now, "coverage_unknown")
        else:
            self._failed(start, reason)
        self._write(None, startup=True)

    def _initialize(self, db: sqlite3.Connection, now: str) -> str:
        validate_usage_schema(db)
        meta = _read_meta(db)
        verify_usage_binding(self._database, meta["enabled_at"])
        if meta["unchecked_since"] is not None:
            db.execute("INSERT INTO usage_gaps VALUES(?, ?, 'unclean_shutdown')",
                       (meta["unchecked_since"], now))
        db.execute("""UPDATE attempts SET outcome='interrupted', error_code='interrupted',
                      missing_reason='interrupted', unpriced_reason='usage_missing'
                      WHERE outcome='running'""")
        return meta["enabled_at"]

    @contextmanager
    def _connect(self, mode: Literal["ro", "rw", "rwc"]) -> Iterator[sqlite3.Connection]:
        # 查询和既有账本写入都不得悄悄重建丢失的文件。忙时立即放弃写入。
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=0)) as db:
            db.row_factory = sqlite3.Row
            db.text_factory = _read_text
            yield db

    def _failed(self, now: str, reason: str) -> None:
        self.partial = True
        if self._pending is None:
            self._pending = {"started_at": now, "ended_at": None, "reason_code": reason}
            logger.warning("模型用量记录不全 reason_code=%s", reason)

    def _write(self, action: Callable[[sqlite3.Connection], None] | None, *, startup: bool = False) -> None:
        opening = self.enabled_at is None
        now = stamp(datetime.now(UTC))
        try:
            # 只在宿主初次装配时允许新建。恢复时随下一次写入试一次，不等待、不重发。
            new = (startup and not self.path.exists() and self._marker is not None
                   and not self._marker.with_name(USAGE_MARKER).exists())
            with self._connect("rwc" if new else "rw") as db, db:
                if new:
                    db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
                    db.execute("INSERT INTO usage_meta VALUES(1, ?, NULL)", (now,))
                else:
                    db.execute("BEGIN IMMEDIATE")
                enabled_at = self._initialize(db, now) if opening else self.enabled_at
                if not opening and _read_meta(db)["enabled_at"] != enabled_at:
                    raise sqlite3.IntegrityError("计量启用时间不一致")
                if self._pending:
                    reason = self._pending["reason_code"]
                    start = enabled_at if reason == "coverage_unknown" else self._pending["started_at"]
                    gap = {"start": start, "end": now, "reason": reason}
                    if reason == "coverage_unknown":
                        # 凭据仍无法核实时，保守延长未知区间，不能用上次的截止时间证明本次覆盖。
                        db.execute("""UPDATE usage_gaps SET ended_at=:end
                                      WHERE started_at=:start AND reason_code=:reason AND ended_at<:end""", gap)
                    # 补记、写入和覆盖水位同事务提交。提交后清理文件前中断也不重复补记。
                    db.execute("""INSERT INTO usage_gaps SELECT :start, :end, :reason
                                  WHERE NOT EXISTS (SELECT 1 FROM usage_gaps
                                      WHERE started_at=:start AND reason_code=:reason)""", gap)
                if action is not None:
                    action(db)
                db.execute("UPDATE usage_meta SET unchecked_since=?", (now if startup or action else None,))
                if opening:
                    self.partial = db.execute("SELECT 1 FROM usage_gaps LIMIT 1").fetchone() is not None
        except (sqlite3.Error, OSError, MaintenanceError, UnicodeEncodeError, OverflowError):
            if startup and self._pending is None and self._marker is not None:
                try:
                    if self.path.parent.is_dir():
                        write_record(self._marker, {"started_at": now})
                except (OSError, MaintenanceError):
                    self._marker = None
                    logger.warning("无法持久化计量缺口起点，当前仅有内存记录")
            self._failed(now, "storage_unavailable" if opening else "storage_write_failed")
            return
        self.enabled_at = enabled_at
        if opening and self._pending and self._marker is not None:
            try:
                trusted_path(self._marker).unlink(missing_ok=True)
            except (OSError, MaintenanceError):
                logger.warning("计量缺口已补记，未核实凭据未能清理")
        self._pending = None

    def close(self) -> None:
        """仅在宿主停止派发、全部模型调用关闭后清除未核实标记。"""
        self._write(None)

    def _conflict(self, db: sqlite3.Connection, when: str, code: str) -> None:
        self.partial = True
        db.execute("INSERT INTO usage_gaps VALUES(?, ?, ?)", (when, when, code))

    def record_call(
        self, *, call_id: str, purpose: str, route_scope: str, started_at: Time,
        finished_at: Time, outcome: str, reason_code: str, scope: UsageScope = UsageScope(),
    ) -> None:
        row = dict(call_id=call_id, purpose=purpose, route_scope=route_scope, started_at=stamp(started_at),
                   finished_at=stamp(finished_at), outcome=outcome, reason_code=reason_code, **asdict(scope))

        def insert(db: sqlite3.Connection) -> None:
            result = db.execute("""INSERT INTO logical_calls VALUES(
                :call_id, :purpose, :route_scope, :started_at, :finished_at, :outcome, :reason_code,
                :scope_kind, :origin, :run_id, :root_run_id, :business_ref, :embedding_kind)
                ON CONFLICT(call_id) DO NOTHING""", row)
            if result.rowcount == 0:
                original = db.execute("SELECT * FROM logical_calls WHERE call_id=?", (call_id,)).fetchone()
                if dict(original) != row:
                    self._conflict(db, row["finished_at"], "call_conflict")

        self._write(insert)

    def start_attempt(
        self, *, attempt_id: str, call_id: str, ordinal: int, purpose: str, provider: str,
        routed_model: str, started_at: datetime, requested_model: str | None = None,
        scope: UsageScope = UsageScope(), batch_index: int | None = None,
    ) -> PendingAttempt:
        prices = PriceSnapshot.load(self.prices_path, provider, started_at)
        row = dict(attempt_id=attempt_id, call_id=call_id, ordinal=ordinal, purpose=purpose,
                   batch_index=batch_index, started_at=stamp(started_at), provider=provider,
                   requested_model=requested_model, routed_model=routed_model, **asdict(scope))

        def insert(db: sqlite3.Connection) -> None:
            db.execute("""INSERT INTO attempts(
                attempt_id, call_id, ordinal, purpose, scope_kind, origin, run_id, root_run_id,
                business_ref, embedding_kind, batch_index, started_at, provider, requested_model, routed_model)
                VALUES(:attempt_id, :call_id, :ordinal, :purpose, :scope_kind, :origin, :run_id,
                :root_run_id, :business_ref, :embedding_kind, :batch_index, :started_at, :provider,
                :requested_model, :routed_model)""", row)

        self._write(insert)
        return PendingAttempt(attempt_id, routed_model, purpose == "embedding", prices)

    def settle_attempt(
        self, attempt: PendingAttempt, *, ended_at: Time, outcome: str, error_code: str | None = None,
        http_status: int | None = None, response_model: str | None = None, input_tokens: int | None = None,
        output_tokens: int | None = None, cached_input_tokens: int | None = None,
        usage_source: str = "unknown", invalid_model: bool = False,
    ) -> None:
        if input_tokens is not None and cached_input_tokens is not None and cached_input_tokens > input_tokens:
            # 缓存是输入子集，供应商给出不可能的分项时保持未知，不能用于折算。
            cached_input_tokens = None
        if invalid_model:
            price, amount, reason = None, None, "invalid_response_model"
        else:
            price, amount, reason = attempt.prices.estimate(
                routed_model=attempt.routed_model, response_model=response_model, embedding=attempt.embedding,
                input_tokens=input_tokens, output_tokens=output_tokens, cached_input_tokens=cached_input_tokens,
            )
        row = dict(ended_at=stamp(ended_at), outcome=outcome, error_code=error_code, http_status=http_status,
                   response_model=response_model, input_tokens=input_tokens, output_tokens=output_tokens,
                   cached_input_tokens=cached_input_tokens, usage_source=usage_source,
                   missing_reason=usage_missing_reason(attempt.embedding, input_tokens, output_tokens, usage_source),
                   price_version=price.version if price else None, currency=price.currency if price else None,
                   unit_rates=json.dumps(price.rates, sort_keys=True) if price else None,
                   amount=amount, unpriced_reason=reason)

        def settle(db: sqlite3.Connection) -> None:
            # 列名固定来自上面的投影，不接受外部字段表达式。
            fields = ", ".join(f"{key}=:{key}" for key in row)
            result = db.execute(f"UPDATE attempts SET {fields} WHERE attempt_id=:id AND outcome='running'",
                                {**row, "id": attempt.attempt_id})
            if result.rowcount == 0:
                original = db.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt.attempt_id,)).fetchone()
                if original is None or any(original[key] != value for key, value in row.items()):
                    self._conflict(db, row["ended_at"], "settlement_conflict" if original else "attempt_missing")

        self._write(settle)

    def gaps(self) -> list[Row]:
        if self.enabled_at is None:
            return [self._pending.copy()] if self._pending else []
        with self._snapshot() as db:
            return self._gaps(db)

    def _gaps(self, db: sqlite3.Connection) -> list[Row]:
        gaps = [dict(r) for r in db.execute("SELECT * FROM usage_gaps ORDER BY started_at")]
        for gap in gaps:
            validate_row(gap)
        if self._pending:
            gaps.append(self._pending.copy())
        return gaps

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        with self._connect("ro") as db:
            # SQLite 的连续 SELECT 默认各自取快照，显式事务才能固定同一版账本。
            db.execute("BEGIN")
            validate_usage_schema(db)
            meta = _read_meta(db)
            if self.enabled_at is None:
                raise sqlite3.OperationalError("计量存储未就绪")
            if meta["enabled_at"] != self.enabled_at:
                raise sqlite3.IntegrityError("计量启用时间不一致")
            yield db

    @staticmethod
    def _rows(
        db: sqlite3.Connection, table: Literal["logical_calls", "attempts"], *,
        start: Time | None, end: Time | None, finished: bool = False, **filters: str | None,
    ) -> list[sqlite3.Row]:
        if filters.get("run_id") is not None and filters.get("root_run_id") is not None:
            raise ValueError("单运行与根运行只能选其一")
        field = "finished_at" if finished else "started_at"
        conditions, args = window(field, start, end)
        for key, value in filters.items():
            if value is not None:
                conditions.append(f"{key}=?")
                args.append(value)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        order = "started_at DESC, attempt_id DESC" if table == "attempts" else f"{field}, call_id"
        return db.execute(f"SELECT * FROM {table}{where} ORDER BY {order}", args).fetchall()

    @staticmethod
    def _visible(items: list[sqlite3.Row], visible: Visible | None) -> list[Row]:
        # 业务鉴权可能需要另读运行仓储，在释放计量库的读锁后再做。
        rows = []
        for item in items:
            row = dict(item)
            if visible is not None and not visible(row):
                continue
            # 授权回调会隐藏索引话题。只复核获准行的原始引用，返回时保留脱敏结果。
            projected_ref = row["business_ref"]
            row["business_ref"] = item["business_ref"]
            validate_row(row)
            row["business_ref"] = projected_ref
            rows.append(row)
        return rows

    def logical_calls(
        self, start: Time | None = None, end: Time | None = None, *, visible: Visible | None = None,
    ) -> list[Row]:
        with self._snapshot() as db:
            rows = self._rows(db, "logical_calls", start=start, end=end, finished=True)
        return self._visible(rows, visible)

    def attempts(
        self, *, run_id: str | None = None, root_run_id: str | None = None,
        start: Time | None = None, end: Time | None = None, purpose: str | None = None,
        provider: str | None = None, model: str | None = None, visible: Visible | None = None,
    ) -> list[Row]:
        with self._snapshot() as db:
            rows = self._rows(db, "attempts", start=start, end=end, run_id=run_id, root_run_id=root_run_id,
                              purpose=purpose, provider=provider, routed_model=model)
        return self._visible(rows, visible)

    def query(
        self, *, start: Time | None = None, end: Time | None = None, purpose: str | None = None,
        provider: str | None = None, model: str | None = None, root_run_id: str | None = None,
        run_id: str | None = None, group_by: str = "purpose", timezone: str = "UTC",
        cursor: str | None = None, limit: int = 30, visible: Visible | None = None,
    ) -> Row:
        by_attempt = provider is not None or model is not None
        with self._snapshot() as db:
            attempt_rows = self._rows(db, "attempts", start=start, end=end, purpose=purpose,
                                      provider=provider, routed_model=model, root_run_id=root_run_id, run_id=run_id)
            call_rows = [] if by_attempt else self._rows(
                db, "logical_calls", start=start, end=end, purpose=purpose, root_run_id=root_run_id, run_id=run_id,
            )
            all_gaps = self._gaps(db)
        attempts = self._visible(attempt_rows, visible)
        calls = self._visible(call_rows, visible)
        lower = stamp(start) if start is not None else None
        upper = stamp(end) if end is not None else None
        filters = [lower, upper, purpose, provider,
                   model, root_run_id, run_id, group_by, timezone]
        result = aggregate(attempts, calls, filters, group_by, timezone, cursor, limit, by_attempt=by_attempt)
        gaps = [gap for gap in all_gaps
                if (upper is None or gap["started_at"] < upper)
                and (lower is None or gap["ended_at"] is None or gap["ended_at"] >= lower)]
        result.update(partial=bool(gaps), enabled_at=self.enabled_at, gaps=gaps)
        return result

    def legacy_usage(self, run: AgentRun, events: Iterable[RunEvent]) -> Row:
        """只展示首次启用尝试记录前已经结束的旧运行。取消补事件没有模型用量。"""
        if self.enabled_at is None:
            return {"legacy": [], "partial": True}
        if stamp(run.started_at) >= self.enabled_at:
            return {"legacy": [], "partial": False}
        if run.ended_at is None or stamp(run.ended_at) >= self.enabled_at:
            return {"legacy": [], "partial": True}
        rows: dict[int, Row] = {}
        for event in events:
            if (event.run_id != run.run_id or event.event_type != "llm_completed"
                    or event.data.get("completion_kind") == "cancelled" or event.sequence in rows):
                continue
            reported: dict[str, int | None] = {}
            for key in ("input_tokens", "output_tokens"):
                count = event.data.get(key)
                reported[key] = count if type(count) is int and count >= 0 else None
            rows[event.sequence] = dict(run_id=run.run_id, sequence=event.sequence, occurred_at=event.occurred_at,
                                        usage_complete=all(reported.values()) and event.data.get("usage_complete") is True,
                                        **reported)
        return {"legacy": list(rows.values()), "partial": False}
