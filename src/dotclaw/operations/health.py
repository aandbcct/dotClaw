"""健康判断只消费已有证据，不发起探测、重试、审批或外部请求。"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Callable

from ..connectors.manager import BindingHealth
from ..personal_tasks.notification_access import Visibility
from .alerts import Component, Evidence, Observation, source_key, stamp
from .signals import Phase, Signals

POLL_SECONDS = 15
DELAY_SECONDS = 30
ALERT_SECONDS = 330
MODEL_WINDOW = timedelta(minutes=30)


class Health(StrEnum):
    OK = "ok"
    ABNORMAL = "abnormal"
    DISABLED = "disabled"
    UNKNOWN = "unknown"


@dataclass
class Report:
    """公开检查结果与监测专用证据分离。维护页面只取得前者。"""

    checks: list[dict] = field(default_factory=list)
    active_incidents: list[dict] = field(default_factory=list)
    observations: list[Observation] = field(default_factory=list)
    partial: bool = False

    def add(self, name: str, state: Health, reason: str, impact: str, *,
            success: datetime | None = None, at: datetime | None = None,
            since: datetime | None = None, **fields: str | int | list[str] | None) -> None:
        self.checks.append({"component": name, "state": state, "reason_code": reason, "impact": impact,
                            "last_success_at": stamp(success) if success else None,
                            "evidence_at": stamp(at) if at else None,
                            "since": stamp(since) if since else None, **fields})


_PHASES = {
    Phase.COLLECTOR: "来源采集唤醒",
    Phase.REMINDERS: "提醒扫描",
    Phase.BACKGROUND: "后台执行推进",
    Phase.FOLLOWUP: "跟进检查唤醒",
    Phase.ASSISTANT: "助理接入补偿",
    Phase.HISTORY: "历史整理",
}
_SERIAL = (Phase.COLLECTOR, Phase.REMINDERS, Phase.BACKGROUND, Phase.FOLLOWUP)


def periodic(report: Report, signals: Signals, now: datetime, scan: datetime | None, *,
             scheduler: bool, background: bool) -> bool:
    """区分独立失败和前序失败造成的未执行。返回采集唤醒是否停滞。"""
    delayed: list[Phase] = []
    independent: set[Phase] = set()
    results: dict[Phase, Observation] = {}
    for phase, pulse in signals.pulses.items():
        serial = phase in _SERIAL
        component = Component.SCHEDULER if serial else Component(phase.value)
        name = _PHASES[phase]
        if serial and (not scheduler or (phase == Phase.BACKGROUND and not background)):
            report.add(phase, Health.DISABLED, "disabled", name + "已关闭")
            results[phase] = Observation(component, phase, Evidence.STOP, now, "disabled")
            continue
        success = scan if phase == Phase.REMINDERS else pulse.success
        start = max(signals.enabled_at, success) if success else signals.enabled_at
        overdue = (now - start).total_seconds() > DELAY_SECONDS
        failed = pulse.failure and (not success or pulse.failure > success)
        at = max((date for date in (success, pulse.started, pulse.failure, pulse.skipped) if date), default=None)
        if failed:
            independent.add(phase)
        if overdue or failed:
            # 两轮巡检间可能先成功、再失败。先结清上次故障，新失败独立计时。
            if success and success >= signals.enabled_at:
                report.observations.append(Observation(component, phase, Evidence.SUCCESS, success, "resumed"))
            reason = "stage_failed" if failed else "delayed"
            report.add(phase, Health.ABNORMAL, reason, name + ("失败" if failed else "延迟"),
                       success=success, at=at, since=start)
            if serial and overdue:
                delayed.append(phase)
            results[phase] = Observation(component, phase, Evidence.FAILURE, now, reason, start, ALERT_SECONDS)
        elif success and success >= signals.enabled_at:
            report.add(phase, Health.OK, "recent_success", name + "正常", success=success, at=at)
            results[phase] = Observation(component, phase, Evidence.SUCCESS, success, "resumed")
        else:
            report.add(phase, Health.UNKNOWN, "no_evidence", name + "等待首次成功", success=success, at=at)
            results[phase] = Observation(component, phase, Evidence.UNKNOWN, now, "no_evidence")
    if delayed:
        first = delayed[0]
        for phase in delayed:
            if phase == first or phase in independent:
                results[phase].details["affected"] = [p.value for p in delayed if p == phase or (
                    phase == first and p not in independent)]
            else:
                results[phase] = Observation(Component.SCHEDULER, phase, Evidence.UNKNOWN, now, "upstream_delay")
    report.observations.extend(results.values())
    cycle = signals.followup_cycle
    if scheduler and cycle.started:
        if cycle.failure and (not cycle.success or cycle.failure > cycle.success):
            report.add("followup_cycle", Health.ABNORMAL, "cycle_failed", "上次跟进检查失败",
                       success=cycle.success, at=cycle.failure)
        elif cycle.success:
            report.add("followup_cycle", Health.OK, "cycle_completed", "最近一次跟进检查已完成",
                       success=cycle.success, at=cycle.success)
        else:
            report.add("followup_cycle", Health.UNKNOWN, "cycle_running", "等待跟进检查完成", at=cycle.started)
    decision = signals.followup_decision
    if scheduler and decision.failure and (not decision.success or decision.failure > decision.success):
        report.add("followup_decision", Health.ABNORMAL, "decision_failed", "最近一次跟进判断或提交失败",
                   success=decision.success, at=decision.failure)
    elif scheduler and decision.success:
        report.add("followup_decision", Health.OK, "decision_completed", "最近一次跟进判断已提交",
                   success=decision.success, at=decision.success)
    return Phase.COLLECTOR in delayed


def models(report: Report, calls: list[dict], gaps: list[dict], now: datetime) -> None:
    """每个逻辑请求仅占一个位置。不同冻结路由的成功不能相互抵消。"""
    grouped: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
    for row in calls:
        if now - MODEL_WINDOW <= datetime.fromisoformat(row["finished_at"]) <= now:
            grouped[row["purpose"], row["route_scope"]][row["call_id"]] = row
    cutoff = max((datetime.fromisoformat(gap["ended_at"]) if gap["ended_at"] else now for gap in gaps),
                 default=now - MODEL_WINDOW)
    if not grouped:
        report.add("model", Health.UNKNOWN, "idle", "近 30 分钟没有可核实的模型请求")
    for (purpose, route), group in grouped.items():
        key = purpose + "/" + route
        failures: list[datetime] = []
        success = None
        disabled = None
        degraded = False
        for row in sorted(group.values(), key=lambda item: (item["finished_at"], item["call_id"])):
            at = datetime.fromisoformat(row["finished_at"])
            if at < cutoff:
                continue
            outcome = row["outcome"]
            if outcome in ("available", "degraded"):
                success, degraded = at, outcome == "degraded"
                failures.clear()
            elif outcome == "error" and row.get("reason_code") == "model_disabled":
                disabled = at
                failures.clear()
            elif outcome == "unavailable":
                failures.append(at)
            elif outcome == "unknown":
                failures.clear()
        # 停用是旧故障的终点。重新启用后的成功和失败都只属于此后的同一路由。
        if disabled:
            report.observations.append(Observation(Component.MODEL, key, Evidence.STOP, disabled, "model_disabled"))
            if success and success <= disabled:
                success = None
        if success:
            report.observations.append(Observation(Component.MODEL, key, Evidence.SUCCESS, success, "available"))
        if failures:
            if len(failures) >= 3 and failures[-1] - failures[0] >= timedelta(minutes=5):
                report.observations.append(Observation(Component.MODEL, key, Evidence.FAILURE,
                                                       failures[-1], "route_unavailable", failures[0]))
            report.add("model", Health.ABNORMAL, "request_failed", "近期模型请求未成功", success=success,
                       at=failures[-1], since=failures[0], purpose=purpose)
        elif success:
            report.add("model", Health.OK, "degraded" if degraded else "available",
                       "备用模型已完成请求" if degraded else "模型可用", success=success, at=success, purpose=purpose)
        elif disabled:
            report.add("model", Health.DISABLED, "model_disabled", "该模型路由已停用", at=disabled, purpose=purpose)
        else:
            report.add("model", Health.UNKNOWN, "no_evidence", "没有可用性结论")


def sources(report: Report, db: sqlite3.Connection, now: datetime, *, scheduler: bool, driver_down: bool,
            visible: Visibility, binding: Callable[[str, str], BindingHealth], enabled_at: datetime,
            resumed_at: datetime | None) -> None:
    """内容可见性和技术失联各自判定。禁用、撤权和重绑从不复用旧内容授权。"""
    rows = db.execute("""SELECT s.*, EXISTS(
        SELECT 1 FROM attention_sources x JOIN attentions a ON a.id=x.attention_id
        WHERE x.source_id=s.id AND a.owner='personal' AND a.status='active') important
        FROM awareness_sources s WHERE s.owner='personal'""")
    by_key: dict[str, list[Observation]] = defaultdict(list)
    anonymous = False
    for row in rows:
        grant = row["grant_id"]
        connection = binding(row["id"], grant)
        key = source_key(row)
        allowed = visible(db, row["id"])
        lost = connection == BindingHealth.INTERRUPTED
        stopped = (not scheduler or row["status"] == "stopped" or connection == BindingHealth.DISABLED
                   or row["last_error"] in ("permission_denied", "binding_changed", "grant_mismatch"))
        if stopped or not row["important"]:
            by_key[key].append(Observation(Component.SOURCE, key, Evidence.STOP, now, "dependency_removed"))
        if stopped:
            if allowed:
                report.add("source", Health.DISABLED, "disabled", "来源已停止或采集已关闭")
            continue
        if not allowed and not lost:
            if row["important"]:
                by_key[key].append(Observation(Component.SOURCE, key, Evidence.UNKNOWN, now, "unknown_grant"))
            continue
        success = datetime.fromisoformat(row["last_success"]) if row["last_success"] else None
        due = datetime.fromisoformat(row["next_due"]) if row["next_due"] else None
        error = row["last_error"]
        failure = lost or bool(error) or row["status"] == "blocked"
        late = due is not None and now >= due
        if allowed:
            report.add("source", Health.ABNORMAL if failure or late else Health.OK if success else Health.UNKNOWN,
                       "collection_failed" if failure else "overdue" if late else "collected" if success else "pending",
                       "采集未完成" if failure or late else "来源采集", success=success, at=success,
                       interval=row["interval"], next_due=row["next_due"], coverage_from=row["coverage_from"],
                       gap=int(row["gap"]), target="sources")
        elif lost and row["important"] and not anonymous:
            report.add("source", Health.ABNORMAL, "connection_interrupted", "一项持续关注的采集连接中断")
            anonymous = True
        if not row["important"]:
            continue
        info = {"source_id": row["id"], "last_success_at": row["last_success"],
                "coverage_from": row["coverage_from"], "gap": bool(row["gap"])}
        if failure or (late and not driver_down):
            if failure:
                since = datetime.fromisoformat(row["updated_at"]) if error and row["updated_at"] else now
            else:
                since = max(due, resumed_at or enabled_at)
            item = Observation(Component.SOURCE, key, Evidence.FAILURE, now,
                               "connection_interrupted" if lost else "collection_failed",
                               max(enabled_at, since, success or enabled_at),
                               max(300, 2 * row["interval"]), info)
        elif success and not late:
            item = Observation(Component.SOURCE, key, Evidence.SUCCESS, success, "collected", details=info)
        else:
            item = Observation(Component.SOURCE, key, Evidence.UNKNOWN, now, "pending")
        by_key[key].append(item)
    # 只在来源完整枚举后判断绑定是否已消失；查询失败不得被当成撤销。
    for (previous,) in db.execute("""SELECT object_key FROM operation_incidents
                                    WHERE component='source' AND state IN ('candidate','active')"""):
        if previous not in by_key:
            report.observations.append(Observation(Component.SOURCE, previous, Evidence.STOP, now, "binding_removed"))
    for key, items in by_key.items():
        # 同一连接可能分批恢复。只用原来源的采集进度核销其失败，不能串用覆盖区间。
        unknown = any(item.result == Evidence.UNKNOWN for item in items)
        live = {item.details["source_id"]: item.details for item in items if item.details}
        if live and not unknown:
            at = max((datetime.fromisoformat(v["last_success_at"]) for v in live.values()
                      if v["last_success_at"]), default=enabled_at)
            report.observations.append(Observation(Component.SOURCE, key, Evidence.SUCCESS, at,
                                                   "collected", details={"sources": live}))
        failures = [item for item in items if item.result == Evidence.FAILURE]
        if failures:
            first = min(failures, key=lambda item: item.since)
            first.details["failed_at"] = {item.details["source_id"]: stamp(now) for item in failures}
            report.observations.append(first)
        elif unknown:
            report.observations.append(next(item for item in items if item.result == Evidence.UNKNOWN))
        elif not live:
            report.observations.append(items[0])
