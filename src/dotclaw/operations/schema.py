"""个人事务 v13。故障与站内通知共用事务，历史通知的标识和外键保持不变。"""

from __future__ import annotations

import sqlite3

from ..personal_tasks.calendar_schema import validate_v12
from ..personal_tasks.repository import PersonalTaskStorageError

VERSION = 13
_OLD = "CHECK(kind IN ('reminder','recovery_summary','followup','background'))"
_NEW = _OLD[:-2] + ",'operations'))"
_INCIDENTS = """CREATE TABLE operation_incidents(
    id INTEGER PRIMARY KEY,
    component TEXT NOT NULL,
    object_key TEXT NOT NULL,
    family TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('candidate','active','resolved','stopped')),
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    opened_at TEXT,
    resolved_at TEXT,
    close_reason TEXT,
    evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json)),
    notification_id INTEGER UNIQUE REFERENCES notifications(id) ON DELETE CASCADE,
    CHECK((state='candidate')=(notification_id IS NULL)),
    CHECK((state='candidate')=(opened_at IS NULL)),
    CHECK((state IN ('resolved','stopped'))=(resolved_at IS NOT NULL)))"""
_OPEN = """CREATE UNIQUE INDEX idx_operations_open
    ON operation_incidents(component,object_key,family) WHERE state IN ('candidate','active')"""


def validate_v13(db: sqlite3.Connection) -> None:
    """禁止在已发布版本上补表，静默修补会掩盖损坏或漏发。"""
    schema = dict(db.execute("""SELECT name,sql FROM sqlite_schema WHERE name IN
        ('notifications','operation_incidents','idx_operations_open','idx_notifications_read')"""))
    if (schema.get("operation_incidents") != _INCIDENTS or schema.get("idx_operations_open") != _OPEN
            or _NEW not in schema.get("notifications", "") or "idx_notifications_read" not in schema):
        raise PersonalTaskStorageError("v13 运行维护表结构不完整")
    if db.execute("""SELECT 1 FROM notifications n LEFT JOIN operation_incidents i ON i.notification_id=n.id
                    WHERE (n.kind='operations')!=(i.id IS NOT NULL) LIMIT 1""").fetchone():
        raise PersonalTaskStorageError("v13 维护通知与故障引用不一致")


def _replace_notifications(db: sqlite3.Connection) -> None:
    definition = db.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='notifications'").fetchone()
    if definition is None or definition[0].count(_OLD) != 1:
        raise PersonalTaskStorageError("v12 通知约束与预期不符")
    # 只调整类型枚举。保留旧版本添加列时的顺序、原始约束、引用和所有显式索引。
    indexes = list(db.execute("""SELECT sql FROM sqlite_schema WHERE tbl_name='notifications'
                                AND type='index' AND sql IS NOT NULL"""))
    if db.execute("SELECT 1 FROM sqlite_schema WHERE tbl_name='notifications' AND type='trigger'").fetchone():
        raise PersonalTaskStorageError("通知表含未识别的触发器")
    sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='notifications'").fetchone()
    db.execute("CREATE TABLE notifications_v13(" + definition[0].partition("(")[2].replace(_OLD, _NEW))
    db.execute("INSERT INTO notifications_v13 SELECT * FROM notifications")
    if (db.execute("SELECT * FROM notifications EXCEPT SELECT * FROM notifications_v13 LIMIT 1").fetchone()
            or db.execute("SELECT (SELECT count(*) FROM notifications) != (SELECT count(*) FROM notifications_v13)").fetchone()[0]):
        raise PersonalTaskStorageError("v13 通知迁移前后不一致")
    db.execute("DROP TABLE notifications")
    db.execute("ALTER TABLE notifications_v13 RENAME TO notifications")
    if sequence:
        db.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='notifications'", (sequence[0],))
    for sql, in indexes:
        db.execute(sql)
    db.execute(_INCIDENTS)
    db.execute(_OPEN)


def migrate_v13(db: sqlite3.Connection) -> None:
    """由持锁的初始化入口在 v12 完成后调用。换表失败回滚到已提交版本。"""
    # 关注模块也引用事务仓储，避免初始化时产生循环导入。
    from ..awareness.schema import validate_v11

    db.execute("PRAGMA foreign_keys=OFF")
    try:
        if db.execute("PRAGMA foreign_keys").fetchone()[0]:
            raise PersonalTaskStorageError("v13 升级需要独立连接")
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (12, VERSION):
            raise PersonalTaskStorageError(f"不支持的数据库版本：{version}")
        validate_v12(db)
        if version == 12:
            _replace_notifications(db)
        validate_v11(db)
        validate_v13(db)
        if version == 12:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise PersonalTaskStorageError("v13 完整性检查失败")
            db.execute("PRAGMA user_version=13")
        db.execute("COMMIT")
    finally:
        if db.in_transaction:
            db.rollback()
        db.execute("PRAGMA foreign_keys=ON")
        if not db.execute("PRAGMA foreign_keys").fetchone()[0]:
            raise PersonalTaskStorageError("无法恢复迁移连接的外键检查")
