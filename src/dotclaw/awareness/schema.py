"""个人事务 v10 → v11。仅在离线升级时替换旧跟进表。"""

from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from ..personal_tasks.followup_models import FollowupNodeKind, FollowupStopReason
from ..personal_tasks.followup_repository import SqliteFollowupRepository
from ..personal_tasks.repository import PersonalTaskStorageError


_ARRANGEMENT = (
    "task_id,status,stop_reason,agreement,source_json,waiting,checkpoints_json,next_check_at,contact_after,"
    "min_contact_interval_minutes,consecutive_not_done,version,created_at,updated_at,mode,discovery_basis,"
    "next_action_reason,review_basis,review_count"
)
_CHECK = (
    "id,task_id,node_id,due_node_ids_json,scheduled_at,task_version,followup_version,progress_sequence,"
    "state,attempt,run_id,input_json,request_json,attempts_json,decision_json,notification_id,"
    "retry_at,error_code,error_message,created_at,updated_at"
)

_TABLES = {
    "awareness_sources": """
        id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL, grant_id TEXT NOT NULL, scope_key TEXT NOT NULL,
        config_json TEXT NOT NULL CHECK(json_valid(config_json)), definition_hash TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1 CHECK(version>0),
        status TEXT NOT NULL CHECK(status IN ('baselining','active','blocked','stopped')),
        interval INTEGER NOT NULL CHECK(interval>0), next_due TEXT, last_success TEXT, sync_position TEXT,
        coverage_from TEXT, gap INTEGER NOT NULL DEFAULT 0 CHECK(gap IN (0,1)), last_error TEXT,
        grant_fingerprint TEXT, created_at TEXT, updated_at TEXT, UNIQUE(owner,scope_key)""",
    "awareness_previews": """
        id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL, actor TEXT NOT NULL, scope_key TEXT NOT NULL,
        config_hash TEXT NOT NULL, definition_hash TEXT NOT NULL, grant_fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL, result_json TEXT, error_code TEXT,
        CHECK((result_json IS NULL) != (error_code IS NULL))""",
    "awareness_collections": """
        id TEXT PRIMARY KEY NOT NULL, source_id TEXT NOT NULL REFERENCES awareness_sources(id),
        source_version INTEGER NOT NULL CHECK(source_version>0), trigger TEXT NOT NULL, due TEXT NOT NULL,
        started TEXT NOT NULL, finished TEXT, state TEXT NOT NULL
            CHECK(state IN ('running','completed','failed','stale','interrupted')),
        position_before TEXT, position_after TEXT, page_count INTEGER NOT NULL DEFAULT 0 CHECK(page_count>=0),
        item_count INTEGER NOT NULL DEFAULT 0 CHECK(item_count>=0), new_count INTEGER NOT NULL DEFAULT 0 CHECK(new_count>=0),
        error_code TEXT, error_message TEXT, UNIQUE(source_id,id)""",
    "awareness_events": """
        id TEXT PRIMARY KEY NOT NULL, source_id TEXT NOT NULL REFERENCES awareness_sources(id),
        collection_id TEXT NOT NULL, item_key TEXT NOT NULL, revision TEXT NOT NULL,
        previous_event_id TEXT REFERENCES awareness_events(id), observed_at TEXT NOT NULL, occurred_at TEXT,
        selected_fields TEXT NOT NULL CHECK(json_valid(selected_fields)),
        status TEXT NOT NULL CHECK(status IN ('baseline','pending','claimed','applied','failed')),
        FOREIGN KEY(source_id,collection_id) REFERENCES awareness_collections(source_id,id),
        UNIQUE(source_id,item_key,revision)""",
    "attentions": """
        id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('task_progress','watch')),
        goal_key TEXT NOT NULL, goal TEXT NOT NULL, task_id TEXT REFERENCES personal_tasks(id) ON DELETE SET NULL,
        expected_result TEXT, waiting_for TEXT, expected_at TEXT, report_at TEXT, timezone TEXT,
        fulfilled_event_id TEXT REFERENCES awareness_events(id), end_condition TEXT,
        latest_basis TEXT REFERENCES awareness_events(id), progress_summary TEXT, stop_basis TEXT,
        status TEXT NOT NULL CHECK(status IN ('active','stopped')), stop_reason TEXT, agreement TEXT,
        source_json TEXT CHECK(source_json IS NULL OR json_valid(source_json)),
        waiting TEXT CHECK(waiting IN ('checkpoint','user','none')),
        checkpoints_json TEXT NOT NULL DEFAULT '[]' CHECK(json_type(checkpoints_json)='array'),
        next_check_at TEXT, contact_after TEXT,
        min_contact_interval_minutes INTEGER CHECK(min_contact_interval_minutes>0),
        consecutive_not_done INTEGER NOT NULL DEFAULT 0 CHECK(consecutive_not_done>=0),
        version INTEGER NOT NULL CHECK(version>0), created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        mode TEXT CHECK(mode IN ('explicit','observed')), discovery_basis TEXT,
        next_action_reason TEXT CHECK(length(next_action_reason)<=500), review_basis TEXT,
        review_count INTEGER NOT NULL DEFAULT 0 CHECK(review_count>=0), UNIQUE(owner,goal_key),
        CHECK((kind='watch' AND mode IS NULL AND end_condition IS NOT NULL) OR
              (kind='task_progress' AND mode IS NOT NULL AND agreement IS NOT NULL AND source_json IS NOT NULL
               AND waiting IS NOT NULL AND (status='active' OR
                   (waiting='none' AND checkpoints_json='[]' AND next_check_at IS NULL))))""",
    "followup_checks": """
        id TEXT PRIMARY KEY NOT NULL, task_id TEXT REFERENCES personal_tasks(id) ON DELETE SET NULL,
        node_id TEXT, due_node_ids_json TEXT, scheduled_at TEXT, task_version INTEGER, followup_version INTEGER,
        progress_sequence INTEGER, state TEXT NOT NULL CHECK(state IN ('pending','running','applied','failed','stale')),
        attempt INTEGER NOT NULL CHECK(attempt BETWEEN 1 AND 3), run_id TEXT, input_json TEXT, request_json TEXT,
        attempts_json TEXT NOT NULL, decision_json TEXT, notification_id INTEGER UNIQUE REFERENCES notifications(id)
            ON DELETE SET NULL, retry_at TEXT, error_code TEXT, error_message TEXT, created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, strategy TEXT NOT NULL CHECK(strategy IN ('task','awareness')),
        trigger_kind TEXT NOT NULL, trigger_key TEXT NOT NULL, attention_id TEXT REFERENCES attentions(id),
        event_id TEXT REFERENCES awareness_events(id), prior_check_id TEXT REFERENCES followup_checks(id),
        relation_kind TEXT CHECK(relation_kind IN ('new','same','older','update','correction','conflict')),
        contact_meta_json TEXT, previous_check_id TEXT REFERENCES followup_checks(id), basis_versions_json TEXT,
        UNIQUE(task_id,node_id),
        CHECK((strategy='task' AND trigger_kind='task_due' AND attention_id IS NOT NULL AND node_id IS NOT NULL
               AND due_node_ids_json IS NOT NULL AND scheduled_at IS NOT NULL AND task_version IS NOT NULL
               AND followup_version IS NOT NULL AND progress_sequence IS NOT NULL)
           OR (strategy='awareness' AND ((trigger_kind='event' AND event_id IS NOT NULL)
               OR (trigger_kind='watch_due' AND attention_id IS NOT NULL))))""",
    "attention_sources": """
        attention_id TEXT NOT NULL REFERENCES attentions(id), source_id TEXT NOT NULL REFERENCES awareness_sources(id),
        PRIMARY KEY(attention_id,source_id)""",
    "check_attentions": """
        check_id TEXT NOT NULL REFERENCES followup_checks(id), attention_id TEXT NOT NULL REFERENCES attentions(id),
        before_version INTEGER, after_version INTEGER, PRIMARY KEY(check_id,attention_id)""",
    "attention_inputs": """
        attention_id TEXT NOT NULL REFERENCES attentions(id), input_message_id TEXT NOT NULL, operation_key TEXT NOT NULL,
        PRIMARY KEY(attention_id,input_message_id,operation_key)""",
    "awareness_job_links": """
        job_id TEXT NOT NULL REFERENCES background_jobs(id), execution_id TEXT,
        attention_id TEXT REFERENCES attentions(id), check_id TEXT REFERENCES followup_checks(id),
        CHECK((attention_id IS NULL) != (check_id IS NULL)),
        FOREIGN KEY(job_id,execution_id) REFERENCES background_executions(job_id,id)""",
}

