"""对照候选副本和停写现场。只输出受影响动作的类别和本机记录号，不重放动作。"""

from __future__ import annotations

import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..assistant.history.repository import embedding_plan
from ..personal_tasks.models import is_overdue
from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from ..runtime.adapters._file_support import migration_ready
from ..runtime.application.ports import RunPersistenceError
from .backup import read_record, source_state
from .integrity import readonly_db, runtime_facts, snapshot_db, validate_migration, validate_usage
from .inventory import PROGRAM, Installation, MaintenanceError, fingerprint
from .schema import VERSION

# 首轮驱动会认领的工作。可自动重试、结果未知的记录都要逐项确认。
_ACTIONS = {
    "turn": "SELECT run_id FROM assistant_turns WHERE phase IN ('preparing','active')",
    "batch": "SELECT run_id FROM assistant_history_batches WHERE state IN ('prepared','running')",
    "execution": "SELECT id FROM background_executions WHERE state!='settled'",
    "control": "SELECT request_id FROM background_control_requests WHERE status IN ('pending','claimed')",
    "followup": """SELECT id FROM followup_checks WHERE state IN ('pending','running')
                   OR (state='failed' AND retry_at IS NOT NULL AND attempt<3)""",
    "event": "SELECT id FROM awareness_events WHERE status IN ('pending','claimed')",
    "collecting": "SELECT id FROM awareness_collections WHERE state='running'",
    "delivery": "SELECT claim_id FROM notification_deliveries WHERE status='attempted'",
}
_SCHEDULES = {
    "reminder": """SELECT r.id,r.next_fire_at,r.*,t.version,t.status FROM task_reminders r
                   JOIN personal_tasks t ON r.task_id=t.id WHERE r.status='active'""",
    "job": "SELECT id,next_fire_at,* FROM background_jobs WHERE lifecycle='active' AND next_fire_at IS NOT NULL",
    "attention": "SELECT id,next_check_at,* FROM attentions WHERE status='active' AND next_check_at IS NOT NULL",
    "report": "SELECT id,report_at,* FROM attentions WHERE status='active' AND report_at IS NOT NULL",
    "collection": "SELECT id,next_due,* FROM awareness_sources WHERE status IN ('active','baselining') AND next_due IS NOT NULL",
}
_REACTIVATABLE = {
    "request": """SELECT * FROM assistant_requests
                  WHERE status IN ('awaiting_input','awaiting_confirmation')""",
    "raw_turn": """SELECT id,raw_revision FROM assistant_turns
                   WHERE phase='ended' AND fragment_state='pending'""",
    # 跟进首次发现依据事务本身。若现场已有处置或修改，不能还原成可再次发现的旧事件。
    "event_review": """SELECT t.id,t.version,t.status,t.planning_json FROM personal_tasks t
                       WHERE t.status IN ('pending','in_progress')
                         AND json_extract(t.planning_json,'$.kind')='event'
                         AND json_type(t.planning_json,'$.event_time')='object'
                         AND NOT EXISTS(SELECT 1 FROM attentions a
                                        WHERE a.kind='task_progress' AND a.task_id=t.id)""",
    "fragment": """SELECT id,raw_revision,process_state FROM assistant_history_fragments
                   WHERE process_state IN ('claimed','pending','deferred')""",
    "rebuild": "SELECT topic_id,target_revision,cursor FROM assistant_topic_rebuilds WHERE state IN ('pending','running')",
}
_RECEIPTS = {
    "request": "SELECT id,status,version FROM assistant_requests",
    "operation": "SELECT operation_key,arguments_hash FROM assistant_operations",
    "task": "SELECT id,version FROM personal_tasks",
    "reminder": "SELECT id,version FROM task_reminders",
    "calendar": "SELECT id,version FROM calendar_preferences",
    "execution": "SELECT id,state FROM background_executions",
    "turn": "SELECT run_id,phase,raw_revision,fragment_state FROM assistant_turns",
    "attention": "SELECT id,status,version FROM attentions",
    "check": "SELECT id,state,attempt,run_id FROM followup_checks",
    "occurrence": "SELECT id,outcome FROM reminder_occurrences",
    "notification": "SELECT id,read_at FROM notifications WHERE kind!='operations'",
    "delivery": "SELECT claim_id,status FROM notification_deliveries",
    "change": "SELECT operation_key,action FROM background_operations",
    "collection": "SELECT id,state FROM awareness_collections",
    "event": "SELECT id,status FROM awareness_events",
    "batch": "SELECT run_id,state FROM assistant_history_batches",
    "control": "SELECT request_id,status FROM background_control_requests",
}


