"""v14 只新增按项控制、授权原话和放行凭据，旧委托继续沿用原执行代次。"""

import sqlite3

from ..personal_tasks.repository import PersonalTaskStorageError


_TABLES = {
    "work_controls": """kind TEXT NOT NULL CHECK(kind IN ('job','attention')), target TEXT NOT NULL,
        job_id TEXT GENERATED ALWAYS AS (CASE WHEN kind='job' THEN target END) REFERENCES background_jobs(id),
        attention_id TEXT GENERATED ALWAYS AS (CASE WHEN kind='attention' THEN target END) REFERENCES attentions(id),
        state TEXT NOT NULL CHECK(state IN ('assistant','pausing','verify','user','completed')),
        version INTEGER NOT NULL, progress_version INTEGER NOT NULL, generation INTEGER NOT NULL,
        steps TEXT NOT NULL, done TEXT NOT NULL DEFAULT '[]', retained TEXT NOT NULL DEFAULT '[]',
        note TEXT, reason TEXT, PRIMARY KEY(kind,target)""",
    "work_receipts": """request_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
        turn_id TEXT REFERENCES assistant_turns(id), payload TEXT NOT NULL, created_at TEXT NOT NULL,
        receipt TEXT NOT NULL, FOREIGN KEY(kind,target) REFERENCES work_controls(kind,target)""",
    "work_calls": """execution_id TEXT NOT NULL REFERENCES background_executions(id),
        run_id TEXT NOT NULL, call_id TEXT NOT NULL, tool TEXT NOT NULL, effect INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('started','returned','unknown','not_started')),
        started_at TEXT NOT NULL, finished_at TEXT, PRIMARY KEY(execution_id,run_id,call_id)""",
    "work_consents": """kind TEXT NOT NULL, target TEXT NOT NULL, turn_id TEXT NOT NULL REFERENCES assistant_turns(id),
        quote TEXT NOT NULL, end_at TEXT, end_event TEXT, sources TEXT NOT NULL, frequency TEXT NOT NULL,
        PRIMARY KEY(kind,target), FOREIGN KEY(kind,target) REFERENCES work_controls(kind,target)""",
}


def migrate_v14(c: sqlite3.Connection) -> None:
    c.execute("BEGIN IMMEDIATE")
    try:
        version = c.execute("PRAGMA user_version").fetchone()[0]
        if version not in (13, 14):
            raise PersonalTaskStorageError(f"不支持的工作库版本：{version}")
        for table, definition in _TABLES.items():
            sql = f"CREATE TABLE {table}({definition})"
            if version == 13:
                c.execute(sql)
            row = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if not row or row[0] != sql:
                raise PersonalTaskStorageError(f"工作控制表结构不符：{table}")
        if version == 13:
            if c.execute("PRAGMA foreign_key_check").fetchone():
                raise PersonalTaskStorageError("工作控制表迁移外键错误")
            c.execute("PRAGMA user_version=14")
        c.commit()
    finally:
        if c.in_transaction:
            c.rollback()