_INDEXES = {
    "idx_awareness_sources_due": "ON awareness_sources(status,next_due,id)",
    "idx_awareness_collections_running": "UNIQUE ON awareness_collections(source_id) WHERE state='running'",
    "idx_awareness_collections_source": "ON awareness_collections(source_id,started,id)",
    "idx_awareness_events_item": "ON awareness_events(source_id,item_key,observed_at,id)",
    "idx_awareness_events_pending": "ON awareness_events(status,observed_at,id)",
    "idx_attentions_progress": "UNIQUE ON attentions(task_id) WHERE kind='task_progress'",
    "idx_attentions_task": "ON attentions(task_id,kind,status)",
    "idx_attentions_due": "ON attentions(status,next_check_at,id)",
    "idx_attentions_report": "ON attentions(status,report_at,id)",
    "idx_followup_checks_state": "ON followup_checks(state,retry_at,scheduled_at)",
    "idx_checks_trigger": "UNIQUE ON followup_checks(strategy,trigger_kind,trigger_key) WHERE strategy='awareness' AND state!='stale'",
    "idx_checks_prior": "ON followup_checks(prior_check_id)",
    "idx_checks_successor": "UNIQUE ON followup_checks(prior_check_id) WHERE state='applied' AND relation_kind IN ('update','correction')",
    "idx_checks_attention": "ON followup_checks(attention_id,updated_at)",
    "idx_checks_event": "ON followup_checks(event_id)",
    "idx_attention_sources_source": "ON attention_sources(source_id,attention_id)",
    "idx_check_attentions_attention": "ON check_attentions(attention_id,check_id)",
    "idx_attention_inputs_input": "ON attention_inputs(input_message_id,attention_id)",
    "idx_execution_job_pair": "UNIQUE ON background_executions(job_id,id)",
    "idx_job_attention": "UNIQUE ON awareness_job_links(job_id,attention_id) WHERE execution_id IS NULL AND attention_id IS NOT NULL",
    "idx_job_check": "UNIQUE ON awareness_job_links(job_id,check_id) WHERE execution_id IS NULL AND check_id IS NOT NULL",
    "idx_execution_attention": "UNIQUE ON awareness_job_links(job_id,execution_id,attention_id) WHERE execution_id IS NOT NULL AND attention_id IS NOT NULL",
    "idx_execution_check": "UNIQUE ON awareness_job_links(job_id,execution_id,check_id) WHERE execution_id IS NOT NULL AND check_id IS NOT NULL",
    "idx_links_attention": "ON awareness_job_links(attention_id,job_id,execution_id)",
    "idx_links_check": "ON awareness_job_links(check_id,job_id,execution_id)",
}