def staged_work(data: Path, validation: dict) -> dict:
    """暂存只统计副本中的未决工作，跨代结构无法直接读取，现场对账留到停写审阅。"""
    pending = None
    if validation["schema"] == VERSION:
        with closing(readonly_db(data.resolve() / "business")) as db:
            pending = {kind: sum(1 for _ in db.execute(query)) for kind, query in _ACTIONS.items()}
    return {"runtime": validation["risks"], "pending": pending, "reconciled": False,
            "requires_review": ["reactivation", "due_work", "index", "usage_loss"]}


def _action_diff(previous: sqlite3.Connection, now: sqlite3.Connection, at: datetime, timezone: ZoneInfo) -> dict:
    risks: list[dict] = []
    added: dict[str, list[str]] = {}
    schedules: list[dict] = []
    for kind, query in _RECEIPTS.items():
        missing = set(map(tuple, now.execute(query))) - set(map(tuple, previous.execute(query)))
        if missing:
            added[kind] = sorted(str(row[0]) for row in missing)
    for kind, query in _ACTIONS.items():
        # 两端都要看。不能通过退回更早的备份抹掉现场尚未查清的执行或发送结果。
        for ident in sorted({row[0] for db in (previous, now) for row in db.execute(query)}):
            risks.append({"kind": kind, "id": ident})
    for kind, query in _REACTIVATABLE.items():
        # 不能把已处理的请求或历史工作变回待处理，也不能恢复旧草案并让用户再次确认。
        for row in sorted(set(map(tuple, previous.execute(query))) - set(map(tuple, now.execute(query)))):
            risks.append({"kind": kind, "id": row[0]})
    for kind, query in _SCHEDULES.items():
        live = set(map(tuple, now.execute(query)))
        for row in previous.execute(query):
            # 日期相同也可能已经更换执行指令、授权、规则或关联任务。
            ident, due = row[:2]
            item = {"kind": kind, "id": ident, "due": due}
            instant = datetime.fromisoformat(due)
            if instant.tzinfo is None or tuple(row) not in live or instant <= at:
                risks.append(item)
            else:
                schedules.append(item)
    # 启动扫描还会为未设显式提醒的过期事务生成汇总。沿用原时区与现时区的截止判定。
    scan = previous.execute("SELECT last_scan_at,timezone FROM reminder_scan_state WHERE id=1").fetchone()
    if scan and scan["last_scan_at"]:
        last, zone = datetime.fromisoformat(scan["last_scan_at"]), ZoneInfo(scan["timezone"])
        for row in previous.execute("""SELECT * FROM personal_tasks WHERE status IN ('pending','in_progress')
                                       AND deadline_kind IS NOT NULL"""):
            task = SqlitePersonalTaskRepository._row_to_task(row)
            if is_overdue(task, at, timezone) and not is_overdue(task, last, zone):
                risks.append({"kind": "overdue_summary", "id": task.id})
    # 已读、已取代、改过延迟时间或已投递的旧通知都不能再次出现在可发送队列。
    unread = """SELECT * FROM notifications WHERE read_at IS NULL AND superseded_at IS NULL
                AND kind!='operations'"""
    live_unread = set(map(tuple, now.execute(unread)))
    receipts = "SELECT notification_id,channel,claim_id,status,attempt_count FROM notification_deliveries"
    changed = {r[0] for r in set(map(tuple, now.execute(receipts))) - set(map(tuple, previous.execute(receipts)))}
    for row in previous.execute(unread):
        if tuple(row) not in live_unread or row["id"] in changed:
            risks.append({"kind": "delivery", "id": row["id"]})
    for row in previous.execute("SELECT id,grant_fingerprint,grant_id,status FROM awareness_sources WHERE status!='stopped'"):
        live = now.execute("SELECT grant_fingerprint,grant_id,status FROM awareness_sources WHERE id=?", (row[0],)).fetchone()
        if live is None or tuple(live) != tuple(row)[1:]:
            risks.append({"kind": "binding", "id": row[0]})
    return {"actions": risks, "new_records": added, "schedules": schedules}


