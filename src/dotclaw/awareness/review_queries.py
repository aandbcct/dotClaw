"""感知判断在领取与提交时共用的候选、授权和覆盖查询。"""

from datetime import datetime
import json
import sqlite3
from zoneinfo import ZoneInfo

from ..personal_tasks.attention_repository import stamp
from ..personal_tasks.followup_models import FollowupContactPreferenceSnapshot
from ..personal_tasks.followup_rules import earliest_contact_at, normalize_followup_contact_key
from ..personal_tasks.notification_access import followup_visible
from ..background.work_links import attention_visible
from .reader import AwarenessReader, SourceReadError
from .intention import invalid_reason
from .repository import find_related_checks, keywords
from .review_input import AwarenessInput


def source_ids(c: sqlite3.Connection, target: str) -> tuple[str, ...]:
    return tuple(row[0] for row in c.execute("""SELECT source_id FROM attention_sources WHERE attention_id=?
        UNION SELECT e.source_id FROM attentions a JOIN awareness_events e ON e.id=a.latest_basis
        WHERE a.id=? ORDER BY source_id""", (target, target)))


def authorized(reader: AwarenessReader, source: sqlite3.Row) -> bool:
    try:
        actor = reader.actor_for(source["grant_id"])
        binding = reader.describe(actor, source["grant_id"])
    except SourceReadError:
        return False
    return (source["scope_key"], source["definition_hash"], source["grant_fingerprint"]) == (
        binding.scope_key, binding.definition_hash, binding.grant_fingerprint)


def coverage(c: sqlite3.Connection, reader: AwarenessReader, target: str, due: datetime) -> str:
    states = set()
    for source_id in source_ids(c, target):
        s = c.execute("SELECT * FROM awareness_sources WHERE id=?", (source_id,)).fetchone()
        if not authorized(reader, s) or s["status"] != "active" or s["last_error"] or s["gap"]:
            states.add("unavailable")
            continue
        if s["coverage_from"] and s["coverage_from"] > stamp(due):
            states.add("unavailable")
        if not s["last_success"] or s["last_success"] < stamp(due) or c.execute(
                "SELECT 1 FROM awareness_collections WHERE source_id=? AND state='running'", (source_id,)).fetchone():
            return "pending"
        if c.execute("""SELECT 1 FROM awareness_events e WHERE e.source_id=?
                AND (e.status IN ('pending','claimed') OR (e.status='failed' AND EXISTS(
                    SELECT 1 FROM followup_checks f WHERE f.event_id=e.id AND f.state='failed'
                    AND f.retry_at IS NOT NULL))) LIMIT 1""", (source_id,)).fetchone():
            return "pending"
        if c.execute("SELECT 1 FROM awareness_events WHERE source_id=? AND status='failed' LIMIT 1",
                     (source_id,)).fetchone():
            states.add("unresolved")
        if c.execute("""SELECT 1 FROM followup_checks f JOIN awareness_events e ON f.event_id=e.id
                WHERE e.source_id=? AND f.state='applied' AND f.relation_kind='conflict'
                AND NOT EXISTS(SELECT 1 FROM followup_checks x WHERE x.prior_check_id=f.prior_check_id
                    AND x.state='applied' AND x.relation_kind IN ('update','correction'))""", (source_id,)).fetchone():
            states.add("unresolved")
    return next((s for s in ("unresolved", "unavailable") if s in states), "covered")


