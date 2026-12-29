"""单次公开页读取。占用后仅原协程有派发权，重启只核对结果。"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
import sqlite3
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..connectors import feeds
from ..connectors.contracts import ConnectorError
from ..connectors.manager import ConnectorManager
from ..connectors.store import Installation
from ..personal_tasks.attention_repository import stamp
from .intention import deadline, invalid_reason, question


def _now() -> datetime:
    return datetime.now(UTC)


class Exploration:
    """与连接管理共享网页绑定锁。读网络期间允许立即撤权。"""

    def __init__(self, manager: ConnectorManager, zone: ZoneInfo, clock: Callable[[], datetime] = _now):
        self.manager = manager
        self.db = manager.watches.sources._db
        self.lock = manager.locks["webpage"]
        self.zone = zone
        self.clock = clock

    def recover(self) -> None:
        with self.db._connection_scope(write=True) as c:
            c.execute("""UPDATE explorations SET status='unknown',reason='重启前缺少完成凭据'
                WHERE status='reserved'""")
            c.execute("""UPDATE explorations SET status='invalid',reason='候选在重启时放弃'
                WHERE status='candidate'""")

    def _candidate(self, item: Installation) -> str | None:
        now = self.clock()
        permission = item.exploration
        since = max(datetime.fromisoformat(permission.since), now - timedelta(days=7))
        with self.db._connection_scope(write=True) as c:
            rows = c.execute("""SELECT * FROM assistant_turns t WHERE assistant_id='personal'
                AND phase='ended' AND outcome='completed' AND accepted_at>=?
                AND NOT EXISTS(SELECT 1 FROM explorations x WHERE x.turn_id=t.id)
                ORDER BY seq""", (since.isoformat()[:19],))
            for row in rows:
                accepted = datetime.fromisoformat(row["accepted_at"])
                if not since <= accepted <= now:
                    continue
                text = row["user_text"].strip()
                subject = permission.subject.casefold()
                if subject not in text.casefold() or not (problem := question(text)):
                    continue
                expires = deadline(text, accepted, self.zone)
                if not expires or expires <= now:
                    continue
                # 主题变动、重授权或换话题都不能让同一意向获得第二次查询。
                prior = c.execute("SELECT intent,quote,question FROM explorations WHERE assistant_id='personal'")
                distinct = any(word in text for word in ("另一趟", "另一个计划", "另一次行程", "另一项活动"))
                if any((old["intent"] in text.casefold() or subject in old["quote"].casefold()
                        or old["question"] == problem) and not (distinct and old["quote"] != text
                        and old["question"] != problem) for old in prior):
                    continue
                key = uuid4().hex
                c.execute("""INSERT INTO explorations(id,assistant_id,turn_id,user_message_id,raw_revision,
                    quote,start_char,accepted_at,intent,question,binding,permission,url,expires_at,created_at,status)
                    VALUES(?,'personal',?,?,?,?,?,?,?,?,?,?,?,?,?,'candidate')""", (key, row["id"],
                    row["user_message_id"], row["raw_revision"], text, row["user_text"].index(text),
                    row["accepted_at"], subject, problem, item.binding, permission.version,
                    permission.url, stamp(expires), stamp(now)))
                return key
        return None

    def _transition(self, key: str, before: str, after: str, *, evidence: dict[str, str] | None = None,
                    reason: str | None = None) -> bool:
        with self.db._connection_scope(write=True) as c:
            row = c.execute("SELECT * FROM explorations WHERE id=? AND status=?", (key, before)).fetchone()
            if not row:
                return False
            item = self.manager.exploration_page()
            now = self.clock()
            invalid = invalid_reason(c, row, now)
            if (not item or item.binding != row["binding"] or item.exploration.version != row["permission"]
                    or item.values["url"] != row["url"]):
                invalid = "页面授权已变更"
            if invalid:
                after, reason, evidence = "invalid", invalid, None
            if evidence:
                c.execute("""UPDATE explorations SET status=?,observed_at=?,revision=?,title=?,excerpt=?
                    WHERE id=?""", (after, stamp(now), evidence["revision"], evidence["title"][:200],
                    evidence["text"][:4000], key))
            elif before != after:
                c.execute("UPDATE explorations SET status=?,reason=? WHERE id=?", (after, reason, key))
            return invalid is None

    async def tick(self) -> None:
        item = self.manager.exploration_page()
        if not item:
            return
        key = await asyncio.to_thread(self._candidate, item)
        if not key:
            return
        async with self.lock:
            if not await asyncio.to_thread(self._transition, key, "candidate", "reserved"):
                return
        async with self.lock:
            if not await asyncio.to_thread(self._transition, key, "reserved", "reserved"):
                return
            # 交给网络前不让出绑定锁，线程只持有冻结的公开地址。
            request = asyncio.create_task(feeds.call("webpage", {"url": item.values["url"]}, "read_page", {}))
            await asyncio.sleep(0)
        try:
            result = await request
        except (feeds.PageReadInterrupted, TimeoutError, ConnectionError) as error:
            await asyncio.to_thread(self._transition, key, "reserved", "unknown", reason=type(error).__name__)
        except ConnectorError as error:
            await asyncio.to_thread(self._transition, key, "reserved", "failed", reason=str(error))
        else:
            async with self.lock:
                await asyncio.to_thread(self._transition, key, "reserved", "collected", evidence=result["items"][0])
