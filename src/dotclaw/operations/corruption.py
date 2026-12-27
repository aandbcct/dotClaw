"""巡检核对库结构变动，重查已有读取者报告的疑点，不在网页请求中扫描整个运行目录。"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Callable

from ..personal_tasks.repository import PersonalTaskStorageError
from ..runtime.adapters.run_repository import RunRepositoryAdapter
from ..runtime.application.ports import RunPersistenceError
from .access import read_db, safe_id
from .alerts import Component, Evidence, Observation
from .integrity import validate_business, validate_usage
from .inventory import Installation, MaintenanceError, digest, group, trusted_path


class Rechecks:
    """两次独立巡检看到静止且一致的结构错误后，才允许写故障。"""

    def __init__(self, install: Installation, repository: RunRepositoryAdapter,
                 executing: Callable[[str], bool]) -> None:
        self.install = install
        self.repository = repository
        self.executing = executing
        self._pending: SimpleQueue[str] = SimpleQueue()
        self._previous: dict[str, tuple | None] = {}
        self._reported: dict[str, str] = {}
        self._revision: tuple[int, int, int] | None = None
        self._checked_business: tuple | None = None
        self.schema_suspect = False

    def suspect(self, run_id: str) -> None:
        if safe_id(run_id):
            self._pending.put("run/" + run_id)

    def database(self, name: str) -> None:
        self._pending.put(name)

    def defer_business(self, observations: list[Observation]) -> None:
        """业务库变动或被占用时只撤销该库本轮判定，其他告警照常处理。"""
        if self._checked_business is None:
            return
        self._previous["business"] = None
        self._revision = None
        self.schema_suspect = True
        observations[:] = [item for item in observations
                           if not (item.component == Component.STORAGE and item.key == "business")]

    def confirm_business(self, observations: list[Observation]) -> None:
        """通知事务取到写锁后、第一笔写入前，复核即将开单或解除的原库版本。"""
        if not any(item.component == Component.STORAGE and item.key == "business" for item in observations):
            return
        try:
            current = self._version("business")[1]
        except (OSError, MaintenanceError):
            current = None
        if current != self._checked_business:
            self.defer_business(observations)

    def _read(self, key: str, path: Path) -> str | None:
        if key in ("business", "usage"):
            try:
                with read_db(path) as db:
                    if key == "business":
                        validate_business(db)
                    else:
                        validate_usage(db, self.install.database)
            except (MaintenanceError, PersonalTaskStorageError, sqlite3.IntegrityError):
                return "database_corrupt"
            except sqlite3.Error as error:
                if getattr(error, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                    return "database_corrupt"
                raise
            return None
        run_id = key[4:]
        stage = "summary_corrupt"
        try:
            run = self.repository._find_run_sync(run_id)
            if not run or run.run_id != run_id:
                return stage
            if run.success_commit_intent:
                raise BlockingIOError
            stage = "events_corrupt"
            events = self.repository._load_events_sync(run.scope, run_id)
            # 仓储允许尚无事件的新运行。曾报损坏的事件文件必须实际可读，不能靠删文件解除。
            if self._reported.get(key) == stage and not events:
                raise BlockingIOError
        except (ValueError, KeyError, TypeError, RunPersistenceError) as error:
            if isinstance(error.__cause__, OSError):
                raise BlockingIOError from error
            return stage
        return None

    def _version(self, key: str) -> tuple[Path, tuple]:
        if key.startswith("run/"):
            run_id = key[4:]
            if not safe_id(run_id) or self.executing(run_id):
                raise BlockingIOError
            root = self.install.runtime / "runs" / run_id
            if any((root / name).exists() for name in ("success_commit.json", "cancel_commit.json")):
                raise BlockingIOError
            primary = root / "run.json"
            paths = (primary, root / "events.jsonl")
        else:
            primary = self.install.mutable[key]
            _, wal, shm, journal = group(primary)
            # 只读打开 WAL 库也会留下空日志和共享索引。仅业务库可在原通知事务中
            # 再确认无在途写入。非空 WAL、热日志及孤立共享索引始终不提供静止证据。
            if (journal.exists() or (wal.exists() and (key != "business" or trusted_path(wal).stat().st_size))
                    or (shm.exists() and not wal.exists())):
                raise BlockingIOError
            paths = (primary,)
        if not primary.is_file():
            raise FileNotFoundError
        return primary, tuple((p.stat().st_mtime_ns, digest(p)) for p in paths if trusted_path(p).is_file())

    def reload(self, db: sqlite3.Connection) -> None:
        """首次巡检或结构变化时核对必需投影。疑点仍须经过两次静止复查。"""
        revision = (self.install.database.stat().st_ino, db.execute("PRAGMA schema_version").fetchone()[0],
                    db.execute("PRAGMA user_version").fetchone()[0])
        if revision != self._revision:
            try:
                validate_business(db, check_contents=False)
            except (MaintenanceError, PersonalTaskStorageError, sqlite3.IntegrityError):
                self.schema_suspect = True
                self._previous.setdefault("business", None)
            else:
                self.schema_suspect = False
            self._revision = revision
        for row in db.execute("""SELECT json_extract(evidence_json,'$.object'),reason_code FROM operation_incidents
            WHERE component='storage' AND state='active'"""):
            if isinstance(row[0], str) and (row[0] in ("business", "usage") or row[0].startswith("run/")):
                self._previous.setdefault(row[0], None)
                self._reported[row[0]] = row[1]

    def poll(self, now: datetime) -> list[Observation]:
        self._checked_business = None
        while True:
            try:
                self._previous.setdefault(self._pending.get_nowait(), None)
            except Empty:
                break
        observations = []
        for key, previous in list(self._previous.items()):
            try:
                path, version = self._version(key)
                error = self._read(key, path)
                if version != self._version(key)[1]:
                    raise BlockingIOError
            except (OSError, sqlite3.Error, MaintenanceError):
                self._previous[key] = None
                continue
            if key == "business":
                self._checked_business = version
            if not error:
                if key == "business":
                    self.schema_suspect = False
                if key in self._reported:
                    observations.append(Observation(Component.STORAGE, key, Evidence.SUCCESS, now, "verified"))
                    del self._reported[key]
                del self._previous[key]
            else:
                if previous == (version, error):
                    observations.append(Observation(Component.STORAGE, key, Evidence.FAILURE, now, error,
                                                    details={"object": key}))
                    self._reported.setdefault(key, error)
                self._previous[key] = (version, error)
        return observations
