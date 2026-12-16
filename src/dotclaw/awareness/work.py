"""后台工作的只读投影。一次查询持有同一读快照，不持久化第二份工作状态。"""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import UTC, datetime
from hashlib import sha256
import json
import sqlite3
from typing import TypedDict

from ..background.work_links import attention_visible, check_visible
from ..personal_tasks.notification_access import FollowupAccessDenied
from ..personal_tasks.repository import NotificationNotFound
from .reports import ReportService


class InvalidCursor(ValueError):
    """翻页条件改变或游标损坏。"""


class WorkRefs(TypedDict):
    source_ids: list[str]
    attention_ids: list[str]
    task_ids: list[str]
    links: list[dict]
    unlinked: bool


# 关联只从真实外键推导。到期判断没有触发事件时，按其关注关联来源。
_GRAPH = """
WITH ca AS (
    SELECT check_id,attention_id FROM check_attentions
    UNION SELECT id,attention_id FROM followup_checks WHERE attention_id IS NOT NULL
), cs AS (
    SELECT f.id check_id,e.source_id FROM followup_checks f JOIN awareness_events e ON e.id=f.event_id
    UNION SELECT ca.check_id,s.source_id FROM ca JOIN attention_sources s USING(attention_id)
        JOIN followup_checks f ON f.id=ca.check_id WHERE f.event_id IS NULL
), targets AS (
    SELECT attention_id,source_id FROM attention_sources
    UNION SELECT ca.attention_id,cs.source_id FROM ca JOIN cs USING(check_id)
), links AS (
    SELECT l.job_id,l.execution_id,l.check_id,l.attention_id,coalesce(l.attention_id,ca.attention_id) target,
           coalesce(cs.source_id,t.source_id) source
    FROM awareness_job_links l LEFT JOIN ca ON ca.check_id=l.check_id
    LEFT JOIN cs ON cs.check_id=l.check_id LEFT JOIN targets t ON t.attention_id=l.attention_id
)
"""

_GROUPS = """
SELECT 'source' group_kind,id,grant_id title,status,coalesce(updated_at,last_success,created_at,'') last_at,
       next_due next_at,last_error error_code FROM awareness_sources WHERE owner='personal'
UNION ALL
SELECT 'attention',id,goal,status,updated_at,CASE WHEN report_at IS NULL THEN next_check_at
       WHEN next_check_at IS NULL THEN report_at ELSE min(report_at,next_check_at) END,NULL
       FROM attentions WHERE owner='personal'
UNION ALL
SELECT 'job',id,title,lifecycle,updated_at,next_fire_at,NULL FROM background_jobs
"""

_HISTORY = _GRAPH + """
SELECT 'collection' kind,id,started at,state status,error_code,NULL run_id,NULL event_id,NULL notification_id,
       NULL job_id,NULL execution_id,new_count,NULL summary,NULL attempts_json
FROM awareness_collections WHERE source_id IN (SELECT value FROM json_each(:sources)) AND :collections
UNION ALL
SELECT CASE WHEN strategy='task' THEN 'task_review' ELSE 'event_review' END,id,created_at,state,error_code,
       run_id,event_id,notification_id,NULL,NULL,NULL,
       coalesce(json_extract(decision_json,'$.summary'),json_extract(decision_json,'$.action')),attempts_json
FROM followup_checks WHERE (:group='source' AND id IN (SELECT check_id FROM cs WHERE source_id=:id))
    OR (:group='attention' AND id IN (SELECT check_id FROM ca WHERE attention_id=:id))
UNION ALL
SELECT 'delegation',e.id,e.created_at,coalesce(e.outcome,e.state),e.error_code,e.run_id,NULL,
       n.id,e.job_id,e.id,NULL,NULL,NULL
FROM background_executions e LEFT JOIN notifications n ON n.background_execution_id=e.id
WHERE (:group='job' AND e.job_id=:id) OR EXISTS (
    SELECT 1 FROM links l WHERE l.job_id=e.job_id AND (l.execution_id IS NULL OR l.execution_id=e.id)
    AND ((:group='source' AND l.source=:id) OR (:group='attention' AND l.target=:id)))
"""


