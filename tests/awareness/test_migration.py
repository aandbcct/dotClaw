"""v11 换表、回滚、再次启动及组合外键。"""

import sqlite3
from zoneinfo import ZoneInfo

import pytest

from dotclaw.awareness import schema
from dotclaw.personal_tasks.calendar_schema import migrate_v12
from dotclaw.personal_tasks.repository import PersonalTaskStorageError
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository

from .conftest import snapshot


async def test_v13_failure_preserves_old_checks_then_reopens(v10_history, monkeypatch):
    path, _, _ = v10_history
    repository = SqlitePersonalTaskRepository(path)
    db = repository._connect()
    try:
        schema.migrate_v11(db, path)
        migrate_v12(db, ZoneInfo("UTC"))
        before = [tuple(row) for row in db.execute("SELECT * FROM followup_checks ORDER BY id")]

        def interrupt(connection):
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 13
            raise sqlite3.OperationalError("迁移中断")

        with monkeypatch.context() as patch:
            patch.setattr(schema, "validate_v11", interrupt)
            with pytest.raises(sqlite3.OperationalError, match="迁移中断"):
                schema.migrate_v13(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 12
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='explorations'").fetchone()
        schema.migrate_v13(db)
        schema.migrate_v13(db)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert [tuple(row)[:-1] for row in db.execute("SELECT * FROM followup_checks ORDER BY id")] == before
        assert db.execute("SELECT count(*) FROM explorations").fetchone()[0] == 0
    finally:
        db.close()


async def test_upgrade_maps_all_legacy_columns_and_indexes(v10_history):
    path, _, (job, other, executions) = v10_history
    with sqlite3.connect(path) as db:
        fields = ",".join(row[1] for row in db.execute("PRAGMA table_info(task_followups)"))
        original = db.execute(f"SELECT {fields} FROM task_followups ORDER BY task_id").fetchall()
        sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='notifications'").fetchone()
    repository = SqlitePersonalTaskRepository(path)
    await repository.initialize()
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=ON")
        assert db.execute("PRAGMA user_version").fetchone() == (14,)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='task_followups'").fetchone()
        assert db.execute("SELECT seq FROM sqlite_sequence WHERE name='notifications'").fetchone() == sequence
        assert db.execute(f"""SELECT {fields} FROM attentions WHERE kind='task_progress' AND owner='personal'
            AND id='task:'||task_id AND goal_key=id AND goal=agreement ORDER BY task_id""").fetchall() == original
        assert not db.execute("""SELECT c.id FROM followup_checks c LEFT JOIN check_attentions a
            ON a.check_id=c.id AND a.attention_id=c.attention_id
            WHERE a.check_id IS NULL OR c.attention_id!='task:'||c.task_id OR c.strategy!='task'
            OR c.trigger_kind!='task_due' OR c.trigger_key!=c.id OR a.before_version!=c.followup_version""").fetchall()
        assert not db.execute("SELECT id FROM notifications WHERE superseded_by_id IS NOT NULL").fetchall()
        for target, value in (("attention_id", "task:legacy-task"), ("check_id", "legacy-check")):
            insert = f"INSERT INTO awareness_job_links(job_id,execution_id,{target}) VALUES(?,?,?)"
            for execution in (None, *executions):
                db.execute(insert, (job, execution, value))
                with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                    db.execute(insert, (job, execution, value))
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                db.execute(insert, (other, executions[0], value))
    await repository.initialize()


@pytest.mark.parametrize("corruption", ["snapshot", "run", "missing_task", "bad_mode"])
async def test_invalid_v10_history_identifies_primary_key(v10_history, corruption):
    path, _, _ = v10_history
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        if corruption == "snapshot":
            db.execute("UPDATE followup_checks SET input_json='{' WHERE id='legacy-check'")
            key = "legacy-check"
        elif corruption == "run":
            key, = db.execute("SELECT id FROM followup_checks WHERE state='running'").fetchone()
            db.execute("UPDATE followup_checks SET run_id='wrong' WHERE id=?", (key,))
        elif corruption == "missing_task":
            db.execute("DELETE FROM personal_tasks WHERE id='legacy-task'")
            key = "legacy-task"
        else:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("UPDATE task_followups SET mode='unknown' WHERE task_id='legacy-task'")
            key = "legacy-task"
    before = snapshot(path)
    with pytest.raises(PersonalTaskStorageError, match=key):
        await SqlitePersonalTaskRepository(path).initialize()
    assert snapshot(path) == before
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (10,)


@pytest.mark.parametrize("failure", ["abort", "erase_pair"])
async def test_failure_after_table_swap_rolls_back_and_restores_foreign_keys(v10_history, monkeypatch, failure):
    path, ids, _ = v10_history
    original = snapshot(path)
    validate = schema.validate_v11

    def inject(db):
        validate(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        if failure == "abort":
            raise sqlite3.OperationalError("换表后中断")
        # 故意同时清空两端，普通外键检查和双向非空检查均发现不了。
        db.execute("UPDATE followup_checks SET notification_id=NULL WHERE notification_id=?", (ids["feedback"],))
        db.execute("UPDATE notifications SET followup_check_id=NULL WHERE id=?", (ids["feedback"],))

    repository = SqlitePersonalTaskRepository(path)
    db = repository._connect()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(schema, "validate_v11", inject)
            with pytest.raises((sqlite3.OperationalError, PersonalTaskStorageError), match="换表后中断|改变了旧检查"):
                schema.migrate_v11(db, path)
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        assert db.execute("SELECT count(*) FROM task_followups").fetchone()[0] > 0
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('attentions','new_followup_checks')").fetchone()
        assert "superseded_by_id" not in {row[1] for row in db.execute("PRAGMA table_info(notifications)")}
    finally:
        db.close()
    assert snapshot(path) == original
    await repository.initialize()
    assert snapshot(path) == original


async def test_v11_reopen_rejects_missing_index_without_repair(tmp_path):
    path = tmp_path / "bad-index.sqlite3"
    repository = SqlitePersonalTaskRepository(path)
    await repository.initialize()
    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX idx_checks_successor")
    with pytest.raises(PersonalTaskStorageError, match="idx_checks_successor"):
        await repository.initialize()
    with sqlite3.connect(path) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='idx_checks_successor'").fetchone()
