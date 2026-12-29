"""感知检查领取、运行恢复和提交。模型运行期间不持有数据库事务。"""

import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..personal_tasks.attention_repository import stamp
from ..personal_tasks.followup_models import FollowupCheckAttempt, FollowupCheckState, FollowupSkip
from ..personal_tasks.repository import PersonalTaskNotFound
from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from .collector import Collector
from .intention import invalid_reason
from .reader import AwarenessReader
from .review_input import AwarenessCheck, AwarenessInput, ReviewResult
from .review_queries import authorized, coverage, freeze, source_ids


def _decode(row: sqlite3.Row) -> AwarenessCheck:
    return AwarenessCheck(id=row["id"], attempt=row["attempt"], run_id=row["run_id"],
        state=FollowupCheckState(row["state"]), input=AwarenessInput.model_validate_json(row["input_json"]),
        request=json.loads(row["request_json"]) if row["request_json"] else None,
        attempts=tuple(FollowupCheckAttempt(**a) for a in json.loads(row["attempts_json"])),
        notification_id=row["notification_id"], retry_at=datetime.fromisoformat(row["retry_at"]) if row["retry_at"] else None,
        error_code=row["error_code"], error_message=row["error_message"], created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]), trigger_kind=row["trigger_kind"],
        event_id=row["event_id"], attention_id=row["attention_id"])


def _load(c: sqlite3.Connection, key: str) -> AwarenessCheck:
    row = c.execute("SELECT * FROM followup_checks WHERE id=? AND strategy='awareness'", (key,)).fetchone()
    if not row:
        raise PersonalTaskNotFound(key)
    return _decode(row)


def _stale(c: sqlite3.Connection, check: AwarenessCheck, now: datetime) -> AwarenessCheck:
    c.execute("""UPDATE followup_checks SET state='stale',updated_at=?,retry_at=NULL,
        error_code=coalesce(error_code,'snapshot_changed') WHERE id=? AND state IN ('pending','running','failed')""",
        (stamp(now), check.id))
    if check.event_id:
        c.execute("UPDATE awareness_events SET status='pending' WHERE id=? AND status IN ('claimed','failed')",
                  (check.event_id,))
    return _load(c, check.id)


def _limit(snapshot: AwarenessInput) -> AwarenessInput:
    # 先撤掉补充历史。核心证据保留原文，超限在检查上显式标记，不交模型推断。
    while snapshot.related and len(snapshot.model_dump_json().encode()) > 32768:
        shorter = dict(snapshot.related)
        shorter.popitem()
        snapshot = snapshot.model_copy(update={"related": shorter, "truncated": True})
    return snapshot