def _validate_pairs(db: sqlite3.Connection) -> None:
    mismatch = db.execute("""
        SELECT 'notifications',n.id,n.followup_check_id FROM notifications n
        WHERE n.kind='followup' AND n.followup_check_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM followup_checks c WHERE c.id=n.followup_check_id AND c.notification_id=n.id)
        UNION ALL
        SELECT 'followup_checks',c.id,c.notification_id FROM followup_checks c
        WHERE c.notification_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM notifications n WHERE n.kind='followup' AND n.id=c.notification_id AND n.followup_check_id=c.id)
        LIMIT 1""").fetchone()
    if mismatch:
        raise PersonalTaskStorageError(f"{mismatch[0]} 主键 {mismatch[1]} 双向引用不匹配，关联 {mismatch[2]}")


def _history_digest(db: sqlite3.Connection) -> bytes:
    """包含双方同时置空、原文、投递、输入、操作回执及通知序列，逐行读取避免复制整库。"""
    digest = sha256()
    for query in (
        "SELECT id,kind,occurrence_id,followup_check_id,contact_keys_json,superseded_at,created_at,read_at,"
        "title,body,background_execution_id,deliver_after,background_event_key FROM notifications ORDER BY id",
        f"SELECT {_CHECK} FROM followup_checks ORDER BY id",
        "SELECT seq FROM sqlite_sequence WHERE name='notifications'",
        *(f"SELECT * FROM {name} ORDER BY rowid" for name in (
            "notification_members", "notification_deliveries", "assistant_input_links", "task_progress",
            "assistant_operations", "background_operations", "background_control_requests",
        )),
    ):
        digest.update(query.encode())
        for row in db.execute(query):
            digest.update(json.dumps(tuple(row), ensure_ascii=False).encode())
    return digest.digest()


