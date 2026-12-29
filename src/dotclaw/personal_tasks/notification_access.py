"""主动联系的历史可见性和即时投递条件，在调用方的读写事务中核对。"""

from collections.abc import Callable
from datetime import datetime
import json
import sqlite3
from zoneinfo import ZoneInfo

from ..awareness.intention import invalid_reason
from .attention_repository import stamp
from .followup_models import FollowupContactPreferenceSnapshot
from .followup_rules import earliest_contact_at


type Visibility = Callable[[sqlite3.Connection, str], bool]


# 已读或渠道已接收即视作联系过；只有已作废且从未到达用户的记录不参与去重。
EFFECTIVE_CONTACT_SQL = """(n.superseded_at IS NULL OR n.read_at IS NOT NULL OR EXISTS(
    SELECT 1 FROM notification_deliveries d WHERE d.notification_id=n.id AND d.status='accepted'))"""


class FollowupAccessDenied(PermissionError):
    """当前助理无权读取或引用这条主动消息。"""


def _check(c: sqlite3.Connection, notification_id: int) -> sqlite3.Row | None:
    return c.execute("""SELECT f.* FROM notifications n JOIN followup_checks f
        ON f.id=n.followup_check_id AND f.notification_id=n.id
        WHERE n.id=? AND n.kind='followup' AND f.state='applied'""", (notification_id,)).fetchone()


def followup_visible(c: sqlite3.Connection, notification_id: int, visible: Visibility | None) -> bool:
    check = _check(c, notification_id)
    if check is None:
        # 合法历史空引用只允许回看原文，单向错配不属于该情况。
        return bool(c.execute("""SELECT 1 FROM notifications n WHERE n.id=? AND n.kind='followup'
            AND n.followup_check_id IS NULL AND NOT EXISTS(
                SELECT 1 FROM followup_checks f WHERE f.notification_id=n.id)""", (notification_id,)).fetchone())
    meta = json.loads(check["contact_meta_json"] or "{}")
    source_ids = set()
    events = set()
    frozen = json.loads(check["input_json"] or "{}")
    if check["strategy"] == "task":
        owner = c.execute("SELECT owner FROM attentions WHERE id=? AND kind='task_progress'",
                          (check["attention_id"],)).fetchone()
        if not owner or owner[0] != "personal":
            return False
        # v3 即使未主动引用事件，正文也可能根据看过的事实撰写。
        events.update(f["event_id"] for f in frozen.get("external_facts", ()) if f["visible"])
        # 事务摘要可能综合了判断时可见的多个来源，按当时的事件追查，不能改用今天的目标。
        for event_id in events:
            source_ids.update(r[0] for r in c.execute("""SELECT json_extract(s.value,'$.id')
                FROM followup_checks f JOIN check_attentions a ON a.check_id=f.id
                JOIN json_each(f.input_json,'$.sources') s
                WHERE f.strategy='awareness' AND f.state='applied' AND f.event_id=?
                AND a.attention_id=? AND json_extract(s.value,'$.visible')=1""",
                (event_id, check["attention_id"])))
    else:
        if not meta:
            return False
        # 正文可能复述判断时看过的跨来源摘要，不能只检查最终列出的引用。
        source_ids.update(s["id"] for s in frozen["sources"].values() if s["visible"])
        if check["event_id"]:
            events.add(check["event_id"])
        if check["prior_check_id"]:
            prior = c.execute("SELECT event_id FROM followup_checks WHERE id=?",
                              (check["prior_check_id"],)).fetchone()
            if prior and prior[0]:
                events.add(prior[0])
    for target in meta.get("targets", ()):
        if not c.execute("SELECT 1 FROM attentions WHERE id=? AND owner='personal'",
                         (target["attention_id"],)).fetchone():
            return False
    for ref in meta.get("evidence_refs", ()):
        if ref.startswith("exploration:"):
            source_ids.add(ref)
        elif ref.startswith("coverage:"):
            source = ref.removeprefix("coverage:")
            # 冻结时已不可见的覆盖仅表达未核实，不包含来源内容。
            if not any(s["id"] == source and not s["visible"] for s in frozen["sources"].values()):
                source_ids.add(source)
        elif not ref.startswith("attention:"):
            events.add(ref)
    for event_id in events:
        event = c.execute("SELECT source_id FROM awareness_events WHERE id=?", (event_id,)).fetchone()
        if not event:
            return False
        source_ids.add(event[0])
    return all(visible is not None and visible(c, key) for key in source_ids)


def withdrawn(c: sqlite3.Connection, notification_id: int, now: datetime, pending: str = "") -> str | None:
    """在已核准查看权限后区分可追溯的历史与当前可用的建议。"""
    row = c.execute("""SELECT x.*,n.superseded_at,EXISTS(SELECT 1 FROM followup_checks newer
        WHERE newer.prior_check_id=f.id AND newer.state='applied'
        AND newer.relation_kind IN ('update','correction')) AS revised
        FROM notifications n JOIN followup_checks f ON f.id=n.followup_check_id
        JOIN explorations x ON x.id=f.exploration_id WHERE n.id=?""", (notification_id,)).fetchone()
    if not row:
        return None
    if row["superseded_at"] or row["revised"]:
        return "已有更新或更正"
    return invalid_reason(c, row, now, pending)


