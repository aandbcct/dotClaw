"""J13 在真实 v12 上验证换表、回滚、外键和旧通知兼容。"""

import sqlite3
from contextlib import closing
from zoneinfo import ZoneInfo

import pytest

from dotclaw.awareness.schema import migrate_v11
from dotclaw.bootstrap.storage_lock import acquire_storage
from dotclaw.operations import schema
from dotclaw.operations.backup import create, stage
from dotclaw.personal_tasks.repository import PersonalTaskStorageError
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from tests.operations.test_alerts import _source


async def test_v11_backup_then_continuous_upgrade_preserves_followup(installation, tmp_path):
    repository = SqlitePersonalTaskRepository(installation.database, ZoneInfo(installation.timezone))
    repository._initialize_to_v10_sync()
    with closing(repository._connect()) as db:
        migrate_v11(db, installation.database)
        _source(db)
        db.execute("""INSERT INTO followup_checks(id,state,attempt,attempts_json,created_at,updated_at,
                      strategy,trigger_kind,trigger_key,attention_id)
                      VALUES('check','applied',1,'[]','2030-01-01','2030-01-01','awareness','watch_due','due','one')""")
        db.execute("""INSERT INTO notifications(id,kind,created_at,title,body,followup_check_id,read_at,contact_keys_json)
                      VALUES(3,'followup','2030-01-01','跟进','正文','check','2030-01-02','[]'),
                            (7,'recovery_summary','2030-01-01','提醒','正文',NULL,NULL,NULL),
                            (99,'recovery_summary','2030-01-01','临时','正文',NULL,NULL,NULL)""")
        db.execute("UPDATE followup_checks SET notification_id=3")
        db.execute("DELETE FROM notifications WHERE id=99")
        db.execute("""INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at)
                      VALUES(3,'browser','receipt','attempted','2030-01-01T00:00:00Z')""")
    snapshot, copy = tmp_path / "snapshot", tmp_path / "isolated"
    with acquire_storage(installation.database) as owner:
        assert create(installation, snapshot, owner)["validation"]["schema"] == 11
        stage(installation, snapshot, copy, owner)
    await repository.initialize()
    await repository.initialize()
    with (closing(repository._connect()) as db,
          closing(sqlite3.connect(copy / "data/business")) as prior):
        assert prior.execute("PRAGMA user_version").fetchone()[0] == 11
        assert db.execute("PRAGMA user_version").fetchone()[0] == 13
        for table in ("notifications", "followup_checks", "notification_deliveries", "attention_sources"):
            query = "SELECT * FROM " + table + " ORDER BY rowid"
            assert list(map(tuple, db.execute(query))) == prior.execute(query).fetchall()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("""INSERT INTO notifications(kind,created_at,title,body)
            VALUES('recovery_summary','2030-01-02T00:00:00Z','提醒','正文')""").lastrowid == 100


def test_v13_keeps_references_sequence_and_preferences(v12):
    with closing(v12._connect()) as db:
        for number in (5, 9, 40):
            db.execute("""INSERT INTO notifications(id,kind,created_at,title,body)
                VALUES(?,'recovery_summary','2030-01-01T00:00:00Z','旧提醒','旧正文')""", (number,))
        db.execute("UPDATE notifications SET read_at=created_at,superseded_by_id=9 WHERE id=5")
        db.execute("DELETE FROM notifications WHERE id=40")
        db.execute("""INSERT INTO notification_deliveries(notification_id,channel,claim_id,status,attempted_at)
            VALUES(5,'browser','old','attempted','2030-01-01T00:00:00Z')""")
        old = db.execute("SELECT * FROM notifications ORDER BY id").fetchall()
        prefs = db.execute("SELECT * FROM calendar_preferences").fetchone()
        schema.migrate_v13(db)
        schema.migrate_v13(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 13
        assert db.execute("SELECT * FROM notifications ORDER BY id").fetchall() == old
        assert db.execute("SELECT * FROM calendar_preferences").fetchone() == prefs
        assert db.execute("SELECT notification_id FROM notification_deliveries").fetchone()[0] == 5
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("""INSERT INTO notifications(kind,created_at,title,body)
            VALUES('recovery_summary','2030-01-02T00:00:00Z','提醒','正文')""").lastrowid == 41
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO notifications(kind,created_at,title,body) VALUES('unexpected','','','')")
        db.execute("DROP INDEX idx_operations_open")
        with pytest.raises(PersonalTaskStorageError, match="v13"):
            schema.migrate_v13(db)
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_v13_rollback_preserves_last_commit(v12, monkeypatch):
    def interrupt(db):
        assert db.execute("SELECT count(*) FROM operation_incidents").fetchone()[0] == 0
        raise sqlite3.OperationalError("模拟换表中断")

    with closing(v12._connect()) as db:
        definition = db.execute("SELECT sql FROM sqlite_schema WHERE name='notifications'").fetchone()[0]
        with monkeypatch.context() as patch:
            patch.setattr(schema, "validate_v13", interrupt)
            with pytest.raises(sqlite3.OperationalError):
                schema.migrate_v13(db)
        assert db.execute("SELECT sql FROM sqlite_schema WHERE name='notifications'").fetchone()[0] == definition
        assert db.execute("PRAGMA user_version").fetchone()[0] == 12
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not db.in_transaction
        schema.migrate_v13(db)