def _validate_legacy(db: sqlite3.Connection, repository: SqliteFollowupRepository) -> None:
    for table, key, column in (
        ("task_progress", "id", "source_json"), ("notifications", "id", "contact_keys_json"),
        ("followup_checks", "id", "input_json"), ("followup_checks", "id", "request_json"),
        ("followup_checks", "id", "decision_json"),
    ):
        invalid = db.execute(f"SELECT {key} FROM {table} WHERE {column} IS NOT NULL AND NOT json_valid({column}) LIMIT 1").fetchone()
        if invalid:
            raise PersonalTaskStorageError(f"{table} 主键 {invalid[0]} 的 {column} 无效")
    for row in db.execute("SELECT * FROM task_followups"):
        key = row["task_id"]
        try:
            if not key or not db.execute("SELECT 1 FROM personal_tasks WHERE id=?", (key,)).fetchone():
                raise ValueError("找不到原事务")
            if row["mode"] not in ("explicit", "observed") or row["status"] not in ("active", "stopped"):
                raise ValueError("跟进模式或状态无效")
            if row["stop_reason"] is not None:
                FollowupStopReason(row["stop_reason"])
            repository._source(json.loads(row["source_json"]))
            nodes = json.loads(row["checkpoints_json"])
            if not isinstance(nodes, list):
                raise ValueError("节点必须为数组")
            for node in nodes:
                FollowupNodeKind(node["kind"])
                if not node["id"] or not repository._dt(node["at"]) or not node["basis_ref"]:
                    raise ValueError("节点依据无效")
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise PersonalTaskStorageError(f"task_followups 主键 {key} 无效：{error}") from error
    for row in db.execute("SELECT * FROM followup_checks"):
        try:
            if not row["id"] or not row["node_id"] or not db.execute(
                "SELECT 1 FROM task_followups WHERE task_id=?", (row["task_id"],)
            ).fetchone():
                raise ValueError("缺少检查标识或原跟进")
            check = repository._check(row)
            if check.input and (check.input.check_id != check.id or check.input.task.id != check.task_id):
                raise ValueError("冻结输入归属不匹配")
            if row["request_json"] is not None and (not isinstance(check.request, dict) or check.request["run_id"] != check.run_id):
                raise ValueError("冻结运行归属不匹配")
            if not isinstance(json.loads(row["due_node_ids_json"]), list) or not isinstance(json.loads(row["attempts_json"]), list):
                raise ValueError("节点或尝试历史必须为数组")
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
            raise PersonalTaskStorageError(f"followup_checks 主键 {row['id']} 无效：{error}") from error


