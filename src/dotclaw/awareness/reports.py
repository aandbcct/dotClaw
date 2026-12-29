"""主动消息与外部事件的只读投影。历史原文、后续结论及当前目标分别查询。"""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from heapq import nlargest
import json
import re
from pathlib import Path
import sqlite3

from ..assistant.history.models import HistoryTarget
from ..background.work_links import attention_visible
from ..personal_tasks.attention_repository import stamp
from ..personal_tasks.notification_access import FollowupAccessDenied, followup_visible, historical_body, withdrawn
from ..personal_tasks.repository import NotificationNotFound
from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from .reader import AwarenessReader
from .repository import keywords
from .sources import _can_read


class ReportService:
    def __init__(self, db_path: Path, reader: AwarenessReader, actor: str = "personal-assistant"):
        self._db = SqlitePersonalTaskRepository(db_path)
        self._reader = reader
        self._actor = actor

    def visible(self, c: sqlite3.Connection, source_id: str) -> bool:
        return self.visible_for(c, self._actor, source_id)

    def visible_for(self, c: sqlite3.Connection, actor: str, source_id: str) -> bool:
        if source_id.startswith("exploration:"):
            return self._reader.exploration_visible(c, actor, source_id)
        source = c.execute("SELECT * FROM awareness_sources WHERE id=? AND owner='personal'", (source_id,)).fetchone()
        return bool(source and any(_can_read(source, b)
                                   for b in self._reader.list_grants(actor, scope_key=source["scope_key"])))

    def can_manage(self, source: sqlite3.Row) -> bool:
        return any(b.grant.id == source["grant_id"] and _can_read(source, b)
                   for b in self._reader.list_grants(self._actor, scope_key=source["scope_key"]))

    def _current(self, c: sqlite3.Connection, key: str) -> dict | None:
        # 禁止越过撤权的中间更正去读取更晚记录。
        current = None
        while key:
            row = c.execute("""SELECT f.id AS check_id,f.event_id,f.notification_id,f.relation_kind,
                    f.updated_at AS created_at,json_extract(f.decision_json,'$.summary') AS summary,e.source_id,
                    f.prior_check_id,f.input_json
                FROM followup_checks f LEFT JOIN awareness_events e ON e.id=f.event_id
                WHERE f.id=? AND f.state='applied'""", (key,)).fetchone()
            if not row or (row["source_id"] and not self.visible(c, row["source_id"])):
                return None
            if row["notification_id"] and not followup_visible(c, row["notification_id"], self.visible):
                return None
            if not row["notification_id"] and any(
                s["visible"] and not self.visible(c, s["id"])
                for s in json.loads(row["input_json"])["sources"].values()
            ):
                return None
            if row["relation_kind"] in ("same", "older", "conflict"):
                key = row["prior_check_id"]
                continue
            current = dict(row)
            current.pop("source_id")
            current.pop("prior_check_id")
            current.pop("input_json")
            successor = c.execute("""SELECT id FROM followup_checks WHERE prior_check_id=?
                AND state='applied' AND relation_kind IN ('update','correction')""", (key,)).fetchone()
            if not successor:
                break
            key = successor[0]
        return current

    def event(self, id: str) -> dict:
        with self._db._connection_scope(snapshot=True) as c:
            return self._event(c, id)

    def _event(self, c: sqlite3.Connection, key: str) -> dict:
        row = c.execute("""SELECT e.id,e.source_id,e.observed_at,e.occurred_at,e.selected_fields,e.status,
                e.previous_event_id,e.revision,f.id AS check_id,f.notification_id
            FROM awareness_events e LEFT JOIN followup_checks f ON f.event_id=e.id
                AND f.state!='stale' AND f.strategy='awareness'
            WHERE e.id=?""", (key,)).fetchone()
        if not row:
            raise NotificationNotFound(key)
        if not self.visible(c, row["source_id"]):
            raise FollowupAccessDenied("当前身份无权读取此事件")
        item = dict(row)
        item["fields"] = json.loads(item.pop("selected_fields"))
        item["revision"] = json.loads(item["revision"])
        item["coverage"] = dict(c.execute("""SELECT status,last_success,gap,coverage_from,last_error
            FROM awareness_sources WHERE id=?""", (row["source_id"],)).fetchone())
        item["current"] = self._current(c, row["check_id"]) if row["check_id"] else None
        if item["notification_id"] and not followup_visible(c, item["notification_id"], self.visible):
            item["notification_id"] = None
        return item

    def record_usage(self, run_id: str, reports: list[dict]) -> None:
        """工具可以临时补查未预装的汇报，在释放给模型前登记本轮的派生依据。"""
        keys = [r["notification_id"] for r in reports if "exploration" in r]
        if not keys:
            return
        with self._db._connection_scope(write=True) as c:
            row = c.execute("""SELECT context_manifest_json FROM assistant_turns
                WHERE assistant_id='personal' AND run_id=? AND phase='active'""", (run_id,)).fetchone()
            if not row or any(not followup_visible(c, key, self.visible) for key in keys):
                raise FollowupAccessDenied("单次依据仅可在有效的本人对话使用")
            manifest = json.loads(row[0])
            manifest["exploration_reports"] = list(dict.fromkeys([*manifest.get("exploration_reports", []), *keys]))
            c.execute("UPDATE assistant_turns SET context_manifest_json=? WHERE run_id=? AND assistant_id='personal'",
                      (json.dumps(manifest, ensure_ascii=False), run_id))

    def resolve_report(self, notification_id: int) -> dict:
        with self._db._connection_scope(snapshot=True) as c:
            return self._report(c, notification_id)

    def _report(self, c: sqlite3.Connection, key: int, now: datetime | None = None, pending: str = "") -> dict:
        row = c.execute("""SELECT n.id AS notification_id,n.title,n.body,n.created_at,n.read_at,
                n.superseded_at,n.superseded_by_id,n.followup_check_id AS check_id,f.strategy,f.event_id,
                f.contact_meta_json,json_extract(f.decision_json,'$.summary') AS summary,
                json_extract(f.decision_json,'$.suggestion') AS suggestion
            FROM notifications n LEFT JOIN followup_checks f ON f.id=n.followup_check_id AND f.notification_id=n.id
            WHERE n.id=? AND n.kind='followup'""", (key,)).fetchone()
        if not row:
            raise NotificationNotFound(key)
        if not followup_visible(c, key, self.visible):
            raise FollowupAccessDenied("当前身份无权读取此汇报")
        report = dict(row)
        meta = json.loads(report.pop("contact_meta_json") or "{}")
        report["purpose"] = meta.get("purpose")
        check = row["check_id"]
        report["basis_status"] = "available" if check else "unavailable"
        counts = dict.fromkeys(("attempted", "accepted", "failed", "skipped"), 0)
        counts.update(dict(c.execute("""SELECT status,count(*) FROM notification_deliveries
            WHERE notification_id=? GROUP BY status""", (key,))))
        report["delivery_summary"] = counts
        event_id = report.pop("event_id")
        refs = list(meta.get("evidence_refs", []))
        if event_id:
            refs.insert(0, event_id)
        report["events"] = [self._event(c, eid) for eid in dict.fromkeys(refs)
                            if not eid.startswith(("attention:", "coverage:", "exploration:"))]
        report["attentions"] = []
        targets = {target["attention_id"] for target in meta.get("targets", ())}
        for item in c.execute("""SELECT a.id,a.kind,a.goal,a.goal_key,a.version,a.status,a.task_id,
                a.progress_summary,a.next_check_at,a.report_at,a.latest_basis
            FROM check_attentions ca JOIN attentions a ON a.id=ca.attention_id
            WHERE ca.check_id=? AND a.owner='personal' ORDER BY a.id""", (check,)):
            if "targets" in meta and item["id"] not in targets:
                continue
            attention = dict(item)
            external = attention.pop("goal_key").startswith("object:")
            if not attention_visible(c, item["id"], self.visible):
                attention["latest_basis"] = None
                attention["progress_summary"] = None
                if external:
                    attention["goal"] = None
            report["attentions"].append(attention)
        report["current"] = self._current(c, check) if check else None
        if report["events"]:
            report["current"] = report["events"][0]["current"]
        elif len(report["attentions"]) == 1 and report["attentions"][0]["latest_basis"]:
            report["current"] = self._event(c, report["attentions"][0]["latest_basis"])["current"]
        successor = row["superseded_by_id"]
        if successor and not followup_visible(c, successor, self.visible):
            report["superseded_by_id"] = None
            report["current"] = None
        page = c.execute("""SELECT x.id,x.turn_id,x.user_message_id,x.raw_revision,x.quote,x.start_char,
                x.accepted_at,x.url,x.title,x.revision,x.observed_at,x.excerpt,x.expires_at
            FROM explorations x JOIN followup_checks f ON f.exploration_id=x.id WHERE f.id=?""", (check,)).fetchone()
        if page:
            report["exploration"] = dict(page)
            reason = withdrawn(c, key, now or datetime.now(UTC), pending)
            report["withdrawn_reason"] = reason
            if reason:
                report["title"] = "历史汇报 · 已失效"
                report["body"] = historical_body(reason, report["body"])
                report["suggestion"] = None
                if reason != "已有更新或更正" or report["current"] and report["current"]["check_id"] == check:
                    report["current"] = None
        return report

    def search(self, *, events: bool, query: str = "", source_id: str | None = None,
               attention_id: str | None = None, since: datetime | None = None,
               cursor: str | None = None, limit: int = 20) -> dict:
        """时间和主键组成稳定游标，来源及目标按实际检查关系过滤。"""
        start = stamp(since) if since else ""
        scope = sha256(json.dumps([self._actor, events, query, source_id, attention_id, start]).encode()).hexdigest()
        before = last = None
        if cursor:
            try:
                token, before, last = json.loads(urlsafe_b64decode(cursor))
                if (token != scope or not isinstance(before, str)
                        or type(last) is not (str if events else int)):
                    raise ValueError("游标筛选不匹配")
            except (ValueError, TypeError) as exc:
                raise ValueError("无效查询游标，请按原条件重新查询") from exc
        with self._db._connection_scope(snapshot=True) as c:
            if source_id and not self.visible(c, source_id):
                raise FollowupAccessDenied("来源不可见")
            if events:
                sql = """SELECT e.id,e.observed_at AS at FROM awareness_events e
                    WHERE e.observed_at>=:start AND (:before IS NULL OR (e.observed_at,e.id)<(:before,:last))
                    AND (:source IS NULL OR e.source_id=:source)
                    AND (:target IS NULL OR EXISTS(SELECT 1 FROM followup_checks f
                        JOIN check_attentions ca ON ca.check_id=f.id WHERE f.event_id=e.id
                        AND f.state='applied' AND ca.attention_id=:target))
                    ORDER BY e.observed_at DESC,e.id DESC"""
            else:
                sql = """SELECT n.id,n.created_at AS at FROM notifications n
                    WHERE n.kind='followup' AND n.created_at>=:start
                    AND (:before IS NULL OR (n.created_at,n.id)<(:before,:last))
                    AND (:target IS NULL OR EXISTS(SELECT 1 FROM check_attentions ca
                        WHERE ca.check_id=n.followup_check_id AND ca.attention_id=:target))
                    ORDER BY n.created_at DESC,n.id DESC"""
            rows = c.execute(sql, dict(start=start, before=before, last=last, source=source_id, target=attention_id))
            items = []
            position = None
            for row in rows:
                try:
                    item = self._event(c, row["id"]) if events else self._report(c, row["id"])
                except FollowupAccessDenied:
                    continue
                if not events and source_id and not any(e["source_id"] == source_id for e in item["events"]):
                    continue
                text = (item["fields"].values() if events else
                        [item["title"], item["body"], item["summary"], *(a["goal"] for a in item["attentions"])])
                if query and not any(query.casefold() in value.casefold() for value in text if value):
                    continue
                if len(items) == limit:
                    return {"items": items, "next_cursor": urlsafe_b64encode(json.dumps(position).encode()).decode()}
                items.append(item)
                position = (scope, row["at"], row["id"])
            return {"items": items, "next_cursor": None}

    def _linked(self, c: sqlite3.Connection, target: HistoryTarget | None) -> list[int]:
        """只用可验证的原轮次、回复或工作链接定位，不按同名合并。"""
        if not target:
            return []
        rows = c.execute("""WITH turns AS (
            SELECT t.id,t.user_message_id FROM assistant_turns t WHERE t.assistant_id='personal' AND (
                (:kind='turn' AND t.id=:key) OR (:kind='episode' AND t.episode_id=:key) OR
                (:kind='topic' AND EXISTS(SELECT 1 FROM assistant_topic_sources s
                    JOIN assistant_history_fragments a ON a.id=s.fragment_id
                    WHERE s.topic_id=:key AND a.turn_id=t.id AND a.raw_revision=t.raw_revision))))
            SELECT f.notification_id FROM followup_checks f WHERE f.notification_id IS NOT NULL AND (
                f.exploration_id IN (SELECT x.id FROM explorations x JOIN turns t ON t.id=x.turn_id)
                OR f.notification_id IN (SELECT j.value FROM turns t JOIN assistant_turns a ON a.id=t.id
                    JOIN json_each(a.context_manifest_json,'$.exploration_reports') j)
                OR f.notification_id IN (SELECT l.notification_id FROM assistant_input_links l
                    JOIN turns t ON t.user_message_id=l.input_message_id WHERE l.assistant_id='personal')
                OR f.id IN (SELECT l.check_id FROM awareness_job_links l JOIN assistant_turn_work_refs w
                    ON (w.kind='background_job' AND w.entity_id=l.job_id AND l.execution_id IS NULL)
                    OR (w.kind='background_execution' AND w.entity_id=l.execution_id)
                    JOIN turns t ON t.id=w.turn_id)) ORDER BY f.notification_id DESC""",
            {"kind": target.kind, "key": target.id})
        return [key for key, in rows if followup_visible(c, key, self.visible)]

    def context(self, user_text: str, now: datetime, explicit: int | None,
                target: HistoryTarget | None = None) -> dict:
        """显式通知与原讨论优先，近期命中仅作为补充。"""
        terms = keywords(user_text)
        with self._db._connection_scope(snapshot=True) as c:
            original = self._report(c, explicit, now, user_text) if explicit is not None else None
            followup = re.search(r"那条|上次你|刚才你|你说的|那[个件]|还适用|^(?:那|还能|能|可以|到底)?(?:少走多少(?:米|步|路)?|有多远|多少|多远|怎么走)[呢呀啊？?。]*$", user_text)
            if not original and not target and followup:
                state = c.execute("""SELECT s.current_episode_id, s.focus_topic_id, t.episode_id
                    FROM assistant_history_state s LEFT JOIN assistant_turns t ON t.seq=s.focus_turn_seq
                    WHERE s.assistant_id='personal'""").fetchone()
                if state and state[0]:
                    target = (HistoryTarget(kind="topic", id=state[1]) if state[1] and state[0] == state[2]
                              else HistoryTarget(kind="episode", id=state[0]))
            linked = self._linked(c, target) if not original else []

            def candidates():
                rows = c.execute("""SELECT n.id,n.created_at,n.title,n.body,f.exploration_id FROM notifications n
                    JOIN followup_checks f ON f.id=n.followup_check_id
                    WHERE f.strategy='awareness' AND f.state='applied' AND n.created_at>=?
                    AND n.created_at<=? AND n.id IS NOT ? ORDER BY n.created_at DESC,n.id DESC""",
                    (stamp(now-timedelta(days=7)), stamp(now), explicit))
                for row in rows:
                    if not followup_visible(c, row["id"], self.visible):
                        continue
                    score = len(terms & keywords(row["title"] + " " + row["body"]))
                    if row["exploration_id"] and not score and not followup:
                        continue
                    yield score, row["created_at"], row["id"]

            keys = linked or [key for _, _, key in nlargest(3, candidates())]
            recent = [self._brief(self._report(c, key, now, user_text), explicit=bool(linked)) for key in keys[:3]]
            result = {"explicit": self._brief(original, explicit=True) if original else None, "recent": recent}
            if linked or any("exploration" in item for item in recent) or original and "exploration" in original:
                result["instruction"] = ("显式引用优先。多个可能对象先用可见线索澄清。仅依据公告摘录回答，"
                    "未写明的距离、原来路线和能否省去一段路都未知，不得补充猜测。失效建议不得沿用。普通追问不可再外查或建立跟进。")
                result["ambiguous"] = not original and len(keys) > 1
                if result["ambiguous"]:
                    # 只有原话或标题可用于点名。未选定时不把候选建议作为回答依据。
                    result["instruction"] = "对象不唯一。这次只问用户指以下哪一项，不回答内容，不查询，不办理。"
                    result["recent"] = [{"notification_id": item["notification_id"],
                        "hint": item["exploration"]["quote"] if "exploration" in item else item["title"],
                        "created_at": item["created_at"]} for item in recent]
            return result

    @staticmethod
    def _brief(report: dict, *, explicit: bool = False) -> dict:
        brief = {k: report[k] for k in ("notification_id", "title", "created_at", "strategy", "purpose", "basis_status",
                                        "superseded_at", "superseded_by_id", "check_id", "current", "attentions")}
        brief["event_ids"] = [e["id"] for e in report["events"]]
        brief["original"] = report["body"] if explicit else report["body"][:240]
        brief["external_summary"] = report["summary"]
        brief["suggestion"] = report["suggestion"]
        if "exploration" in report:
            brief["exploration"] = report["exploration"]
            brief["withdrawn_reason"] = report["withdrawn_reason"]
        return brief
