"""事务持续跟进的 SQLite 迁移与仓储。"""

import asyncio
import hashlib
from dataclasses import asdict, replace
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4
from zoneinfo import ZoneInfo

from .followup_models import (ExternalFact, FollowupCheckContextV3, AppliedFollowupCheck, FollowupArrangementSnapshot, FollowupCheck, InvalidFollowupDecision,
    FollowupCheckAttempt, FollowupCheckContext, FollowupCheckState, FollowupContactPreferenceSnapshot,
    FollowupContactSnapshot, FollowupDecision, FollowupDecisionV2, FollowupDetail, FollowupProgress, FollowupReportKind, FollowupSource, FollowupSourceKind,
    FollowupSkip, FollowupTaskSnapshot, FollowupStatus, FollowupStopReason, FollowupWaiting, FollowupReminderCoverage, FollowupNodeKind, FollowupMode, FollowupNextContact, JSONValue)
from .notification_access import EFFECTIVE_CONTACT_SQL, Visibility, followup_visible
from .models import PersonalTask, PersonalTaskStatus, ReminderChange, TaskDeadline
from .repository import PersonalTaskNotFound, PersonalTaskStorageError, PersonalTaskVersionConflict
from .service import InvalidPersonalTaskInput
from .followup_rules import earliest_contact_at, event_basis_ref, last_event_day, make_checkpoint, normalize_event_contact_key, task_checkpoints


if TYPE_CHECKING:
    from ..awareness.review_store import ReviewStore


# 准备、重试和提交共用同一联系历史，避免已替代的未送达询问占用联系依据或间隔。
_TASK_CONTACTS_SQL = f"""FROM notifications n JOIN followup_checks fc ON fc.id=n.followup_check_id
    WHERE fc.strategy='task' AND fc.task_id=? AND n.kind='followup' AND {EFFECTIVE_CONTACT_SQL}"""


def migrate_followup_schema(connection: sqlite3.Connection) -> None:
    """在外层数据库事务中创建 v5 表并扩展通知历史。"""
    from ..assistant.sqlite_repository import migrate_followup_request_kind
    migrate_followup_request_kind(connection)
    operation_rows = connection.execute("SELECT operation_key,session_id,run_id,call_id,tool_name,arguments_hash,request_id,result_json,created_at FROM assistant_operations").fetchall()
    connection.execute("DROP INDEX IF EXISTS idx_assistant_operations_session_run_created")
    connection.execute("ALTER TABLE assistant_operations RENAME TO assistant_operations_v4")
    connection.execute("CREATE TABLE assistant_operations(operation_key TEXT PRIMARY KEY NOT NULL,session_id TEXT NOT NULL,run_id TEXT,call_id TEXT,tool_name TEXT NOT NULL,arguments_hash TEXT NOT NULL,request_id TEXT,result_json TEXT NOT NULL,created_at TEXT NOT NULL,origin TEXT NOT NULL CHECK((origin='tool' AND run_id IS NOT NULL AND call_id IS NOT NULL) OR (origin='web' AND request_id IS NOT NULL AND run_id IS NULL AND call_id IS NULL)))")
    connection.executemany("INSERT INTO assistant_operations(operation_key,session_id,run_id,call_id,tool_name,arguments_hash,request_id,result_json,created_at,origin) VALUES(?,?,?,?,?,?,?,?,?,'tool')", [tuple(row) for row in operation_rows])
    connection.execute("DROP TABLE assistant_operations_v4")
    connection.execute("CREATE INDEX idx_assistant_operations_session_run_created ON assistant_operations(session_id,run_id,created_at,operation_key)")
    for statement in (
        "CREATE TABLE task_progress(id TEXT PRIMARY KEY,task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,sequence INTEGER NOT NULL CHECK(sequence>0),summary TEXT NOT NULL CHECK(length(summary)<=2000),blocker TEXT CHECK(blocker IS NULL OR length(blocker)<=1000),report TEXT NOT NULL CHECK(report IN ('updated','not_done','completed','cancelled')),source_json TEXT NOT NULL,quote TEXT NOT NULL CHECK(length(quote)<=1000),operation_key TEXT NOT NULL UNIQUE,operation_hash TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(task_id,sequence))",
        "CREATE TABLE task_followups(task_id TEXT PRIMARY KEY REFERENCES personal_tasks(id) ON DELETE CASCADE,status TEXT NOT NULL CHECK(status IN ('active','stopped')),stop_reason TEXT,agreement TEXT NOT NULL,source_json TEXT NOT NULL,waiting TEXT NOT NULL CHECK(waiting IN ('checkpoint','user','none')),checkpoints_json TEXT NOT NULL,next_check_at TEXT,contact_after TEXT,min_contact_interval_minutes INTEGER CHECK(min_contact_interval_minutes IS NULL OR min_contact_interval_minutes>0),consecutive_not_done INTEGER NOT NULL CHECK(consecutive_not_done>=0),version INTEGER NOT NULL CHECK(version>0),created_at TEXT NOT NULL,updated_at TEXT NOT NULL,CHECK((status='stopped' AND waiting='none' AND checkpoints_json='[]' AND next_check_at IS NULL) OR status='active'))",
        "CREATE INDEX idx_followups_due ON task_followups(status,next_check_at)",
    ):
        connection.execute(statement)
    members = connection.execute("SELECT * FROM notification_members").fetchall()
    deliveries = connection.execute("SELECT * FROM notification_deliveries").fetchall()
    connection.execute("DROP INDEX IF EXISTS idx_members_task")
    connection.execute("DROP INDEX IF EXISTS idx_notifications_read")
    connection.execute("""CREATE TABLE notifications_v5(id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL CHECK(kind IN ('reminder','recovery_summary','followup')),occurrence_id TEXT UNIQUE REFERENCES reminder_occurrences(id) ON DELETE CASCADE,followup_check_id TEXT UNIQUE REFERENCES followup_checks(id) ON DELETE SET NULL,contact_keys_json TEXT,superseded_at TEXT,created_at TEXT NOT NULL,read_at TEXT,title TEXT NOT NULL,body TEXT NOT NULL,CHECK((kind='reminder')=(occurrence_id IS NOT NULL)),CHECK(kind!='followup' OR contact_keys_json IS NOT NULL),CHECK(followup_check_id IS NULL OR kind='followup'),CHECK(kind='followup' OR (contact_keys_json IS NULL AND superseded_at IS NULL)))""")
    connection.execute("""CREATE TABLE followup_checks(id TEXT PRIMARY KEY,task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,node_id TEXT NOT NULL,due_node_ids_json TEXT NOT NULL,scheduled_at TEXT NOT NULL,task_version INTEGER NOT NULL,followup_version INTEGER NOT NULL,progress_sequence INTEGER NOT NULL,state TEXT NOT NULL CHECK(state IN ('pending','running','applied','failed','stale')),attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 3),run_id TEXT,input_json TEXT,request_json TEXT,attempts_json TEXT NOT NULL,decision_json TEXT,notification_id INTEGER UNIQUE REFERENCES notifications_v5(id) ON DELETE SET NULL,retry_at TEXT,error_code TEXT,error_message TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,UNIQUE(task_id,node_id))""")
    connection.execute("CREATE INDEX idx_followup_checks_state ON followup_checks(state,retry_at,scheduled_at)")
    connection.execute("CREATE TABLE assistant_contact_preferences(id INTEGER PRIMARY KEY CHECK(id=1),window_start TEXT NOT NULL,window_end TEXT NOT NULL,version INTEGER NOT NULL CHECK(version>0),updated_at TEXT NOT NULL)")
    connection.execute("CREATE TABLE assistant_input_links(input_message_id TEXT PRIMARY KEY,session_id TEXT NOT NULL,notification_id INTEGER REFERENCES notifications_v5(id) ON DELETE SET NULL,created_at TEXT NOT NULL)")
    connection.execute("INSERT INTO notifications_v5(id,kind,occurrence_id,created_at,read_at,title,body) SELECT id,kind,occurrence_id,created_at,read_at,title,body FROM notifications")
    connection.execute("ALTER TABLE notification_members RENAME TO notification_members_v4")
    connection.execute("ALTER TABLE notification_deliveries RENAME TO notification_deliveries_v4")
    connection.execute("ALTER TABLE notifications RENAME TO notifications_v4")
    connection.execute("ALTER TABLE notifications_v5 RENAME TO notifications")
    connection.execute("DROP TABLE notifications_v4")
    connection.execute("CREATE TABLE notification_members(notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,task_id TEXT NOT NULL REFERENCES personal_tasks(id) ON DELETE CASCADE,title_snapshot TEXT NOT NULL,missed INTEGER NOT NULL CHECK(missed IN (0,1)),overdue INTEGER NOT NULL CHECK(overdue IN (0,1)),PRIMARY KEY(notification_id,task_id))")
    connection.executemany("INSERT INTO notification_members VALUES(?,?,?,?,?)", [tuple(row) for row in members])
    connection.execute("DROP TABLE notification_members_v4")
    connection.execute("""CREATE TABLE notification_deliveries(notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,channel TEXT NOT NULL,claim_id TEXT NOT NULL UNIQUE,status TEXT NOT NULL CHECK(status IN ('attempted','accepted','failed','skipped')),attempted_at TEXT NOT NULL,reported_at TEXT,error TEXT,attempt_count INTEGER NOT NULL DEFAULT 1 CHECK(attempt_count>0),PRIMARY KEY(notification_id,channel))""")
    connection.executemany("INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at,reported_at,error) VALUES(?,?,?,?,?,?,?)", [tuple(row[:7]) for row in deliveries])
    connection.execute("DROP TABLE notification_deliveries_v4")
    connection.execute("INSERT INTO assistant_contact_preferences(id,window_start,window_end,version,updated_at) VALUES(1,'09:00','20:00',1,?)", (datetime.now(UTC).isoformat(),))
    connection.execute("CREATE INDEX idx_members_task ON notification_members(task_id)")
    connection.execute("CREATE INDEX idx_notifications_read ON notifications(read_at,id)")
    violations = connection.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise sqlite3.IntegrityError("v5 迁移产生外键错误")


def validate_followup_schema(connection: sqlite3.Connection, *, schema_version: int = 6) -> None:
    followup_columns = "task_id,status,stop_reason,agreement,source_json,waiting,checkpoints_json,next_check_at,contact_after,min_contact_interval_minutes,consecutive_not_done,version,created_at,updated_at"
    if schema_version >= 6:
        followup_columns += ",mode,discovery_basis,next_action_reason,review_basis,review_count"
    for table, columns in {
        "task_progress": "id,task_id,sequence,summary,blocker,report,source_json,quote,operation_key,operation_hash,created_at",
        "task_followups": followup_columns,
        "followup_checks": "id,task_id,node_id,due_node_ids_json,scheduled_at,task_version,followup_version,progress_sequence,state,attempt,run_id,input_json,request_json,attempts_json,decision_json,notification_id,retry_at,error_code,error_message,created_at,updated_at",
        "assistant_contact_preferences": "id,window_start,window_end,version,updated_at",
        "assistant_input_links": ("input_message_id,assistant_id,notification_id,created_at" if schema_version >= 8
                                  else "input_message_id,session_id,notification_id,created_at"),
        "notifications": "followup_check_id,contact_keys_json,superseded_at",
        "notification_deliveries": "attempt_count",
    }.items():
        if schema_version >= 11 and table in {"task_followups", "followup_checks"}:
            # v11 将安排移到 attentions，并由关注模块核验新的检查表。
            continue
        connection.execute(f"SELECT {columns} FROM {table} LIMIT 0")


def visible_detail(c: sqlite3.Connection, detail: FollowupDetail, visible: Visibility | None) -> FollowupDetail:
    """按当前读者过滤回执快照，不用今天的业务状态替代当时的跟进事实。"""
    from ..background.work_links import attention_visible

    contacts = tuple(item for item in detail.recent_contacts if followup_visible(c, item.notification_id, visible))
    arrangement = detail.arrangement
    error = detail.recent_error
    if arrangement and (len(contacts) != len(detail.recent_contacts)
                        or not attention_visible(c, f"task:{detail.task.id}", visible or (lambda *_: False))):
        # 模型生成的等待理由、复查目的和异常详情也可能复述来源内容。
        nodes = tuple(replace(n, purpose="复查进展") if n.kind == FollowupNodeKind.REVIEW else n
                      for n in arrangement.checkpoints)
        arrangement = replace(arrangement, next_action_reason=None, checkpoints=nodes)
        if error:
            error = (error[0], "检查失败，当前无权查看详细依据")
    return replace(detail, recent_contacts=contacts, arrangement=arrangement, recent_error=error)