def _index_sql(name: str, definition: str) -> str:
    unique = "UNIQUE " if definition.startswith("UNIQUE ") else ""
    return f"CREATE {unique}INDEX {name} {definition.removeprefix('UNIQUE ')}"


_EXPLORATIONS = """
    id TEXT PRIMARY KEY NOT NULL, assistant_id TEXT NOT NULL CHECK(assistant_id='personal'),
    turn_id TEXT NOT NULL UNIQUE REFERENCES assistant_turns(id),
    user_message_id TEXT NOT NULL REFERENCES assistant_turns(user_message_id), raw_revision INTEGER NOT NULL,
    quote TEXT NOT NULL, start_char INTEGER NOT NULL, accepted_at TEXT NOT NULL,
    intent TEXT NOT NULL, question TEXT NOT NULL, binding TEXT NOT NULL, permission TEXT NOT NULL,
    url TEXT NOT NULL, expires_at TEXT NOT NULL, created_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('candidate','reserved','unknown','failed','invalid','collected')),
    reason TEXT, observed_at TEXT, revision TEXT, title TEXT, excerpt TEXT,
    CHECK(status!='collected' OR (observed_at IS NOT NULL AND revision IS NOT NULL AND excerpt IS NOT NULL))"""

# 虚拟外键仅约束单次判断，旧的触发键和列顺序保持不变。
_CHECKS_V13 = _TABLES["followup_checks"].replace(
    "UNIQUE(task_id,node_id)",
    """exploration_id TEXT GENERATED ALWAYS AS (CASE WHEN trigger_kind='exploration' THEN trigger_key END)
            VIRTUAL REFERENCES explorations(id), UNIQUE(task_id,node_id)""",
).replace("OR (trigger_kind='watch_due'", """OR (trigger_kind='exploration' AND event_id IS NULL AND attention_id IS NULL)
               OR (trigger_kind='watch_due'""")


def validate_v11(db: sqlite3.Connection) -> None:
    """已发布结构只读核对，缺表、索引或约束时不得补建。"""
    definitions = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type IN ('table','index')"))
    if "task_followups" in definitions:
        raise PersonalTaskStorageError("v11 残留 task_followups")
    tables = _TABLES
    if db.execute("PRAGMA user_version").fetchone()[0] >= 13:
        tables = tables | {"explorations": _EXPLORATIONS, "followup_checks": _CHECKS_V13}
    for name, definition in tables.items():
        # SQLite 改名时只会重写表名的引号，列定义和约束保持原文。
        if definitions.get(name, "").partition("(")[2] != definition + ")":
            raise PersonalTaskStorageError(f"v11 表结构不完整：{name}")
    for name, definition in _INDEXES.items():
        if definitions.get(name) != _index_sql(name, definition):
            raise PersonalTaskStorageError(f"v11 索引不完整：{name}")
    references = {(row[3], row[2], row[4]) for row in db.execute("PRAGMA foreign_key_list(notifications)")}
    if not {("superseded_by_id", "notifications", "id"), ("followup_check_id", "followup_checks", "id")} <= references:
        raise PersonalTaskStorageError("v11 通知引用不完整")
    _validate_pairs(db)
    violation = db.execute("PRAGMA foreign_key_check").fetchone()
    if violation:
        raise PersonalTaskStorageError(f"v11 外键错误：{tuple(violation)}")


