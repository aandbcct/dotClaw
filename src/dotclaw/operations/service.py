"""宿主内独立巡检和维护查询。查询不写故障，退出前等待最后一次巡检释放数据库。"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from typing import Callable
from uuid import uuid4

from ..awareness.reports import ReportService
from ..config.settings import Config
from ..connectors.manager import BindingHealth, ConnectorManager
from ..mcp.client import McpClientState
from ..mcp.provider import MCPToolProvider
from ..runtime.adapters.run_repository import RunRepositoryAdapter
from ..runtime.application.run_watch_service import RunWatchService
from ..trace.service import TraceService
from ..shared_memory.hub import HubClient
from ..shared_memory.port import SharedMemoryPort
from .access import ReadScope, read_db
from .alerts import Component, Evidence, incident_detail, reconcile, stamp
from .backup import USAGE_MARKER, last_verified, usage_expected, write_record
from .corruption import Rechecks
from .diagnostics import Diagnostics
from .health import Health, MODEL_WINDOW, POLL_SECONDS, Report, models, periodic, sources
from .inventory import EXTERNAL, PRICES, Installation, MaintenanceError
from .signals import Signals
from .usage import UsageLedger, mark_usage_missing

logger = logging.getLogger(__name__)


def dependency_health(provider: MCPToolProvider | None, connectors: ConnectorManager,
                      memory: SharedMemoryPort | None) -> dict[str, Health]:
    """依赖仅看现有连接证据，不泄露服务名称、地址和错误正文。"""
    memory_state = Health.DISABLED if memory is None else Health.UNKNOWN
    if isinstance(memory, HubClient):
        memory_state = {True: Health.OK, False: Health.ABNORMAL, None: Health.UNKNOWN}[memory.connected]
    connector_state = Health.OK if connectors.clients else Health.DISABLED
    if connectors.errors or any(client.transport_interrupted for client in tuple(connectors.clients.values())):
        connector_state = Health.ABNORMAL
    states = {item[0] for item in provider.get_server_states().values()} if provider else set()
    if states & {McpClientState.CRASHED, McpClientState.FAILED}:
        mcp_state = Health.ABNORMAL
    elif states == {McpClientState.CONNECTED}:
        mcp_state = Health.OK
    else:
        mcp_state = Health.UNKNOWN if states else Health.DISABLED
    return {"memory": memory_state, "mcp": mcp_state, "connectors": connector_state}


def open_usage(install: Installation) -> UsageLedger | None:
    """记录已启用状态。应有库丢失时保留缺口且不创建空账本替代。"""
    try:
        if not install.usage.is_file() and usage_expected(install):
            logger.error("计量库缺失，请检查本机备份")
            mark_usage_missing(install.database)
            return None
        ledger = UsageLedger(install.database, install.root / PRICES)
        marker = install.state / USAGE_MARKER
        if ledger.enabled_at and not marker.is_file():
            write_record(marker, {"enabled_at": ledger.enabled_at})
        return ledger
    except (OSError, sqlite3.Error, MaintenanceError):
        logger.error("计量登记不可用")
        return None


class Operations:
    """宿主为每一安装注入同一个运行仓储、业务可见性和计量旁库。"""

    def __init__(self, install: Installation, config: Config, reports: ReportService,
                 repository: RunRepositoryAdapter, watch: RunWatchService, trace: TraceService,
                 signals: Signals, usage: UsageLedger | None, executing: Callable[[str], bool],
                 binding: Callable[[str, str], BindingHealth],
                 dependencies: Callable[[], dict[str, Health]]) -> None:
        self.install = install
        self.config = config
        self.reports = reports
        self.repository = repository
        self.signals = signals
        self.usage = usage
        self.binding = binding
        self.dependencies = dependencies
        self.generation = uuid4().hex
        self.rechecks = Rechecks(install, repository, executing)
        self.diagnostics = Diagnostics(install, reports, repository, watch, trace, usage,
                                       install.root / config.debug.log_file, self.rechecks)
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._last_poll: datetime | None = None
        self._driver_down = False
        self._resumed_at: datetime | None = None
        self._unwritten = False
        self._storage_warnings: dict[str, str] = {}

    def start(self) -> None:
        """宿主就绪后开始独立轮询，不借用可能停摆的提醒定时器。"""
        self._task = asyncio.create_task(self._run(), name="operations-patrol")

    async def stop(self) -> None:
        self._stopping.set()
        if self._task:
            await self._task
            self._task = None

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                await asyncio.to_thread(self.poll, self.signals.clock())
            except (OSError, sqlite3.Error, ValueError, KeyError, MaintenanceError):
                logger.error("运行维护巡检失败，等待下次复查")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=POLL_SECONDS)
            except TimeoutError:
                continue

    def backup_status(self) -> dict:
        result = {"categories": [*self.install.mutable, *self.install.reference, "settings"],
                  "omissions": list(EXTERNAL), "last_verified_backup": None, "partial": False}
        try:
            result["last_verified_backup"] = last_verified(self.install)
        except (OSError, KeyError, MaintenanceError):
            result["partial"] = True
        return result

    def incident(self, notification_id: int) -> dict:
        with read_db(self.install.database) as db:
            item = incident_detail(db, notification_id, self.reports.visible)
            if not item:
                raise LookupError
            return item

    def _read_business(self, report: Report, now: datetime, *, patrol: bool) -> None:
        with read_db(self.install.database) as db:
            if patrol:
                self.rechecks.reload(db)
            else:
                # 先按当前权限读告警，后续某个业务投影不可用时仍可查看已确认的损坏。
                for row in db.execute("""SELECT notification_id FROM operation_incidents
                    WHERE state='active' ORDER BY opened_at DESC,id DESC"""):
                    detail = incident_detail(db, row[0], self.reports.visible)
                    report.active_incidents.append({"notification_id": row[0], **detail})
            scan = db.execute("SELECT last_scan_at FROM reminder_scan_state WHERE id=1").fetchone()
            down = periodic(report, self.signals, now, datetime.fromisoformat(scan[0]) if scan else None,
                            scheduler=self.config.scheduler.enabled, background=self.config.background.enabled)
            resumed = now if self._driver_down and not down else self._resumed_at
            sources(report, db, now, scheduler=self.config.scheduler.enabled, driver_down=down,
                    visible=self.reports.visible, binding=self.binding, enabled_at=self.signals.enabled_at,
                    resumed_at=resumed)
            if patrol:
                self._resumed_at, self._driver_down = resumed, down
            scope = ReadScope(db, self.install, self.reports, self.repository)
            failed = scope.failed_deliveries()
            report.add("delivery", Health.ABNORMAL if failed else Health.OK,
                       "delivery_failed" if failed else "no_failures",
                       "系统投递曾失败，站内通知仍可查看" if failed else "未记录系统投递失败", failed=failed)
            pending, batches, indexing, preparation = scope.history_queue()
            report.add("history_queue", Health.ABNORMAL if batches or indexing else Health.OK,
                       "prepare_failed" if preparation else "backlog",
                       "整理准备失败，请检查原批次" if preparation else "历史整理与索引",
                       pending=pending, failed=batches, index_failed_count=indexing)
            if self.rechecks.schema_suspect:
                report.add("business", Health.UNKNOWN, "schema_unverified", "个人事务库结构待复查", at=now)
                report.partial = True
            else:
                report.add("business", Health.OK, "readable", "个人事务库可读", at=now)
            try:
                if self.usage is None:
                    raise sqlite3.OperationalError
                calls = self.usage.logical_calls(now - MODEL_WINDOW, visible=scope.metering)
                gaps = self.usage.gaps()
                models(report, calls, gaps, now)
                report.add("usage", Health.ABNORMAL if gaps else Health.OK,
                           "usage_gap" if gaps else "recording", "用量记录不全" if gaps else "计量可用")
                report.partial |= bool(gaps) or scope.partial
                if patrol:
                    for key in scope.damaged:
                        self.rechecks.suspect(key)
            except sqlite3.Error:
                report.partial = True
                report.add("usage", Health.UNKNOWN, "usage_unavailable", "计量不可用，金额未知")
                if patrol:
                    self.rechecks.database("usage")

    def _snapshot(self, now: datetime, *, patrol: bool) -> Report:
        report = Report()
        report.add("service", Health.OK, "online", "宿主可响应", at=now)
        try:
            self._read_business(report, now, patrol=patrol)
        except (sqlite3.Error, OSError, ValueError, MaintenanceError):
            report.partial = True
            report.add("business", Health.UNKNOWN, "storage_unavailable", "业务数据暂时不可读")
            if patrol:
                self.rechecks.database("business")
        return report

    def health(self) -> dict:
        """重新读取当前证据，不依赖上次巡检的缓存，也不触发任何业务补偿。"""
        now = self.signals.clock()
        report = self._snapshot(now, patrol=False)
        elapsed = now - (self._last_poll or self.signals.enabled_at)
        if elapsed > timedelta(seconds=45):
            report.add("patrol", Health.ABNORMAL, "patrol_stalled", "检查已中断", success=self._last_poll)
        elif not self._last_poll:
            report.add("patrol", Health.UNKNOWN, "pending", "等待首次巡检")
        if self._unwritten:
            report.add("notification", Health.ABNORMAL, "unwritten", "通知未写入")
            report.partial = True
        for reason in set(self._storage_warnings.values()):
            report.add("storage", Health.ABNORMAL, reason, "复查确认数据损坏，请先保全原始数据")
        try:
            if self.install.runtime.is_dir():
                next(self.install.runtime.iterdir(), None)
                report.add("runtime", Health.OK, "readable", "运行目录可读", at=now)
            else:
                report.add("runtime", Health.UNKNOWN, "no_runtime", "尚无运行目录")
            free = shutil.disk_usage(self.install.database.parent).free
            report.add("disk", Health.OK if free else Health.ABNORMAL, "free_space", "事务库所在卷剩余空间",
                       free_bytes=free)
        except OSError:
            report.add("runtime", Health.UNKNOWN, "storage_unavailable", "无法核对运行目录或剩余空间")
            report.partial = True
        for key, value in self.dependencies().items():
            report.add(key, value, value.value, {"memory": "共享记忆", "mcp": "外部工具", "connectors": "连接器"}[key])
        backup = self.backup_status()
        report.partial |= backup["partial"]
        ordering = {Health.ABNORMAL: 0, Health.UNKNOWN: 1, Health.OK: 2, Health.DISABLED: 3}
        return {"observed_at": stamp(now), "generation": self.generation,
                "timezone": self.install.timezone, "partial": report.partial,
                "last_verified_backup": backup["last_verified_backup"], "active_incidents": report.active_incidents,
                "checks": sorted(report.checks, key=lambda item: ordering[item["state"]])}

    def poll(self, now: datetime) -> None:
        """同一巡检循环串行调用，数据库不可写时保留本机提示，下轮按当前证据重验。"""
        report = self._snapshot(now, patrol=True)
        report.observations.extend(self.rechecks.poll(now))
        try:
            with closing(sqlite3.connect(self.install.database.as_uri() + "?mode=rw",
                                         uri=True, timeout=0.25, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                reconcile(db, report.observations, now, self.generation, before_apply=self.rechecks.confirm_business)
            self._unwritten = False
        except sqlite3.Error as error:
            if getattr(error, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                self.rechecks.defer_business(report.observations)
            self._unwritten = True
            logger.error("维护通知未写入，下轮按当前证据复核")
        for item in report.observations:
            if item.component != Component.STORAGE:
                continue
            if item.result == Evidence.FAILURE:
                self._storage_warnings[item.identity] = item.reason
            elif item.result == Evidence.SUCCESS:
                self._storage_warnings.pop(item.identity, None)
        self._last_poll = now