def historical_body(reason: str, body: str) -> str:
    return f"原建议已撤下（{reason}），当前适用性未知。以下仅为当时原文：\n{body}"


def can_deliver_followup(c: sqlite3.Connection, notification: sqlite3.Row, now: datetime,
                         visible: Visibility | None, timezone: ZoneInfo) -> bool:
    """候选、认领、重试和发送前复核共用条件；认领状态由各渠道另行核验。"""
    from ..awareness.review_queries import source_ids

    if (notification["read_at"] or notification["superseded_at"] or not notification["followup_check_id"]
            or (notification["deliver_after"] and datetime.fromisoformat(notification["deliver_after"]) > now)
            or not followup_visible(c, notification["id"], visible) or withdrawn(c, notification["id"], now)):
        return False
    check = _check(c, notification["id"])
    assert check is not None
    meta = json.loads(check["contact_meta_json"] or "{}")
    question = meta.get("purpose", "question") == "question"
    targets = meta.get("targets", [{"attention_id": check["attention_id"]}])
    if question and check["strategy"] == "task":
        task = c.execute("""SELECT 1 FROM personal_tasks t JOIN notification_members m ON m.task_id=t.id
            WHERE m.notification_id=? AND t.id=? AND t.status IN ('pending','in_progress')
            AND coalesce((SELECT max(sequence) FROM task_progress WHERE task_id=t.id),0)=?""",
            (notification["id"], check["task_id"], check["progress_sequence"])).fetchone()
        if not task:
            return False
    pref = c.execute("SELECT window_start,window_end,version FROM assistant_contact_preferences WHERE id=1").fetchone()
    preferences = FollowupContactPreferenceSnapshot(*pref)
    explicit = bool(meta.get("promised_at")) or any(
        item["kind"] == "user_time" for item in json.loads(notification["contact_keys_json"]))
    if earliest_contact_at(now, timezone=timezone, preferences=preferences, contact_after=None,
                           last_contact=None, min_contact_interval_minutes=None, explicit_user_time_due=explicit) > now:
        return False
    sources = set()
    for target in targets:
        row = c.execute("SELECT * FROM attentions WHERE id=? AND owner='personal'",
                        (target["attention_id"],)).fetchone()
        if c.execute("""SELECT 1 FROM work_controls w LEFT JOIN work_consents a
                ON a.target=w.target AND a.kind=w.kind WHERE w.attention_id=?
                AND (w.state!='assistant' OR a.end_at<=?)""", (target["attention_id"], stamp(now))).fetchone():
            return False
        if not row or row["stop_reason"] == "user_stopped" or (question and row["status"] != "active"):
            return False
        if row["contact_after"] and datetime.fromisoformat(row["contact_after"]) > now:
            return False
        if row["min_contact_interval_minutes"]:
            previous = c.execute(f"""SELECT max(n.created_at) FROM notifications n JOIN followup_checks f
                ON f.id=n.followup_check_id WHERE n.id<? AND {EFFECTIVE_CONTACT_SQL} AND (f.attention_id=? OR EXISTS(
                    SELECT 1 FROM json_each(f.contact_meta_json,'$.targets') t
                    WHERE json_extract(t.value,'$.attention_id')=?))""",
                (notification["id"], row["id"], row["id"])).fetchone()[0]
            if previous and earliest_contact_at(now, timezone=timezone, preferences=preferences, contact_after=None,
                    last_contact=datetime.fromisoformat(previous), min_contact_interval_minutes=row["min_contact_interval_minutes"],
                    explicit_user_time_due=explicit) > now:
                return False
        if question:
            # 同一任务可以保留无关节点。进度问题由精确节点失效及上面的进展序号判定。
            if row["kind"] == "watch" and row["version"] != target["version"]:
                return False
            sources.update(source_ids(c, row["id"]))
    refs = [ref for ref in meta.get("evidence_refs", ()) if not ref.startswith(("attention:", "coverage:", "exploration:"))]
    for ref in refs:
        if c.execute("""SELECT 1 FROM followup_checks old JOIN followup_checks newer ON newer.prior_check_id=old.id
            WHERE old.event_id=? AND newer.relation_kind='correction' AND newer.state='applied'""", (ref,)).fetchone():
            return False
        if question:
            sources.add(c.execute("SELECT source_id FROM awareness_events WHERE id=?", (ref,)).fetchone()[0])
    for source in sources:
        if not visible or not visible(c, source) or c.execute("""SELECT 1 FROM awareness_events WHERE source_id=?
                AND status IN ('pending','claimed','failed')""", (source,)).fetchone():
            return False
    return True
