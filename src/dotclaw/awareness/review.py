"""在检查仓储的同一事务内兑现感知判断。"""

from datetime import datetime
import json
import sqlite3
from zoneinfo import ZoneInfo

from ..personal_tasks.attention_repository import (
    _supersede, apply_node_resolution, apply_watch_review, create_watch, stamp,
)
from ..personal_tasks.followup_models import FollowupContactPreferenceSnapshot
from ..personal_tasks.followup_rules import earliest_contact_at
from .decision import (
    AwarenessDecision, Close, Contact, Create, ResolveNodes, Update, awareness_snapshot, awareness_system_prompt,
    correction_refs, notification_refs, parse_awareness_decision, report_due, review_nodes, validate_decision,
)
from .models import AttentionEvidence, AttentionPatch
from .repository import object_key
from .review_input import AwarenessCheck, AwarenessInput


__all__ = [
    "AwarenessDecision", "ReviewStale", "awareness_snapshot", "awareness_system_prompt",
    "commit_review", "parse_awareness_decision",
]


class ReviewStale(Exception):
    """写入依据已更改，外层回滚后沿原触发重新判断。"""


def _deliver_after(c: sqlite3.Connection, context: AwarenessInput, targets: list[str], now: datetime) -> str:
    pref = c.execute("SELECT * FROM assistant_contact_preferences WHERE id=1").fetchone()
    preferences = FollowupContactPreferenceSnapshot(pref["window_start"], pref["window_end"], pref["version"])
    floor = max(now, context.contact_allowed_at)
    for ref in targets:
        row = context.attentions.get(ref)
        if not row:
            continue
        last = row["last_contact"]
        floor = earliest_contact_at(floor, timezone=ZoneInfo(context.timezone), preferences=preferences,
            contact_after=datetime.fromisoformat(row["contact_after"]) if row["contact_after"] else None,
            last_contact=datetime.fromisoformat(last["created_at"]) if last else None,
            min_contact_interval_minutes=row["min_contact_interval_minutes"], explicit_user_time_due=report_due(context))
    return stamp(earliest_contact_at(floor, timezone=ZoneInfo(context.timezone), preferences=preferences,
        contact_after=None, last_contact=None, min_contact_interval_minutes=None, explicit_user_time_due=report_due(context)))


def _notify(c: sqlite3.Connection, check: AwarenessCheck, contact: Contact, now: datetime) -> int:
    context = check.input
    title = {"question": "需要你确认", "report": "助理汇报", "correction": "汇报更正"}[contact.purpose]
    return c.execute("""INSERT INTO notifications(kind,followup_check_id,contact_keys_json,created_at,title,body,deliver_after)
        VALUES('followup',?,'[]',?,?,?,?) RETURNING id""", (check.id, stamp(now), title, contact.message,
        _deliver_after(c, context, contact.targets, now))).fetchone()[0]


def _apply_change(c: sqlite3.Connection, row: dict, change: Update | Close | ResolveNodes | None,
                  evidence: AttentionEvidence, promised_id: int | None, unverified: bool) -> int:
    if isinstance(change, ResolveNodes):
        node_ids = [row["nodes"][ref]["id"] for ref in change.nodes if ref in row["nodes"]]
        return apply_node_resolution(c, row["id"], row["version"], node_ids, evidence)
    patch = None
    fulfilled = None
    if isinstance(change, Update):
        values = change.model_dump(exclude_unset=True, exclude={"op", "target", "evidence", "fulfilled"})
        if values:
            patch = AttentionPatch.model_validate(values)
        fulfilled = change.fulfilled
    if isinstance(change, Close) and evidence.event_id:
        fulfilled = True
    return apply_watch_review(c, row["id"], row["version"], evidence, patch=patch, fulfilled=fulfilled,
        expired=isinstance(change, Close) and not evidence.event_id, report_notification_id=promised_id,
        unverified=unverified)


