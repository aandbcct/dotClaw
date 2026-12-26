"""按来源串行采集。领取与提交各用独立写事务，分页期间不占数据库锁。"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import logging
from pathlib import Path
import sqlite3
from uuid import uuid4

from pydantic import ValidationError

from ..personal_tasks.attention_repository import stamp
from ..personal_tasks.repository import PersonalTaskStorageError
from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from .mapping import Position, SourceConfig, SourceItem, parse_page, validate_binding
from .reader import AwarenessReader, GrantBinding, SourceReadError


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CollectionResult:
    items: tuple[SourceItem, ...]
    next_sync: Position | None
    pages: int
    count: int


class Collector:
    def __init__(self, db_path: Path, reader: AwarenessReader, *, clock: Callable[[], datetime] | None = None):
        self._db = SqlitePersonalTaskRepository(db_path)
        self._reader = reader
        self._clock = clock or (lambda: datetime.now(UTC))
        self._pending = asyncio.Event()
        self._driver: asyncio.Task[None] | None = None
        self._stopping = False

    async def start(self) -> None:
        if self._driver is not None:
            return
        self._stopping = False
        await asyncio.to_thread(self._recover)
        self._driver = asyncio.create_task(self._drive(), name="awareness-collection")
        await self.wake()

    async def wake(self) -> None:
        if self._driver is not None and not self._stopping:
            self._pending.set()

    async def stop(self) -> None:
        self._stopping = True
        if self._driver is not None:
            self._pending.set()
            await self._driver
            self._driver = None

    def _recover(self) -> None:
        with self._db._connection_scope(write=True) as db:
            db.execute("""UPDATE awareness_collections SET state='interrupted',finished=?,error_code='interrupted'
                WHERE state='running'""", (stamp(self._clock()),))

    async def _drive(self) -> None:
        while not self._stopping:
            await self._pending.wait()
            self._pending.clear()
            if self._stopping:
                return
            try:
                for source_id, due in await asyncio.to_thread(self._due):
                    if self._stopping:
                        return
                    await self.collect(source_id, due)
            except (sqlite3.Error, PersonalTaskStorageError):
                logger.exception("来源采集数据库操作失败，等待下次唤醒")

    def _due(self) -> list[tuple[str, datetime]]:
        with self._db._connection_scope() as db:
            return [(row["id"], datetime.fromisoformat(row["next_due"])) for row in db.execute("""
                SELECT id,next_due FROM awareness_sources s WHERE status IN ('baselining','active')
                AND next_due<=? AND NOT EXISTS (SELECT 1 FROM awareness_collections c
                    WHERE c.source_id=s.id AND c.state='running') ORDER BY next_due,id""", (stamp(self._clock()),))]

    async def ensure_coverage(self, source_ids: tuple[str, ...], due_at: datetime) -> None:
        """只提前仍未覆盖的下一次轮询，已在途、失败冷却和授权下限不被绕过。"""
        if self._driver is None or self._stopping or due_at > self._clock():
            return
        await asyncio.to_thread(self._request_coverage, source_ids, due_at)
        await self.wake()

    def _request_coverage(self, source_ids: tuple[str, ...], due_at: datetime) -> None:
        now = self._clock()
        with self._db._connection_scope(write=True) as db:
            for key in source_ids:
                source = db.execute("""SELECT * FROM awareness_sources WHERE id=? AND status='active'
                    AND last_success<? AND last_error IS NULL AND gap=0 AND next_due>?
                    AND NOT EXISTS(SELECT 1 FROM awareness_collections WHERE source_id=? AND state='running')""",
                    (key, stamp(due_at), stamp(now), key)).fetchone()
                if source is None:
                    continue
                try:
                    binding = self._binding(source)
                except SourceReadError:
                    # 到期采集会在外部调用前按相同授权检查登记阻塞原因。
                    next_due = now
                else:
                    lower_bound = datetime.fromisoformat(source["last_success"]) + timedelta(
                        seconds=binding.grant.min_interval_seconds)
                    next_due = max(now, lower_bound)
                db.execute("UPDATE awareness_sources SET next_due=min(next_due,?) WHERE id=?", (stamp(next_due), key))

    def _binding(self, source: sqlite3.Row) -> GrantBinding:
        grant_id = source["grant_id"]
        actor = self._reader.actor_for(grant_id)
        binding = self._reader.describe(actor, grant_id)
        if (binding.scope_key, binding.definition_hash, binding.grant_fingerprint) != (
            source["scope_key"], source["definition_hash"], source["grant_fingerprint"]
        ):
            raise SourceReadError("binding_changed")
        return binding

    def claim_collection(self, source_id: str, due_at: datetime, trigger: str) -> str | None:
        with self._db._connection_scope(write=True) as db:
            if self._stopping:
                return None
            now = stamp(self._clock())
            key = uuid4().hex
            created = db.execute("""INSERT INTO awareness_collections(
                    id,source_id,source_version,trigger,due,started,state,position_before)
                SELECT ?,id,version,CASE WHEN gap=1 AND status='active' AND sync_position IS NULL
                    THEN 'resync' ELSE ? END,next_due,?,'running',sync_position
                FROM awareness_sources WHERE id=? AND status IN ('active','baselining') AND next_due=? AND next_due<=?
                ON CONFLICT(source_id) WHERE state='running' DO NOTHING""",
                (key, trigger, now, source_id, stamp(due_at), now))
            return key if created.rowcount else None

    def _source(self, collection_id: str) -> sqlite3.Row:
        with self._db._connection_scope() as db:
            row = db.execute("""SELECT s.* FROM awareness_sources s JOIN awareness_collections c
                ON c.source_id=s.id WHERE c.id=? AND c.state='running' AND s.version=c.source_version
                AND s.status IN ('active','baselining')""", (collection_id,)).fetchone()
            if row is None:
                raise SourceReadError("stale")
            return row

    async def collect(self, source_id: str, due_at: datetime, trigger: str = "scheduled") -> int | None:
        if self._stopping:
            return None
        key = await asyncio.to_thread(self.claim_collection, source_id, due_at, trigger)
        if key is None:
            return None
        pages = count = 0
        try:
            source = await asyncio.to_thread(self._source, key)
            try:
                config = SourceConfig.model_validate_json(source["config_json"])
                sync = json.loads(source["sync_position"]) if source["sync_position"] is not None else None
            except (ValidationError, json.JSONDecodeError):
                raise SourceReadError("invalid_config") from None
            position = 1 if config.page.kind == "number" else None
            seen = set()
            items = []
            issue_total = None
            while True:
                if pages:
                    source = await asyncio.to_thread(self._source, key)
                if self._stopping:
                    raise SourceReadError("interrupted", blocked=False)
                binding = self._binding(source)
                validate_binding(config, binding)
                payload = await self._reader.read(binding.grant.agent_id, source["grant_id"],
                    definition_hash=source["definition_hash"], grant_fingerprint=source["grant_fingerprint"],
                    page_position=position, sync_position=sync)
                pages += 1
                page = parse_page(config, binding, payload, page_position=position)
                count += page.raw_count
                if count > 5000 or (pages == 100 and page.next_page is not None):
                    raise SourceReadError("collection_limit")
                items.extend(page.items)
                position = page.next_page
                if binding.github_issues:
                    if issue_total is None:
                        issue_total = payload["totalCount"]
                    if (payload["totalCount"] != issue_total or count > issue_total
                            or (position is not None and count == issue_total)
                            or (position is None and len({item.item_key for item in items}) != issue_total)):
                        raise SourceReadError("invalid_boundary")
                if position is None:
                    break
                if position in seen:
                    raise SourceReadError("page_loop")
                seen.add(position)
            result = CollectionResult(tuple(items), page.next_sync, pages, count)
            return await asyncio.to_thread(self.commit_collection, key, source["version"], result)
        except SourceReadError as error:
            await asyncio.to_thread(self._fail, key, error, pages, count)
            return None
        except (sqlite3.Error, PersonalTaskStorageError):
            await asyncio.to_thread(self._fail, key, SourceReadError("storage", blocked=False), pages, count)
            raise

    def _fail(self, key: str, error: SourceReadError, pages: int, count: int) -> None:
        now = self._clock()
        with self._db._connection_scope(write=True) as db:
            source = db.execute("""SELECT s.*,c.source_version FROM awareness_collections c
                JOIN awareness_sources s ON s.id=c.source_id WHERE c.id=? AND c.state='running'""", (key,)).fetchone()
            if source is None:
                return
            stale = source["version"] != source["source_version"] or source["status"] not in ("active", "baselining")
            state = "stale" if stale else "interrupted" if error.code == "interrupted" else "failed"
            db.execute("""UPDATE awareness_collections SET state=?,finished=?,page_count=?,item_count=?,error_code=?
                WHERE id=?""", (state, stamp(now), pages, count, "stale" if stale else error.code, key))
            if state != "failed":
                return
            gap = error.code == "invalid_cursor"
            blocked = error.blocked or gap
            retry_at = None if blocked else stamp(now + timedelta(seconds=max(source["interval"], error.retry_after or 0)))
            db.execute("""UPDATE awareness_sources SET status=?,next_due=?,last_error=?,gap=max(gap,?),updated_at=?
                WHERE id=?""", ("blocked" if blocked else source["status"], retry_at, error.code,
                                int(gap), stamp(now), source["id"]))
            if source["last_error"] is None:
                logger.warning("来源采集失败 source_id=%s code=%s", source["id"], error.code)

    def commit_collection(self, collection_id: str, version: int, result: CollectionResult) -> int | None:
        now = self._clock()
        with self._db._connection_scope(write=True) as db:
            source = db.execute("""SELECT s.*,c.source_version FROM awareness_sources s JOIN awareness_collections c
                ON c.source_id=s.id WHERE c.id=? AND c.state='running'""", (collection_id,)).fetchone()
            if source is None:
                return None
            if (source["version"] != version or source["source_version"] != version
                    or source["status"] not in ("active", "baselining")):
                db.execute("""UPDATE awareness_collections SET state='stale',finished=?,page_count=?,
                    item_count=?,error_code='stale' WHERE id=?""",
                    (stamp(now), result.pages, result.count, collection_id))
                return None
            # 写锁内只复核当前本地授权，不调用远端工具。
            binding = self._binding(source)
            baseline = source["status"] == "baselining"
            added = 0
            for item in result.items:
                item_key = json.dumps(item.item_key, ensure_ascii=False)
                revision = json.dumps(item.revision, ensure_ascii=False)
                fields = json.dumps(item.fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                existing = db.execute("""SELECT selected_fields FROM awareness_events
                    WHERE source_id=? AND item_key=? AND revision=?""", (source["id"], item_key, revision)).fetchone()
                if existing:
                    if json.loads(existing[0]) != item.fields:
                        raise SourceReadError("revision_conflict")
                    continue
                previous = db.execute("""SELECT id FROM awareness_events WHERE source_id=? AND item_key=?
                    ORDER BY observed_at DESC,rowid DESC LIMIT 1""", (source["id"], item_key)).fetchone()
                db.execute("""INSERT INTO awareness_events(id,source_id,collection_id,item_key,revision,previous_event_id,
                    observed_at,occurred_at,selected_fields,status) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (uuid4().hex, source["id"], collection_id, item_key, revision, previous[0] if previous else None,
                     stamp(now), item.fields.get("occurred_at"), fields, "baseline" if baseline else "pending"))
                added += 1
            position = json.dumps(result.next_sync, ensure_ascii=False) if result.next_sync is not None else None
            interval = max(source["interval"], binding.grant.min_interval_seconds)
            db.execute("""UPDATE awareness_sources SET status='active',last_success=?,sync_position=?,gap=0,
                coverage_from=CASE WHEN status='baselining' OR gap=1 THEN ? ELSE coverage_from END,
                next_due=?,last_error=NULL,updated_at=? WHERE id=?""",
                (stamp(now), position, stamp(now), stamp(now + timedelta(seconds=interval)), stamp(now), source["id"]))
            db.execute("""UPDATE awareness_collections SET state='completed',finished=?,position_after=?,
                page_count=?,item_count=?,new_count=? WHERE id=?""",
                (stamp(now), position, result.pages, result.count, added, collection_id))
            return added
