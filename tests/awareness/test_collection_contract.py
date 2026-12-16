"""跨阶段合成输入。仅替代尚未交付的来源入口和采集仓储。"""

import asyncio
from datetime import timedelta
import sqlite3
from unittest.mock import Mock

import pytest

from .conftest import NOW


WAITING = {
    "goal": "核对录用结果", "waiting_for": "甲公司的答复",
    "next_check_at": NOW + timedelta(hours=1), "report_at": NOW + timedelta(days=1),
}
FACT = "甲公司确认录用，周五入职"
CORRECTION = "甲公司更正为下周一入职"
PAGES = {
    ("mail", None): {"data": {"messages": [{"message_id": "m1", "version": "1", "summary": FACT}]},
                     "next_page": "p2", "sync_token": "c3"},
    ("mail", "p2"): {"data": {"messages": []}, "next_page": None, "sync_token": "c19"},
    ("mail", "corrected"): {"data": {"messages": [{"message_id": "m1", "version": "2", "summary": CORRECTION}]},
                            "next_page": None, "sync_token": "c51"},
    ("board", 1): {"items": [{"id": "b1", "revision": "7", "text": FACT}], "has_more": True, "page": 1},
    ("board", 2): {"items": [], "has_more": False, "page": 2},
}


class CollectionDouble:
    """通过数据库约束和事务模拟 A–C，供 P2 直接替换。"""

    def __init__(self, db):
        self.db = db
        db.executescript("""
            CREATE TABLE sources(id TEXT PRIMARY KEY, version INTEGER DEFAULT 1, cursor TEXT);
            CREATE TABLE attempts(id INTEGER PRIMARY KEY, source TEXT REFERENCES sources, due TEXT,
                trigger TEXT, status TEXT DEFAULT 'running', UNIQUE(source,due));
            CREATE TABLE events(source TEXT REFERENCES sources, object TEXT, revision TEXT, body TEXT,
                status TEXT DEFAULT 'pending', PRIMARY KEY(source,object,revision));
        """)

    def save_source(self, source_id):
        with self.db:
            self.db.execute("INSERT INTO sources(id) VALUES(?) ON CONFLICT(id) DO NOTHING", (source_id,))

    def claim_collection(self, source_id, due_at, trigger):
        with self.db:
            row = self.db.execute("""INSERT INTO attempts(source,due,trigger) VALUES(?,?,?)
                ON CONFLICT(source,due) DO NOTHING RETURNING id""", (source_id, due_at.isoformat(), trigger)).fetchone()
            return row[0] if row else None

    def commit_collection(self, collection_id, version, result):
        with self.db:
            source, current = self.db.execute("""SELECT s.id,s.version FROM attempts a JOIN sources s
                ON s.id=a.source WHERE a.id=? AND a.status='running'""", (collection_id,)).fetchone()
            status = "stale" if current != version else "completed"
            if isinstance(result, Exception):
                self.db.execute("UPDATE attempts SET status='failed' WHERE id=?", (collection_id,))
                return None
            self.db.execute("UPDATE attempts SET status=? WHERE id=?", (status, collection_id))
            if status == "stale":
                return 0
            items, cursor = result
            count = self.db.executemany("""INSERT INTO events(source,object,revision,body)
                VALUES(?,?,?,?) ON CONFLICT DO NOTHING""", [(source, *item) for item in items]).rowcount
            self.db.execute("UPDATE sources SET cursor=? WHERE id=?", (cursor, source))
            return count


@pytest.fixture
def collection(tmp_path):
    db = sqlite3.connect(tmp_path / "collection.sqlite3")
    db.execute("PRAGMA foreign_keys=ON")
    try:
        yield CollectionDouble(db)
    finally:
        db.close()


def read_page(source_id, expected_version, page_position, sync_position):
    if expected_version != 1:
        raise PermissionError("已撤权")
    if source_id == "mail":
        page = PAGES[source_id, "corrected" if sync_position == "c19" else page_position]
        items = [(item["message_id"], item["version"], item["summary"]) for item in page["data"]["messages"]]
        return items, page["next_page"], page["sync_token"]
    page = PAGES[source_id, page_position]
    items = [(item["id"], item["revision"], item["text"]) for item in page["items"]]
    return items, page["page"] + 1 if page["has_more"] else None, None


