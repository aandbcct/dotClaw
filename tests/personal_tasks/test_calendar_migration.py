"""G22：真实旧结构、升级回滚、重开及备份恢复。"""

import asyncio
from contextlib import closing
from dataclasses import replace
import sqlite3

from tests.upgrade_support import prepare_upgrade
from zoneinfo import ZoneInfo

import pytest

from dotclaw.awareness.schema import migrate_v11
from dotclaw.personal_tasks import calendar_schema
from dotclaw.personal_tasks.models import InvalidPersonalTaskInput
from dotclaw.personal_tasks.repository import PersonalTaskStorageError
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


@pytest.fixture
def legacy_calendar(tmp_path):
    path = tmp_path / "calendar.sqlite3"
    repository = SqlitePersonalTaskRepository(path, ZoneInfo("Asia/Shanghai"))
    repository._initialize_to_v10_sync()
    with closing(repository._connect()) as db:
        migrate_v11(db, path)
        db.execute("""INSERT INTO personal_tasks VALUES('old','组会','','pending',NULL,NULL,
            '2030-01-01T10:00:00Z','2030-01-01T10:00:00Z',NULL,2,
            '{"kind":"event","event_time":{"kind":"date","value":"2030-01-05"},"scheduled_time":null,"time_text":"周六","related_task_id":null}')""")
        with closing(sqlite3.connect(tmp_path / "backup.sqlite3")) as backup:
            db.backup(backup)
    prepare_upgrade(path)
    return repository


async def test_v12_reopen_preserves_rows_and_can_restore(legacy_calendar, tmp_path):
    repo = legacy_calendar
    await asyncio.gather(repo.initialize(), repo.initialize())
    await repo.initialize()
    with closing(repo._connect()) as db, closing(sqlite3.connect(tmp_path / "backup.sqlite3")) as backup:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 13
        assert tuple(db.execute("SELECT * FROM calendar_preferences").fetchone()) == (1, 1, "Asia/Shanghai", "[]")
        assert tuple(db.execute("SELECT * FROM personal_tasks").fetchone()) == backup.execute("SELECT * FROM personal_tasks").fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        backup.backup(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='calendar_preferences'").fetchall()


async def test_v12_failure_preserves_v11_and_allows_retry(legacy_calendar, monkeypatch):
    def interrupt(db):
        assert db.execute("SELECT count(*) FROM calendar_preferences").fetchone()[0] == 1
        raise sqlite3.OperationalError("注入升级中断")

    with monkeypatch.context() as patch:
        patch.setattr(calendar_schema, "validate_v12", interrupt)
        with pytest.raises(PersonalTaskStorageError, match="注入升级中断"):
            await legacy_calendar.initialize()
    with closing(legacy_calendar._connect()) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='calendar_preferences'").fetchall()
    await legacy_calendar.initialize()
    assert (await legacy_calendar.get("old")).planning.time_text == "周六"


@pytest.mark.parametrize("damage", ["DROP TABLE calendar_preferences", "DELETE FROM calendar_preferences", "PRAGMA user_version=999"])
async def test_v12_does_not_repair_corruption(legacy_calendar, damage):
    await legacy_calendar.initialize()
    with closing(legacy_calendar._connect()) as db:
        db.execute(damage)
    with pytest.raises(PersonalTaskStorageError, match="v12|不支持"):
        await legacy_calendar.initialize()


async def test_g04_g22_legacy_preparation_after_event_is_preserved_but_cannot_be_added(legacy_calendar):
    repo = legacy_calendar
    # 旧版本允许在事件之后排准备。升级保留原事实，不能把它当作新的合法排期。
    with closing(repo._connect()) as db:
        db.execute("""INSERT INTO personal_tasks VALUES('prep','准备材料','','pending',NULL,NULL,
            '2030-01-01T10:00:00Z','2030-01-01T10:00:00Z',NULL,1,
            '{"kind":"task","event_time":null,"scheduled_time":{"kind":"date","value":"2030-01-06"},"time_text":"周日","related_task_id":"old"}')""")
        before = db.execute("SELECT * FROM personal_tasks WHERE id='prep'").fetchone()
    prepare_upgrade(repo._db_path)
    await repo.initialize()
    with closing(repo._connect()) as db:
        assert tuple(db.execute("SELECT * FROM personal_tasks WHERE id='prep'").fetchone()) == tuple(before)
    prep = await repo.get("prep")
    assert prep.planning.related_task_id == "old" and prep.planning.start.value.isoformat() == "2030-01-06"
    await repo.replace(replace(prep, title="补齐材料", version=2), expected_version=1)
    await repo.initialize()
    assert (await repo.get("prep")).planning == prep.planning
    with pytest.raises(InvalidPersonalTaskInput, match="关联事件"):
        await repo.create(replace(prep, id="new"))
    assert await repo.get("new") is None