class ReviewStore:
    def __init__(self, db_path: Path, reader: AwarenessReader, collector: Collector,
                 timezone: ZoneInfo = ZoneInfo("UTC")):
        self._db = SqlitePersonalTaskRepository(db_path)
        self._reader = reader
        self._collector = collector
        self._timezone = timezone

    def _transaction(self, write, action, *args):
        with self._db._connection_scope(write=write, snapshot=not write) as c:
            return action(c, *args)

    def visible(self, c: sqlite3.Connection, source_id: str) -> bool:
        if source_id.startswith("exploration:"):
            return self._reader.exploration_visible(c, "personal-assistant", source_id)
        row = c.execute("SELECT * FROM awareness_sources WHERE id=? AND owner='personal'", (source_id,)).fetchone()
        return bool(row and authorized(self._reader, row))

    def coverage(self, c: sqlite3.Connection, attention_id: str, due_at: datetime) -> str:
        return coverage(c, self._reader, attention_id, due_at)

    async def ensure_coverage(self, attention_id: str, due_at: datetime) -> None:
        ids = await asyncio.to_thread(self._transaction, False, source_ids, attention_id)
        if ids:
            await self._collector.ensure_coverage(ids, due_at)

    async def owns_check(self, check_id: str) -> bool:
        return await asyncio.to_thread(self._transaction, False, lambda c: bool(c.execute(
            "SELECT 1 FROM followup_checks WHERE id=? AND strategy='awareness'", (check_id,)).fetchone()))

    async def load_check(self, check_id: str) -> AwarenessCheck:
        return await asyncio.to_thread(self._transaction, False, _load, check_id)

    async def list_recoverable(self) -> tuple[AwarenessCheck, ...]:
        return await asyncio.to_thread(self._transaction, False, lambda c: tuple(_decode(row)
            for row in c.execute("""SELECT * FROM followup_checks WHERE strategy='awareness'
                AND (state IN ('pending','running') OR (state='failed' AND retry_at IS NOT NULL))
                ORDER BY created_at,id""")))

    async def prepare_event(self, event_id: str, now: datetime) -> AwarenessCheck | None:
        return await asyncio.to_thread(self._transaction, True, self._new, now, event_id, None, None)

    async def prepare_next(self, now: datetime) -> AwarenessCheck | None:
        check, waiting = await asyncio.to_thread(self._transaction, True, self._prepare, now)
        for source, due in waiting.items():
            await self._collector.ensure_coverage((source,), due)
        return check

    def _expire_watches(self, c, now):
        # 只终止本人的明确安排，不改变其他目标共享的采集授权。
        for row in c.execute("""SELECT a.id,a.status,a.goal,x.end_at,x.sources,t.seq FROM work_consents x
                JOIN attentions a ON a.id=x.target JOIN assistant_turns t ON t.id=x.turn_id
                WHERE x.kind='attention' AND a.status='active'""").fetchall():
            expired = row["end_at"] and row["end_at"] <= stamp(now)
            revoked = any(not self.visible(c, s) or not c.execute(
                "SELECT 1 FROM awareness_sources WHERE id=? AND status='active'", (s,)).fetchone()
                for s in json.loads(row["sources"]))
            cancelled = c.execute("""SELECT id FROM assistant_turns WHERE assistant_id='personal' AND seq>?
                AND (instr(user_text,?) OR instr(user_text,?)) AND (instr(user_text,'别盯') OR instr(user_text,'不再')
                OR instr(user_text,'不用') OR instr(user_text,'取消') OR instr(user_text,'停止'))""",
                (row["seq"], row["goal"], row["id"])).fetchone()
            if expired or revoked or cancelled:
                c.execute("""UPDATE attentions SET status='stopped',stop_reason=?,stop_basis=?,version=version+1,
                    next_check_at=NULL,report_at=NULL,updated_at=? WHERE id=?""",
                    ("user_stopped" if cancelled else "expired", cancelled[0] if cancelled else row["id"], stamp(now), row["id"]))
                c.execute("""UPDATE work_controls SET state='completed',version=version+1 WHERE attention_id=?""", (row["id"],))

    def _prepare(self, c, now):
        self._expire_watches(c, now)
        waiting = {}
        for row in c.execute("""SELECT * FROM followup_checks WHERE strategy='awareness'
            AND (state IN ('running','pending') OR (state='failed' AND retry_at<=? AND attempt<3))
            ORDER BY state='failed',created_at,id""", (stamp(now),)):
            check = _decode(row)
            if not self._valid(c, check, now):
                _stale(c, check, now)
                continue
            if check.state == FollowupCheckState.FAILED:
                attempt = check.attempt + 1
                c.execute("""UPDATE followup_checks SET state='pending',attempt=?,run_id=?,request_json=NULL,
                    retry_at=NULL,error_code=NULL,error_message=NULL,updated_at=? WHERE id=?""",
                    (attempt, f"followup-{check.id}-{attempt}", stamp(now), check.id))
                if check.event_id:
                    c.execute("UPDATE awareness_events SET status='claimed' WHERE id=?", (check.event_id,))
                check = _load(c, check.id)
            return check, waiting
        for row in c.execute("""SELECT x.id FROM explorations x WHERE x.status='collected'
                AND x.expires_at>? AND NOT EXISTS(SELECT 1 FROM followup_checks f
                WHERE f.trigger_kind='exploration' AND f.trigger_key=x.id AND f.state!='stale') ORDER BY x.observed_at""", (stamp(now),)):
            check = self._new(c, now, None, None, None, exploration_id=row["id"])
            if check:
                return check, waiting
        # 同一时间轴只排序触发标识。约定时间相同时先检查覆盖，关联事件待判则让出。
        rows = c.execute("""SELECT id AS target,NULL AS event_id,NULL AS source_id,0 AS seq,
                CASE WHEN report_at IS NULL OR next_check_at<report_at THEN next_check_at ELSE report_at END AS due,
                CASE WHEN report_at<=:now AND next_check_at<=:now THEN max(report_at,next_check_at) END AS through_at
            FROM attentions WHERE kind='watch' AND owner='personal' AND status='active'
                AND NOT EXISTS (SELECT 1 FROM work_controls w WHERE w.attention_id=attentions.id AND w.state!='assistant')
                AND (report_at<=:now OR next_check_at<=:now)
            UNION ALL
            SELECT NULL,e.id,e.source_id,e.rowid,b.finished,NULL FROM awareness_events e
            JOIN awareness_collections b ON b.id=e.collection_id JOIN awareness_sources s ON s.id=e.source_id
            WHERE e.status='pending' AND s.status='active' AND b.state='completed'
            ORDER BY due,source_id,target,seq""", {"now": stamp(now)})
        blocked = set()
        for row in rows:
            target = row["target"]
            due = None
            if target:
                due = datetime.fromisoformat(row["due"])
                through = datetime.fromisoformat(row["through_at"]) if row["through_at"] else due
                if self.coverage(c, target, through) == "pending":
                    for source in source_ids(c, target):
                        waiting[source] = max(through, waiting.get(source, through))
                    continue
            elif row["source_id"] in blocked:
                continue
            elif not self.visible(c, row["source_id"]):
                blocked.add(row["source_id"])
                continue
            check = self._new(c, now, row["event_id"], target, due)
            if check:
                return check, waiting
        return None, waiting

    def _new(self, c, now, event_id, target, due, previous=None, exploration_id=None):
        if event_id and not c.execute("SELECT 1 FROM awareness_events WHERE id=? AND status='pending'",
                                      (event_id,)).fetchone():
            return None
        key = uuid4().hex
        frozen = freeze(c, self._reader, self._timezone, key, now, event_id, target, due, exploration_id)
        if not frozen:
            return None
        frozen = _limit(frozen)
        trigger_key = exploration_id or event_id or json.dumps([target, frozen.attentions["a1"]["version"], stamp(due)])
        if c.execute("""SELECT 1 FROM followup_checks WHERE strategy='awareness' AND trigger_kind=?
                AND trigger_key=? AND state!='stale'""", (frozen.trigger_kind, trigger_key)).fetchone():
            return None
        versions = {a["id"]: a["version"] for a in frozen.attentions.values()}
        encoded = frozen.model_dump_json()
        large = len(encoded.encode()) > 32768
        c.execute("""INSERT INTO followup_checks(id,strategy,trigger_kind,trigger_key,event_id,attention_id,
            scheduled_at,state,attempt,run_id,input_json,attempts_json,created_at,updated_at,previous_check_id,
            basis_versions_json,error_code,error_message)
            VALUES(?,'awareness',?,?,?,?,?,?,1,?,?,'[]',?,?,?,?,?,?)""",
            (key, frozen.trigger_kind, trigger_key, event_id, target, stamp(due or now),
             "failed" if large else "pending", f"followup-{key}-1", encoded, stamp(now), stamp(now),
             previous, json.dumps(versions), "input_too_large" if large else None,
             "核心证据超过判断预算，请人工查看" if large else None))
        if event_id:
            c.execute("UPDATE awareness_events SET status=? WHERE id=?", ("failed" if large else "claimed", event_id))
        return None if large else _load(c, key)

    def _valid(self, c, check: AwarenessCheck, now: datetime) -> bool:
        self._expire_watches(c, now)
        saved = check.input
        for target in saved.attentions.values():
            if c.execute("""SELECT 1 FROM work_consents WHERE kind='attention' AND target=?
                    AND end_at<=?""", (target["id"], stamp(now))).fetchone():
                return False
        if check.attention_id:
            target = saved.attentions["a1"]
            if any(t and stamp(saved.now) < t <= stamp(now) for t in (target["report_at"], target["next_check_at"])):
                # 运行期间跨入另一检查点，不能用较早的覆盖时间同时消费两个约定。
                return False
        if check.event_id:
            expected = "failed" if check.state == FollowupCheckState.FAILED else "claimed"
            if not c.execute("SELECT 1 FROM awareness_events WHERE id=? AND status=?",
                             (check.event_id, expected)).fetchone():
                return False
        key = None
        if saved.trigger_kind == "exploration":
            key = saved.events["e1"]["id"]
            row = c.execute("SELECT * FROM explorations WHERE id=?", (key,)).fetchone()
            if not row or invalid_reason(c, row, now):
                return False
        current = freeze(c, self._reader, self._timezone, check.id, saved.now, check.event_id,
                         check.attention_id, saved.scheduled_at, key)
        if current is None:
            return False
        # 无变化轮询只推进成功时间，不应因此重置失败检查的尝试预算。
        ignored = {"sources": {"__all__": {"last_success"}}}
        return _limit(current).model_dump(exclude=ignored) == saved.model_dump(exclude=ignored)

    async def validate_check(self, check_id: str, attempt: int, now: datetime):
        return await asyncio.to_thread(self._transaction, True, self._validate, check_id, attempt, now)

    def _validate(self, c, key, attempt, now):
        check = _load(c, key)
        if check.state == FollowupCheckState.STALE:
            return FollowupSkip("stale")
        if check.attempt != attempt or check.state not in (FollowupCheckState.PENDING, FollowupCheckState.RUNNING):
            raise ValueError("检查尝试或状态不匹配")
        if not self._valid(c, check, now):
            _stale(c, check, now)
            return FollowupSkip("stale")
        return check

    async def bind_request(self, check_id: str, attempt: int, request_json: dict, now: datetime):
        def bind(c):
            check = self._validate(c, check_id, attempt, now)
            if isinstance(check, FollowupSkip):
                return check
            if request_json["run_id"] != check.run_id:
                raise ValueError("运行标识不匹配")
            if check.request is not None:
                if check.request != request_json:
                    raise ValueError("请求已冻结")
                return check
            attempts = json.loads(c.execute("SELECT attempts_json FROM followup_checks WHERE id=?",
                                            (check_id,)).fetchone()[0])
            attempts.append(dict(attempt=attempt, run_id=check.run_id, outcome="running"))
            c.execute("""UPDATE followup_checks SET state='running',request_json=?,attempts_json=?,updated_at=?
                WHERE id=?""", (json.dumps(request_json, ensure_ascii=False), json.dumps(attempts), stamp(now), check_id))
            return _load(c, check_id)
        return await asyncio.to_thread(self._transaction, True, bind)

    async def mark_run_completed(self, check_id: str, attempt: int, now: datetime) -> AwarenessCheck:
        def complete(c):
            check = _load(c, check_id)
            if check.state == FollowupCheckState.STALE:
                return check
            if check.state != FollowupCheckState.RUNNING or check.attempt != attempt:
                raise ValueError("完成标记与当前尝试不匹配")
            c.execute("""UPDATE followup_checks SET updated_at=?,
                attempts_json=json_set(attempts_json,'$[#-1].outcome','completed') WHERE id=?""",
                (stamp(now), check_id))
            return _load(c, check_id)
        return await asyncio.to_thread(self._transaction, True, complete)

    async def fail_check(self, check_id: str, error_code: str, error_message: str, now: datetime,
                         *, attempt: int) -> AwarenessCheck:
        def fail(c):
            check = _load(c, check_id)
            if check.state in (FollowupCheckState.STALE, FollowupCheckState.APPLIED) or check.attempt != attempt:
                return check
            if check.state == FollowupCheckState.FAILED:
                return check
            attempts = json.loads(c.execute("SELECT attempts_json FROM followup_checks WHERE id=?",
                                            (check_id,)).fetchone()[0])
            if check.state == FollowupCheckState.PENDING:
                attempts.append(dict(attempt=attempt, run_id=check.run_id))
            attempts[-1].update(outcome="failed", error_code=error_code)
            retry = (stamp(now + timedelta(seconds=60 if attempt == 1 else 300))
                     if attempt < 3 and error_code != "binding_mismatch" else None)
            c.execute("""UPDATE followup_checks SET state='failed',attempts_json=?,retry_at=?,error_code=?,
                error_message=?,updated_at=? WHERE id=?""",
                (json.dumps(attempts), retry, error_code, error_message[:1000], stamp(now), check_id))
            if check.event_id:
                c.execute("UPDATE awareness_events SET status='failed' WHERE id=?", (check.event_id,))
            return _load(c, check_id)
        return await asyncio.to_thread(self._transaction, True, fail)

    async def retry_check(self, check_id: str, now: datetime) -> AwarenessCheck:
        return await asyncio.to_thread(self._transaction, True, self.retry_in_connection, check_id, now)

    def retry_in_connection(self, c: sqlite3.Connection, check_id: str, now: datetime) -> AwarenessCheck:
        """Web 操作必须在同一次写事务内同时保留原检查和请求回执。"""
        prior = _load(c, check_id)
        if prior.state != FollowupCheckState.FAILED or prior.retry_at is not None:
            raise ValueError("只有自动重试已停止的失败检查可人工重试")
        _stale(c, prior, now)
        check = self._new(c, now, prior.event_id, prior.attention_id, prior.input.scheduled_at, prior.id,
                          prior.input.events["e1"]["id"] if prior.trigger_kind == "exploration" else None)
        if not check:
            raise ValueError("当前依据不可重试")
        return check

    async def apply_check(self, check_id: str, decision, now: datetime, *, attempt: int) -> ReviewResult:
        from .review import ReviewStale, commit_review

        def apply(c):
            check = _load(c, check_id)
            if check.state in (FollowupCheckState.APPLIED, FollowupCheckState.STALE):
                return ReviewResult(check, check.notification_id)
            if (check.state != FollowupCheckState.RUNNING or check.attempt != attempt
                    or check.attempts[-1].outcome != "completed"):
                raise ValueError("检查尚未成功完成当前运行")
            if not self._valid(c, check, now):
                return ReviewResult(_stale(c, check, now), None)
            c.execute("SAVEPOINT review_commit")
            try:
                notification = commit_review(c, check, decision, now)
            except (ReviewStale, sqlite3.IntegrityError) as error:
                if isinstance(error, sqlite3.IntegrityError) and "followup_checks.prior_check_id" not in str(error):
                    raise
                c.execute("ROLLBACK TO review_commit")
                return ReviewResult(_stale(c, check, now), None)
            return ReviewResult(_load(c, check_id), notification)
        return await asyncio.to_thread(self._transaction, True, apply)