def commit_review(connection: sqlite3.Connection, check: AwarenessCheck, decision: AwarenessDecision,
                  now: datetime) -> int | None:
    """调用方持有写锁并复核本次运行、权限、候选集和旧结果；本函数不单独提交。"""
    c = connection
    context = check.input
    validate_decision(decision, context, now)
    contact = decision.contact
    single = context.trigger_kind == "exploration"
    if single and decision.valid_until:
        c.execute("UPDATE explorations SET expires_at=min(expires_at,?) WHERE id=?",
                  (stamp(decision.valid_until), context.events["e1"]["id"]))
    if contact and context.trigger_kind in ("event", "exploration"):
        # 持续采集与单次读取可能交错提交，同一公开摘录不重复联系。
        text = context.events["e1"]["fields"].get("text", "")
        if any(old["notification_id"] and (single or old["source_id"].startswith("exploration:"))
               and (old["summary"] == decision.summary or old["summary"] in text and
                    old["fields"].get("text") == text) for old in context.related.values()):
            contact = None
            decision = decision.model_copy(update={"contact": None})
    if single and contact:
        page = context.events["e1"]
        body = (f"公告原文：「{decision.summary}」\n可能的影响：{contact.message}"
                f"\n出处：{page['fields']['url']}（读取于 {page['observed_at']}）")
        contact = contact.model_copy(update={"message": body})
    if context.coverage != "covered":
        # 运行原文仍由运行仓储保留。检查摘要和实际通知均不得把未核实的推测存为事实。
        goal = context.attentions["a1"]["goal"] or "这项等待"
        reason = "仍有未解决的判断或冲突" if context.coverage == "unresolved" else "来源暂时无法核实"
        summary = f"关于「{goal}」，{reason}，目前还不能确认最新结果。"
        if contact:
            contact = contact.model_copy(update={"message": "到约定汇报时间了。" + summary})
        decision = decision.model_copy(update={"summary": summary, "contact": contact, "suggestion": None})
    relation = decision.relation
    prior = context.related[relation.prior] if relation.prior else None
    prior_id = prior["id"] if prior else None
    if prior_id and relation.kind in ("update", "correction") and c.execute("""
        SELECT 1 FROM followup_checks WHERE prior_check_id=? AND state='applied'
        AND relation_kind IN ('update','correction')""", (prior_id,)).fetchone():
        raise ReviewStale("前件已有更新")
    changes = {change.target: change for change in decision.changes}
    involved = set(changes)
    if contact:
        involved.update(contact.targets)
    if context.trigger_kind == "watch_due":
        involved.add("a1")
    targets = {}
    versions = {}
    for ref in sorted(involved):
        if isinstance(changes.get(ref), Create):
            continue
        row = context.attentions[ref]
        actual = c.execute("SELECT version,status FROM attentions WHERE id=?", (row["id"],)).fetchone()
        if not actual or actual["version"] != row["version"] or actual["status"] != row["status"]:
            raise ReviewStale("关注版本已改变")
        targets[ref] = row["id"]
        versions[ref] = row["version"]

    evidence = AttentionEvidence(check_id=check.id, event_id=check.event_id, summary=decision.summary, now=now)
    event = context.events["e1"] if check.event_id else None
    for ref, change in changes.items():
        if isinstance(change, Create):
            assert event is not None
            source_ids = [context.sources[s]["id"] for s in change.source_ids]
            source_ids.append(event["source_id"])
            target, reused = create_watch(c, goal_key=object_key(event["source_id"], event["item_key"], change.goal),
                goal=change.goal, end_condition=change.end_condition, now=now, source_ids=source_ids,
                task_id=context.tasks[change.task_id]["id"] if change.task_id else None,
                expected_at=change.expected_at, next_check_at=change.next_check_at, event_id=event["id"])
            if reused:
                raise ValueError("同一对象已有关注，不能重复创建或绕过停止")
            c.execute("UPDATE attentions SET progress_summary=? WHERE id=?", (decision.summary, target))
            targets[ref] = target
            versions[ref] = 1
        elif isinstance(change, Close) or (event and isinstance(change, Update) and change.progress_summary):
            _supersede(c, targets[ref], now, stopped=False)

    # 必达约定只能在同事务内已有站内汇报后消费。最终元数据在所有版本确定后写入。
    notification_id = _notify(c, check, contact, now) if contact else None
    promised = report_due(context)
    if promised:
        c.execute("""UPDATE followup_checks SET contact_meta_json='{"purpose":"report"}' WHERE id=?""", (check.id,))
    node_ids = []
    superseded = correction_refs(context, prior) if relation.kind == "correction" and prior else set()
    references = notification_refs(context)
    for ref in sorted(involved):
        change = changes.get(ref)
        created = isinstance(change, Create)
        before = None if created else versions[ref]
        if not isinstance(change, Create) and (change or context.trigger_kind == "watch_due"):
            row = context.attentions[ref]
            versions[ref] = _apply_change(c, row, change, evidence, notification_id if promised else None,
                                          context.coverage != "covered")
            if isinstance(change, ResolveNodes):
                nodes = review_nodes(ref, row)
                node_ids.extend(nodes[node]["id"] for node in change.nodes)
                if any(nodes[node].get("consumed") for node in change.nodes):
                    superseded.update(k for k, old in references.items()
                                      if old["notification_id"] == row["last_contact"]["notification_id"])
            if event:
                c.execute("""INSERT INTO attention_sources(attention_id,source_id) VALUES(?,?)
                    ON CONFLICT(attention_id,source_id) DO NOTHING""", (targets[ref], event["source_id"]))
        c.execute("""INSERT INTO check_attentions(check_id,attention_id,before_version,after_version)
            VALUES(?,?,?,?)""", (check.id, targets[ref], before, versions[ref]))

    meta = None
    if contact:
        superseded.update(contact.replaces)
        refs = {k: e["id"] for k, e in context.events.items()}
        if single:
            refs["e1"] = "exploration:" + context.events["e1"]["id"]
        refs.update({k: "coverage:" + s["id"] for k, s in context.sources.items()})
        refs.update({k: "attention:" + row["id"] for k, row in context.attentions.items()})
        meta = json.dumps({
            "purpose": contact.purpose,
            "targets": [{"attention_id": targets[r], "version": versions[r]} for r in contact.targets],
            "evidence_refs": [refs[r] for r in contact.evidence], "node_ids": node_ids,
            "promised_at": context.attentions["a1"]["report_at"] if promised else None,
            "replaces": [old["notification_id"] for r, old in references.items() if r in superseded],
        }, ensure_ascii=False)
        for target in {targets[ref] for ref in contact.targets}:
            c.execute("""INSERT INTO notification_members(notification_id,task_id,title_snapshot,missed,overdue)
                SELECT ?,t.id,t.title,0,0 FROM attentions a JOIN personal_tasks t ON t.id=a.task_id WHERE a.id=?
                ON CONFLICT(notification_id,task_id) DO NOTHING""", (notification_id, target))
    # 无联系的更正也必须撤下已被推翻的事实。已因目标变化撤下的旧提问可补本轮替代引用。
    for ref in superseded:
        old = references[ref]
        changed = c.execute("""UPDATE notifications SET superseded_at=coalesce(superseded_at,?),superseded_by_id=?
            WHERE id=? AND superseded_by_id IS NULL AND (superseded_at IS NULL OR superseded_at=?)""",
            (stamp(now), notification_id, old["notification_id"], stamp(now)))
        if changed.rowcount != 1:
            raise ReviewStale("旧汇报已被取代")
    applied = c.execute("""UPDATE followup_checks SET state='applied',decision_json=?,notification_id=?,
        prior_check_id=?,relation_kind=?,contact_meta_json=?,updated_at=?
        WHERE id=? AND strategy='awareness' AND state='running' AND attempt=?""",
        (decision.model_dump_json(by_alias=True, exclude_unset=True), notification_id, prior_id, relation.kind,
         meta, stamp(now), check.id, check.attempt))
    if applied.rowcount != 1:
        raise ReviewStale("检查尝试已改变")
    if check.event_id and c.execute("""UPDATE awareness_events SET status='applied'
            WHERE id=? AND status='claimed'""", (check.event_id,)).rowcount != 1:
        raise ReviewStale("本次证据已释放")
    return notification_id
