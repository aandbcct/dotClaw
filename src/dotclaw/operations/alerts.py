"""持续故障的站内生命周期。更新故障和原通知共用同一事务，不参与系统投递。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from ..personal_tasks.notification_access import Visibility
from .inventory import fingerprint


class Component(StrEnum):
    """有持续告警语义的观察对象。"""

    SCHEDULER = "scheduler"
    ASSISTANT = "assistant"
    HISTORY = "history"
    SOURCE = "source"
    MODEL = "model"
    STORAGE = "storage"


class Evidence(StrEnum):
    FAILURE = "failure"
    SUCCESS = "success"
    STOP = "stop"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Observation:
    """一次有时间依据的观测。内部对象键永远不进入提醒、外部响应或导出。"""

    component: Component
    key: str
    result: Evidence
    at: datetime
    reason: str
    since: datetime | None = None
    delay: int = 0
    details: dict = field(default_factory=dict)

    @property
    def identity(self) -> str:
        if self.component == Component.SOURCE:
            return self.key
        return fingerprint([self.component, self.key])


_MESSAGES = {
    Component.SCHEDULER: "周期工作持续延迟，请检查提醒扫描和后台处理。",
    Component.ASSISTANT: "助理请求处理持续延迟。",
    Component.HISTORY: "历史整理持续无法推进。",
    Component.SOURCE: "一项持续关注的采集连接中断。",
    Component.MODEL: "一类模型请求持续不可用。",
    Component.STORAGE: "复查确认本地数据损坏，请先保全数据。",
}


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def source_key(row: sqlite3.Row) -> str:
    """托管来源按原连接合并，其余绑定还需匹配指纹或原来源。"""
    grant = row["grant_id"]
    return fingerprint([grant, None if grant.startswith("dc_") else row["grant_fingerprint"] or row["id"]])


def incident_detail(db: sqlite3.Connection, notification_id: int,
                    visible: Visibility | None = None) -> dict | None:
    """只投影通用故障及时间，不返回真实路由、来源或运行标识。"""
    row = db.execute("""SELECT component,state,first_seen_at,last_seen_at,opened_at,resolved_at,
        close_reason,reason_code,evidence_json,object_key FROM operation_incidents WHERE notification_id=?""",
                     (notification_id,)).fetchone()
    if not row:
        return None
    result = dict(row)
    key = result.pop("object_key")
    evidence = json.loads(result.pop("evidence_json"))
    result["impact"] = _MESSAGES[Component(row["component"])]
    result["affected"] = evidence.get("affected", [])
    if row["component"] == Component.SOURCE:
        source = db.execute("SELECT id,grant_id,grant_fingerprint FROM awareness_sources WHERE id=?",
                            (evidence["source_id"],)).fetchone()
        if not source or source_key(source) != key or not visible or not visible(db, source["id"]):
            return result
        result["target"] = "sources"
        result["coverage"] = {
            "state": "gap" if evidence.get("gap") else "unknown",
            "last_success_at": evidence.get("last_success_at"),
            "coverage_from": evidence.get("coverage_from"), "resumed_from": evidence.get("resumed_from"),
        }
    return result


def _apply(db: sqlite3.Connection, item: Observation, now: datetime, generation: str) -> None:
    key = item.identity
    row = db.execute("""SELECT * FROM operation_incidents WHERE component=? AND object_key=?
        AND family='availability' AND state IN ('candidate','active')""", (item.component, key)).fetchone()
    at = stamp(item.at)
    observed = stamp(now)
    if item.result != Evidence.FAILURE:
        if not row:
            return
        info = json.loads(row["evidence_json"])
        stopped = item.result == Evidence.STOP
        if stopped and item.component == Component.MODEL and at <= row["last_seen_at"]:
            return
        if item.result == Evidence.UNKNOWN:
            if row["state"] == "candidate" and info.pop("generation", None) is not None:
                # 保留中断事实，恢复观测时不能从来源表旧的失败时间倒推持续时长。
                db.execute("UPDATE operation_incidents SET evidence_json=? WHERE id=?", (json.dumps(info), row["id"]))
            return
        if item.result == Evidence.SUCCESS:
            if item.component == Component.SOURCE:
                current = item.details["sources"]
                pending = info.get("failed_at", {info["source_id"]: row["last_seen_at"]})
                remaining = set(pending).intersection(current)
                if not remaining:
                    stopped, at = True, observed
                else:
                    successes = {key: current[key]["last_success_at"] for key in remaining}
                    if any(not date or datetime.fromisoformat(date) <= datetime.fromisoformat(pending[key])
                           for key, date in successes.items()):
                        return
                    at = stamp(max(datetime.fromisoformat(date) for date in successes.values()))
                    if info["source_id"] in remaining:
                        info["resumed_from"] = current[info["source_id"]]["coverage_from"]
            elif at <= row["last_seen_at"]:
                return
        if row["state"] == "candidate":
            db.execute("DELETE FROM operation_incidents WHERE id=?", (row["id"],))
            return
        state = "stopped" if stopped else "resolved"
        reason = "dependency_removed" if stopped and item.result == Evidence.SUCCESS else item.reason
        db.execute("""UPDATE operation_incidents SET state=?,resolved_at=?,close_reason=?,evidence_json=?
                    WHERE id=?""", (state, at, reason, json.dumps(info), row["id"]))
        suffix = "已停止关注此故障。" if stopped else "已恢复。"
        db.execute("UPDATE notifications SET title=?,body=? WHERE id=? AND kind='operations'",
                   ("运行维护 · " + suffix[:-1], suffix + " 原提醒为“" + _MESSAGES[item.component] + "”",
                    row["notification_id"]))
        return

    first = item.since or item.at
    prior = json.loads(row["evidence_json"]) if row else {}
    info = {**item.details, "generation": generation, "observed": observed}
    if row:
        continuous = (prior.get("generation") == generation and
                      now - datetime.fromisoformat(prior["observed"]) <= timedelta(seconds=45))
        if row["state"] == "active" or continuous:
            first = datetime.fromisoformat(row["first_seen_at"])
            if item.component == Component.SOURCE:
                info["failed_at"] = {**prior.get("failed_at", {}), **info["failed_at"]}
                if prior["source_id"] != info["source_id"]:
                    info["gap"] = prior["gap"]
                info.update({k: prior[k] for k in ("source_id", "coverage_from", "last_success_at") if k in prior})
                info["gap"] = prior.get("gap", False) or info.get("gap", False)
        else:
            first = now
        if row["state"] == "active":
            db.execute("""UPDATE operation_incidents SET last_seen_at=max(last_seen_at,?),evidence_json=?
                          WHERE id=?""", (at, json.dumps(info), row["id"]))
            return
    else:
        # 重送旧终态不能在已经恢复的同一故障之后再开一条。
        latest = db.execute("""SELECT max(resolved_at) FROM operation_incidents
             WHERE component=? AND object_key=? AND family='availability'""", (item.component, key)).fetchone()[0]
        if latest and at <= latest:
            return

    due = now >= first + timedelta(seconds=item.delay)
    notification_id = None
    if due:
        notification_id = db.execute("""INSERT INTO notifications(kind,created_at,title,body)
            VALUES('operations',?,'运行维护 · 需要处理',?)""", (observed, _MESSAGES[item.component])).lastrowid
    fields = ("active" if due else "candidate", stamp(first), at, item.reason, observed if due else None,
              json.dumps(info), notification_id)
    if row:
        db.execute("""UPDATE operation_incidents SET state=?,first_seen_at=?,last_seen_at=?,reason_code=?,
            opened_at=?,evidence_json=?,notification_id=? WHERE id=?""", (*fields, row["id"]))
    else:
        db.execute("""INSERT INTO operation_incidents(component,object_key,family,state,first_seen_at,
            last_seen_at,reason_code,opened_at,evidence_json,notification_id)
            VALUES(?,?,'availability',?,?,?,?,?,?,?)""", (item.component, key, *fields))


def reconcile(db: sqlite3.Connection, observations: list[Observation], now: datetime, generation: str, *,
              before_apply: Callable[[list[Observation]], None] | None = None) -> None:
    """在原仓储的独立连接上先取得写锁再读活动故障。异常由调用者展示，下一轮重新求值。"""
    db.execute("BEGIN IMMEDIATE")
    try:
        if before_apply is not None:
            before_apply(observations)
        for item in observations:
            _apply(db, item, now, generation)
        db.commit()
    finally:
        if db.in_transaction:
            db.rollback()
