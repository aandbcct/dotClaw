"""每个归属单独保存只读问答。原件、解析缓存和问答在同一事务中变更。"""

import json
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path


class ItemConflict(Exception):
    """模型调用期间记录发生变化。"""


class ItemMissing(Exception):
    """引用的记录或原件不存在。"""


class MediaStore:
    """使用宿主已核实的目录，普通会话目录只能由会话管理器创建。"""

    def __init__(self, directory: Path):
        self.path = directory / "media.sqlite3"

    @contextmanager
    def _open(self, *, create: bool = False):
        mode = "rwc" if create else "rw"
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=0.1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA secure_delete=ON")
            with db:
                if create:
                    db.execute("""CREATE TABLE IF NOT EXISTS items (
                        id TEXT PRIMARY KEY, name TEXT NOT NULL, revision INTEGER NOT NULL,
                        turns TEXT NOT NULL, notice TEXT NOT NULL, updated INTEGER NOT NULL,
                        original BLOB, parsed TEXT
                    )""")
                yield db

    def items(self) -> list[dict]:
        if not self.path.exists():
            return []
        with self._open() as db:
            rows = db.execute("""SELECT id, name, revision, turns, notice, original IS NULL AS deleted
                                 FROM items ORDER BY updated DESC, rowid DESC""")
            return [dict(row) | {"turns": json.loads(row["turns"]), "deleted": bool(row["deleted"])}
                    for row in rows]

    def read(self, item_id: str) -> sqlite3.Row:
        if not self.path.exists():
            raise ItemMissing
        with self._open() as db:
            row = db.execute("SELECT * FROM items WHERE id=? AND original IS NOT NULL", (item_id,)).fetchone()
            if row is None:
                raise ItemMissing
            return row

    def check_revision(self, item_id: str, revision: int) -> None:
        if not self.path.exists():
            raise ItemMissing
        with self._open() as db:
            if not db.execute("SELECT 1 FROM items WHERE id=? AND revision=? AND original IS NOT NULL",
                              (item_id, revision)).fetchone():
                raise ItemConflict

    def save(self, item_id: str | None, revision: int, name: str, turns: list[dict],
             notice: str, original: bytes, parsed: str) -> str:
        encoded = json.dumps(turns, ensure_ascii=False)
        if item_id is not None and not self.path.exists():
            raise ItemMissing
        with self._open(create=item_id is None) as db:
            if item_id is None:
                item_id = uuid.uuid4().hex
                db.execute("INSERT INTO items VALUES (?, ?, 1, ?, ?, ?, ?, ?)",
                           (item_id, name, encoded, notice, time.time_ns(), original, parsed))
            else:
                # 追问只替换问答与缓存，绝不回写持有的旧原件。
                result = db.execute("""UPDATE items SET revision=revision+1, turns=?, notice=?, updated=?, parsed=?
                                       WHERE id=? AND revision=? AND original IS NOT NULL""",
                                    (encoded, notice, time.time_ns(), parsed, item_id, revision))
                if not result.rowcount:
                    raise ItemConflict
            return item_id

    def delete(self, item_id: str, *, original_only: bool) -> None:
        if not self.path.exists():
            raise ItemMissing
        with self._open() as db:
            if original_only:
                result = db.execute("""UPDATE items SET original=NULL, parsed=NULL, revision=revision+1, updated=?
                                       WHERE id=? AND original IS NOT NULL""", (time.time_ns(), item_id))
            else:
                result = db.execute("DELETE FROM items WHERE id=?", (item_id,))
            if not result.rowcount:
                raise ItemMissing