def _candidates(c: sqlite3.Connection, event: sqlite3.Row, visible: set[str]) -> tuple[list, bool]:
    fields = json.loads(event["selected_fields"])
    terms = keywords(fields.get("title", "") + " " + fields.get("text", ""))
    direct = {r[0] for r in c.execute("""SELECT DISTINCT a.attention_id FROM check_attentions a
        JOIN followup_checks f ON f.id=a.check_id JOIN awareness_events e ON e.id=f.event_id
        WHERE e.source_id=? AND e.item_key=? AND f.state='applied'""", (event["source_id"], event["item_key"]))}
    linked = {r[0] for r in c.execute("SELECT attention_id FROM attention_sources WHERE source_id=?",
                                      (event["source_id"],))}
    rows = c.execute("""SELECT a.*,e.source_id AS basis_source FROM attentions a
        LEFT JOIN awareness_events e ON e.id=a.latest_basis
        WHERE a.owner='personal' AND NOT EXISTS (SELECT 1 FROM work_controls w
            WHERE w.attention_id=a.id AND w.state!='assistant') ORDER BY a.updated_at DESC,a.id""").fetchall()
    same_task = set()
    scores = []
    for row in rows:
        if row["basis_source"] and row["basis_source"] not in visible and row["goal_key"].startswith("object:"):
            continue
        stable = (row["goal_key"].startswith("object:") and
                  json.loads(row["goal_key"][7:])[:2] == [event["source_id"], event["item_key"]])
        overlap = len(terms & keywords(" ".join(row[k] or "" for k in
                                      ("goal", "waiting_for", "expected_result", "end_condition"))))
        if (stable or row["id"] in direct) and row["task_id"]:
            same_task.add(row["task_id"])
        scores.append((row, stable, overlap))
    ranked = []
    for row, stable, overlap in scores:
        score = (row["id"] in direct, stable, row["task_id"] in same_task, row["id"] in linked, overlap)
        if any(score):
            ranked.append((score, row))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _, row in ranked[:10]], len(ranked) > 10


def _consumed_questions(c: sqlite3.Connection, task_id: str, check_id: str, nodes: list[dict]) -> list[dict]:
    """原检查可能含多个同时到期的节点，只给出实际联系过的普通询问。"""
    old = c.execute("""SELECT f.input_json,n.contact_keys_json,f.contact_meta_json FROM followup_checks f
        JOIN notifications n ON n.id=f.notification_id WHERE f.id=?""", (check_id,)).fetchone()
    progress = {r[0] for r in c.execute("SELECT id FROM task_progress WHERE task_id=?", (task_id,))}

    def key(node):
        return normalize_followup_contact_key(node["kind"], node["basis_ref"], task_id, progress)

    contacted = {key(entry) for entry in json.loads(old["contact_keys_json"])}
    contacted_ids = set(json.loads(old["contact_meta_json"])["node_ids"]) if old["contact_meta_json"] else None
    live = {node["id"] for node in nodes}
    return [node for node in json.loads(old["input_json"])["due_checkpoints"]
            if node["id"] not in live and not node["explicit_time"]
            and (contacted_ids is None or node["id"] in contacted_ids)
            and node["kind"] in ("review", "planned_result", "progress") and key(node) in contacted]


