"""按运行归属读取观察快照、追踪和计量。绝不调用有提交恢复副作用的读取接口。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from ..awareness.reports import ReportService
from ..runtime.adapters.run_repository import RunRepositoryAdapter
from ..runtime.application.ports import RunPersistenceError
from ..runtime.application.run_watch_service import RunWatchService
from ..runtime.domain.facts import AgentRun, RunErrorCode, RunOriginKind
from ..runtime.domain.scope import RunScopeKind
from ..runtime.domain.tool_recovery import ToolCallState, ToolEffectCertainty
from ..trace.models import SpanKind, TraceIssueKind, TraceSpanStatus
from ..trace.redaction import CREDENTIAL_PATTERNS
from ..trace.service import TraceService
from .access import ReadScope, read_db
from .corruption import Rechecks
from .inventory import PROGRAM, Installation, MaintenanceError, fingerprint, trusted_path
from .usage import UsageLedger
from .usage_context import UsageScope
from .usage_query import window

_LOG = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+\s+\[(WARNING|ERROR|CRITICAL)\] "
                  r"dotclaw[\w.]* session_id=\S+ run_id=(\S+) ")
_READ_ERRORS = (RunPersistenceError, OSError, ValueError, UnicodeError, KeyError, TypeError)


def _log_evidence(path: Path, run_id: str) -> list[str]:
    """只检查有明确运行关联的结构化行头，原文与堆栈不进入读模型。"""
    if not trusted_path(path).is_file():
        return ["log_unavailable"]
    result: set[str] = set()
    with path.open("rb") as log:
        if path.stat().st_size > 512 * 1024:
            log.seek(-512 * 1024, 2)
            log.readline()
            result.add("log_partial")
        for raw in log:
            match = _LOG.match(raw.decode("utf-8", errors="replace"))
            if match and match[2] == run_id:
                result.add("log_warning" if match[1] == "WARNING" else "log_error")
    return sorted(result)


def _state(run: AgentRun, committing: bool, executing: bool | None = None) -> str:
    if committing:
        return "committing"
    if run.state.is_ended():
        return run.state.outcome().value
    if run.state.is_waiting_approval():
        return "waiting_approval"
    if run.state.is_waiting_delegation():
        return "waiting_delegation"
    if executing is False:
        return "waiting_recovery"
    return "running" if executing else "active"


def _summary(run: AgentRun, committing: bool, executing: bool | None = None) -> dict:
    return {"run_id": run.run_id, "root_run_id": run.root_run_id, "started_at": run.started_at,
            "ended_at": None if committing else run.ended_at, "committing": committing,
            "purpose": UsageScope.from_run(run).purpose("chat"), "state": _state(run, committing, executing),
            "reason_code": run.error.code.value if run.error else None, "partial": False}


class Diagnostics:
    """每次访问都创建独立的可见性视图，首次鉴权后才读取运行的明细与追踪。"""

    def __init__(self, installation: Installation, reports: ReportService, runs: RunRepositoryAdapter,
                 watch: RunWatchService, trace: TraceService, usage: UsageLedger | None, log: Path,
                 rechecks: Rechecks) -> None:
        self.install = installation
        self.reports = reports
        self.runs = runs
        self.watch = watch
        self.trace = trace
        self.usage = usage
        self.log = log
        self.rechecks = rechecks

    def _scope(self, db: sqlite3.Connection) -> ReadScope:
        return ReadScope(db, self.install, self.reports, self.runs)

    def _require(self, run_id: str) -> AgentRun:
        with read_db(self.install.database) as db:
            scope = self._scope(db)
            run = scope.find(run_id)
            if run_id in scope.damaged:
                self.rechecks.suspect(run_id)
            if not run:
                raise LookupError
            return run

    def list_runs(self, *, start: datetime | None = None, end: datetime | None = None,
                  purpose: str | None = None, model: str | None = None, error_code: str | None = None,
                  cursor: str | None = None, limit: int = 30) -> dict:
        """仅枚举摘要，游标绑定所有筛选条件。单条读取失败保留其余可见结果。"""
        window("started_at", start, end)
        filters = [str(start), str(end), purpose, model, error_code]
        items = []
        with read_db(self.install.database) as db:
            scope = self._scope(db)
            for run in scope.list_runs():
                try:
                    started = datetime.fromisoformat(run.started_at)
                    if started.tzinfo is None:
                        raise ValueError
                except ValueError:
                    scope.partial = True
                    continue
                if (start and started < start) or (end and started >= end):
                    continue
                if model and run.policy.model_id != model:
                    continue
                directory = self.install.runtime / "runs" / run.run_id
                committing = bool(run.success_commit_intent or (directory / "success_commit.json").is_file()
                                  or (directory / "cancel_commit.json").is_file())
                summary = _summary(run, committing)
                if (purpose and summary["purpose"] != purpose) or (error_code and summary["reason_code"] != error_code):
                    continue
                items.append(summary)
            for key in scope.damaged:
                self.rechecks.suspect(key)
        items.sort(key=lambda item: (datetime.fromisoformat(item["started_at"]), item["run_id"]), reverse=True)

        def position(item: dict) -> str:
            return fingerprint([filters, item["started_at"], item["run_id"]])
        offset = 0
        if cursor:
            offset = next((i + 1 for i, row in enumerate(items) if position(row) == cursor), 0)
            if not offset:
                raise ValueError("运行游标已失效")
        page = items[offset:offset + limit]
        return {"items": page, "partial": scope.partial,
                "next_cursor": position(page[-1]) if page and offset + limit < len(items) else None}

    def usage_view(self, **filters) -> dict:
        """明细、分组、总计、覆盖率和页游标都基于同一份可见结果。"""
        if not self.usage:
            raise sqlite3.OperationalError("计量不可用")
        with read_db(self.install.database) as db:
            scope = self._scope(db)
            try:
                result = self.usage.query(**filters, timezone=self.install.timezone, visible=scope.metering)
            except sqlite3.Error:
                self.rechecks.database("usage")
                raise
            result["partial"] |= scope.partial
            return result

    def _related(self, run: AgentRun) -> tuple[list[str], dict | None]:
        with read_db(self.install.database) as db:
            scope = self._scope(db)
            if not scope.find(run.run_id):
                raise LookupError
            root = scope.find(run.root_run_id or run.run_id)
            target = None
            if root and root.scope.kind == RunScopeKind.SESSION:
                target = {"kind": "session", "id": root.scope.owner_id}
            elif root and root.scope.kind == RunScopeKind.BACKGROUND:
                target = {"kind": "execution", "id": root.scope.context_id}
            elif root and root.origin.kind == RunOriginKind.ASSISTANT_FOLLOWUP:
                target = {"kind": "check", "id": root.origin.reference_id}
            links = [item.run_id for item in scope.list_runs()
                     if item.parent_run_id == run.run_id or run.parent_run_id == item.run_id]
        return sorted(links), target

    def _attempts(self, run_id: str) -> list[dict]:
        with read_db(self.install.database) as db:
            scope = self._scope(db)
            return self.usage.attempts(run_id=run_id, visible=scope.metering)

    async def detail(self, run_id: str) -> dict:
        """观察两端的代次与游标，文件还在追加时标注不完整，不据此重试或更改运行。"""
        run = await asyncio.to_thread(self._require, run_id)
        result = {**_summary(run, bool(run.success_commit_intent)), "steps": [], "issues": [],
                  "attempts": [], "related_runs": [], "legacy": []}
        try:
            observation = await self.watch.snapshot_run(run_id)
            result.update(_summary(observation.run, observation.committing, observation.executing))
            if observation.cancellation and not observation.terminal and not observation.committing:
                result["state"] = "cancelling"
            ledger = await self.runs.load_tool_ledger(run.scope, run_id)
            if ledger and any(call.state == ToolCallState.UNCERTAIN or
                              (call.result and call.result.effect_certainty == ToolEffectCertainty.UNKNOWN)
                              for call in ledger.calls):
                result["issues"].append("tool_effect_unknown")
            trace = await self.trace.get_trace(run_id)
            for ordinal, span in enumerate(trace.spans, 1):
                elapsed = None
                if span.ended_at:
                    delta = datetime.fromisoformat(span.ended_at) - datetime.fromisoformat(span.started_at)
                    elapsed = max(0, round(delta.total_seconds() * 1000))
                result["steps"].append({"sequence": ordinal, "kind": span.kind.value, "state": span.status.value,
                                        "duration_ms": elapsed, "evidence": "trace"})
            result["issues"].extend(sorted({issue.kind.value for issue in trace.issues}))
            result["partial"] = trace.source.is_partial or bool(trace.issues)
            if self.usage:
                historical = self.usage.legacy_usage(observation.run, observation.events)
                result["legacy"] = historical["legacy"]
                result["partial"] |= historical["partial"]
            after = await self.watch.snapshot_run(run_id)
            if (observation.generation, observation.cursor, observation.committing) != (
                after.generation, after.cursor, after.committing
            ):
                result["partial"] = True
                result["issues"].append("observation_changed")
        except _READ_ERRORS:
            self.rechecks.suspect(run_id)
            result["partial"] = True
            result["issues"].append("snapshot_unreadable")
            if not result["steps"]:
                result["state"] = "unknown"
        try:
            result["log_evidence"] = await asyncio.to_thread(_log_evidence, self.log, run_id)
            result["partial"] |= any(code in ("log_partial", "log_unavailable") for code in result["log_evidence"])
        except (OSError, MaintenanceError):
            result.update(log_evidence=["log_unavailable"], partial=True)
        if not self.usage:
            result["issues"].append("usage_unavailable")
            result["partial"] = True
        else:
            try:
                result["attempts"] = await asyncio.to_thread(self._attempts, run_id)
            except sqlite3.Error:
                self.rechecks.database("usage")
                result["issues"].append("usage_unavailable")
                result["partial"] = True
        result["related_runs"], result["target"] = await asyncio.to_thread(self._related, run)
        latest = await asyncio.to_thread(self._require, run_id)
        if latest.scope != run.scope:
            raise LookupError
        return result


def diagnostic(detail: dict) -> bytes:
    """重新组装固定字段，不复制原对象。预览与保存共用完全确定的字节表示。"""
    states = {"committing", "completed", "cancelled", "abandoned", "failed", "waiting_approval",
              "waiting_delegation", "waiting_recovery", "cancelling", "active", "running", "unknown"}
    reasons = {code.value for code in RunErrorCode}
    issues = {code.value for code in TraceIssueKind} | {
        "tool_effect_unknown", "observation_changed", "snapshot_unreadable", "usage_unavailable",
    }
    result = {"format": 1, "program": PROGRAM, "run": 1, "partial": bool(detail["partial"]),
              "state": detail["state"] if detail["state"] in states else "unknown",
              "reason_code": detail["reason_code"] if detail["reason_code"] in reasons else None,
              "issues": [code for code in detail["issues"] if code in issues], "steps": [], "attempts": []}
    for index, step in enumerate(detail["steps"], 1):
        if step["kind"] in SpanKind and step["state"] in TraceSpanStatus:
            elapsed = step.get("duration_ms")
            result["steps"].append({"number": index, "kind": step["kind"], "state": step["state"],
                                    "duration_ms": elapsed if type(elapsed) is int and elapsed >= 0 else None})
    for index, attempt in enumerate(detail["attempts"], 1):
        counts = {k: v if type(v) is int and v >= 0 else None for k in (
            "input_tokens", "output_tokens", "cached_input_tokens") if (v := attempt.get(k)) is not None}
        status = attempt.get("http_status")
        result["attempts"].append({"number": index, **counts, "missing": bool(attempt.get("missing_reason")),
                                   "http_status": status if type(status) is int and 100 <= status <= 599 else None})
    serialized = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if any(pattern.search(serialized) for pattern in CREDENTIAL_PATTERNS):
        raise MaintenanceError("unsafe_diagnostic")
    return serialized.encode("utf-8")