def _search_risk(db: sqlite3.Connection, ledger: Path, since: str) -> str | None:
    """整理领取前已做的向量检索没有批次回执，不能把同一片段当作从未检索。"""
    if not ledger.is_file():
        return "unknown"
    with closing(readonly_db(ledger)) as usage:
        enabled, unchecked = usage.execute("SELECT enabled_at,unchecked_since FROM usage_meta").fetchone()
        if enabled > since or unchecked or usage.execute(
                "SELECT 1 FROM usage_gaps WHERE ended_at IS NULL OR ended_at>=? LIMIT 1", (since,)).fetchone():
            return "unknown"
        for table in ("attempts", "logical_calls"):
            for row in usage.execute(f"""SELECT DISTINCT business_ref FROM {table}
                    WHERE origin='assistant_history' AND run_id IS NULL AND embedding_kind='history_search'
                    AND started_at>=?""", (since,)):
                if not db.execute("SELECT 1 FROM assistant_history_batches WHERE id=?", (row[0],)).fetchone():
                    return "unclaimed"
    return None


def _index_risks(install: Installation, before: sqlite3.Connection, now: sqlite3.Connection, diff: dict,
                 saved_usage: Path, live_usage: Path) -> None:
    """首启会重配已就绪概要的索引。即使旧行并非待处理，模型、版本或维度变化也会再次付费。"""
    # 即使没有待索引概要，宿主仍要装配路由器。先做与启动相同的本地结构核对。
    routes = install.static_routes()
    topics = before.execute("SELECT id FROM assistant_topics WHERE assistant_id='personal' AND summary_state='ready'").fetchall()
    # 未分片原文也会在首次启动时生成可领取的片段。检索先于领取，要看两端的计量证据。
    waiting = before.execute("""SELECT t.id, t.finished_at FROM assistant_turns t
        WHERE t.assistant_id='personal' AND t.phase='ended' AND (t.fragment_state='pending' OR
          (t.fragment_state='ready' AND EXISTS (SELECT 1 FROM assistant_history_fragments f
            WHERE f.turn_id=t.id AND f.process_state='pending')))
        ORDER BY julianday(t.finished_at),t.id LIMIT 1""").fetchone()
    if not topics and not waiting:
        return
    if install.binding == "desktop":
        path = install.state / "desktop-index.json"
        record = read_record(path) if path.is_file() else {}
        key = record.get("key")
        if (record.get("binding") != install.credentials_boundary() or not isinstance(key, str)
                or record.get("dimensions") != (install.embedding_dimensions if key else 0)):
            key = None
    else:
        route = routes.get("embedding")
        key = (route[0] if route else "") if route is not None else None
    if key is None or "${" in key:
        if waiting:
            diff["actions"].append({"kind": "history_search", "id": waiting[0], "outcome": "unknown"})
        diff["actions"].extend({"kind": "index", "id": row[0], "outcome": "unknown"} for row in topics)
        return
    dimensions = install.embedding_dimensions if key else 0
    diff["index_proof"] = fingerprint([key, dimensions])
    if not key:
        return
    if waiting:
        from .usage_query import stamp

        since = stamp(waiting[1])
        risk = ("unknown" if (install.state / "usage-unverified.json").exists() else
                _search_risk(now, live_usage, since) or _search_risk(before, saved_usage, since))
        if risk:
            diff["actions"].append({"kind": "history_search", "id": waiting[0], "outcome": risk})
    live = {(topic, version): state for topic, version, _, state in embedding_plan(now, "personal", key, dimensions)}
    for topic, version, _, state in embedding_plan(before, "personal", key, dimensions):
        if state == "pending":
            outcome = "completed" if live.get((topic, version)) == "ready" else "unknown"
            diff["actions"].append({"kind": "index", "id": topic, "outcome": outcome})