def _attention(c: sqlite3.Connection, row: sqlite3.Row, visible: set[str], node_start: int) -> dict:
    item = {key: row[key] for key in (
        "id", "kind", "goal", "goal_key", "version", "status", "stop_reason", "task_id", "progress_summary",
        "latest_basis", "expected_result", "expected_at", "end_condition", "waiting_for", "next_check_at",
        "report_at", "fulfilled_event_id", "contact_after", "min_contact_interval_minutes",
        "review_basis", "review_count")}
    item["source_ids"] = list(source_ids(c, row["id"]))
    nodes = json.loads(row["checkpoints_json"])
    item["nodes"] = {f"n{i}": {**n, "protected": n["explicit_time"] or n["kind"] not in (
        "review", "planned_result", "progress")} for i, n in enumerate(nodes, node_start)}
    item["agreements"] = []
    for agreement in c.execute("""SELECT t.user_text,o.tool_name,json_extract(o.result_json,'$.data.summary') AS summary
            FROM attention_inputs a JOIN assistant_operations o ON o.operation_key=a.operation_key
            JOIN assistant_turns t ON t.user_message_id=a.input_message_id
            WHERE a.attention_id=? ORDER BY a.rowid DESC""", (row["id"],)):
        if agreement["tool_name"].endswith(".close"):
            break
        summary = agreement["summary"] or ""
        if len(item["agreements"]) < 2 or "report_at" in summary or agreement["tool_name"].endswith(".create"):
            item["agreements"].append(agreement["user_text"])
        if "report_at" in summary or "status" in summary or agreement["tool_name"].endswith(".create"):
            break
    last = c.execute("""SELECT f.id AS check_id,n.id AS notification_id,n.created_at,n.body AS message,
            n.superseded_at,json_extract(f.contact_meta_json,'$.purpose') AS purpose,
            f.strategy,e.source_id,
            json_extract(f.contact_meta_json,'$.evidence_refs') AS evidence_refs
        FROM followup_checks f JOIN notifications n ON n.id=f.notification_id
        LEFT JOIN awareness_events e ON e.id=f.event_id
        WHERE f.state='applied' AND n.superseded_at IS NULL AND
            ((f.strategy='task' AND f.attention_id=?) OR EXISTS(
                SELECT 1 FROM json_each(f.contact_meta_json,'$.targets') t
                WHERE json_extract(t.value,'$.attention_id')=?))
        ORDER BY n.created_at DESC,n.id DESC LIMIT 1""", (row["id"], row["id"])).fetchone()
    item["last_contact"] = None
    if last and followup_visible(c, last["notification_id"], lambda _, key: key in visible):
        item["last_contact"] = dict(last)
        item["last_contact"]["evidence_refs"] = json.loads(last["evidence_refs"] or "[]")
        if last["strategy"] == "task" and last["purpose"] in (None, "question"):
            consumed = _consumed_questions(c, row["task_id"], last["check_id"], nodes)
            if consumed:
                item["last_contact"].update(purpose="question", resolved_candidates=consumed)
    if not attention_visible(c, row["id"], lambda _, key: key in visible):
        for key in ("progress_summary", "latest_basis", "fulfilled_event_id", "waiting_for", "expected_result", "last_contact"):
            item[key] = None
        for node in item["nodes"].values():
            if node["kind"] == "review":
                node["purpose"] = "原复查依据不可用"
        if row["goal_key"].startswith("object:"):
            item["goal"] = item["end_condition"] = None
    return item


