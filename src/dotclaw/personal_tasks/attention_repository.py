"""关注写入均使用调用方的 SQLite 写事务，不在这里提交。"""

from datetime import UTC, datetime, timedelta
import json
import sqlite3
from uuid import uuid4

from ..awareness.models import AttentionEvidence, AttentionPatch
from .repository import PersonalTaskNotFound


class AttentionConflict(ValueError):
    """目标不存在、已停止或版本已变化，调用方须重新读取。"""


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def require_attention(c: sqlite3.Connection, target: str, version: int, kind: str) -> sqlite3.Row:
    row = c.execute("SELECT * FROM attentions WHERE id=? AND owner='personal' AND kind=? AND version=?",
                    (target, kind, version)).fetchone()
    if row is None:
        raise AttentionConflict(target)
    return row


def _save(c: sqlite3.Connection, row: sqlite3.Row, fields: dict, now: datetime,
          check_id: str | None = None) -> int:
    # 列名只来自内部固定字段和通过严格模型解析的补丁。
    assignments = "".join(f"{name}=?," for name in fields)
    target = row["id"]
    changed = c.execute(f"""UPDATE attentions SET {assignments}version=version+1,updated_at=?
        WHERE id=? AND version=?""", (*fields.values(), stamp(now), target, row["version"]))
    if changed.rowcount != 1:
        raise AttentionConflict(target)
    if row["kind"] == "watch" and c.execute("PRAGMA user_version").fetchone()[0] >= 14:
        c.execute("""UPDATE work_controls SET version=version+1,progress_version=progress_version+1,
            state=CASE WHEN ?='stopped' THEN 'completed' ELSE state END WHERE attention_id=?""",
            (fields.get("status"), target))
    # 事件检查可能覆盖多个目标，须在提交时重验整个候选集，不能在此丢弃领取的事件。
    c.execute("""UPDATE followup_checks SET state='stale',updated_at=?,
        error_code=coalesce(error_code,'attention_changed')
        WHERE attention_id=? AND trigger_kind IN ('task_due','watch_due') AND id IS NOT ?
        AND state IN ('pending','running','failed')""", (stamp(now), target, check_id))
    return row["version"] + 1


def _supersede(c: sqlite3.Connection, target: str, now: datetime, *, stopped: bool) -> None:
    c.execute("""UPDATE notifications SET superseded_at=? WHERE superseded_at IS NULL
        AND followup_check_id IN (SELECT f.id FROM followup_checks f
        WHERE (f.attention_id=? OR EXISTS (SELECT 1 FROM json_each(f.contact_meta_json,'$.targets') t
            WHERE json_extract(t.value,'$.attention_id')=?))
        AND (? OR json_extract(f.contact_meta_json,'$.purpose')='question'
            OR (f.strategy='task' AND f.contact_meta_json IS NULL)))""",
        (stamp(now), target, target, stopped))


def detach_task(connection: sqlite3.Connection, task_id: str, now: datetime) -> None:
    """事务删除后保留目标、检查及其历史引用。"""
    for row in connection.execute("SELECT * FROM attentions WHERE task_id=?", (task_id,)).fetchall():
        changes: dict[str, str | None] = {"task_id": None}
        if row["kind"] == "task_progress":
            if row["status"] == "active":
                changes.update(status="stopped", stop_reason="task_ended", stop_basis=task_id,
                               waiting="none", checkpoints_json="[]", next_check_at=None)
            _supersede(connection, row["id"], now, stopped=True)
        _save(connection, row, changes, now)
    connection.execute("UPDATE followup_checks SET task_id=NULL WHERE task_id=?", (task_id,))


def apply_node_resolution(connection: sqlite3.Connection, target: str, version: int,
                          nodes: list[str], evidence: AttentionEvidence) -> int:
    row = require_attention(connection, target, version, "task_progress")
    if row["status"] != "active" or not evidence.event_id:
        raise AttentionConflict(target)
    current = json.loads(row["checkpoints_json"])
    allowed = {n["id"] for n in current if not n["explicit_time"]
               and n["kind"] in ("progress", "review", "planned_result")}
    if len(set(nodes)) != len(nodes) or not allowed.issuperset(nodes):
        raise ValueError("只能移除本目标可撤销的条件节点")
    remaining = [n for n in current if n["id"] not in nodes]
    occupied = {r[0] for r in connection.execute(
        "SELECT node_id FROM followup_checks WHERE attention_id=? AND strategy='task'", (target,))}
    for node in remaining:
        if node["id"] in occupied:
            node["id"] = str(uuid4())
    fields = dict(checkpoints_json=json.dumps(remaining, ensure_ascii=False),
                  next_check_at=min((n["at"] for n in remaining), default=None),
                  waiting="checkpoint" if remaining else "none",
                  latest_basis=evidence.event_id, progress_summary=evidence.summary)
    # 只让依据与本次撤销节点相同的旧询问失效，不能按事务一次撤销全部联系。
    resolved = {(n["kind"], n["basis_ref"]) for n in current if n["id"] in nodes}
    if resolved:
        questions = connection.execute("""SELECT n.id,n.contact_keys_json FROM notifications n
            JOIN followup_checks f ON f.id=n.followup_check_id
            WHERE f.attention_id=? AND f.strategy='task' AND n.superseded_at IS NULL
            AND (f.contact_meta_json IS NULL OR json_extract(f.contact_meta_json,'$.purpose')='question')""",
            (target,)).fetchall()
        for question in questions:
            if any((k["kind"], k["basis_ref"]) in resolved for k in json.loads(question["contact_keys_json"])):
                connection.execute("UPDATE notifications SET superseded_at=? WHERE id=?",
                                   (stamp(evidence.now), question["id"]))
    return _save(connection, row, fields, evidence.now, evidence.check_id)