def test_collection_rollback_and_stale_batch(collection):
    collection.save_source("mail")
    collection.save_source("mail")
    attempt = collection.claim_collection("mail", NOW, "scheduled")
    assert collection.claim_collection("mail", NOW, "scheduled") is None
    items, token, _ = read_page("mail", 1, None, None)
    _, _, cursor = read_page("mail", 1, token, None)
    db = collection.db
    db.execute("""CREATE TRIGGER crash BEFORE UPDATE OF cursor ON sources
                  BEGIN SELECT RAISE(ABORT,'写入位置失败'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="写入位置失败"):
        collection.commit_collection(attempt, 1, (items, cursor))
    assert db.execute("SELECT status FROM attempts").fetchall() == [("running",)]
    assert db.execute("SELECT * FROM events").fetchall() == []
    db.execute("DROP TRIGGER crash")
    db.execute("UPDATE sources SET version=2")
    assert collection.commit_collection(attempt, 1, (items, cursor)) == 0
    assert db.execute("SELECT status FROM attempts").fetchall() == [("stale",)]
    assert db.execute("SELECT cursor FROM sources").fetchall() == [(None,)]
    assert db.execute("SELECT * FROM events").fetchall() == []


def collect_mail(collection, reader):
    attempt = collection.claim_collection("mail", NOW, "scheduled")
    try:
        items, token, _ = reader("mail", 1, None, None)
        last, _, cursor = reader("mail", 1, token, None)
    except (TimeoutError, PermissionError, RuntimeError, KeyError) as error:
        collection.commit_collection(attempt, 1, error)
        raise
    return collection.commit_collection(attempt, 1, (items + last, cursor))


@pytest.mark.parametrize("error", [TimeoutError(), PermissionError(), RuntimeError("429"), KeyError("version")])
def test_second_page_failure_does_not_advance(collection, error):
    collection.save_source("mail")
    reader = Mock(side_effect=[read_page("mail", 1, None, None), error])
    with pytest.raises(type(error)):
        collect_mail(collection, reader)
    reader.assert_called_with("mail", 1, "p2", None)
    assert collection.db.execute("SELECT status FROM attempts").fetchall() == [("failed",)]
    assert collection.db.execute("SELECT cursor FROM sources").fetchone() == (None,)
    assert not collection.db.execute("SELECT * FROM events").fetchall()


async def test_two_frozen_inputs_before_correction(collection):
    for source, first in (("mail", None), ("board", 1)):
        collection.save_source(source)
        attempt = collection.claim_collection(source, NOW, "scheduled")
        items, position, _ = read_page(source, 1, first, None)
        last, end, cursor = read_page(source, 1, position, None)
        assert end is None
        assert collection.commit_collection(attempt, 1, (items + last, cursor)) == 1

    # 在两个判断均已取到输入后更正同一对象。后续接入判断端口时沿用此屏障。
    frozen = asyncio.Queue()
    resume = asyncio.Event()

    async def review(source):
        row = collection.db.execute("SELECT revision,body FROM events WHERE source=? AND status='pending'",
                                    (source,)).fetchone()
        await frozen.put(source)
        await resume.wait()
        return row

    async with asyncio.TaskGroup() as group:
        reviews = [group.create_task(review(source)) for source in ("mail", "board")]
        try:
            assert {await frozen.get(), await frozen.get()} == {"mail", "board"}
            attempt = collection.claim_collection("mail", NOW + timedelta(hours=1), "scheduled")
            corrected, _, cursor = read_page("mail", 1, None, "c19")
            assert collection.commit_collection(attempt, 1, (corrected, cursor)) == 1
        finally:
            resume.set()
    assert [task.result() for task in reviews] == [("1", FACT), ("7", FACT)]
    assert collection.db.execute("SELECT body FROM events WHERE source='mail' ORDER BY revision").fetchall() == [
        (FACT,), (CORRECTION,)]