class WorkView:
    """在调用方持有的单次连接上重验每个对象，排除无权记录后再计数和分页。"""

    def __init__(self, c: sqlite3.Connection, reports: ReportService):
        self.c = c
        self.reports = reports
        self.access = {}

    def allowed(self, kind, key):
        if (kind, key) not in self.access:
            if kind == "source":
                ok = self.reports.visible(self.c, key)
            elif kind == "attention":
                ok = attention_visible(self.c, key, self.reports.visible)
            elif kind == "check":
                ok = check_visible(self.c, key, self.reports.visible)
            else:
                ok = True
            self.access[kind, key] = ok
        return self.access[kind, key]

    def require(self, kind, key):
        table = {"source": "awareness_sources", "attention": "attentions", "check": "followup_checks",
                 "job": "background_jobs", "collection": "awareness_collections"}[kind]
        row = self.c.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone()
        if not row:
            raise NotificationNotFound(key)
        if kind == "collection":
            kind, key = "source", row["source_id"]
        if not self.allowed(kind, key):
            raise FollowupAccessDenied("当前对象不可见")
        return row

    def refs(self, kind, key, execution=None, *, job_only=False) -> WorkRefs:
        sources, targets, tasks = set(), set(), set()
        links = []
        if kind == "source":
            sources.add(key)
            targets.update(r[0] for r in self.c.execute(_GRAPH +
                "SELECT attention_id FROM targets WHERE source_id=?", (key,)))
        elif kind == "attention":
            targets.add(key)
            sources.update(r[0] for r in self.c.execute(_GRAPH +
                "SELECT source_id FROM targets WHERE attention_id=?", (key,)))
        elif kind == "check":
            targets.update(r[0] for r in self.c.execute(_GRAPH +
                "SELECT attention_id FROM ca WHERE check_id=?", (key,)))
            sources.update(r[0] for r in self.c.execute(_GRAPH +
                "SELECT source_id FROM cs WHERE check_id=?", (key,)))
        else:
            task = self.c.execute("SELECT task_id FROM background_jobs WHERE id=?", (key,)).fetchone()[0]
            if task:
                tasks.add(task)
        column = {"job": "job_id", "attention": "target", "source": "source", "check": "check_id"}[kind]
        rows = self.c.execute(_GRAPH + f"""SELECT * FROM links WHERE {column}=?
            AND (execution_id IS NULL OR (?=0 AND (? IS NULL OR execution_id=?)))
            ORDER BY job_id,execution_id,attention_id,check_id""", (key, job_only, execution, execution))
        linked = False
        seen = set()
        for row in rows:
            linked = True
            if ((row["check_id"] and not self.allowed("check", row["check_id"]))
                    or (row["target"] and not self.allowed("attention", row["target"]))
                    or (row["source"] and not self.allowed("source", row["source"]))):
                continue
            if kind == "job":
                if row["target"]:
                    targets.add(row["target"])
                if row["source"]:
                    sources.add(row["source"])
            identity = tuple(row[:4])
            if identity not in seen:
                seen.add(identity)
                links.append({"job_id": row["job_id"], "execution_id": row["execution_id"],
                              "scope": "execution" if row["execution_id"] else "job",
                              "attention_id": row["attention_id"], "check_id": row["check_id"]})
        targets = sorted(t for t in targets if self.allowed("attention", t))
        tasks.update(r[0] for r in self.c.execute("""SELECT task_id FROM attentions
            WHERE task_id IS NOT NULL AND id IN (SELECT value FROM json_each(?))""", (json.dumps(targets),)))
        return WorkRefs(source_ids=sorted(s for s in sources if self.allowed("source", s)), attention_ids=targets,
                        task_ids=sorted(tasks), links=links, unlinked=kind == "job" and not tasks and not linked)

    def history_rows(self, group, key, refs, before=None, *, collections=True):
        sql = "SELECT * FROM (" + _HISTORY + ") WHERE (:at IS NULL OR (at,id,kind)<(:at,:last,:kind)) ORDER BY at DESC,id DESC,kind DESC"
        params = dict(group=group, id=key, sources=json.dumps(refs["source_ids"]), collections=collections and group != "job")
        params.update(zip(("at", "last", "kind"), before or (None, None, None)))
        for row in self.c.execute(sql, params):
            if row["kind"].endswith("_review") and not self.allowed("check", row["id"]):
                continue
            if row["kind"] == "delegation" and group != "job" and not any(
                link["job_id"] == row["job_id"] and link["execution_id"] in (None, row["id"])
                for link in refs["links"]
            ):
                continue
            yield row

    def group(self, row, refs, executions=None):
        kind, key = row["group_kind"], row["id"]
        # 周期性空检查可达数万条，计数不构造逐条历史对象。
        counts = dict(self.c.execute("""SELECT count(*) collection_count,0 review_count,
            count(*) FILTER(WHERE state='completed' AND new_count=0) unchanged_count,
            max(started) FILTER(WHERE state='completed' AND new_count=0) last_unchanged_at
            FROM awareness_collections WHERE source_id IN (SELECT value FROM json_each(?))""",
            (json.dumps(refs["source_ids"] if kind != "job" else []),)).fetchone())
        runs = set()
        error = row["error_code"]
        for entry in self.history_rows(kind, key, refs, collections=False):
            if executions is not None and entry["execution_id"] not in executions:
                continue
            if entry["kind"].endswith("_review"):
                counts["review_count"] += 1
                runs.update(a["run_id"] for a in json.loads(entry["attempts_json"]))
            elif entry["run_id"]:
                runs.add(entry["run_id"])
            if not error and entry["status"] in ("failed", "interrupted"):
                error = entry["error_code"]
        return {**row, **refs, **counts, "run_count": len(runs), "error_code": error}

    @staticmethod
    def matches(refs, filters):
        return all(not filters.get(k) or filters[k] in refs[k+"s"] for k in ("source_id", "task_id", "attention_id"))

    def history_item(self, row) -> dict:
        result = dict(row)
        result.pop("attempts_json")
        count = result.pop("new_count")
        if row["kind"] == "delegation":
            refs = self.refs("job", row["job_id"], row["id"])
        elif row["kind"] == "collection":
            source = self.c.execute("SELECT source_id FROM awareness_collections WHERE id=?", (row["id"],)).fetchone()[0]
            refs = self.refs("source", source)
            refs["links"] = []
            if row["status"] == "completed":
                result["summary"] = f"新增 {count} 项" if count else "无变化"
        else:
            refs = self.refs("check", row["id"])
        return result | refs

    def detail(self, kind, key):
        row = self.require(kind, key)
        if kind in ("source", "attention"):
            base = self.c.execute("SELECT * FROM (" + _GROUPS + ") WHERE group_kind=? AND id=?", (kind, key)).fetchone()
            item = self.group(base, self.refs(kind, key))
            actions = []
            if kind == "attention":
                fields = ("kind", "goal", "task_id", "progress_summary", "report_at", "next_check_at",
                          "end_condition", "expected_result", "waiting_for", "expected_at", "latest_basis")
                if row["kind"] == "watch" and row["status"] == "active":
                    actions.append("close")
            else:
                fields = ("interval", "last_success", "coverage_from")
                item["gap"] = bool(row["gap"])
                if row["status"] != "stopped" and self.reports.can_manage(row):
                    actions.append("stop")
                    if self.can_retry_source(row):
                        actions.append("retry")
            return item | {k: row[k] for k in fields} | {"version": row["version"], "actions": actions}
        base = dict(id=key, error_code=row["error_code"], status=row["state"], job_id=None, execution_id=None)
        if kind == "collection":
            fields = ("page_count", "item_count", "new_count", "started", "finished", "trigger", "source_version")
            events = [dict(id=e[0], fields={k: v[:240] for k, v in json.loads(e[1]).items() if k != "url"},
                           status=e[2]) for e in self.c.execute(
                "SELECT id,selected_fields,status FROM awareness_events WHERE collection_id=? ORDER BY observed_at,id", (key,))]
            coverage = self.c.execute("""SELECT coverage_from,last_success,gap,status FROM awareness_sources
                WHERE id=?""", (row["source_id"],)).fetchone()
            base.update(kind="collection", at=row["started"], run_id=None, event_id=None, notification_id=None,
                        summary=None, events=events, due=row["due"], current_coverage=dict(coverage))
            item = self.refs("source", row["source_id"])
            item["links"] = []
        else:
            fields = ("attempt", "trigger_kind", "retry_at", "relation_kind", "run_id", "event_id", "notification_id")
            prior = row["prior_check_id"]
            attempts = [{k: a[k] for k in ("attempt", "run_id", "outcome")} for a in json.loads(row["attempts_json"])]
            decision = json.loads(row["decision_json"] or "{}")
            base.update(kind="task_review" if row["strategy"] == "task" else "event_review", at=row["created_at"],
                        summary=decision.get("summary") or decision.get("action"), attempts=attempts,
                        coverage=json.loads(row["input_json"] or "{}").get("coverage"),
                        prior_check_id=prior if prior and self.allowed("check", prior) else None,
                        actions=["retry"] if can_retry_check(row) else [])
            item = self.refs("check", key)
        return item | base | {k: row[k] for k in fields}

    def can_retry_source(self, row):
        if (row["status"] == "stopped" or not row["last_error"] or row["last_error"] == "invalid_cursor"
                or row["next_due"] and datetime.fromisoformat(row["next_due"]) > datetime.now(UTC)):
            return False
        return not self.c.execute("SELECT 1 FROM awareness_collections WHERE source_id=? AND state='running'",
                                  (row["id"],)).fetchone()

    def page(self, group=None, key=None, *, cursor=None, limit=20, **filters):
        scope = sha256(json.dumps([group, key, filters], sort_keys=True).encode()).hexdigest()
        before = None
        if cursor:
            try:
                token, at, last, category = json.loads(urlsafe_b64decode(cursor))
                if token != scope or not all(isinstance(x, str) for x in (at, last, category)):
                    raise InvalidCursor("游标与筛选条件不匹配")
                before = at, last, category
            except (TypeError, ValueError) as exc:
                raise InvalidCursor("游标无效，请重新查询") from exc
        for field, kind in (("source_id", "source"), ("attention_id", "attention")):
            if filters.get(field):
                self.require(kind, filters[field])
        history = group and group != "task"
        if history:
            self.require(group, key)
            rows = self.history_rows(group, key, self.refs(group, key), before)
        else:
            params = dict(task=key if group == "task" else None, status=filters.get("status"))
            params.update(zip(("at", "last", "category"), before or (None, None, None)))
            rows = self.c.execute("SELECT * FROM (" + _GROUPS + """)
                WHERE (:at IS NULL OR (last_at,id,group_kind)<(:at,:last,:category))
                AND (:task IS NULL OR (group_kind='attention' AND id IN (
                    SELECT id FROM attentions WHERE task_id=:task)))
                AND (:status IS NULL OR status=:status)
                ORDER BY last_at DESC,id DESC,group_kind DESC""", params)
        items = []
        position = None
        for row in rows:
            if filters.get("status") and row["status"] != filters["status"]:
                continue
            work_type = filters.get("type")
            if history:
                category = row["kind"]
                if work_type and category != work_type:
                    continue
                if filters.get("execution_id") and row["execution_id"] != filters["execution_id"]:
                    continue
                item = self.history_item(row)
                at = row["at"]
            else:
                category = row["group_kind"]
                at = row["last_at"]
                if work_type and category not in {"collection": ("source",), "delegation": ("job",),
                        "task_review": ("attention",), "event_review": ("source", "attention")}[work_type]:
                    continue
                if not self.allowed(category, row["id"]):
                    continue
                if category == "attention" and work_type:
                    target = self.c.execute("SELECT kind FROM attentions WHERE id=?", (row["id"],)).fetchone()[0]
                    if work_type == "task_review" and target != "task_progress":
                        continue
                    if work_type == "event_review" and target == "task_progress" and not self.c.execute(_GRAPH +
                        """SELECT 1 FROM ca JOIN followup_checks f ON ca.check_id=f.id
                        WHERE ca.attention_id=? AND f.strategy='awareness'""", (row["id"],)).fetchone():
                        continue
                item = self.refs(category, row["id"])
            if filters.get("unlinked") and not item["unlinked"]:
                continue
            if not self.matches(item, filters):
                continue
            executions = None
            if category == "job" and any(filters.get(k) for k in ("source_id", "task_id", "attention_id")):
                # 组级匹配不能把第一轮的来源和第二轮的关注拼成一次命中。
                job = row["id"]
                if not self.matches(self.refs("job", job, job_only=True), filters):
                    candidates = {link["execution_id"] for link in item["links"] if link["execution_id"]}
                    matching = {e: refs for e in candidates if self.matches(refs := self.refs("job", job, e), filters)}
                    executions = set(matching)
                    if not executions:
                        continue
                    item["task_ids"] = sorted({key for refs in matching.values() for key in refs["task_ids"]})
                    item["source_ids"] = sorted({key for refs in matching.values() for key in refs["source_ids"]})
                    item["attention_ids"] = sorted({key for refs in matching.values() for key in refs["attention_ids"]})
                    item["links"] = [link for link in item["links"] if not link["execution_id"]
                                     or link["execution_id"] in executions]
            if len(items) == limit:
                token = urlsafe_b64encode(json.dumps(position).encode()).decode()
                return {"items": items, "next_cursor": token}
            if group == "task":
                item = self.detail("attention", row["id"])
            elif not history:
                item = self.group(row, item, executions)
            items.append(item)
            position = scope, at, row["id"], category
        return {"items": items, "next_cursor": None}


def can_retry_check(row):
    return row["strategy"] == "awareness" and row["state"] == "failed" and row["retry_at"] is None