def freeze(c: sqlite3.Connection, reader: AwarenessReader, timezone: ZoneInfo, check_id: str,
           now: datetime, event_id: str | None, attention_id: str | None, due: datetime | None,
           exploration_id: str | None = None) -> AwarenessInput | None:
    sources = {s["id"]: s for s in c.execute("SELECT * FROM awareness_sources WHERE owner='personal' ORDER BY id")}
    visible = {key for key, s in sources.items() if authorized(reader, s)}
    if event_id or exploration_id:
        for ref, observed in c.execute("SELECT 'exploration:'||id,observed_at FROM explorations WHERE status='collected'"):
            if reader.exploration_visible(c, "personal-assistant", ref):
                visible.add(ref)
                sources[ref] = dict(id=ref, version=1, status="collected", last_success=observed,
                                    gap=None, last_error=None, coverage_from=None)
    related = {}
    events = {}
    truncated = False
    state = "covered"
    if exploration_id:
        ref = "exploration:" + exploration_id
        row = c.execute("SELECT * FROM explorations WHERE id=?", (exploration_id,)).fetchone()
        if ref not in visible or invalid_reason(c, row, now):
            return None
        fields = dict(title=row["title"], text=row["excerpt"], url=row["url"])
        page = dict(id=exploration_id, source_id=ref, item_key=row["url"], revision=row["revision"],
                    fields=fields, observed_at=row["observed_at"], previous_event_id=None,
                    question=row["question"], occurred_at=None)
        events["e1"] = page
        related, truncated = find_related_checks(c, page | {"selected_fields": json.dumps(fields)},
                                                  "personal", now, visible, set())
        candidates, event_ids = [], []
    elif event_id:
        event = c.execute("SELECT * FROM awareness_events WHERE id=?", (event_id,)).fetchone()
        if event["source_id"] not in visible or sources[event["source_id"]]["status"] != "active":
            return None
        candidates, truncated = _candidates(c, event, visible)
        related, more = find_related_checks(c, event, "personal", now, visible, {a["id"] for a in candidates})
        truncated |= more
        event_ids = [event_id, event["previous_event_id"]]
    else:
        assert attention_id is not None and due is not None
        row = c.execute("""SELECT * FROM attentions WHERE id=? AND kind='watch' AND status='active'
            AND NOT EXISTS (SELECT 1 FROM work_controls w WHERE w.attention_id=attentions.id AND w.state!='assistant')""",
                        (attention_id,)).fetchone()
        if not row or due > now or stamp(due) not in (row["report_at"], row["next_check_at"]):
            return None
        # 离线恢复或手动重试时，较早复查与必达时点可能同时到期。
        through = max(t for t in (row["report_at"], row["next_check_at"]) if t and t <= stamp(now))
        state = coverage(c, reader, attention_id, datetime.fromisoformat(through))
        if state == "pending":
            return None
        candidates = [row]
        event_ids = [row["latest_basis"], row["fulfilled_event_id"]]
    for eid in dict.fromkeys(event_ids):
        if eid:
            e = c.execute("""SELECT id,source_id,item_key,revision,observed_at,occurred_at,
                previous_event_id,selected_fields FROM awareness_events WHERE id=?""", (eid,)).fetchone()
            if e["source_id"] in visible:
                item = dict(e)
                item["fields"] = json.loads(item.pop("selected_fields"))
                events[f"e{len(events)+1}"] = item
    attentions = {}
    node_start = 1
    for i, row in enumerate(candidates, 1):
        details = _attention(c, row, visible, node_start)
        attentions[f"a{i}"] = details
        node_start += len(details["nodes"])
    tasks = {}
    for task in dict.fromkeys(a["task_id"] for a in candidates if a["task_id"]):
        record = c.execute("""SELECT id,title,status,version,(SELECT coalesce(max(sequence),0) FROM task_progress
            WHERE task_id=t.id) AS progress_sequence FROM personal_tasks t WHERE id=?""", (task,)).fetchone()
        tasks[f"t{len(tasks)+1}"] = dict(record)
    relevant = {e["source_id"] for e in events.values()} | {r["source_id"] for r in related.values()}
    for item in attentions.values():
        relevant.update(item["source_ids"])
    ordered = sorted(relevant, key=lambda key: (not event_id or key != events["e1"]["source_id"], key))
    selected = {f"s{i}": {**{k: sources[s][k] for k in (
        "id", "version", "status", "last_success", "gap", "last_error", "coverage_from")}, "visible": s in visible}
        for i, s in enumerate(ordered, 1)}
    preference = c.execute("SELECT * FROM assistant_contact_preferences WHERE id=1").fetchone()
    pref = FollowupContactPreferenceSnapshot(preference["window_start"], preference["window_end"], preference["version"])
    main = attentions["a1"] if attention_id else None
    last = main["last_contact"] if main else None
    contact = earliest_contact_at(now, timezone=timezone, preferences=pref,
        contact_after=datetime.fromisoformat(main["contact_after"]) if main and main["contact_after"] else None,
        last_contact=datetime.fromisoformat(last["created_at"]) if last else None,
        min_contact_interval_minutes=main["min_contact_interval_minutes"] if main else None,
        explicit_user_time_due=bool(main and main["report_at"] and main["report_at"] <= stamp(now)))
    return AwarenessInput(check_id=check_id, now=now, timezone=timezone.key, event_id=event_id,
        attention_id=attention_id, trigger_kind="exploration" if exploration_id else "event" if event_id else "watch_due", scheduled_at=due,
        preference_version=pref.version, contact_allowed_at=contact, coverage=state, truncated=truncated,
        events=events, sources=selected, tasks=tasks, attentions=attentions, related=related)
