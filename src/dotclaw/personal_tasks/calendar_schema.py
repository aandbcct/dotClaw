"""个人事务 v12 时间窗口。旧安排与历史草案按原字节保留。"""

import sqlite3
from zoneinfo import ZoneInfo

from .repository import PersonalTaskStorageError


_PREFERENCES = """CREATE TABLE calendar_preferences(
    id INTEGER PRIMARY KEY CHECK(id=1),
    version INTEGER NOT NULL CHECK(version>=1),
    timezone TEXT NOT NULL,
    windows_json TEXT NOT NULL CHECK(json_valid(windows_json) AND json_type(windows_json)='array'))"""


def validate_v12(db: sqlite3.Connection) -> None:
    """检查时间窗口的结构和唯一行，不对损坏的库自动补表。"""
    definition = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='calendar_preferences'").fetchone()
    if definition is None or definition[0] != _PREFERENCES:
        raise PersonalTaskStorageError("v12 时间窗口表结构不完整")
    if db.execute("SELECT 1 FROM calendar_preferences WHERE id=1").fetchone() is None:
        raise PersonalTaskStorageError("v12 时间窗口记录缺失")


def migrate_v12(db: sqlite3.Connection, timezone: ZoneInfo) -> None:
    """在独立写事务内升级 v11，并在持锁后再次判断版本。"""
    # 关注仓储也使用事务仓储，延迟导入以免模块初始化互相引用。
    from ..awareness.schema import validate_v11

    db.execute("BEGIN IMMEDIATE")
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (11, 12, 13, 14):
            raise PersonalTaskStorageError(f"不支持的数据库版本：{version}")
        validate_v11(db)
        if version == 11:
            db.execute(_PREFERENCES)
            db.execute("INSERT INTO calendar_preferences VALUES(1,1,?,'[]')", (timezone.key,))
        validate_v12(db)
        if version == 11:
            db.execute("PRAGMA user_version=12")
        db.execute("COMMIT")
    finally:
        if db.in_transaction:
            db.rollback()