def _usage_loss(live: Path, incoming: Path) -> dict | None:
    """按调用、尝试和缺口核对将消失或被旧状态覆盖的事实，不输出调用编号或金额。"""
    counts = {}
    starts, ends = [], []
    with closing(readonly_db(live)) as db:
        validate_usage(db)
        db.execute("ATTACH DATABASE ? AS incoming", (incoming.as_uri() + "?mode=ro&immutable=1",))
        if db.execute("""SELECT enabled_at FROM main.usage_meta
                         EXCEPT SELECT enabled_at FROM incoming.usage_meta""").fetchone():
            raise MaintenanceError("usage_mismatch")
        # 异常退出时，尝试和终态都可能未写入。不能用旧库的干净关闭覆盖现场未结清的水位。
        unchecked = db.execute("SELECT unchecked_since FROM main.usage_meta").fetchone()[0]
        if unchecked:
            starts.append(unchecked)
        for table, finish in (("logical_calls", "finished_at"), ("attempts", "ended_at"), ("usage_gaps", "ended_at")):
            # 相同 ID 但结算不同也会丢失已知费用。两个表均经相同版本的结构检查。
            count, first, last = db.execute(f"""
                SELECT count(*), min(started_at), max(coalesce({finish}, started_at)) FROM (
                    SELECT * FROM main.{table} EXCEPT SELECT * FROM incoming.{table}
                )""").fetchone()
            counts[table] = count
            if count:
                starts.append(first)
                ends.append(last)
    if not starts:
        return None
    return {**counts, "started_at": min(starts), "ended_at": None if unchecked else max(ends)}


def compare(install: Installation, folder: Path, manifest: dict, at: datetime) -> dict:
    """拒绝旧权限、新到期工作、未决外部结果和跨安装还原。缺失现场证据时不发确认。"""
    if (manifest["program"] != PROGRAM or manifest["validation"]["schema"] != VERSION
            or manifest["installation"] != install.identity):
        raise MaintenanceError("incompatible_snapshot")
    source = source_state(install)
    if source["binding"] != manifest["source"]["binding"]:
        raise MaintenanceError("binding_changed")
    data = folder / "data"
    if not migration_ready(data / "sessions", data / "runtime", original=(install.sessions, install.runtime)):
        raise MaintenanceError("migration_binding")
    live_files, incoming = source["files"], manifest["members"]
    if ("usage" in live_files) != ("usage" in incoming):
        raise MaintenanceError("usage_mismatch")
    for key in ("web", *install.reference):
        def belongs(name: str) -> bool:
            return name == key or name.startswith(key + "/")
        if ({k: v for k, v in live_files.items() if belongs(k)}
                != {k: v for k, v in incoming.items() if belongs(k)}):
            raise MaintenanceError("permissions_changed")
    with tempfile.TemporaryDirectory() as temp:
        current = Path(temp) / "business"
        snapshot_db(install.database, current)
        validate_migration(install.sessions, install.runtime, current, original=(install.sessions, install.runtime))
        loss = None
        usage = Path(temp) / "usage"
        if "usage" in incoming:
            snapshot_db(install.usage, usage)
            loss = _usage_loss(usage, data / "usage")
        with closing(readonly_db(data / "business")) as before, closing(readonly_db(current)) as now:
            if now.execute("PRAGMA user_version").fetchone()[0] != VERSION:
                raise MaintenanceError("incompatible_installation")
            diff = _action_diff(before, now, at.astimezone(UTC), ZoneInfo(install.timezone))
            _index_risks(install, before, now, diff, data / "usage", usage)
        if loss:
            diff["usage_loss"] = loss
    # 不能只看目录时间。给用户列出会随切换丢失的审批、工具和记忆提交回执。
    try:
        _, _, saved = runtime_facts(data / "runtime", data / "sessions")
        _, risks, live = runtime_facts(install.runtime, install.sessions)
    except RunPersistenceError as error:
        raise MaintenanceError("invalid_dataset") from error
    for kind, records in live.items():
        changed = sorted({ident for ident, _ in records - saved[kind]})
        if changed:
            diff["new_records"][kind] = changed
    diff["changed_runs"] = sorted({
        name.split("/")[2] for name in live_files
        if name.startswith("runtime/runs/") and live_files[name] != incoming.get(name)
    })
    diff["changed_files"] = sum(live_files.get(key) != manifest["source"]["files"].get(key)
                                for key in live_files.keys() | manifest["source"]["files"].keys())
    diff["risks"] = sorted(set(risks) | set(manifest["validation"]["risks"]))
    diff["source_digest"] = fingerprint(source)
    return diff