class SqliteFollowupRepository:
    def __init__(self, db_path: Path, *, connection: sqlite3.Connection | None = None,
                 review_store: "ReviewStore | None" = None, visible: Visibility | None = None):
        self._review_store = review_store
        self._visible = visible
        self._db_path = db_path
        self._connection = connection

    @contextmanager
    def _scope(self, write: bool = False):
        connection = self._connection
        owned = connection is None
        if connection is None:
            connection = sqlite3.connect(self._db_path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        if owned:
            connection.execute("PRAGMA foreign_keys=ON")
        try:
            if owned:
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            if owned and connection.in_transaction:
                connection.execute("COMMIT")
        except BaseException:
            if owned and connection.in_transaction:
                connection.rollback()
            raise
        finally:
            if owned:
                connection.close()

    @staticmethod
    def _stamp(value: datetime | None) -> str | None:
        return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z") if value else None

    @staticmethod
    def _dt(value: str | None) -> datetime | None:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC) if value else None

    async def list_due(self, *, now: datetime, limit: int = 20) -> tuple[str, ...]:
        return await asyncio.to_thread(self._list_due, now, limit)

    async def discover_observations(self, *, now: datetime, timezone: ZoneInfo, limit: int = 20) -> tuple[str, ...]:
        return await asyncio.to_thread(self._discover_observations, now, limit, timezone)

    def _discover_observations(self, now: datetime, limit: int, timezone: ZoneInfo) -> tuple[str, ...]:
        if limit <= 0:
            return ()
        limit = min(limit, 20)
        now = now.astimezone(UTC)
        with self._scope(True) as c:
            rows = c.execute(
                "SELECT t.* FROM personal_tasks t WHERE t.status IN ('pending','in_progress') "
                "AND json_extract(t.planning_json,'$.kind')='event' "
                "AND json_type(t.planning_json,'$.event_time')='object' "
                "AND NOT EXISTS(SELECT 1 FROM attentions f WHERE f.kind='task_progress' AND f.task_id=t.id)"
            ).fetchall()
            from .sqlite_repository import SqlitePersonalTaskRepository
            candidates = []
            today = now.astimezone(timezone).date()
            earliest = today - timedelta(days=7)
            for row in rows:
                task = SqlitePersonalTaskRepository._row_to_task(row)
                event_day = last_event_day(task, timezone)
                if earliest <= event_day < today:
                    candidates.append((event_day, task.id, task))
            candidates.sort(key=lambda item: (item[0], item[1]))
            discovered = []
            window_start = c.execute("SELECT window_start FROM assistant_contact_preferences WHERE id=1").fetchone()[0]
            for event_day, task_id, task in candidates[:limit]:
                event_time = task.planning.event_time
                event_ref = event_basis_ref(task_id, event_time.kind, event_time.value)
                review_at = now
                if task.planning.end_time:
                    window = datetime.combine(event_day + timedelta(days=1), time.fromisoformat(window_start), timezone)
                    review_at = max(now, window.astimezone(UTC))
                checkpoint = make_checkpoint(FollowupNodeKind.REVIEW, review_at, "核对事件结果", event_ref, False)
                checkpoint_json = json.dumps([{
                    "id": checkpoint.id,
                    "kind": checkpoint.kind.value,
                    "at": self._stamp(checkpoint.at),
                    "purpose": checkpoint.purpose,
                    "basis_ref": checkpoint.basis_ref,
                    "explicit_time": checkpoint.explicit_time,
                }], ensure_ascii=False)
                source = FollowupSource(FollowupSourceKind.TASK_CHANGE, task.updated_at, task_version=task.version)
                source_json = json.dumps(asdict(source), default=lambda value: value.value if hasattr(value, "value") else value.isoformat())
                stamp = self._stamp(now)
                cursor = c.execute(
                    "INSERT INTO attentions(id,owner,kind,goal_key,goal,task_id,status,stop_reason,agreement,source_json,waiting,checkpoints_json,next_check_at,contact_after,min_contact_interval_minutes,consecutive_not_done,version,created_at,updated_at,mode,discovery_basis,next_action_reason,review_basis,review_count) "
                    "VALUES(?,'personal','task_progress',?,'事件后结果核对（系统主动关注）',?,'active',NULL,'事件后结果核对（系统主动关注）',?,'checkpoint',?,?,NULL,NULL,0,1,?,?,'observed',?,NULL,?,0) "
                    "ON CONFLICT(task_id) WHERE kind='task_progress' DO NOTHING",
                    (f"task:{task_id}", f"task:{task_id}", task_id, source_json, checkpoint_json, self._stamp(checkpoint.at), stamp, stamp, event_ref, event_ref),
                )
                if cursor.rowcount:
                    discovered.append(task_id)
            return tuple(discovered)

    def _list_due(self, now, limit):
        with self._scope() as c:
            rows = c.execute("SELECT f.task_id FROM attentions f JOIN personal_tasks t ON t.id=f.task_id WHERE f.kind='task_progress' AND f.status='active' AND t.status IN ('pending','in_progress') AND f.next_check_at<=? AND NOT EXISTS(SELECT 1 FROM followup_checks q WHERE q.strategy='task' AND q.attention_id=f.id AND q.state IN ('pending','running')) AND NOT EXISTS(SELECT 1 FROM followup_checks q WHERE q.strategy='task' AND q.attention_id=f.id AND q.state='failed' AND (q.retry_at IS NULL OR q.attempt>=3 OR q.retry_at>?)) ORDER BY f.next_check_at,f.task_id LIMIT ?", (self._stamp(now), self._stamp(now), limit)).fetchall()
            return tuple(row[0] for row in rows)

    async def get_preferences(self) -> FollowupContactPreferenceSnapshot:
        return await asyncio.to_thread(self._get_preferences)

    def _get_preferences(self):
        with self._scope() as c:
            row = c.execute("SELECT * FROM assistant_contact_preferences WHERE id=1").fetchone()
            return FollowupContactPreferenceSnapshot(row["window_start"], row["window_end"], row["version"])

    async def update_preferences(self, preferences, *, expected_version: int, now: datetime, timezone: str):
        return await asyncio.to_thread(self._update_preferences, preferences, expected_version, now, timezone)

    def _update_preferences(self, p, expected, now, timezone):
        with self._scope(True) as c:
            cur = c.execute("UPDATE assistant_contact_preferences SET window_start=?,window_end=?,version=version+1,updated_at=? WHERE id=1 AND version=?", (p.window_start, p.window_end, self._stamp(now), expected))
            if not cur.rowcount:
                raise PersonalTaskVersionConflict("contact_preferences")
            from .followup_rules import _windowed
            for row in c.execute("SELECT * FROM attentions WHERE kind='task_progress' AND status='active'").fetchall():
                nodes=json.loads(row["checkpoints_json"])
                invalidated_ids=set()
                for check in c.execute("SELECT due_node_ids_json FROM followup_checks WHERE strategy='task' AND task_id=? AND state IN ('pending','running','failed')",(row["task_id"],)).fetchall():
                    invalidated_ids.update(json.loads(check[0]))
                for node in nodes:
                    previous=node["at"]
                    if node["kind"] != FollowupNodeKind.REVIEW.value and not node["explicit_time"]:
                        node["at"]=self._stamp(_windowed(self._dt(node["at"]),ZoneInfo(timezone),p))
                    if node["id"] in invalidated_ids or node["at"] != previous:
                        node["id"]=str(uuid4())
                nodes.sort(key=lambda node:(node["at"],node["id"]))
                c.execute("UPDATE attentions SET checkpoints_json=?,next_check_at=?,version=version+1,updated_at=? WHERE kind='task_progress' AND task_id=?",(json.dumps(nodes),self._stamp(min((self._dt(node["at"]) for node in nodes),default=None)),self._stamp(now),row["task_id"]))
                c.execute("UPDATE followup_checks SET state='stale',error_code='preferences_changed',updated_at=? WHERE strategy='task' AND task_id=? AND state IN ('pending','running','failed')",(self._stamp(now),row["task_id"]))
            return FollowupContactPreferenceSnapshot(p.window_start, p.window_end, expected + 1)

    async def bind_request(self, check_id: str, attempt: int, request_json: dict[str, JSONValue], now: datetime) -> FollowupCheck | FollowupSkip:
        return await asyncio.to_thread(self._bind_request, check_id, attempt, request_json, now)

    def _bind_request(self, check_id, attempt, request, now):
        with self._scope(True) as c:
            row = c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?", (check_id,)).fetchone()
            if row is None:
                raise PersonalTaskNotFound(check_id)
            encoded = json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if row["attempt"] == attempt and row["state"] == "running" and row["request_json"] == encoded:
                return self._check(row)
            if row["attempt"] != attempt or row["state"] != "pending" or row["request_json"] is not None:
                raise ValueError("检查不处于可绑定完整请求的 pending 状态")
            if request["run_id"] != row["run_id"]:
                raise ValueError("运行标识与检查不匹配")
            task=c.execute("SELECT version,status FROM personal_tasks WHERE id=?",(row["task_id"],)).fetchone()
            f=c.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?",(row["task_id"],)).fetchone()
            pref=self._get_preferences_sync(c)
            progress=c.execute("SELECT coalesce(max(sequence),0) FROM task_progress WHERE task_id=?",(row["task_id"],)).fetchone()[0]
            nodes={node["id"]:node for node in json.loads(f["checkpoints_json"])} if f else {}
            due_ids=set(json.loads(row["due_node_ids_json"]))
            snapshot=json.loads(row["input_json"])
            due_valid=due_ids.issubset(nodes) and all(self._dt(nodes[node_id]["at"]) <= now for node_id in due_ids)
            if task is None or task["status"] not in ("pending","in_progress") or f is None or f["status"] != "active" or task["version"] != row["task_version"] or f["version"] != row["followup_version"] or progress != row["progress_sequence"] or pref.version != snapshot["preference_version"] or not due_valid:
                self._stale_check(c,row,now,"snapshot_changed")
                return FollowupSkip("stale")
            if not self._facts_current(c, f, row):
                self._stale_check(c, row, now, "evidence_changed")
                return FollowupSkip("stale")
            run_id = request["run_id"]
            attempts = json.loads(row["attempts_json"])
            attempts.append({"attempt": attempt, "run_id": run_id, "outcome": "running", "error_code": None})
            c.execute("UPDATE followup_checks SET request_json=?,run_id=?,state='running',attempts_json=?,updated_at=? WHERE strategy='task' AND id=?", (encoded, run_id, json.dumps(attempts), self._stamp(now), check_id))
            return self._check(c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?", (check_id,)).fetchone())

    async def list_recoverable(self) -> tuple[FollowupCheck, ...]:
        return await asyncio.to_thread(self._list_recoverable)

    def _list_recoverable(self):
        with self._scope() as c:
            return tuple(self._check(row) for row in c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND state IN ('pending','running','failed') ORDER BY created_at,id").fetchall())

    async def mark_run_completed(self, check_id: str, attempt: int, now: datetime) -> FollowupCheck:
        return await asyncio.to_thread(self._mark_run_completed, check_id, attempt, now)

    def _mark_run_completed(self, check_id, attempt, now):
        with self._scope(True) as c:
            row = c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?", (check_id,)).fetchone()
            if row is None:
                raise PersonalTaskNotFound(check_id)
            if row["state"] != "running" or row["attempt"] != attempt or row["request_json"] is None:
                raise ValueError("运行完成标记与当前冻结请求不匹配")
            attempts = json.loads(row["attempts_json"])
            attempts[-1].update(outcome="completed")
            c.execute("UPDATE followup_checks SET attempts_json=?,updated_at=? WHERE strategy='task' AND id=?", (json.dumps(attempts), self._stamp(now), check_id))
            return self._check(c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?", (check_id,)).fetchone())

    async def retry_check(self, check_id: str, *, now: datetime) -> FollowupCheck:
        return await asyncio.to_thread(self._retry_check, check_id, now)

    def _retry_check(self, check_id, now):
        with self._scope(True) as c:
            row = c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?", (check_id,)).fetchone()
            if row is None:
                raise PersonalTaskNotFound(check_id)
            return self._retry_check_sync(c, row, now)

    async def retry_latest(self, task_id: str, expected_task_version: int, expected_followup_version: int, now: datetime) -> FollowupCheck:
        return await asyncio.to_thread(self._retry_latest, task_id, expected_task_version, expected_followup_version, now)

    def _retry_latest(self, task_id, expected_task_version, expected_followup_version, now):
        with self._scope(True) as c:
            task = c.execute("SELECT version FROM personal_tasks WHERE id=?", (task_id,)).fetchone()
            followup = c.execute("SELECT version FROM attentions WHERE kind='task_progress' AND task_id=?", (task_id,)).fetchone()
            if task is None:
                raise PersonalTaskNotFound(task_id)
            if task["version"] != expected_task_version or followup is None or followup["version"] != expected_followup_version:
                raise PersonalTaskVersionConflict(task_id)
            row = c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND task_id=? ORDER BY created_at DESC,id DESC LIMIT 1", (task_id,)).fetchone()
            if row is None or row["state"] != "failed":
                raise InvalidPersonalTaskInput("最新跟进检查不是可重试的 failed 状态")
            return self._retry_check_sync(c, row, now)

    def _retry_check_sync(self, c, row, now):
        if row["state"] != "failed":
            raise InvalidPersonalTaskInput("只有 failed 检查可以人工重试")
        old_nodes = set(json.loads(row["due_node_ids_json"]))
        followup = c.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?", (row["task_id"],)).fetchone()
        if followup is None or followup["status"] != "active":
            raise InvalidPersonalTaskInput("跟进已停止，不能重试")
        nodes = json.loads(followup["checkpoints_json"])
        replacements = {node["id"]: str(uuid4()) for node in nodes if node["id"] in old_nodes}
        if not replacements:
            raise InvalidPersonalTaskInput("失败检查没有仍有效的候选节点")
        for node in nodes:
            if node["id"] in replacements:
                node["id"] = replacements[node["id"]]
        c.execute("UPDATE attentions SET checkpoints_json=?,version=version+1,updated_at=? WHERE kind='task_progress' AND task_id=?", (json.dumps(nodes), self._stamp(now), row["task_id"]))
        c.execute("UPDATE followup_checks SET state='stale',error_code='manual_retry',updated_at=? WHERE strategy='task' AND id=?", (self._stamp(now), row["id"]))
        # 换号、重建冻结输入和关联原检查必须在同一写事务中完成。
        repository = SqliteFollowupRepository(self._db_path, connection=c, review_store=self._review_store)
        retry = repository._prepare_check(
            row["task_id"], now, json.loads(row["input_json"])["timezone"], previous_check_id=row["id"]
        )
        if isinstance(retry, FollowupSkip):
            raise InvalidPersonalTaskInput("失败检查没有仍可执行的候选节点")
        return retry

    async def load_check(self, check_id: str) -> FollowupCheck:
        return await asyncio.to_thread(self._load_check, check_id)

    async def validate_check(self, check_id: str, attempt: int, now: datetime):
        return await asyncio.to_thread(self._validate_check, check_id, attempt, now)

    def _validate_check(self, check_id, attempt, now):
        with self._scope(True) as c:
            check=c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?",(check_id,)).fetchone()
            if check is None: raise PersonalTaskNotFound(check_id)
            if check["state"] == "stale": return FollowupSkip("stale")
            active_state = check["state"] == "pending" or (
                check["state"] == "running" and check["request_json"] is not None
            )
            if not active_state or check["attempt"] != attempt:
                raise ValueError("检查 attempt 或状态与请求绑定不匹配")
            task=c.execute("SELECT version FROM personal_tasks WHERE id=?",(check["task_id"],)).fetchone()
            f=c.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?",(check["task_id"],)).fetchone()
            prefs=self._get_preferences_sync(c)
            progress=c.execute("SELECT coalesce(max(sequence),0) FROM task_progress WHERE task_id=?",(check["task_id"],)).fetchone()[0]
            nodes=json.loads(f["checkpoints_json"]) if f else []
            node_ids={node["id"] for node in nodes if self._dt(node["at"]) <= now}
            valid=(task is not None and f is not None and f["status"] == "active" and task["version"] == check["task_version"] and f["version"] == check["followup_version"] and progress == check["progress_sequence"] and prefs.version == json.loads(check["input_json"])["preference_version"] and set(json.loads(check["due_node_ids_json"])).issubset(node_ids))
            if valid and f is not None and not self._facts_current(c, f, check):
                self._stale_check(c, check, now, "evidence_changed")
                return FollowupSkip("stale")
            if not valid:
                self._stale_check(c,check,now,"snapshot_changed")
                return FollowupSkip("stale")
            return self._check(check)

    def _load_check(self, check_id):
        with self._scope() as c:
            row = c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?", (check_id,)).fetchone()
            if row is None:
                raise PersonalTaskNotFound(check_id)
            return self._check(row)

    def _check(self, row):
        context = self._context(json.loads(row["input_json"])) if row["input_json"] else None
        request = json.loads(row["request_json"]) if row["request_json"] else None
        decision = None
        if row["decision_json"]:
            if context is None:
                raise ValueError("已保存跟进决定缺少冻结输入版本")
            decision_model = {1: FollowupDecision, 2: FollowupDecisionV2, 3: FollowupDecisionV2}[context.schema_version]
            decision = decision_model.model_validate_json(row["decision_json"], strict=True)
        return FollowupCheck(row["id"], row["task_id"], row["node_id"], tuple(json.loads(row["due_node_ids_json"])), self._dt(row["scheduled_at"]), row["task_version"], row["followup_version"], row["progress_sequence"], FollowupCheckState(row["state"]), row["attempt"], row["run_id"], context, request, tuple(FollowupCheckAttempt(**a) for a in json.loads(row["attempts_json"])), decision, row["notification_id"], self._dt(row["retry_at"]), row["error_code"], row["error_message"], self._dt(row["created_at"]), self._dt(row["updated_at"]))

    @classmethod
    def _source(cls, raw):
        return FollowupSource(FollowupSourceKind(raw["kind"]), cls._dt(raw["recorded_at"]), raw.get("session_id"), raw.get("input_message_id"), raw.get("run_id"), raw.get("request_id"), raw.get("task_version"))

    @classmethod
    def _context(cls, raw):
        from .followup_models import FollowupCheckpoint, FollowupContactSnapshot, FollowupNodeKind
        schema_version = raw.get("schema_version", 1)
        if schema_version not in (1, 2, 3) or type(schema_version) is not int:
            raise ValueError("跟进检查快照版本无效")
        contact_allowed_at = cls._dt(raw.get("contact_allowed_at"))
        if schema_version in (2, 3) and contact_allowed_at is None:
            raise ValueError(f"v{schema_version} 跟进快照缺少 contact_allowed_at")
        task = raw["task"]
        task = FollowupTaskSnapshot(**task)
        progress = raw["progress"]
        if progress:
            progress["source"] = cls._source(progress["source"])
            progress["created_at"] = cls._dt(progress["created_at"])
            from .followup_models import FollowupReportKind
            progress["report"] = FollowupReportKind(progress["report"])
            progress = FollowupProgress(**progress)
        arrangement = raw["arrangement"]
        arrangement["source"] = cls._source(arrangement["source"])
        arrangement["checkpoints"] = tuple(FollowupCheckpoint(n["id"], FollowupNodeKind(n["kind"]), cls._dt(n["at"]), n["purpose"], n["basis_ref"], n["explicit_time"]) for n in arrangement["checkpoints"])
        arrangement["next_check_at"] = cls._dt(arrangement["next_check_at"])
        arrangement["contact_after"] = cls._dt(arrangement["contact_after"])
        arrangement["mode"] = FollowupMode(arrangement.get("mode", "explicit"))
        arrangement.setdefault("discovery_basis", None)
        arrangement.setdefault("next_action_reason", None)
        arrangement.setdefault("review_basis", None)
        arrangement.setdefault("review_count", 0)
        arrangement["status"] = FollowupStatus(arrangement["status"])
        arrangement["stop_reason"] = FollowupStopReason(arrangement["stop_reason"]) if arrangement["stop_reason"] else None
        arrangement["waiting"] = FollowupWaiting(arrangement["waiting"])
        arrangement = FollowupArrangementSnapshot(**arrangement)
        preferences = FollowupContactPreferenceSnapshot(**raw["contact_preferences"])
        contacts = tuple(FollowupContactSnapshot(c["notification_id"], cls._dt(c["created_at"]), c["title"], c["body"], tuple((FollowupNodeKind(k), b) for k,b in c["contact_keys"]), cls._dt(c["read_at"])) for c in raw["recent_contacts"])
        recent=[]
        from .followup_models import FollowupReportKind
        for item in raw["recent_progress"]:
            item["source"]=cls._source(item["source"]); item["created_at"]=cls._dt(item["created_at"]); item["report"]=FollowupReportKind(item["report"])
            recent.append(FollowupProgress(**item))
        coverage=tuple(FollowupReminderCoverage(item["reminder_id"],item["occurrence_id"],item["task_id"],item["kind"],cls._dt(item["scheduled_at"]),item["notification_id"]) for item in raw["reminder_coverage"])
        context = FollowupCheckContext(raw["check_id"], tuple(FollowupCheckpoint(n["id"], FollowupNodeKind(n["kind"]), cls._dt(n["at"]), n["purpose"], n["basis_ref"], n["explicit_time"]) for n in raw["due_checkpoints"]), cls._dt(raw["now"]), raw["timezone"], task, progress, tuple(recent), arrangement, preferences, contacts, tuple((FollowupNodeKind(k),b) for k,b in raw["already_contacted"]), coverage, raw["progress_sequence"], raw["preference_version"], schema_version, contact_allowed_at)

        if schema_version != 3:
            return context
        facts = tuple(ExternalFact(**{**fact, "node_bases": tuple(fact["node_bases"])})
                      for fact in raw["external_facts"])
        if not facts:
            raise ValueError("v3 快照缺少关联事实")
        return FollowupCheckContextV3(**vars(context), external_facts=facts)

    async def fail_check(self, check_id: str, error_code: str, error_message: str, now: datetime) -> FollowupCheck:
        return await asyncio.to_thread(self._fail_check, check_id, error_code, error_message, now)

    def _fail_check(self, check_id, code, message, now):
        with self._scope(True) as c:
            row = c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?", (check_id,)).fetchone()
            if row is None:
                raise PersonalTaskNotFound(check_id)
            if row["state"] not in ("pending", "running"):
                raise ValueError("只有待运行或已运行的检查可以记录失败")
            attempts = json.loads(row["attempts_json"])
            if row["state"] == "pending":
                attempts.append(dict(attempt=row["attempt"], run_id=row["run_id"]))
            attempts[-1].update(outcome="failed", error_code=code)
            retry = now + timedelta(seconds=(60 if row["attempt"] == 1 else 300)) if row["attempt"] < 3 and code != "binding_mismatch" else None
            c.execute("UPDATE followup_checks SET state='failed',attempts_json=?,retry_at=?,error_code=?,error_message=?,updated_at=? WHERE strategy='task' AND id=?", (json.dumps(attempts), self._stamp(retry), code, message[:1000], self._stamp(now), check_id))
            return self._check(c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?", (check_id,)).fetchone())

    def _external_snapshot(self, c: sqlite3.Connection, f: sqlite3.Row, due: list[dict]) -> list[dict] | None:
        """None 表示应先让出判断驱动，空列表表示沿用原事务快照。"""
        event_id = f["latest_basis"]
        linked = c.execute("SELECT 1 FROM attention_sources WHERE attention_id=?", (f["id"],)).fetchone()
        if not linked and not event_id:
            return []
        due_at = max(datetime.fromisoformat(node["at"]) for node in due)
        coverage = self._review_store.coverage(c, f["id"], due_at) if self._review_store else "unavailable"
        if coverage == "pending":
            return None
        event = c.execute(
            """SELECT e.id,e.source_id,e.observed_at FROM awareness_events e
               WHERE e.id=? AND e.status='applied' AND NOT EXISTS(
                   SELECT 1 FROM followup_checks prior JOIN followup_checks next ON next.prior_check_id=prior.id
                   WHERE prior.strategy='awareness' AND next.strategy='awareness' AND prior.event_id=e.id AND next.state='applied' AND next.relation_kind IN ('update','correction'))""",
            (event_id,),
        ).fetchone()
        from ..background.work_links import attention_visible
        visible = bool(event and coverage == "covered" and self._review_store
                       and attention_visible(c, f["id"], self._review_store.visible))
        return [{
            "attention_id": f["id"], "version": f["version"],
            "event_id": event_id if visible else None,
            "observed_at": event["observed_at"] if visible else None,
            "summary": f["progress_summary"] if visible else None,
            "node_bases": [node["basis_ref"] for node in due],
            "visible": visible, "coverage": coverage if visible or coverage == "unresolved" else "unavailable",
        }]

    @staticmethod
    def _source_versions(c: sqlite3.Connection, attention_id: str) -> dict[str, int]:
        from ..awareness.review_queries import source_ids
        return {key: c.execute("SELECT version FROM awareness_sources WHERE id=?", (key,)).fetchone()[0]
                for key in source_ids(c, attention_id)}

    def _facts_current(self, c: sqlite3.Connection, f: sqlite3.Row, row: sqlite3.Row) -> bool:
        snapshot = json.loads(row["input_json"])
        if snapshot.get("schema_version") == 3:
            visible = self._review_store.visible if self._review_store else None
            if any(not followup_visible(c, contact["notification_id"], visible)
                   for contact in snapshot["recent_contacts"]):
                return False
        if row["basis_versions_json"] and json.loads(row["basis_versions_json"]) != self._source_versions(c, f["id"]):
            return False
        return self._external_snapshot(c, f, snapshot["due_checkpoints"]) == snapshot.get("external_facts", [])

    async def prepare_check(self, task_id: str, now: datetime, timezone: str = "UTC") -> FollowupCheck | FollowupSkip:
        result = await asyncio.to_thread(self._prepare_check, task_id, now, timezone)
        if isinstance(result, FollowupSkip) and result.reason == "awaiting_evidence" and self._review_store:
            assert result.due_at is not None
            await self._review_store.ensure_coverage(f"task:{task_id}", result.due_at)
        return result

    def _prepare_check(self, task_id, now, timezone, *, previous_check_id: str | None = None):
        with self._scope(True) as c:
            task_row = c.execute("SELECT * FROM personal_tasks WHERE id=?", (task_id,)).fetchone()
            if task_row is None:
                return FollowupSkip("not_found")
            f = c.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?", (task_id,)).fetchone()
            if f is None or f["status"] != "active" or task_row["status"] not in ("pending", "in_progress"):
                return FollowupSkip("inactive")
            nodes = json.loads(f["checkpoints_json"])
            due = [n for n in nodes if self._dt(n["at"]) <= now]
            if not due:
                return FollowupSkip("not_due")
            active = c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND task_id=? AND state IN ('pending','running')", (task_id,)).fetchone()
            # v10 人工重试可能只写入了检查号，恢复时原地补齐尚未冻结的输入。
            if active and (active["state"] != "pending" or active["input_json"] is not None):
                return FollowupSkip("already_running")
            contact = c.execute("SELECT max(n.created_at) " + _TASK_CONTACTS_SQL, (task_id,)).fetchone()[0]
            eligible_at = self._dt(f["contact_after"])
            if f["min_contact_interval_minutes"] and contact:
                interval_at = self._dt(contact) + timedelta(minutes=f["min_contact_interval_minutes"])
                eligible_at = max(eligible_at, interval_at) if eligible_at else interval_at
            has_review = any(node["kind"] == FollowupNodeKind.REVIEW.value for node in due)
            if eligible_at and eligible_at > now and not has_review:
                for node in due:
                    node["at"] = self._stamp(eligible_at)
                nodes.sort(key=lambda n: (n["at"], n["id"]))
                c.execute("UPDATE attentions SET checkpoints_json=?,next_check_at=?,version=version+1,updated_at=? WHERE kind='task_progress' AND task_id=?", (json.dumps(nodes), nodes[0]["at"], self._stamp(now), task_id))
                return FollowupSkip("not_due")
            from .followup_rules import _windowed
            prefs = self._get_preferences_sync(c)
            zone = ZoneInfo(timezone)
            moved = False
            for node in due:
                if node["kind"] != FollowupNodeKind.REVIEW.value and not node["explicit_time"]:
                    adjusted = _windowed(self._dt(node["at"]), zone, prefs)
                    if adjusted > now:
                        node["at"] = self._stamp(adjusted)
                        moved = True
            if moved:
                nodes.sort(key=lambda n: (n["at"], n["id"]))
                c.execute("UPDATE attentions SET checkpoints_json=?,next_check_at=?,version=version+1,updated_at=? WHERE kind='task_progress' AND task_id=?", (json.dumps(nodes), nodes[0]["at"], self._stamp(now), task_id))
                due = [n for n in due if self._dt(n["at"]) <= now]
                if not due:
                    return FollowupSkip("not_due")
            contact_rows = c.execute("SELECT n.contact_keys_json " + _TASK_CONTACTS_SQL, (task_id,)).fetchall()
            covered = {
                normalize_event_contact_key(item["kind"], item["basis_ref"], task_id)
                for row in contact_rows for item in json.loads(row[0])
            }
            due = [
                node for node in due
                if node["kind"] == FollowupNodeKind.REVIEW.value
                or normalize_event_contact_key(node["kind"], node["basis_ref"], task_id) not in covered
            ]
            covered_nodes = [
                node for node in nodes
                if node["kind"] != FollowupNodeKind.REVIEW.value
                and self._dt(node["at"]) <= now
                and normalize_event_contact_key(node["kind"], node["basis_ref"], task_id) in covered
            ]
            if covered_nodes:
                covered_ids = {n["id"] for n in covered_nodes}
                nodes = [n for n in nodes if n["id"] not in covered_ids]
                c.execute("UPDATE attentions SET checkpoints_json=?,next_check_at=?,version=version+1,updated_at=? WHERE kind='task_progress' AND task_id=?", (json.dumps(nodes), self._stamp(min((self._dt(n["at"]) for n in nodes), default=None)), self._stamp(now), task_id))
            if not due:
                return FollowupSkip("covered")
            due.sort(key=lambda n: (n["at"], n["id"]))
            progress = c.execute("SELECT * FROM task_progress WHERE task_id=? ORDER BY sequence DESC LIMIT 1", (task_id,)).fetchone()
            recent_progress_rows = c.execute("SELECT * FROM task_progress WHERE task_id=? ORDER BY sequence DESC LIMIT 5", (task_id,)).fetchall()
            recent_contact_rows = c.execute("SELECT n.* " + _TASK_CONTACTS_SQL + " ORDER BY n.id DESC LIMIT 10", (task_id,)).fetchall()
            reminder_rows = c.execute("SELECT n.id AS notification_id,ro.id AS occurrence_id,ro.task_id,r.id AS reminder_id,r.rule_json,ro.scheduled_at FROM notifications n JOIN reminder_occurrences ro ON ro.id=n.occurrence_id JOIN task_reminders r ON r.id=ro.reminder_id JOIN notification_members m ON m.notification_id=n.id WHERE m.task_id=? AND n.kind='reminder'", (task_id,)).fetchall()
            reminder_coverage=[]
            for node in tuple(due):
                if node["kind"] != "deadline_risk":
                    continue
                for reminder in reminder_rows:
                    rule=json.loads(reminder["rule_json"])
                    scheduled=self._dt(reminder["scheduled_at"])
                    if rule["kind"] in ("before_deadline","before_date") and abs((scheduled-self._dt(node["at"])).total_seconds()) <= 1800:
                        reminder_coverage.append({"reminder_id":reminder["reminder_id"],"occurrence_id":reminder["occurrence_id"],"task_id":task_id,"kind":rule["kind"],"scheduled_at":self._stamp(scheduled),"notification_id":reminder["notification_id"]})
                        due.remove(node)
                        nodes=[n for n in nodes if n["id"] != node["id"]]
                        break
            if reminder_coverage:
                c.execute("UPDATE attentions SET checkpoints_json=?,next_check_at=?,version=version+1,updated_at=? WHERE kind='task_progress' AND task_id=?", (json.dumps(nodes),self._stamp(min((self._dt(n["at"]) for n in nodes),default=None)),self._stamp(now),task_id))
            if not due:
                return FollowupSkip("covered")
            task_row = c.execute("SELECT * FROM personal_tasks WHERE id=?", (task_id,)).fetchone()
            f = c.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?", (task_id,)).fetchone()
            nodes = json.loads(f["checkpoints_json"])
            current_nodes = {node["id"]: node for node in nodes}
            due = [current_nodes[node["id"]] for node in due if node["id"] in current_nodes and self._dt(current_nodes[node["id"]]["at"]) <= now]
            if not due:
                return FollowupSkip("covered")
            f=c.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?",(task_id,)).fetchone()
            retry = c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND task_id=? AND node_id=? AND state='failed' ORDER BY updated_at DESC LIMIT 1", (task_id, due[0]["id"])).fetchone()
            if retry and (retry["retry_at"] is None or retry["attempt"] >= 3 or self._dt(retry["retry_at"]) > now):
                return FollowupSkip("not_due")
            if active:
                due.sort(key=lambda node: node["id"] != active["node_id"])
            existing = active or retry
            check_id = existing["id"] if existing else str(uuid4())
            attempt = retry["attempt"] + 1 if retry else 1
            run_id = f"followup-{check_id}-{attempt}"
            from .sqlite_repository import SqlitePersonalTaskRepository
            task_obj=SqlitePersonalTaskRepository._row_to_task(task_row)
            event=task_obj.planning.event_time; scheduled=task_obj.planning.scheduled_time
            task_snapshot={"id":task_id,"title":task_obj.title,"description":task_obj.description,"status":task_obj.status.value,"deadline_kind":task_obj.deadline.kind if task_obj.deadline else None,"deadline":task_obj.deadline.value.isoformat() if task_obj.deadline else None,"event_time_kind":event.kind if event else None,"event_time":event.value.isoformat() if event else None,"scheduled_time_kind":scheduled.kind if scheduled else None,"scheduled_time":scheduled.value.isoformat() if scheduled else None,"time_text":task_obj.planning.time_text,"version":task_obj.version}
            if task_obj.planning.end_time:
                task_snapshot["end_time_kind"] = task_obj.planning.end_time.kind
                task_snapshot["end_time"] = task_obj.planning.end_time.value.isoformat()
            def progress_json(item):
                return {"id":item["id"],"sequence":item["sequence"],"summary":item["summary"],"blocker":item["blocker"],"report":item["report"],"source":json.loads(item["source_json"]),"quote":item["quote"],"created_at":item["created_at"],"operation_key":item["operation_key"]}
            visible = self._review_store.visible if self._review_store else None
            recent_contacts=[{"notification_id":item["id"],"created_at":item["created_at"],"title":item["title"],"body":item["body"],"contact_keys":[[entry["kind"],entry["basis_ref"]] for entry in json.loads(item["contact_keys_json"])],"read_at":item["read_at"]} for item in recent_contact_rows if followup_visible(c, item["id"], visible)]
            contact_allowed = earliest_contact_at(now, timezone=zone, preferences=prefs, contact_after=self._dt(f["contact_after"]), last_contact=self._dt(contact) if contact else None, min_contact_interval_minutes=f["min_contact_interval_minutes"], explicit_user_time_due=any(n["kind"] == FollowupNodeKind.USER_TIME.value for n in due))
            facts = self._external_snapshot(c, f, due)
            if facts is None:
                return FollowupSkip("awaiting_evidence", max(datetime.fromisoformat(node["at"]) for node in due))
            if retry and not self._facts_current(c, f, retry):
                self._stale_check(c, retry, now, "evidence_changed")
                return FollowupSkip("stale")
            snapshot_version = json.loads(retry["input_json"]).get("schema_version", 1) if retry else (3 if facts else 2)
            if snapshot_version in (2, 3):
                from .followup_rules import normalize_followup_contact_key
                progress_ids = {item[0] for item in c.execute("SELECT id FROM task_progress WHERE task_id=?", (task_id,)).fetchall()}
                contacted = tuple(sorted({normalize_followup_contact_key(kind, basis, task_id, progress_ids) for kind, basis in covered}))
            else:
                contacted = tuple(sorted(covered))
            context = {"schema_version":snapshot_version,"contact_allowed_at":contact_allowed.isoformat() if snapshot_version in (2, 3) else None,"check_id": check_id, "due_checkpoints": due, "now": now.isoformat(), "timezone": timezone, "task": task_snapshot, "progress": progress_json(progress) if progress else None, "recent_progress": [progress_json(item) for item in recent_progress_rows], "arrangement": {"status":f["status"],"stop_reason":f["stop_reason"],"agreement":f["agreement"],"source":json.loads(f["source_json"]),"waiting":f["waiting"],"checkpoints":nodes,"next_check_at":f["next_check_at"],"contact_after":f["contact_after"],"min_contact_interval_minutes":f["min_contact_interval_minutes"],"consecutive_not_done":f["consecutive_not_done"],"version":f["version"],"mode":f["mode"],"discovery_basis":f["discovery_basis"],"next_action_reason":f["next_action_reason"],"review_basis":f["review_basis"],"review_count":f["review_count"]},"contact_preferences":{"window_start":prefs.window_start,"window_end":prefs.window_end,"version":prefs.version},"recent_contacts":recent_contacts,"already_contacted":[list(item) for item in contacted],"reminder_coverage":reminder_coverage,"progress_sequence":progress["sequence"] if progress else 0,"preference_version":prefs.version}
            if snapshot_version == 3:
                context["external_facts"] = facts
                if not facts[0]["visible"]:
                    context["recent_contacts"] = []
                    context["arrangement"]["next_action_reason"] = None
                    # due 和 arrangement 使用同一批节点，清除前次模型计划中的外部摘要。
                    for node in nodes:
                        if node["kind"] == FollowupNodeKind.REVIEW.value:
                            node["purpose"] = "复查进展"
            encoded = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
            if len(encoded.encode("utf-8")) > 32 * 1024:
                raise ValueError("跟进检查快照超过 32 KiB")
            if retry or active:
                c.execute("UPDATE followup_checks SET due_node_ids_json=?,scheduled_at=?,task_version=?,followup_version=?,progress_sequence=?,state='pending',attempt=?,run_id=?,input_json=?,request_json=NULL,retry_at=NULL,error_code=NULL,error_message=NULL,updated_at=? WHERE strategy='task' AND id=?", (json.dumps([n["id"] for n in due]),due[0]["at"],task_row["version"],f["version"],progress["sequence"] if progress else 0,attempt,run_id,encoded,self._stamp(now),check_id))
            else:
                c.execute(
                    "INSERT INTO followup_checks(strategy,trigger_kind,trigger_key,attention_id,id,task_id,"
                    "node_id,due_node_ids_json,scheduled_at,task_version,followup_version,progress_sequence,"
                    "state,attempt,run_id,input_json,request_json,attempts_json,created_at,updated_at,previous_check_id) "
                    "VALUES('task','task_due',?,?,?,?,?,?,?,?,?,?,'pending',?,?,?,NULL,'[]',?,?,?)",
                    (check_id, f["id"], check_id, task_id, due[0]["id"], json.dumps([n["id"] for n in due]),
                     due[0]["at"], task_row["version"], f["version"], progress["sequence"] if progress else 0,
                     attempt, run_id, encoded, self._stamp(now), self._stamp(now), previous_check_id),
                )
            if snapshot_version == 3:
                c.execute("UPDATE followup_checks SET basis_versions_json=? WHERE strategy='task' AND id=?",
                          (json.dumps(self._source_versions(c, f["id"])), check_id))
            c.execute(
                "INSERT INTO check_attentions(check_id,attention_id,before_version) VALUES(?,?,?) "
                "ON CONFLICT(check_id,attention_id) DO UPDATE SET before_version=excluded.before_version",
                (check_id, f["id"], f["version"]),
            )
            return self._check(c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?", (check_id,)).fetchone())

    def _get_preferences_sync(self,c):
        r=c.execute("SELECT * FROM assistant_contact_preferences WHERE id=1").fetchone()
        return FollowupContactPreferenceSnapshot(r["window_start"],r["window_end"],r["version"])

    async def apply_check(self, check_id: str, decision: FollowupDecision | FollowupDecisionV2, now: datetime) -> AppliedFollowupCheck:
        return await asyncio.to_thread(self._apply_check, check_id, decision, now)

    def _apply_check(self, check_id, decision, now):
        with self._scope(True) as c:
            row=c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?",(check_id,)).fetchone()
            if row is None: raise PersonalTaskNotFound(check_id)
            if row["state"] == "applied": return AppliedFollowupCheck(self._check(row),row["notification_id"],tuple(json.loads(row["due_node_ids_json"])))
            if row["state"] == "stale": return AppliedFollowupCheck(self._check(row),None,())
            if row["state"] != "running": raise ValueError("检查必须处于 running 状态")
            if not row["attempts_json"] or json.loads(row["attempts_json"])[-1]["outcome"] != "completed":
                raise ValueError("只有当前 Runtime attempt 已完成才能提交检查结果")
            f=c.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?",(row["task_id"],)).fetchone()
            task=c.execute("SELECT version FROM personal_tasks WHERE id=?",(row["task_id"],)).fetchone()
            pref=self._get_preferences_sync(c)
            progress = c.execute("SELECT coalesce(max(sequence),0) FROM task_progress WHERE task_id=?", (row["task_id"],)).fetchone()[0]
            if task is None or f is None or progress != row["progress_sequence"] or task["version"] != row["task_version"] or f["version"] != row["followup_version"] or pref.version != json.loads(row["input_json"])["preference_version"]:
                return self._stale_check(c, row, now, "version_conflict")
            if not self._facts_current(c, f, row):
                return self._stale_check(c, row, now, "evidence_changed")
            context=self._check(row).input
            if context.schema_version in (2, 3):
                return self._apply_v2(c, row, f, context, decision, now)
            decision.validate_for_context(context)
            if set(decision.evidence_refs) - self._evidence_ids(context):
                raise ValueError("evidence_refs 引用了冻结快照之外的标识")
            context_nodes={node.id:node for node in context.due_checkpoints}
            contact_after=self._dt(f["contact_after"])
            last_contact=c.execute("SELECT max(n.created_at) " + _TASK_CONTACTS_SQL,(row["task_id"],)).fetchone()[0]
            if f["min_contact_interval_minutes"] and last_contact:
                interval=self._dt(last_contact)+timedelta(minutes=f["min_contact_interval_minutes"])
                contact_after=max(contact_after,interval) if contact_after else interval
            if contact_after and now < contact_after:
                return self._stale_check(c,row,now,"contact_limit_changed")
            new_keys={
                normalize_event_contact_key(item["kind"],item["basis_ref"],row["task_id"])
                for record in c.execute("SELECT n.contact_keys_json " + _TASK_CONTACTS_SQL,(row["task_id"],)).fetchall()
                for item in json.loads(record[0])
            }
            requested={
                normalize_event_contact_key(context_nodes[result.node_id].kind.value,context_nodes[result.node_id].basis_ref,row["task_id"])
                for result in decision.node_results if result.outcome.value == "contact"
            }
            if new_keys & requested:
                return self._stale_check(c,row,now,"contact_already_generated")
            local_time=now.astimezone(ZoneInfo(context.timezone)).timetz().replace(tzinfo=None)
            start_h,start_m=map(int,pref.window_start.split(":")); end_h,end_m=map(int,pref.window_end.split(":"))
            if any(result.node_id == node.id and result.outcome.value == "contact" and not node.explicit_time and not (time(start_h,start_m) <= local_time < time(end_h,end_m)) for node in context.due_checkpoints for result in decision.node_results):
                return self._stale_check(c,row,now,"contact_window_changed")
            risk_nodes=[node for node in context.due_checkpoints if node.kind == FollowupNodeKind.DEADLINE_RISK and (node.kind.value,node.basis_ref) in requested]
            if risk_nodes:
                reminders=c.execute("SELECT r.rule_json,ro.scheduled_at FROM notifications n JOIN reminder_occurrences ro ON ro.id=n.occurrence_id JOIN task_reminders r ON r.id=ro.reminder_id JOIN notification_members m ON m.notification_id=n.id WHERE m.task_id=? AND n.kind='reminder'",(row["task_id"],)).fetchall()
                for node in risk_nodes:
                    if any(json.loads(reminder["rule_json"])["kind"] in ("before_deadline","before_date") and abs((self._dt(reminder["scheduled_at"])-node.at).total_seconds()) <= 1800 for reminder in reminders):
                        return self._stale_check(c,row,now,"reminder_covered")
            nodes=json.loads(f["checkpoints_json"]); results={x.node_id:x for x in decision.node_results}
            consumed=[]; replacement=[]; contact_keys=[]
            for n in nodes:
                result=results.get(n["id"])
                if result is None: replacement.append(n); continue
                consumed.append(n["id"])
                if result.outcome.value == "defer":
                    from .followup_rules import _windowed
                    deferred=result.next_at
                    if contact_after and deferred < contact_after:
                        deferred=contact_after
                    deferred=_windowed(deferred,ZoneInfo(context.timezone),pref)
                    new=dict(n); new["id"]=str(uuid4()); new["at"]=self._stamp(deferred); replacement.append(new)
                elif result.outcome.value == "contact": contact_keys.append({"kind":n["kind"],"basis_ref":n["basis_ref"]})
            notification_id=None
            if contact_keys:
                contact_keys.sort(key=lambda k:(k["kind"],k["basis_ref"]))
                cur=c.execute("INSERT INTO notifications(kind,occurrence_id,followup_check_id,contact_keys_json,superseded_at,created_at,title,body) VALUES('followup',NULL,?,?,NULL,?,?,?)",(check_id,json.dumps(contact_keys,sort_keys=True),self._stamp(now),c.execute("SELECT title FROM personal_tasks WHERE id=?",(row["task_id"],)).fetchone()[0],decision.message))
                notification_id=cur.lastrowid
                c.execute("INSERT INTO notification_members(notification_id,task_id,title_snapshot,missed,overdue) VALUES(?,?,?,0,0)",(notification_id,row["task_id"],c.execute("SELECT title FROM personal_tasks WHERE id=?",(row["task_id"],)).fetchone()[0]))
            waiting="user" if contact_keys else (f["waiting"] if replacement else "user")
            changed = c.execute("UPDATE attentions SET checkpoints_json=?,next_check_at=?,waiting=?,version=version+1,updated_at=? WHERE kind='task_progress' AND id=? AND version=?",(json.dumps(replacement),self._stamp(min((self._dt(n["at"]) for n in replacement),default=None)),waiting,self._stamp(now),row["attention_id"], row["followup_version"]))
            if changed.rowcount != 1:
                raise PersonalTaskVersionConflict(row["task_id"])
            self._commit_task_check(c, row, decision, notification_id, now)
            updated=c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?",(check_id,)).fetchone()
            return AppliedFollowupCheck(self._check(updated),notification_id,tuple(consumed))

    def _apply_v2(self, c, row, f, context, decision, now):
        if not isinstance(decision, FollowupDecisionV2):
            raise InvalidFollowupDecision("v2 快照必须使用 v2 决定")
        try:
            decision.validate_for_context(context)
            if decision.next_plan is not None and decision.next_plan.at < now + timedelta(seconds=60):
                raise ValueError("next_plan.at 提交时必须至少晚于当前时间 60 秒")
            if set(decision.evidence_refs) - self._evidence_ids(context):
                raise ValueError("evidence_refs 引用了冻结快照之外的标识")
        except ValueError as exc:
            raise InvalidFollowupDecision(str(exc)) from exc
        has_contact = any(result.outcome.value == "contact" for result in decision.node_results)
        last_contact_raw = c.execute("SELECT max(n.created_at) " + _TASK_CONTACTS_SQL, (row["task_id"],)).fetchone()[0]
        current_allowed = earliest_contact_at(
            now,
            timezone=ZoneInfo(context.timezone),
            preferences=self._get_preferences_sync(c),
            contact_after=self._dt(f["contact_after"]),
            last_contact=self._dt(last_contact_raw),
            min_contact_interval_minutes=f["min_contact_interval_minutes"],
            explicit_user_time_due=any(node.kind == FollowupNodeKind.USER_TIME for node in context.due_checkpoints),
        )
        if has_contact and now < current_allowed:
            return self._stale_check(c, row, now, "contact_not_yet_allowed")
        context_nodes = {node.id: node for node in context.due_checkpoints}
        from .followup_rules import normalize_followup_contact_key, normalize_progress_basis_ref
        progress_ids = {item[0] for item in c.execute("SELECT id FROM task_progress WHERE task_id=?", (row["task_id"],)).fetchall()}
        if f["review_basis"]:
            review_id = f["review_basis"].removeprefix("progress:")
            if ":" not in review_id:
                progress_ids.add(review_id)
        requested = {
            normalize_followup_contact_key(context_nodes[result.node_id].kind.value, context_nodes[result.node_id].basis_ref, row["task_id"], progress_ids)
            for result in decision.node_results if result.outcome.value == "contact"
        }
        risk_nodes = [node for node in context.due_checkpoints if node.kind == FollowupNodeKind.DEADLINE_RISK and normalize_followup_contact_key(node.kind.value, node.basis_ref, row["task_id"], progress_ids) in requested]
        if risk_nodes:
            reminders = c.execute("SELECT r.rule_json,ro.scheduled_at FROM notifications n JOIN reminder_occurrences ro ON ro.id=n.occurrence_id JOIN task_reminders r ON r.id=ro.reminder_id JOIN notification_members m ON m.notification_id=n.id WHERE m.task_id=? AND n.kind='reminder'", (row["task_id"],)).fetchall()
            if any(json.loads(reminder["rule_json"])["kind"] in ("before_deadline", "before_date") and abs((self._dt(reminder["scheduled_at"]) - node.at).total_seconds()) <= 1800 for node in risk_nodes for reminder in reminders):
                return self._stale_check(c, row, now, "reminder_covered")
        contacted = {
            normalize_followup_contact_key(context_nodes[result.node_id].kind.value, context_nodes[result.node_id].basis_ref, row["task_id"], progress_ids)
            for result in decision.node_results if result.outcome.value == "contact"
        }
        historical = {
            normalize_followup_contact_key(item["kind"], item["basis_ref"], row["task_id"], progress_ids)
            for record in c.execute("SELECT n.contact_keys_json " + _TASK_CONTACTS_SQL, (row["task_id"],)).fetchall()
            for item in json.loads(record[0])
        }
        if contacted & historical:
            raise InvalidFollowupDecision("同一联系依据已联系")
        nodes = json.loads(f["checkpoints_json"])
        due_ids = {result.node_id for result in decision.node_results}
        replacement = [node for node in nodes if node["id"] not in due_ids]
        for node in nodes:
            if node["id"] in due_ids and node["kind"] == FollowupNodeKind.USER_TIME.value:
                result = next(value for value in decision.node_results if value.node_id == node["id"])
                if result.outcome.value != "contact":
                    raise InvalidFollowupDecision("到期的 user_time 必须联系")
        review_basis = normalize_progress_basis_ref(f["review_basis"], progress_ids) if f["review_basis"] else None
        review_count = f["review_count"]
        reviewed_nodes = [context_nodes[r.node_id] for r in decision.node_results if context_nodes[r.node_id].kind == FollowupNodeKind.REVIEW]
        if reviewed_nodes:
            basis = normalize_progress_basis_ref(reviewed_nodes[0].basis_ref, progress_ids)
            review_count = review_count + 1 if review_basis == basis else 1
            review_basis = basis
        plan = decision.next_plan
        reason = decision.waiting_reason
        plan_basis = normalize_progress_basis_ref(plan.basis_ref, progress_ids) if plan else None
        if plan and review_count >= 3 and plan_basis == review_basis:
            plan = None
            plan_basis = None
            reason = "暂未形成新的联系依据，等待新信息"
        if plan:
            existing_review = next((n for n in replacement if n["kind"] == FollowupNodeKind.REVIEW.value and normalize_progress_basis_ref(n["basis_ref"], progress_ids) == plan_basis and self._dt(n["at"]) == plan.at), None)
            replacement = [n for n in replacement if n["kind"] != FollowupNodeKind.REVIEW.value]
            if existing_review:
                existing_review["basis_ref"] = plan_basis
                replacement.append(existing_review)
            else:
                replacement.append({"id":str(uuid4()),"kind":FollowupNodeKind.REVIEW.value,"at":self._stamp(plan.at),"purpose":plan.purpose,"basis_ref":plan_basis,"explicit_time":False})
        for node in replacement:
            if node["kind"] == FollowupNodeKind.REVIEW.value:
                node["basis_ref"] = normalize_progress_basis_ref(node["basis_ref"], progress_ids)
        if sum(n["kind"] == FollowupNodeKind.REVIEW.value for n in replacement) > 1 or len(replacement) > 8:
            raise InvalidFollowupDecision("安排节点总数不能超过 8 个")
        contact_keys = []
        for result in decision.node_results:
            if result.outcome.value == "contact":
                key_kind, key_basis = normalize_followup_contact_key(context_nodes[result.node_id].kind.value,
                    context_nodes[result.node_id].basis_ref, row["task_id"], progress_ids)
                contact_keys.append({"kind":key_kind,"basis_ref":key_basis})
        notification_id = None
        if contact_keys:
            contact_keys.sort(key=lambda k:(k["kind"],k["basis_ref"]))
            title = c.execute("SELECT title FROM personal_tasks WHERE id=?", (row["task_id"],)).fetchone()[0]
            cur = c.execute("INSERT INTO notifications(kind,occurrence_id,followup_check_id,contact_keys_json,superseded_at,created_at,title,body) VALUES('followup',NULL,?,?,NULL,?,?,?)", (row["id"],json.dumps(contact_keys,sort_keys=True),self._stamp(now),title,decision.message))
            notification_id = cur.lastrowid
            c.execute("INSERT INTO notification_members(notification_id,task_id,title_snapshot,missed,overdue) VALUES(?,?,?,0,0)", (notification_id,row["task_id"],title))
        replacement.sort(key=lambda n:(n["at"],n["id"]))
        waiting = "user" if contact_keys else ("checkpoint" if replacement else "user")
        changed = c.execute("UPDATE attentions SET checkpoints_json=?,next_check_at=?,waiting=?,next_action_reason=?,review_basis=?,review_count=?,version=version+1,updated_at=? WHERE kind='task_progress' AND id=? AND version=?", (json.dumps(replacement),self._stamp(min((self._dt(n["at"]) for n in replacement),default=None)),waiting,reason,review_basis,review_count,self._stamp(now),row["attention_id"], row["followup_version"]))
        if changed.rowcount != 1:
            raise PersonalTaskVersionConflict(row["task_id"])
        self._commit_task_check(c, row, decision, notification_id, now)
        updated = c.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?",(row["id"],)).fetchone()
        return AppliedFollowupCheck(self._check(updated),notification_id,tuple(due_ids))

    def _commit_task_check(
        self, c: sqlite3.Connection, row: sqlite3.Row, decision: FollowupDecision | FollowupDecisionV2,
        notification_id: int | None, now: datetime,
    ) -> None:
        metadata = None
        if notification_id is not None:
            context = self._check(row).input
            assert context is not None
            contacted = {r.node_id for r in decision.node_results if r.outcome.value == "contact"}
            nodes = [node for node in context.due_checkpoints if node.id in contacted]
            promised = min((node.at for node in nodes if node.kind == FollowupNodeKind.USER_TIME), default=None)
            refs = [fact.event_id for fact in context.external_facts if fact.visible and fact.event_id in decision.evidence_refs] if isinstance(context, FollowupCheckContextV3) else []
            # 事务策略已在提交前核对联系下限，站内消息可立即交给投递端复核。
            c.execute("UPDATE notifications SET deliver_after=? WHERE id=?", (self._stamp(now), notification_id))
            metadata = json.dumps({
                "purpose": "report" if promised and isinstance(context, FollowupCheckContextV3) else "question",
                "targets": [{"attention_id": row["attention_id"], "version": row["followup_version"] + 1}],
                "evidence_refs": refs, "node_ids": [node.id for node in nodes],
                "promised_at": self._stamp(promised), "replaces": [],
            })
        c.execute(
            "UPDATE followup_checks SET state='applied',decision_json=?,notification_id=?,contact_meta_json=?,updated_at=? "
            "WHERE strategy='task' AND id=?",
            (decision.model_dump_json(), notification_id, metadata, self._stamp(now), row["id"]),
        )
        c.execute(
            "UPDATE check_attentions SET after_version=? WHERE check_id=? AND attention_id=?",
            (row["followup_version"] + 1, row["id"], row["attention_id"]),
        )

    def _stale_check(self, connection, row, now, code):
        f=connection.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?",(row["task_id"],)).fetchone()
        if f:
            nodes=json.loads(f["checkpoints_json"])
            due=set(json.loads(row["due_node_ids_json"]))
            replacements={node["id"]:str(uuid4()) for node in nodes if node["id"] in due}
            eligibility=self._dt(f["contact_after"])
            last=connection.execute("SELECT max(n.created_at) " + _TASK_CONTACTS_SQL,(row["task_id"],)).fetchone()[0]
            if f["min_contact_interval_minutes"] and last:
                interval=self._dt(last)+timedelta(minutes=f["min_contact_interval_minutes"])
                eligibility=max(eligibility,interval) if eligibility else interval
            eligibility=max(eligibility,now) if eligibility else now
            context=self._check(row).input
            if code == "contact_not_yet_allowed" and context.contact_allowed_at is not None:
                eligibility=max(eligibility,context.contact_allowed_at)
            from .followup_rules import _windowed
            preference=self._get_preferences_sync(connection)
            for node in nodes:
                if node["id"] in replacements:
                    old_at=self._dt(node["at"])
                    node["id"]=replacements[node["id"]]
                    if code != "evidence_changed":
                        node["at"]=self._stamp(_windowed(max(old_at,eligibility),ZoneInfo(context.timezone),preference) if not node["explicit_time"] else max(old_at,eligibility))
            if replacements:
                connection.execute("UPDATE attentions SET checkpoints_json=?,next_check_at=?,version=version+1,updated_at=? WHERE kind='task_progress' AND task_id=?",(json.dumps(nodes),self._stamp(min((self._dt(n["at"]) for n in nodes),default=None)),self._stamp(now),row["task_id"]))
        connection.execute("UPDATE followup_checks SET state='stale',error_code=?,updated_at=? WHERE strategy='task' AND id=?",(code,self._stamp(now),row["id"]))
        check=connection.execute("SELECT * FROM followup_checks WHERE strategy='task' AND id=?",(row["id"],)).fetchone()
        return AppliedFollowupCheck(self._check(check),None,())

    @staticmethod
    def _evidence_ids(context: FollowupCheckContext) -> set[str]:
        from .followup_rules import followup_evidence_ids
        return followup_evidence_ids(context)

    async def get(self, task_id: str, *, for_update: bool = False) -> FollowupDetail:
        return await asyncio.to_thread(self._get, task_id, for_update)

    def _get(self, task_id, for_update):
        with self._scope() as c:
            task_row = c.execute("SELECT * FROM personal_tasks WHERE id=?", (task_id,)).fetchone()
            if task_row is None:
                raise PersonalTaskNotFound(task_id)
            from .sqlite_repository import SqlitePersonalTaskRepository
            task = SqlitePersonalTaskRepository._row_to_task(task_row)
            from .followup_models import FollowupNodeKind, FollowupCheckpoint
            task_snapshot = FollowupTaskSnapshot(task.id, task.title, task.description, task.status.value,
                task.deadline.kind if task.deadline else None, task.deadline.value.isoformat() if task.deadline else None,
                task.planning.event_time.kind if task.planning.event_time else None, task.planning.event_time.value.isoformat() if task.planning.event_time else None,
                task.planning.scheduled_time.kind if task.planning.scheduled_time else None, task.planning.scheduled_time.value.isoformat() if task.planning.scheduled_time else None,
                task.planning.time_text, task.version,
                task.planning.end_time.kind if task.planning.end_time else None,
                task.planning.end_time.value.isoformat() if task.planning.end_time else None)
            latest = c.execute("SELECT * FROM task_progress WHERE task_id=? ORDER BY sequence DESC LIMIT 1", (task_id,)).fetchone()
            progress = None
            if latest:
                raw = json.loads(latest["source_json"])
                progress = FollowupProgress(latest["id"],latest["sequence"],latest["summary"],latest["blocker"],FollowupReportKind(latest["report"]),self._source(raw),latest["quote"],self._dt(latest["created_at"]),latest["operation_key"])
            f = c.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?", (task_id,)).fetchone()
            arrangement = None
            if f:
                raw_nodes=json.loads(f["checkpoints_json"])
                checkpoints=tuple(FollowupCheckpoint(n["id"],FollowupNodeKind(n["kind"]),self._dt(n["at"]),n["purpose"],n["basis_ref"],n["explicit_time"]) for n in raw_nodes)
                source=self._source(json.loads(f["source_json"]))
                arrangement=FollowupArrangementSnapshot(FollowupStatus(f["status"]),FollowupStopReason(f["stop_reason"]) if f["stop_reason"] else None,f["agreement"],source,FollowupWaiting(f["waiting"]),checkpoints,self._dt(f["next_check_at"]),self._dt(f["contact_after"]),f["min_contact_interval_minutes"],f["consecutive_not_done"],f["version"],FollowupMode(f["mode"]),f["discovery_basis"],f["next_action_reason"],f["review_basis"],f["review_count"])
            contacts=[]
            for n in c.execute("SELECT * FROM notifications WHERE followup_check_id IN (SELECT id FROM followup_checks WHERE strategy='task' AND task_id=?) AND kind='followup' ORDER BY id DESC LIMIT 10",(task_id,)).fetchall():
                keys=tuple((FollowupNodeKind(k["kind"]),k["basis_ref"]) for k in json.loads(n["contact_keys_json"]))
                contacts.append(FollowupContactSnapshot(n["id"],self._dt(n["created_at"]),n["title"],n["body"],keys,self._dt(n["read_at"])))
            error=c.execute("SELECT error_code,error_message FROM followup_checks WHERE strategy='task' AND task_id=? AND error_code IS NOT NULL ORDER BY updated_at DESC LIMIT 1",(task_id,)).fetchone()
            detail = FollowupDetail(task_snapshot,progress,arrangement,tuple(contacts),tuple(error) if error else None)
            # 编辑安排使用原始节点，不能把只读投影的占位说明回写成业务事实。
            return detail if for_update else visible_detail(c, detail, self._visible)

    async def append_progress(self, task_id: str, progress: FollowupProgress, *, expected_task_version: int, expected_followup_version: int | None) -> None:
        return await asyncio.to_thread(self._append_progress, task_id, progress, expected_task_version, expected_followup_version)

    async def record_feedback(self, task_id: str, progress: FollowupProgress, *, expected_task_version: int, expected_followup_version: int, deadline_supplied: bool, deadline: TaskDeadline | None, scheduled_time_supplied: bool, scheduled_time: TaskDeadline | None, contact_after_supplied: bool, contact_after: datetime | None, next_contact_supplied: bool, next_contact: FollowupNextContact | None, now: datetime, timezone: ZoneInfo) -> tuple[ReminderChange, ...]:
        return await asyncio.to_thread(self._record_feedback, task_id, progress, expected_task_version, expected_followup_version, deadline_supplied, deadline, scheduled_time_supplied, scheduled_time, contact_after_supplied, contact_after, next_contact_supplied, next_contact, now, timezone)

    def _record_feedback(self, task_id, progress, expected_task_version, expected_followup_version, deadline_supplied, deadline, scheduled_time_supplied, scheduled_time, contact_after_supplied, contact_after, next_contact_supplied, next_contact, now, timezone):
        with self._scope(True) as c:
            task_row = c.execute("SELECT * FROM personal_tasks WHERE id=?", (task_id,)).fetchone()
            f = c.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?", (task_id,)).fetchone()
            if task_row is None:
                raise PersonalTaskNotFound(task_id)
            source_data = asdict(progress.source)
            source_json = json.dumps(source_data, default=lambda value: value.value if hasattr(value, "value") else value.isoformat())
            source_identity = {key: value for key, value in source_data.items() if key != "recorded_at"}
            next_contact_data = next_contact.model_dump(mode="json") if next_contact is not None else None
            digest_values = [task_id, expected_task_version, expected_followup_version, progress.summary, progress.blocker,
                progress.report.value, progress.quote, source_identity, deadline_supplied, deadline,
                scheduled_time_supplied, scheduled_time, contact_after_supplied, contact_after,
                next_contact_supplied, next_contact_data]
            digest = hashlib.sha256(json.dumps(digest_values, ensure_ascii=False, sort_keys=True,
                default=lambda value: value.value.isoformat() if hasattr(value, "value") else value.isoformat()).encode()).hexdigest()
            duplicate = c.execute("SELECT operation_hash FROM task_progress WHERE operation_key=?", (progress.operation_key,)).fetchone()
            if duplicate:
                if duplicate[0] != digest:
                    raise ValueError("幂等键参数不一致")
                return ()
            if f is None or task_row["version"] != expected_task_version or f["version"] != expected_followup_version:
                raise PersonalTaskVersionConflict(task_id)
            if next_contact is not None and next_contact.at.astimezone(UTC) <= now.astimezone(UTC):
                raise InvalidPersonalTaskInput("next_contact.at 必须是未来时间")
            if f["status"] == "stopped" and next_contact_supplied and next_contact is not None:
                raise InvalidPersonalTaskInput("已停止的跟进需先明确重新启用，不能通过反馈安排联系")
            invalidated_ids = set()
            for check_row in c.execute("SELECT due_node_ids_json FROM followup_checks WHERE strategy='task' AND task_id=? AND state IN ('pending','running','failed')", (task_id,)).fetchall():
                invalidated_ids.update(json.loads(check_row[0]))
            from .sqlite_repository import SqlitePersonalTaskRepository
            before = SqlitePersonalTaskRepository._row_to_task(task_row)
            if scheduled_time_supplied and before.planning.kind.value == "event":
                raise InvalidPersonalTaskInput("事件不能设置任务执行时间")
            planning = before.planning.move_scheduled(scheduled_time) if scheduled_time_supplied else before.planning
            new_deadline = deadline if deadline_supplied else before.deadline
            status = before.status
            completed_at = before.completed_at
            if progress.report == FollowupReportKind.COMPLETED:
                status = PersonalTaskStatus.COMPLETED
                completed_at = now
            elif progress.report == FollowupReportKind.CANCELLED:
                status = PersonalTaskStatus.CANCELLED
                completed_at = None
            reminder_changes = ()
            if new_deadline != before.deadline or planning != before.planning or status != before.status:
                updated = replace(before, deadline=new_deadline, planning=planning, status=status, completed_at=completed_at,
                    updated_at=now, version=before.version + 1)
                task_repo = SqlitePersonalTaskRepository(self._db_path, timezone, connection=c)
                _, reminder_changes = task_repo._replace_sync(updated, expected_task_version, now, timezone)
            sequence = c.execute("SELECT coalesce(max(sequence),0)+1 FROM task_progress WHERE task_id=?", (task_id,)).fetchone()[0]
            c.execute("INSERT INTO task_progress(id,task_id,sequence,summary,blocker,report,source_json,quote,operation_key,operation_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (progress.id, task_id, sequence, progress.summary, progress.blocker, progress.report.value, source_json,
                    progress.quote, progress.operation_key, digest, self._stamp(progress.created_at)))
            f = c.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?", (task_id,)).fetchone()
            if progress.report in (FollowupReportKind.COMPLETED, FollowupReportKind.CANCELLED):
                return reminder_changes
            new_contact_after = contact_after if contact_after_supplied else self._dt(f["contact_after"])
            last_contact = c.execute("SELECT max(n.created_at) " + _TASK_CONTACTS_SQL, (task_id,)).fetchone()[0]
            lower_bound = new_contact_after
            if f["min_contact_interval_minutes"] is not None and last_contact:
                interval_at = self._dt(last_contact) + timedelta(minutes=f["min_contact_interval_minutes"])
                lower_bound = max(lower_bound, interval_at) if lower_bound else interval_at
            if next_contact is not None and lower_bound is not None and next_contact.at.astimezone(UTC) < lower_bound:
                raise InvalidPersonalTaskInput("明确联系时间早于已有联系下限；请同时调整 contact_after")
            count = f["consecutive_not_done"] + (progress.report == FollowupReportKind.NOT_DONE)
            if progress.report == FollowupReportKind.UPDATED:
                count = 0
            if f["status"] == "stopped":
                waiting = "none"
                nodes = []
                next_action_reason = f["next_action_reason"]
                review_basis = f["review_basis"]
                review_count = f["review_count"]
            else:
                nodes = [node for node in json.loads(f["checkpoints_json"])
                    if node["kind"] not in (FollowupNodeKind.PROGRESS.value, FollowupNodeKind.REVIEW.value)]
                slot_prefix = f"next-contact:{task_id}:"
                if next_contact_supplied:
                    nodes = [node for node in nodes if not (
                        node["kind"] == FollowupNodeKind.USER_TIME.value and node["basis_ref"].startswith(slot_prefix))]
                    if next_contact is not None:
                        source_id = progress.source.input_message_id or progress.source.request_id
                        checkpoint = make_checkpoint(FollowupNodeKind.USER_TIME, next_contact.at,
                            next_contact.purpose, f"{slot_prefix}{source_id}", True)
                        nodes.append({"id":checkpoint.id,"kind":checkpoint.kind.value,"at":self._stamp(checkpoint.at),
                            "purpose":checkpoint.purpose,"basis_ref":checkpoint.basis_ref,"explicit_time":checkpoint.explicit_time})
                for node in nodes:
                    if node["kind"] == FollowupNodeKind.USER_TIME.value and node["basis_ref"].startswith(slot_prefix):
                        if lower_bound is not None and self._dt(node["at"]) < lower_bound:
                            raise InvalidPersonalTaskInput("明确联系时间早于已有联系下限；请同时调整 contact_after")
                review_basis = f"progress:{progress.id}"
                review = make_checkpoint(FollowupNodeKind.REVIEW, now, "根据最新进展判断下一步", review_basis, False)
                nodes.append({"id":review.id,"kind":review.kind.value,"at":self._stamp(review.at),
                    "purpose":review.purpose,"basis_ref":review.basis_ref,"explicit_time":review.explicit_time})
                if len(nodes) > 8:
                    raise InvalidPersonalTaskInput("跟进节点最多 8 个")
                waiting = "checkpoint"
                next_action_reason = "已记录，正在安排下一步"
                review_count = 0
            for node in nodes:
                if node["id"] in invalidated_ids:
                    node["id"] = str(uuid4())
            nodes.sort(key=lambda node: (node["at"], node["id"]))
            changed = c.execute("UPDATE attentions SET source_json=?,waiting=?,checkpoints_json=?,next_check_at=?,contact_after=?,consecutive_not_done=?,review_basis=?,review_count=?,next_action_reason=?,version=?,updated_at=? WHERE kind='task_progress' AND id=? AND version=?",
                (source_json, waiting, json.dumps(nodes), self._stamp(min((self._dt(n["at"]) for n in nodes), default=None)),
                    self._stamp(new_contact_after), count, review_basis, review_count, next_action_reason,
                    expected_followup_version + 1, self._stamp(now), f["id"], f["version"]))
            if changed.rowcount != 1:
                raise PersonalTaskVersionConflict(task_id)
            c.execute("UPDATE followup_checks SET state='stale',error_code='feedback_received',updated_at=? WHERE strategy='task' AND task_id=? AND state IN ('pending','running','failed')", (self._stamp(now), task_id))
            _supersede_pending_questions(c, task_id, f["id"], now)
            return reminder_changes

    def _append_progress(self, task_id, progress, expected_task_version, expected_followup_version):
        with self._scope(True) as c:
            task=c.execute("SELECT version FROM personal_tasks WHERE id=?",(task_id,)).fetchone()
            if task is None: raise PersonalTaskNotFound(task_id)
            if task["version"] != expected_task_version: raise PersonalTaskVersionConflict(task_id)
            f=c.execute("SELECT version FROM attentions WHERE kind='task_progress' AND task_id=?",(task_id,)).fetchone()
            if (f["version"] if f else None) != expected_followup_version: raise PersonalTaskVersionConflict(task_id)
            sequence=c.execute("SELECT coalesce(max(sequence),0)+1 FROM task_progress WHERE task_id=?",(task_id,)).fetchone()[0]
            source=json.dumps(asdict(progress.source),default=lambda value:value.value if hasattr(value,"value") else value.isoformat())
            operation_hash=hashlib.sha256(json.dumps([task_id,progress.summary,progress.blocker,progress.report.value,progress.quote,source],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
            existing=c.execute("SELECT operation_hash FROM task_progress WHERE operation_key=?",(progress.operation_key,)).fetchone()
            if existing:
                if existing[0] != operation_hash: raise ValueError("幂等键参数不一致")
                return
            c.execute("INSERT INTO task_progress(id,task_id,sequence,summary,blocker,report,source_json,quote,operation_key,operation_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",(progress.id,task_id,sequence,progress.summary,progress.blocker,progress.report.value,source,progress.quote,progress.operation_key,operation_hash,self._stamp(progress.created_at)))

    async def upsert_followup(self, task_id: str, arrangement: FollowupArrangementSnapshot, *, expected_task_version: int, expected_followup_version: int | None) -> None:
        return await asyncio.to_thread(self._upsert_followup, task_id, arrangement, expected_task_version, expected_followup_version)

    def _upsert_followup(self, task_id, arrangement, expected_task_version, expected_followup_version):
        with self._scope(True) as c:
            task=c.execute("SELECT version FROM personal_tasks WHERE id=?",(task_id,)).fetchone()
            if task is None: raise PersonalTaskNotFound(task_id)
            if task["version"] != expected_task_version: raise PersonalTaskVersionConflict(task_id)
            old=c.execute("SELECT version,created_at,status FROM attentions WHERE kind='task_progress' AND task_id=?",(task_id,)).fetchone()
            if (old["version"] if old else None) != expected_followup_version: raise PersonalTaskVersionConflict(task_id)
            if len(arrangement.checkpoints)>8:
                raise InvalidPersonalTaskInput("跟进节点最多 8 个")
            if arrangement.status == FollowupStatus.STOPPED and (arrangement.checkpoints or arrangement.waiting != FollowupWaiting.NONE):
                raise InvalidPersonalTaskInput("stopped 跟进必须无节点并等待 none")
            if arrangement.status == FollowupStatus.ACTIVE and not arrangement.checkpoints and arrangement.waiting != FollowupWaiting.USER:
                raise InvalidPersonalTaskInput("active 无节点时必须等待 user")
            nodes=[{"id":n.id,"kind":n.kind.value,"at":self._stamp(n.at),"purpose":n.purpose,"basis_ref":n.basis_ref,"explicit_time":n.explicit_time} for n in arrangement.checkpoints]
            used={row[0] for row in c.execute("SELECT node_id FROM followup_checks WHERE strategy='task' AND task_id=?",(task_id,)).fetchall()}
            for node in nodes:
                if node["id"] in used:
                    node["id"]=str(uuid4())
            source=json.dumps(asdict(arrangement.source),default=lambda value:value.value if hasattr(value,"value") else value.isoformat())
            now=self._stamp(arrangement.source.recorded_at); version=(old["version"]+1 if old else 1)
            consecutive_not_done = 0 if old and old["status"] == FollowupStatus.STOPPED.value and arrangement.status == FollowupStatus.ACTIVE else arrangement.consecutive_not_done
            attention_id = f"task:{task_id}"
            stop_basis = None
            if arrangement.status == FollowupStatus.STOPPED:
                stop_basis = arrangement.source.input_message_id or arrangement.source.request_id or arrangement.source.run_id
            changed = c.execute(
                """INSERT INTO attentions(
                    id,owner,kind,goal_key,goal,task_id,status,stop_reason,stop_basis,agreement,source_json,
                    waiting,checkpoints_json,next_check_at,contact_after,min_contact_interval_minutes,
                    consecutive_not_done,version,created_at,updated_at,mode,discovery_basis,next_action_reason,
                    review_basis,review_count
                ) VALUES(?,'personal','task_progress',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(task_id) WHERE kind='task_progress' DO UPDATE SET
                    goal=excluded.goal,status=excluded.status,stop_reason=excluded.stop_reason,
                    stop_basis=excluded.stop_basis,agreement=excluded.agreement,source_json=excluded.source_json,
                    waiting=excluded.waiting,checkpoints_json=excluded.checkpoints_json,
                    next_check_at=excluded.next_check_at,contact_after=excluded.contact_after,
                    min_contact_interval_minutes=excluded.min_contact_interval_minutes,
                    consecutive_not_done=excluded.consecutive_not_done,version=excluded.version,
                    updated_at=excluded.updated_at,mode=excluded.mode,discovery_basis=excluded.discovery_basis,
                    next_action_reason=excluded.next_action_reason,review_basis=excluded.review_basis,
                    review_count=excluded.review_count
                WHERE attentions.id=excluded.id AND attentions.version=?""",
                (attention_id, attention_id, arrangement.agreement, task_id, arrangement.status.value,
                 arrangement.stop_reason.value if arrangement.stop_reason else None, stop_basis,
                 arrangement.agreement, source, arrangement.waiting.value, json.dumps(nodes),
                 self._stamp(min((n.at for n in arrangement.checkpoints), default=None)),
                 self._stamp(arrangement.contact_after), arrangement.min_contact_interval_minutes,
                 consecutive_not_done, version, old["created_at"] if old else now, now, arrangement.mode.value,
                 arrangement.discovery_basis, arrangement.next_action_reason, arrangement.review_basis,
                 arrangement.review_count, expected_followup_version),
            )
            if changed.rowcount != 1:
                raise PersonalTaskVersionConflict(task_id)
            c.execute("UPDATE followup_checks SET state='stale',error_code='followup_changed',updated_at=? WHERE strategy='task' AND task_id=? AND state IN ('pending','running','failed')",(now,task_id))
            if arrangement.status == FollowupStatus.STOPPED:
                from .attention_repository import _supersede
                _supersede(c, attention_id, arrangement.source.recorded_at, stopped=True)

    async def apply_task_change(self, connection: sqlite3.Connection, before: PersonalTask, after: PersonalTask, source: FollowupSource, *, now: datetime, timezone: ZoneInfo) -> None:
        await asyncio.to_thread(apply_task_change_sync, connection, before, after, source, now=now, timezone=timezone)


def _supersede_pending_questions(connection: sqlite3.Connection, task_id: str, attention_id: str, now: datetime) -> None:
    """已到达用户或已读的询问仍是可追溯的联系记录。"""
    connection.execute("""UPDATE notifications SET superseded_at=?
        WHERE kind='followup' AND superseded_at IS NULL AND read_at IS NULL
        AND followup_check_id IN (SELECT id FROM followup_checks WHERE
            ((strategy='task' AND task_id=?) OR EXISTS (SELECT 1 FROM json_each(contact_meta_json,'$.targets') t
                WHERE json_extract(t.value,'$.attention_id')=?))
            AND coalesce(json_extract(contact_meta_json,'$.purpose'),'question')='question')
        AND NOT EXISTS (SELECT 1 FROM notification_deliveries d
            WHERE d.notification_id=notifications.id AND d.status='accepted')""",
        (SqliteFollowupRepository._stamp(now), task_id, attention_id))


def apply_task_change_sync(connection, before: PersonalTask, after: PersonalTask, source: FollowupSource, *, now: datetime, timezone: ZoneInfo) -> None:
    """在事务原有写事务中同步结束状态或重建时间依据节点。"""
    row = connection.execute("SELECT * FROM attentions WHERE kind='task_progress' AND task_id=?", (after.id,)).fetchone()
    if row is None:
        return
    if row["status"] == "stopped" and after.status.value in ("pending", "in_progress"):
        return
    if after.status.value not in ("pending", "in_progress"):
        connection.execute("UPDATE attentions SET status='stopped',stop_reason='task_ended',stop_basis=task_id,waiting='none',checkpoints_json='[]',next_check_at=NULL,version=version+1,updated_at=? WHERE kind='task_progress' AND task_id=?", (SqliteFollowupRepository._stamp(now), after.id))
        connection.execute("UPDATE followup_checks SET state='stale',error_code='task_ended',updated_at=? WHERE strategy='task' AND task_id=? AND state IN ('pending','running','failed')", (SqliteFollowupRepository._stamp(now), after.id))
        _supersede_pending_questions(connection, after.id, row["id"], now)
        return
    preferences = connection.execute("SELECT window_start,window_end,version FROM assistant_contact_preferences WHERE id=1").fetchone()
    prior = json.loads(row["checkpoints_json"])
    deadline_changed=before.deadline != after.deadline
    before_plan=before.planning.scheduled_time or before.planning.event_time
    after_plan=after.planning.scheduled_time or after.planning.event_time
    end_changed = before.planning.end_time != after.planning.end_time
    plan_changed = before_plan != after_plan or end_changed or before.planning.kind != after.planning.kind
    before_event=before.planning.event_time if before.planning.kind.value == "event" else None
    after_event=after.planning.event_time if after.planning.kind.value == "event" else None
    event_changed = before.planning.kind != after.planning.kind or before_event != after_event or end_changed
    observed_event_change=row["mode"] == FollowupMode.OBSERVED.value and event_changed
    discovery_basis=row["discovery_basis"]
    review_basis=row["review_basis"]
    review_count=row["review_count"]
    next_action_reason=row["next_action_reason"]
    if deadline_changed or plan_changed or observed_event_change:
        generated = task_checkpoints(after, now=now, timezone=timezone, preferences=FollowupContactPreferenceSnapshot(preferences[0], preferences[1], preferences[2]))
        generated_json=[json.loads(json.dumps(asdict(node),default=lambda value:value.value if hasattr(value,"value") else value.isoformat())) for node in generated]
        replaced_kinds=set()
        if deadline_changed: replaced_kinds.update(("deadline_risk","deadline_result"))
        if plan_changed: replaced_kinds.add("planned_result")
        if observed_event_change:
            if after_event is not None:
                checkpoints=[node for node in prior if node["kind"] != FollowupNodeKind.REVIEW.value]
                local_day = last_event_day(after, timezone)
                start_hour,start_minute=map(int,preferences[0].split(":"))
                review_at=datetime.combine(local_day+timedelta(days=1),time(start_hour,start_minute),timezone).astimezone(UTC)
                new_basis=event_basis_ref(after.id,after_event.kind,after_event.value)
                review=make_checkpoint(FollowupNodeKind.REVIEW,review_at,"核对事件结果",new_basis,False)
                checkpoints.append({"id":review.id,"kind":review.kind.value,"at":SqliteFollowupRepository._stamp(review.at),"purpose":review.purpose,"basis_ref":review.basis_ref,"explicit_time":review.explicit_time})
                discovery_basis=new_basis
                review_basis=new_basis
                review_count=0
            else:
                checkpoints=[node for node in prior if not (node["kind"] == FollowupNodeKind.REVIEW.value and node["basis_ref"] == discovery_basis)]
                old_basis=discovery_basis
                discovery_basis=None
                if review_basis == old_basis:
                    review_basis=None
                    review_count=0
            next_action_reason=None
            checkpoints.extend(node for node in generated_json if node["kind"] in ("deadline_risk","deadline_result") and deadline_changed)
        else:
            checkpoints=[node for node in prior if node["kind"] not in replaced_kinds]
            if event_changed and discovery_basis:
                # 观察转为明确跟进后，原观察回顾仅在原事件时间仍有效时保留。
                checkpoints = [node for node in checkpoints if not (
                    node["kind"] == FollowupNodeKind.REVIEW.value and node["basis_ref"] == discovery_basis)]
                if review_basis == discovery_basis:
                    review_basis, review_count, next_action_reason = None, 0, None
                discovery_basis = None
            checkpoints.extend(node for node in generated_json if node["kind"] in replaced_kinds)
    else:
        checkpoints=prior
    # 用被替换的原时间依据定位已消费的旧节点，保留同一事务的其他联系和仍成立的汇报。
    stale_bases = set()
    if event_changed and row["discovery_basis"]:
        stale_bases.add(row["discovery_basis"])
    if deadline_changed and before.deadline:
        stale_bases.add(f"task:{after.id}:deadline:{before.deadline.value.isoformat()}")
    if plan_changed and before_plan:
        origin = "scheduled" if before.planning.scheduled_time else "event"
        basis = f"task:{after.id}:{origin}:{before_plan.value.isoformat()}"
        stale_bases.add(normalize_event_contact_key("planned_result", basis, after.id)[1])
    if stale_bases:
        for notification in connection.execute("""SELECT n.id,n.contact_keys_json,
                json_extract(fc.contact_meta_json,'$.node_ids') AS contacted,
                json_extract(fc.input_json,'$.due_checkpoints') AS due
                FROM notifications n
                JOIN followup_checks fc ON fc.id=n.followup_check_id
                WHERE fc.strategy='task' AND fc.task_id=? AND n.kind='followup' AND n.superseded_at IS NULL
                AND n.read_at IS NULL AND coalesce(json_extract(fc.contact_meta_json,'$.purpose'),'question')='question'
                AND NOT EXISTS(SELECT 1 FROM notification_deliveries d WHERE d.notification_id=n.id
                    AND d.status='accepted')""", (after.id,)).fetchall():
            if any(normalize_event_contact_key(item["kind"], item["basis_ref"], after.id)[1] in stale_bases
                   for item in json.loads(notification["contact_keys_json"])):
                connection.execute("UPDATE notifications SET superseded_at=? WHERE id=?",
                                   (SqliteFollowupRepository._stamp(now), notification["id"]))
                # 消息整条失效，但其中与原时间无关的约定并未送达。按实际联系过的节点重排，
                # 不复用已提交检查的节点号，也不让已替换的下次联系或回顾覆盖新约定。
                contacted = set(json.loads(notification["contacted"] or "[]"))
                if len(contacted) < 2:
                    continue
                for node in json.loads(notification["due"]):
                    if (node["id"] not in contacted or
                            normalize_event_contact_key(node["kind"], node["basis_ref"], after.id)[1] in stale_bases):
                        continue
                    if node["basis_ref"].startswith("next-contact:") and any(
                            n["basis_ref"].startswith("next-contact:") for n in checkpoints):
                        continue
                    if node["kind"] == FollowupNodeKind.REVIEW.value and any(
                            n["kind"] == node["kind"] for n in checkpoints):
                        continue
                    checkpoints.append(node)
    active_due=set()
    for check in connection.execute("SELECT due_node_ids_json FROM followup_checks WHERE strategy='task' AND task_id=?",(after.id,)).fetchall():
        active_due.update(json.loads(check[0]))
    changed_kinds=set()
    if deadline_changed: changed_kinds.update(("deadline_risk","deadline_result"))
    if plan_changed: changed_kinds.add("planned_result")
    if observed_event_change:
        changed_kinds.add(FollowupNodeKind.REVIEW.value)
    for checkpoint in checkpoints:
        if checkpoint["id"] in active_due or checkpoint["kind"] in changed_kinds:
            checkpoint["id"]=str(uuid4())
    if len(checkpoints)>8:
        raise InvalidPersonalTaskInput("跟进节点最多 8 个")
    checkpoints.sort(key=lambda node: (node["at"], node["id"]))
    next_at = min((node["at"] for node in checkpoints), default=None)
    connection.execute("UPDATE attentions SET source_json=?,checkpoints_json=?,next_check_at=?,waiting=?,version=version+1,updated_at=?,discovery_basis=?,review_basis=?,review_count=?,next_action_reason=? WHERE kind='task_progress' AND task_id=?", (json.dumps(asdict(source), default=lambda value: value.value if hasattr(value, "value") else value.isoformat()), json.dumps(checkpoints), next_at, "checkpoint" if checkpoints else "user", SqliteFollowupRepository._stamp(now), discovery_basis, review_basis, review_count, next_action_reason, after.id))
    connection.execute("UPDATE followup_checks SET state='stale',error_code='task_changed',updated_at=? WHERE strategy='task' AND task_id=? AND state IN ('pending','running','failed')", (SqliteFollowupRepository._stamp(now), after.id))