def _replace_tables(db: sqlite3.Connection, path: Path) -> None:
    _validate_pairs(db)
    _validate_legacy(db, SqliteFollowupRepository(path, connection=db))
    original = _history_digest(db)
    for name, definition in _TABLES.items():
        table = "new_followup_checks" if name == "followup_checks" else name
        db.execute(f"CREATE TABLE {table}({definition})")
    db.execute(f"""INSERT INTO attentions(id,owner,kind,goal_key,goal,{_ARRANGEMENT})
        SELECT 'task:'||task_id,'personal','task_progress','task:'||task_id,agreement,{_ARRANGEMENT}
        FROM task_followups""")
    db.execute(f"""INSERT INTO new_followup_checks({_CHECK},strategy,trigger_kind,trigger_key,attention_id)
        SELECT {_CHECK},'task','task_due',id,'task:'||task_id FROM followup_checks""")
    for old, new, columns in (
        ("task_followups", "attentions", _ARRANGEMENT),
        ("followup_checks", "new_followup_checks", _CHECK),
    ):
        if db.execute(f"SELECT (SELECT count(*) FROM {old}) != (SELECT count(*) FROM {new})").fetchone()[0] or db.execute(
            f"SELECT {columns} FROM {old} EXCEPT SELECT {columns} FROM {new} LIMIT 1"
        ).fetchone():
            raise PersonalTaskStorageError(f"{old} 迁移前后数据不一致")
    _validate_pairs(db)
    db.execute("DROP TABLE followup_checks")
    db.execute("ALTER TABLE new_followup_checks RENAME TO followup_checks")
    db.execute("ALTER TABLE notifications ADD COLUMN superseded_by_id INTEGER REFERENCES notifications(id)")
    for name, definition in _INDEXES.items():
        db.execute(_index_sql(name, definition))
    db.execute("""INSERT INTO check_attentions(check_id,attention_id,before_version,after_version)
        SELECT id,attention_id,followup_version,
            CASE WHEN state='applied' THEN followup_version+1 ELSE NULL END FROM followup_checks""")
    db.execute("DROP TABLE task_followups")
    validate_v11(db)
    if _history_digest(db) != original:
        raise PersonalTaskStorageError("v11 迁移改变了旧检查、通知、关联或操作回执")
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise PersonalTaskStorageError("v11 完整性检查失败")


def migrate_v11(db: sqlite3.Connection, path: Path) -> None:
    """调用方传入专用连接，禁止在已打开的事务内切换外键检查。"""
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        if db.execute("PRAGMA foreign_keys").fetchone()[0]:
            raise PersonalTaskStorageError("无法关闭迁移连接的外键检查")
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 10:
            _replace_tables(db, path)
            db.execute("PRAGMA user_version=11")
        elif version in (11, 12, 13, 14):
            # 另一启动者可能在本次等锁期间已经完成日程升级。
            validate_v11(db)
        else:
            raise PersonalTaskStorageError(f"不支持的数据库版本：{version}")
        db.execute("COMMIT")
    finally:
        if db.in_transaction:
            db.rollback()
        db.execute("PRAGMA foreign_keys=ON")
        if not db.execute("PRAGMA foreign_keys").fetchone()[0]:
            raise PersonalTaskStorageError("无法恢复迁移连接的外键检查")


def migrate_v13(db: sqlite3.Connection) -> None:
    """换表和旧记录核对在同一事务内完成，原判断和通知不重建。"""
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 12:
            db.execute(f"CREATE TABLE explorations({_EXPLORATIONS})")
            db.execute(f"CREATE TABLE new_followup_checks({_CHECKS_V13})")
            db.execute("INSERT INTO new_followup_checks SELECT * FROM followup_checks")
            columns = ",".join(r[1] for r in db.execute("PRAGMA table_info(followup_checks)"))
            if db.execute(f"""SELECT * FROM followup_checks EXCEPT
                    SELECT {columns} FROM new_followup_checks LIMIT 1""").fetchone():
                raise PersonalTaskStorageError("v13 判断迁移数据不一致")
            db.execute("DROP TABLE followup_checks")
            db.execute("ALTER TABLE new_followup_checks RENAME TO followup_checks")
            for name, definition in _INDEXES.items():
                if "ON followup_checks(" in definition:
                    db.execute(_index_sql(name, definition))
            db.execute("PRAGMA user_version=13")
            validate_v11(db)
        elif version not in (13, 14):
            raise PersonalTaskStorageError(f"不支持的数据库版本：{version}")
        db.commit()
    finally:
        if db.in_transaction:
            db.rollback()
        db.execute("PRAGMA foreign_keys=ON")