def _times(fields: dict, now: datetime, *, user: bool, floor: datetime | None = None) -> None:
    if "report_at" in fields and not user:
        raise ValueError("更改必达时点须引用当前用户原话")
    for name in ("expected_at", "next_check_at", "report_at"):
        value = fields.get(name)
        if value is None:
            continue
        if value.utcoffset() is None:
            raise ValueError("时间须包含时区")
        if name != "expected_at" and value <= now:
            raise ValueError("安排须晚于当前时刻")
        if name == "report_at":
            if floor and value < floor:
                raise ValueError("必达时点早于允许联系的时刻")
            fields["timezone"] = str(value.tzinfo)
        fields[name] = stamp(value)


def _links(c: sqlite3.Connection, target: str, source_ids: list[str]) -> None:
    c.execute("DELETE FROM attention_sources WHERE attention_id=?", (target,))
    for source_id in dict.fromkeys(source_ids):
        added = c.execute("""INSERT INTO attention_sources(attention_id,source_id)
            SELECT ?,id FROM awareness_sources WHERE id=? AND owner='personal'""", (target, source_id))
        if not added.rowcount:
            raise ValueError("未知来源")


def create_watch(c: sqlite3.Connection, *, goal_key: str, goal: str, end_condition: str,
                 now: datetime, source_ids: list[str], task_id: str | None = None,
                 expected_at: datetime | None = None, next_check_at: datetime | None = None,
                 report_at: datetime | None = None, user: bool = False,
                 event_id: str | None = None) -> tuple[str, bool]:
    """同键只返回原记录，尤其不重新启用已经停止的关注。"""
    if task_id and not c.execute("SELECT 1 FROM personal_tasks WHERE id=?", (task_id,)).fetchone():
        raise PersonalTaskNotFound(task_id)
    times = dict(expected_at=expected_at, next_check_at=next_check_at)
    if report_at is not None:
        times["report_at"] = report_at
    _times(times, now, user=user)
    target = str(uuid4())
    added = c.execute("""INSERT INTO attentions(id,owner,kind,goal_key,goal,end_condition,task_id,
        expected_at,next_check_at,report_at,timezone,status,version,created_at,updated_at,latest_basis)
        VALUES(?,'personal','watch',?,?,?,?,?,?,?,?,'active',1,?,?,?)
        ON CONFLICT(owner,goal_key) DO NOTHING""",
        (target, goal_key, goal, end_condition, task_id, times["expected_at"], times["next_check_at"],
         times.get("report_at"), times.get("timezone"), stamp(now), stamp(now), event_id))
    if not added.rowcount:
        return c.execute("SELECT id FROM attentions WHERE owner='personal' AND goal_key=?",
                         (goal_key,)).fetchone()[0], True
    _links(c, target, source_ids)
    return target, False


def _ended(reason: str, basis: str) -> dict:
    return dict(status="stopped", stop_reason=reason, stop_basis=basis,
                next_check_at=None, report_at=None)


def change_watch(c: sqlite3.Connection, row: sqlite3.Row, patch: AttentionPatch, *,
                 now: datetime, input_message_id: str | None, event_id: str | None) -> int:
    fields = patch.model_dump(exclude_unset=True)
    if row["status"] == "stopped":
        if not input_message_id or patch.status != "active" or input_message_id == row["stop_basis"]:
            raise AttentionConflict(row["id"])
        fields.update(stop_reason=None, stop_basis=None, fulfilled_event_id=None)
    elif patch.status:
        raise ValueError("关注已经启用")
    floor = datetime.fromisoformat(row["contact_after"]) if row["contact_after"] else None
    if patch.report_at and row["min_contact_interval_minutes"]:
        last = c.execute("""SELECT max(n.created_at) FROM notifications n JOIN check_attentions a
            ON a.check_id=n.followup_check_id WHERE a.attention_id=?""", (row["id"],)).fetchone()[0]
        if last:
            interval = datetime.fromisoformat(last) + timedelta(minutes=row["min_contact_interval_minutes"])
            floor = max(floor, interval) if floor else interval
    _times(fields, now, user=input_message_id is not None, floor=floor)
    if event_id:
        fields["latest_basis"] = event_id
    if row["status"] == "active" and row["fulfilled_event_id"]:
        if patch.next_check_at:
            raise ValueError("已达成的关注不能安排条件复查")
        if "report_at" in fields and patch.report_at is None:
            fields.update(_ended("fulfilled", row["fulfilled_event_id"]))
    sources = fields.pop("source_ids", None)
    if sources is not None:
        _links(c, row["id"], sources)
    if input_message_id and ("next_check_at" in fields or patch.progress_summary):
        fields.update(review_count=0, review_basis=None)
    if patch.progress_summary:
        _supersede(c, row["id"], now, stopped=False)
    return _save(c, row, fields, now)


def close_watch(c: sqlite3.Connection, row: sqlite3.Row, now: datetime, input_message_id: str) -> int:
    if row["status"] != "active":
        raise AttentionConflict(row["id"])
    _supersede(c, row["id"], now, stopped=True)
    return _save(c, row, _ended("user_stopped", input_message_id), now)


def apply_watch_review(c: sqlite3.Connection, target: str, version: int, evidence: AttentionEvidence,
                       *, patch: AttentionPatch | None = None, fulfilled: bool | None = None,
                       expired: bool = False, report_notification_id: int | None = None,
                       unverified: bool = False) -> int:
    """判断提交只写一次版本。调用方先写本次必达通知，并在同一事务中保存检查关联。"""
    row = require_attention(c, target, version, "watch")
    if row["status"] != "active":
        raise AttentionConflict(target)
    fields = patch.model_dump(exclude_unset=True) if patch else {}
    if fields.keys() - {"progress_summary", "waiting_for", "expected_result", "expected_at", "next_check_at"}:
        raise ValueError("判断无权修改该字段")
    _times(fields, evidence.now, user=False)
    if evidence.event_id:
        fields.update(latest_basis=evidence.event_id, review_basis=evidence.event_id, review_count=0)
        fields.setdefault("progress_summary", evidence.summary)
    elif fields.get("next_check_at"):
        fields.update(review_basis=row["latest_basis"] or evidence.check_id, review_count=row["review_count"] + 1)
    if unverified and report_notification_id is not None:
        # 未决冲突下保留已核实历史，不能凭旧达成标记自动结束等待。
        fields["fulfilled_event_id"] = None
    if fulfilled is not None:
        if not evidence.event_id or (not fulfilled and not row["fulfilled_event_id"]):
            raise ValueError("达成或更正需有对应事件")
        fields["fulfilled_event_id"] = evidence.event_id if fulfilled else None
    result = fields.get("fulfilled_event_id", row["fulfilled_event_id"])
    if not evidence.event_id and row["next_check_at"] and row["next_check_at"] <= stamp(evidence.now):
        fields.setdefault("next_check_at", None)
    consent = c.execute("""SELECT frequency,end_at FROM work_consents
        WHERE kind='attention' AND target=?""", (target,)).fetchone()
    if consent and consent["frequency"] in ("daily", "weekly"):
        # 普通事件不改变已约定的复查节奏。恢复时直接跨过错过的检查点。
        fields.pop("next_check_at", None)
        if row["next_check_at"] and row["next_check_at"] <= stamp(evidence.now):
            interval = timedelta(days=1 if consent["frequency"] == "daily" else 7)
            due = datetime.fromisoformat(row["next_check_at"])
            due += ((evidence.now - due) // interval + 1) * interval
            fields["next_check_at"] = stamp(due) if not consent["end_at"] or stamp(due) < consent["end_at"] else None
    if result:
        fields["next_check_at"] = None
    if (report_notification_id is None and row["report_at"] and row["report_at"] <= stamp(evidence.now)
            and c.execute("""SELECT 1 FROM followup_checks WHERE id=? AND trigger_kind='watch_due'
                AND attention_id=?""", (evidence.check_id, target)).fetchone()):
        raise ValueError("到期的必达约定缺少本次汇报")
    if report_notification_id is not None:
        if not row["report_at"] or row["report_at"] > stamp(evidence.now) or not c.execute(
            """SELECT 1 FROM notifications n JOIN followup_checks f ON f.id=n.followup_check_id
               WHERE n.id=? AND n.kind='followup' AND f.id=? AND f.trigger_kind='watch_due'
               AND f.attention_id=? AND json_extract(f.contact_meta_json,'$.purpose')='report'""",
            (report_notification_id, evidence.check_id, target)).fetchone():
            raise ValueError("到时成功写入本次汇报才能消费约定")
        fields["report_at"] = None
    if not fields.get("report_at", row["report_at"]):
        if result:
            fields.update(_ended("fulfilled", result))
        elif expired:
            fields.update(_ended("expired", evidence.check_id))
    if not fields:
        return version
    return _save(c, row, fields, evidence.now, evidence.check_id)
