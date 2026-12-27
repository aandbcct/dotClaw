"""历史表的唯一写入仓储；所有发布、进度及回执在同一短事务提交。"""

import asyncio
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from uuid import UUID, uuid4, uuid5

from pydantic import TypeAdapter

from ...personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from .fragments import count_tokens, fragment_turn
from .models import (
    BatchAttempt, ContextManifest, CorrectionCommand, CorrectionReceipt,
    FocusReceipt, FrozenBatchInput, HistoryBatch, HistoryBatchProposal,
    HistoryEpisode, HistoryErrorReceipt, HistoryFragment, HistoryOperation,
    HistoryReceipt, HistorySourceRef, HistoryState, HistoryTarget, HistoryTopic,
    HistoryTurn, TopicEmbedding, TopicRebuild, TopicSummary, TurnWorkRef,
    episode_idle_deadline,
)


class HistoryConflict(RuntimeError):
    """版本、幂等键或当前状态不允许该历史变更。"""


class HistoryNotFound(LookupError):
    """引用不属于当前助理或目标不存在。"""


class HistoryValidationError(ValueError):
    """模型输出或来源不满足冻结批次契约。"""


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def embedding_plan(connection: sqlite3.Connection, assistant_id: str, model_key: str,
                   dimensions: int) -> list[tuple[str, int, bool, str]]:
    """按当前概要和路由推演索引状态，供启动配置与离线恢复共用。"""
    rows = connection.execute("""SELECT t.id,t.summary_version,e.summary_version,e.model_key,e.dimensions,e.state
        FROM assistant_topics t LEFT JOIN assistant_topic_embeddings e ON e.topic_id=t.id
        WHERE t.assistant_id=? AND t.summary_state='ready' ORDER BY t.id""", (assistant_id,))
    result = []
    for topic, version, old_version, old_model, old_dims, state in rows:
        replace = (old_version, old_model, old_dims) != (version, model_key, dimensions)
        if replace:
            state = "pending" if model_key else "disabled"
        result.append((topic, version, replace, state))
    return result


class SqliteAssistantHistoryRepository:
    """持有共享数据库地址并原子维护历史事实和派生索引。"""

    def __init__(self, db_path: Path, *, connection: sqlite3.Connection | None = None):
        self._db_path = db_path
        self._connection = connection
        self._database = SqlitePersonalTaskRepository(db_path, connection=connection)

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextmanager
    def connection_scope(self, *, write: bool = False):
        """共享连接由外层负责事务和关闭，通知绑定可复用此连接。"""
        with self._database._connection_scope(write=write, snapshot=not write) as connection:
            yield connection

    async def _run(self, function, *args):
        # 外部连接可能有线程亲和性，不把调用方连接转交其他线程。
        if self._connection is not None:
            return function(*args)
        return await asyncio.to_thread(function, *args)

    @staticmethod
    def _turn(row: sqlite3.Row) -> HistoryTurn:
        data = dict(row)
        data["context_manifest"] = ContextManifest.model_validate_json(data.pop("context_manifest_json"))
        value = data.pop("continue_ref_json")
        data["continue_ref"] = HistoryTarget.model_validate_json(value) if value else None
        return HistoryTurn.model_validate(data)

    @staticmethod
    def _fragment(row: sqlite3.Row) -> HistoryFragment:
        data = dict(row)
        data["deferred_topic_ids"] = json.loads(data.pop("deferred_topic_ids_json"))
        return HistoryFragment.model_validate(data)

    @staticmethod
    def _batch(row: sqlite3.Row) -> HistoryBatch:
        data = dict(row)
        data["attempts"] = [BatchAttempt.model_validate(a) for a in json.loads(data.pop("attempts_json"))]
        data["frozen_input"] = FrozenBatchInput.model_validate_json(data.pop("frozen_input_json"))
        result = data.pop("result_json")
        data["result"] = HistoryBatchProposal.model_validate_json(result) if result else None
        return HistoryBatch.model_validate(data)

    @staticmethod
    def _operation(row: sqlite3.Row) -> HistoryOperation:
        data = dict(row)
        data["receipt"] = TypeAdapter(HistoryReceipt).validate_json(data.pop("receipt_json"))
        return HistoryOperation.model_validate(data)

    @staticmethod
    def _owned(connection: sqlite3.Connection, table: str, id: str, assistant_id: str) -> sqlite3.Row:
        row = connection.execute(f"SELECT * FROM assistant_{table} WHERE id=? AND assistant_id=?", (id, assistant_id)).fetchone()
        if row is None:
            raise HistoryNotFound(id)
        return row

    def _read_rows(self, sql: str, parameters: tuple = ()) -> list[sqlite3.Row]:
        with self.connection_scope() as connection:
            return connection.execute(sql, parameters).fetchall()

    async def get_state(self, assistant_id: str = "personal") -> HistoryState:
        rows = await self._run(self._read_rows, "SELECT * FROM assistant_history_state WHERE assistant_id=?", (assistant_id,))
        if not rows:
            raise HistoryNotFound(assistant_id)
        return HistoryState.model_validate(dict(rows[0]))

    async def get_turn(self, assistant_id: str, turn_id: str) -> HistoryTurn | None:
        rows = await self._run(self._read_rows, "SELECT * FROM assistant_turns WHERE assistant_id=? AND id=?", (assistant_id, turn_id))
        return self._turn(rows[0]) if rows else None

    async def find_turn(self, assistant_id: str, *, run_id: str | None = None, client_request_id: str | None = None) -> HistoryTurn | None:
        if (run_id is None) == (client_request_id is None):
            raise ValueError("必须指定一个运行或客户端请求ID")
        column, value = ("run_id", run_id) if run_id is not None else ("client_request_id", client_request_id)
        rows = await self._run(self._read_rows, f"SELECT * FROM assistant_turns WHERE assistant_id=? AND {column}=?", (assistant_id, value))
        return self._turn(rows[0]) if rows else None

    async def list_turns(self, assistant_id: str, *, episode_id: str | None = None, phases: tuple[str, ...] = (), limit: int = 100, after_seq: int = 0) -> list[HistoryTurn]:
        sql = "SELECT * FROM assistant_turns WHERE assistant_id=? AND seq>?"
        args: list = [assistant_id, after_seq]
        if episode_id is not None:
            sql += " AND episode_id=?"
            args.append(episode_id)
        if phases:
            sql += f" AND phase IN ({','.join('?' for _ in phases)})"
            args.extend(phases)
        sql += " ORDER BY seq LIMIT ?"
        args.append(limit)
        return [self._turn(r) for r in await self._run(self._read_rows, sql, tuple(args))]

    async def get_episode(self, assistant_id: str, episode_id: str) -> HistoryEpisode | None:
        rows = await self._run(self._read_rows, "SELECT * FROM assistant_episodes WHERE assistant_id=? AND id=?", (assistant_id, episode_id))
        return HistoryEpisode.model_validate(dict(rows[0])) if rows else None

    async def get_topic(self, assistant_id: str, topic_id: str) -> HistoryTopic | None:
        rows = await self._run(self._read_rows, "SELECT * FROM assistant_topics WHERE assistant_id=? AND id=?", (assistant_id, topic_id))
        return HistoryTopic.model_validate(dict(rows[0])) if rows else None

    async def get_summary(self, assistant_id: str, topic_id: str) -> TopicSummary | None:
        rows = await self._run(self._read_rows, "SELECT s.content_json FROM assistant_topics t JOIN assistant_topic_summaries s ON s.topic_id=t.id AND s.version=t.summary_version WHERE t.assistant_id=? AND t.id=? AND t.summary_state='ready'", (assistant_id, topic_id))
        return TopicSummary.model_validate_json(rows[0][0]) if rows else None

    async def list_fragments(self, assistant_id: str, *, turn_id: str | None = None, states: tuple[str, ...] = (), limit: int = 100) -> list[HistoryFragment]:
        sql = "SELECT f.* FROM assistant_history_fragments f JOIN assistant_turns t ON t.id=f.turn_id WHERE t.assistant_id=?"
        args: list = [assistant_id]
        if turn_id is not None:
            sql += " AND t.id=?"
            args.append(turn_id)
        if states:
            sql += f" AND f.process_state IN ({','.join('?' for _ in states)})"
            args.extend(states)
        sql += " ORDER BY t.seq,f.order_in_turn LIMIT ?"
        args.append(limit)
        return [self._fragment(r) for r in await self._run(self._read_rows, sql, tuple(args))]

    def _source(self, connection: sqlite3.Connection, assistant_id: str, ref: HistorySourceRef) -> str:
        row = self._owned(connection, "turns", ref.turn_id, assistant_id)
        text = row["user_text"] if ref.role == "user" else row["assistant_text"]
        if row["raw_revision"] != ref.raw_revision or text is None or ref.end_char > len(text):
            raise HistoryConflict("原文引用版本或字符范围失效")
        if ref.fragment_id is not None:
            fragment = connection.execute("SELECT * FROM assistant_history_fragments WHERE id=?", (ref.fragment_id,)).fetchone()
            if fragment is None or any(fragment[key] != getattr(ref, key) for key in ("turn_id", "raw_revision", "role", "start_char", "end_char")):
                raise HistoryValidationError("片段与原文引用不一致")
        return text[ref.start_char:ref.end_char]

    async def read_source(self, assistant_id: str, ref: HistorySourceRef) -> str:
        def read():
            with self.connection_scope() as connection:
                return self._source(connection, assistant_id, ref)
        return await self._run(read)

    async def accept_turn(self, turn: HistoryTurn, episode: HistoryEpisode, *, bind_notification: Callable[[sqlite3.Connection], None] | None = None) -> tuple[HistoryTurn, bool]:
        """同事务去重、互斥、开段/续段并写输入；重复请求不再次绑通知。"""
        return await self._run(self._accept_turn, turn, episode, bind_notification)

    def _accept_turn(self, turn: HistoryTurn, episode: HistoryEpisode, bind_notification) -> tuple[HistoryTurn, bool]:
        if turn.phase != "preparing" or turn.raw_revision != 1 or turn.seq != 0:
            raise ValueError("接受接口只允许新的准备中轮次")
        if (episode.id, episode.assistant_id) != (turn.episode_id, turn.assistant_id):
            raise ValueError("轮次与交谈段归属不一致")
        with self.connection_scope(write=True) as connection:
            existing = connection.execute("SELECT * FROM assistant_turns WHERE assistant_id=? AND client_request_id=?", (turn.assistant_id, turn.client_request_id)).fetchone()
            if existing:
                if existing["request_hash"] != turn.request_hash:
                    raise HistoryConflict("同一client_request_id不能用于不同请求")
                return self._turn(existing), True
            state = connection.execute("SELECT * FROM assistant_history_state WHERE assistant_id=?", (turn.assistant_id,)).fetchone()
            if state is None:
                raise HistoryNotFound(turn.assistant_id)
            if connection.execute("SELECT 1 FROM assistant_turns WHERE assistant_id=? AND phase!='ended'", (turn.assistant_id,)).fetchone():
                raise HistoryConflict("已有未结束的前台轮次")
            current = connection.execute("SELECT * FROM assistant_episodes WHERE id=?", (state["current_episode_id"],)).fetchone()
            new_episode = current is None or (
                current["last_finished_at"] is not None
                and datetime.fromisoformat(turn.accepted_at) >= episode_idle_deadline(current["last_finished_at"])
            )
            if new_episode:
                if current:
                    connection.execute("UPDATE assistant_episodes SET closed_at=?,revision=revision+1 WHERE id=?", (turn.accepted_at, current["id"]))
                values = episode.model_dump()
                connection.execute(f"INSERT INTO assistant_episodes({','.join(values)}) VALUES({','.join('?' for _ in values)})", tuple(values.values()))
            elif current["id"] != episode.id:
                raise HistoryConflict("当前输入必须延续现有交谈段")
            else:
                connection.execute("UPDATE assistant_episodes SET revision=revision+1 WHERE id=?", (episode.id,))
            values = turn.model_dump(exclude={"seq", "context_manifest", "continue_ref"})
            values["context_manifest_json"] = turn.context_manifest.model_dump_json()
            values["continue_ref_json"] = turn.continue_ref.model_dump_json() if turn.continue_ref else None
            connection.execute(f"INSERT INTO assistant_turns({','.join(values)}) VALUES({','.join('?' for _ in values)})", tuple(values.values()))
            connection.execute("UPDATE assistant_history_state SET current_episode_id=?,revision=revision+1 WHERE assistant_id=?", (episode.id, turn.assistant_id))
            if turn.continue_ref is not None:
                target = turn.continue_ref
                table = {"topic": "topics", "turn": "turns", "episode": "episodes"}[target.kind]
                self._owned(connection, table, target.id, turn.assistant_id)
                if target.kind == "topic":
                    seq = connection.execute("SELECT seq FROM assistant_turns WHERE id=?", (turn.id,)).fetchone()[0]
                    connection.execute("UPDATE assistant_history_state SET focus_topic_id=?,focus_turn_seq=?,focus_version=focus_version+1 WHERE assistant_id=?", (target.id, seq, turn.assistant_id))
            if bind_notification is not None:
                bind_notification(connection)
            return self._turn(connection.execute("SELECT * FROM assistant_turns WHERE id=?", (turn.id,)).fetchone()), False

    async def mark_prepared(self, assistant_id: str, run_id: str) -> HistoryTurn:
        def write():
            with self.connection_scope(write=True) as connection:
                connection.execute("UPDATE assistant_turns SET phase='active',frozen_request_json=NULL,error_code=NULL,error_message=NULL WHERE assistant_id=? AND run_id=? AND phase='preparing'", (assistant_id, run_id))
                row = connection.execute("SELECT * FROM assistant_turns WHERE assistant_id=? AND run_id=?", (assistant_id, run_id)).fetchone()
                if row is None:
                    raise HistoryNotFound(run_id)
                return self._turn(row)
        return await self._run(write)

    async def mark_prepare_error(self, assistant_id: str, run_id: str, code: str, message: str) -> None:
        def write():
            with self.connection_scope(write=True) as connection:
                connection.execute("UPDATE assistant_turns SET error_code=?,error_message=? WHERE assistant_id=? AND run_id=? AND phase='preparing'", (code, message, assistant_id, run_id))
        await self._run(write)

    async def project_result(self, assistant_id: str, run_id: str, *, assistant_text: str | None, outcome: str, finished_at: str, work_refs: list[TurnWorkRef], error_code: str | None = None, error_message: str | None = None) -> HistoryTurn:
        """只保存已落盘运行事实；重复结算仅幂等补齐工作引用。"""
        def write():
            with self.connection_scope(write=True) as connection:
                row = connection.execute("SELECT * FROM assistant_turns WHERE assistant_id=? AND run_id=?", (assistant_id, run_id)).fetchone()
                if row is None:
                    raise HistoryNotFound(run_id)
                current = self._turn(row)
                if current.phase != "ended":
                    updated = current.model_copy(update={"phase": "ended", "outcome": outcome, "assistant_text": assistant_text, "finished_at": finished_at, "error_code": error_code, "error_message": error_message, "raw_revision": 2, "fragment_state": "pending", "frozen_request_json": None})
                    HistoryTurn.model_validate(updated.model_dump())
                    connection.execute("UPDATE assistant_turns SET phase='ended',outcome=?,assistant_text=?,finished_at=?,error_code=?,error_message=?,raw_revision=2,fragment_state='pending',frozen_request_json=NULL WHERE id=?", (outcome, assistant_text, finished_at, error_code, error_message, current.id))
                    connection.execute("UPDATE assistant_episodes SET last_finished_at=?,revision=revision+1 WHERE id=?", (finished_at, current.episode_id))
                elif (current.assistant_text, current.outcome, current.finished_at) != (assistant_text, outcome, finished_at):
                    raise HistoryConflict("同一运行的终态原文不能改写")
                for ref in work_refs:
                    if (ref.turn_id, ref.run_id) != (current.id, run_id):
                        raise HistoryValidationError("工作引用运行归属不一致")
                    values = (ref.turn_id, ref.kind, ref.entity_id, ref.call_id, ref.run_id, ref.relation, ref.source_receipt_ref.model_dump_json())
                    old = connection.execute("SELECT * FROM assistant_turn_work_refs WHERE turn_id=? AND kind=? AND entity_id=? AND call_id=?", values[:4]).fetchone()
                    if old is None:
                        connection.execute("INSERT INTO assistant_turn_work_refs VALUES(?,?,?,?,?,?,?)", values)
                    elif tuple(old) != values:
                        raise HistoryConflict("同一工作引用的事实不一致")
                return self._turn(connection.execute("SELECT * FROM assistant_turns WHERE id=?", (current.id,)).fetchone())
        return await self._run(write)

    async def index_turn(self, assistant_id: str, turn_id: str, *, retry_failed: bool = False) -> HistoryTurn:
        """原文事务之后单独切片；失败只记录索引状态并继续向外抛错。"""
        turn = await self.get_turn(assistant_id, turn_id)
        if turn is None:
            raise HistoryNotFound(turn_id)
        if turn.phase != "ended":
            raise HistoryConflict("原文终态之前不能生成历史片段")
        if turn.fragment_state == "ready" or (turn.fragment_state == "failed" and not retry_failed):
            return turn
        try:
            fragments = await self._run(fragment_turn, turn)
            return await self._run(self._save_fragments, turn, fragments)
        except (ValueError, KeyError, OSError, RuntimeError, sqlite3.Error) as error:
            await self._run(self._mark_fragment_failed, turn, str(error))
            raise

    def _mark_fragment_failed(self, turn: HistoryTurn, message: str) -> None:
        with self.connection_scope(write=True) as connection:
            connection.execute("UPDATE assistant_turns SET fragment_state='failed',fragment_error=? WHERE id=? AND raw_revision=? AND fragment_state!='ready'", (message, turn.id, turn.raw_revision))

    def _save_fragments(self, turn: HistoryTurn, fragments: list[HistoryFragment]) -> HistoryTurn:
        with self.connection_scope(write=True) as connection:
            current = self._turn(self._owned(connection, "turns", turn.id, turn.assistant_id))
            if current.raw_revision != turn.raw_revision:
                raise HistoryConflict("切片期间原文版本改变")
            if current.fragment_state == "ready":
                return current
            for fragment in fragments:
                values = fragment.model_dump(exclude={"deferred_topic_ids"})
                values["deferred_topic_ids_json"] = _json(fragment.deferred_topic_ids)
                connection.execute(f"INSERT INTO assistant_history_fragments({','.join(values)}) VALUES({','.join('?' for _ in values)})", tuple(values.values()))
                text = turn.user_text if fragment.role == "user" else turn.assistant_text
                connection.execute("INSERT INTO assistant_fragment_fts(fragment_id,text) VALUES(?,?)", (fragment.id, text[fragment.start_char:fragment.end_char]))
            connection.execute("UPDATE assistant_turns SET fragment_state='ready',fragment_error=NULL WHERE id=?", (turn.id,))
            self._bind_correction_fragments(connection, turn, fragments)
            return self._turn(connection.execute("SELECT * FROM assistant_turns WHERE id=?", (turn.id,)).fetchone())

    def _sorted_source_ids(self, connection: sqlite3.Connection, topic_id: str) -> list[str]:
        return [r[0] for r in connection.execute("SELECT f.id FROM assistant_topic_sources s JOIN assistant_history_fragments f ON f.id=s.fragment_id JOIN assistant_turns t ON t.id=f.turn_id WHERE s.topic_id=? ORDER BY t.seq,CASE f.role WHEN 'user' THEN 0 ELSE 1 END,f.start_char,f.id", (topic_id,))]

    def _bind_correction_fragments(self, connection: sqlite3.Connection, turn: HistoryTurn, fragments: list[HistoryFragment]) -> None:
        corrections = connection.execute("SELECT c.* FROM assistant_history_corrections c JOIN assistant_topic_rebuilds r ON r.topic_id=c.topic_id WHERE r.pending_turn_id=? AND c.turn_id=? ORDER BY c.created_at,c.id", (turn.id, turn.id)).fetchall()
        for correction in corrections:
            start = turn.user_text.index(correction["source_quote"])
            end = start + len(correction["source_quote"])
            selected = [f for f in fragments if f.role == "user" and f.start_char < end and f.end_char > start]
            for fragment in selected:
                connection.execute("INSERT OR IGNORE INTO assistant_topic_sources(topic_id,fragment_id,added_correction_id,revision) VALUES(?,?,?,1)", (correction["topic_id"], fragment.id, correction["id"]))
            connection.execute("UPDATE assistant_topics SET revision=revision+1 WHERE id=?", (correction["topic_id"],))
        for topic_id in {r["topic_id"] for r in corrections}:
            topic = connection.execute("SELECT * FROM assistant_topics WHERE id=?", (topic_id,)).fetchone()
            connection.execute("UPDATE assistant_topic_rebuilds SET target_revision=?,source_ids_json=?,cursor=0,pending_turn_id=NULL,draft_summary_json=NULL,applied_batch_ids_json='[]',state='pending',last_error=NULL WHERE topic_id=?", (topic["revision"], _json(self._sorted_source_ids(connection, topic_id)), topic_id))

    async def get_batch(self, assistant_id: str, batch_id: str) -> HistoryBatch | None:
        rows = await self._run(self._read_rows, "SELECT * FROM assistant_history_batches WHERE assistant_id=? AND id=?", (assistant_id, batch_id))
        return self._batch(rows[0]) if rows else None

    async def list_batches(self, assistant_id: str, *, states: tuple[str, ...] = (), limit: int = 100) -> list[HistoryBatch]:
        sql = "SELECT * FROM assistant_history_batches WHERE assistant_id=?"
        args: list = [assistant_id]
        if states:
            sql += f" AND state IN ({','.join('?' for _ in states)})"
            args.extend(states)
        return [self._batch(r) for r in await self._run(self._read_rows, sql + " ORDER BY created_at,id LIMIT ?", tuple(args + [limit]))]

    def _validate_frozen(self, connection: sqlite3.Connection, batch: HistoryBatch) -> None:
        frozen = batch.frozen_input
        for source in frozen.sources + frozen.overlap_sources + frozen.backfill_sources:
            if source.ref.fragment_id != source.id or self._source(connection, batch.assistant_id, source.ref) != source.content:
                raise HistoryConflict("冻结来源已改变")
            turn = self._owned(connection, "turns", source.ref.turn_id, batch.assistant_id)
            if (turn["seq"], turn["episode_id"], turn["outcome"]) != (source.turn_seq, source.episode_id, source.turn_outcome):
                raise HistoryConflict("冻结来源运行事实不一致")
        for topic in frozen.topics:
            row = self._owned(connection, "topics", topic.id, batch.assistant_id)
            effective_version = row["summary_version"] if row["summary_state"] == "ready" else None
            if (row["revision"], effective_version, row["summary_state"]) != (topic.revision, topic.summary_version, topic.summary_state):
                raise HistoryConflict("冻结话题版本已改变")
        for episode in frozen.episodes:
            self._owned(connection, "episodes", episode.id, batch.assistant_id)
        if batch.kind == "incremental" and {e.id for e in frozen.episodes} != {s.episode_id for s in frozen.sources}:
            raise HistoryValidationError("标题输入必须恰好覆盖新增来源的交谈段")
        if batch.kind == "rebuild":
            rebuild = connection.execute("SELECT * FROM assistant_topic_rebuilds WHERE topic_id=?", (frozen.rebuild.topic_id,)).fetchone()
            if rebuild is None or rebuild["pending_turn_id"] is not None or (rebuild["target_revision"], rebuild["cursor"]) != (frozen.rebuild.target_revision, frozen.rebuild.cursor):
                raise HistoryConflict("重建控制版本已改变")
            ids = json.loads(rebuild["source_ids_json"])
            if ids[frozen.rebuild.cursor:frozen.rebuild.next_cursor] != [s.id for s in frozen.sources] or len(ids) != frozen.rebuild.total_sources:
                raise HistoryValidationError("重建页必须对应冻结来源集合")

    async def claim_batch(self, batch: HistoryBatch) -> HistoryBatch:
        """先持久冻结输入，再领取新来源；不改变overlap/backfill进度。"""
        def write():
            if batch.state != "prepared" or batch.attempt != 1 or batch.attempts or batch.attempt_started_at is not None or batch.kind != batch.frozen_input.kind:
                raise ValueError("新批次必须是首次准备状态")
            with self.connection_scope(write=True) as connection:
                existing = connection.execute("SELECT * FROM assistant_history_batches WHERE id=?", (batch.id,)).fetchone()
                if existing:
                    old = self._batch(existing)
                    if (old.assistant_id, old.run_id, old.frozen_input, old.frozen_request_json) != (batch.assistant_id, batch.run_id, batch.frozen_input, batch.frozen_request_json):
                        raise HistoryConflict("同批次ID不能改变冻结输入")
                    return old
                self._validate_frozen(connection, batch)
                values = batch.model_dump(exclude={"attempts", "frozen_input", "result"})
                values.update(attempts_json=_json([]), frozen_input_json=batch.frozen_input.model_dump_json(), result_json=None)
                connection.execute(f"INSERT INTO assistant_history_batches({','.join(values)}) VALUES({','.join('?' for _ in values)})", tuple(values.values()))
                if batch.kind == "incremental":
                    for source in batch.frozen_input.sources:
                        changed = connection.execute("UPDATE assistant_history_fragments SET process_state='claimed',batch_id=? WHERE id=? AND process_state='pending'", (batch.id, source.id)).rowcount
                        if changed != 1:
                            raise HistoryConflict("新增来源已被其他批次领取")
                else:
                    connection.execute("UPDATE assistant_topic_rebuilds SET state='running' WHERE topic_id=?", (batch.frozen_input.rebuild.topic_id,))
                return batch
        return await self._run(write)

    def _validate_proposal(self, connection: sqlite3.Connection, batch: HistoryBatch, proposal: HistoryBatchProposal) -> None:
        frozen = batch.frozen_input
        sources = {s.id for s in frozen.sources + frozen.overlap_sources + frozen.backfill_sources}
        fresh = {s.id for s in frozen.sources}
        topics = {t.id: t for t in frozen.topics}
        works = {(w.kind, w.entity_id) for w in frozen.work_refs}
        if batch.kind == "rebuild":
            rebuild = frozen.rebuild
            if len(proposal.topics) != 1 or proposal.unassigned_source_ids or proposal.deferred_sources or proposal.episode_titles:
                raise HistoryValidationError("重建只允许一个指定话题概要")
            item = proposal.topics[0]
            topic = topics.get(rebuild.topic_id)
            if topic is None or item.ref.kind != "existing" or item.ref.id != rebuild.topic_id or item.ref.expected_revision != rebuild.target_revision or item.add_source_ids or (item.title, item.scope_text) != (topic.title, topic.scope_text):
                raise HistoryValidationError("重建不能修改话题标题、范围或关联")
        else:
            assigned = {id for item in proposal.topics for id in item.add_source_ids}
            unassigned = set(proposal.unassigned_source_ids)
            deferred = {item.source_id for item in proposal.deferred_sources}
            if assigned & unassigned or assigned & deferred or unassigned & deferred or not unassigned <= fresh or not deferred <= fresh or fresh != ((assigned & fresh) | unassigned | deferred):
                raise HistoryValidationError("新增来源必须完整且不跨分类处理")
            expected_titles = {e.id: e.revision for e in frozen.episodes}
            if {e.episode_id: e.expected_revision for e in proposal.episode_titles} != expected_titles:
                raise HistoryValidationError("输出标题必须恰好覆盖输入交谈段版本")
            for item in proposal.deferred_sources:
                if any(id not in topics or topics[id].summary_state != "dirty" for id in item.topic_ids):
                    raise HistoryValidationError("deferred只能等待输入中的dirty话题")
        for item in proposal.topics:
            if not set(item.add_source_ids) <= sources:
                raise HistoryValidationError("话题关联了未输入来源")
            old_summary = None
            if item.ref.kind == "existing":
                topic = topics.get(item.ref.id)
                if topic is None or topic.revision != item.ref.expected_revision:
                    raise HistoryValidationError("话题不在冻结输入或引用版本不一致")
                if batch.kind == "incremental" and topic.summary_state == "dirty":
                    raise HistoryValidationError("dirty话题只能有界重建")
                old_summary = topic.summary
                linked = {r[0] for r in connection.execute("SELECT fragment_id FROM assistant_topic_sources WHERE topic_id=?", (topic.id,))}
            else:
                linked = set()
            if batch.kind == "rebuild":
                old_summary = frozen.rebuild.prior_draft
            allowed = set(sources)
            if old_summary:
                allowed.update(id for conclusion in old_summary.items() for id in conclusion.source_ids)
            linked.update(item.add_source_ids)
            if batch.kind == "rebuild":
                # 重建固定来源由控制行持有，不推进其增量整理状态。
                row = connection.execute("SELECT source_ids_json FROM assistant_topic_rebuilds WHERE topic_id=?", (frozen.rebuild.topic_id,)).fetchone()
                linked = set(json.loads(row[0]))
            for conclusion in item.summary.items():
                if not set(conclusion.source_ids) <= (allowed & linked):
                    raise HistoryValidationError("概要结论引用必须属于本话题且实际出现在输入")
            if frozen.schema_version >= 3:
                for conclusion in item.summary.confirmed:
                    for id in conclusion.source_ids:
                        row = connection.execute("SELECT role FROM assistant_history_fragments WHERE id=?", (id,)).fetchone()
                        if row is None or row[0] != "user":
                            raise HistoryValidationError("已确认事实必须全部引用直接用户来源")
            if not {(w.kind, w.entity_id) for w in item.summary.related_work} <= works:
                raise HistoryValidationError("概要引用未知工作对象")

    def _refresh_topic_fts(self, connection: sqlite3.Connection, topic_id: str, summary: TopicSummary | None) -> None:
        row = connection.execute("SELECT title,scope_text FROM assistant_topics WHERE id=?", (topic_id,)).fetchone()
        connection.execute("DELETE FROM assistant_topic_fts WHERE topic_id=?", (topic_id,))
        connection.execute("INSERT INTO assistant_topic_fts(topic_id,title,scope_text,summary_text) VALUES(?,?,?,?)", (topic_id, row["title"], row["scope_text"], "\n".join(i.text for i in summary.items()) if summary else ""))

    def _publish_summary(self, connection: sqlite3.Connection, batch: HistoryBatch, topic_id: str, summary: TopicSummary, now: str) -> None:
        topic = connection.execute("SELECT * FROM assistant_topics WHERE id=?", (topic_id,)).fetchone()
        version = (topic["summary_version"] or 0) + 1
        coverage = self._sorted_source_ids(connection, topic_id)
        connection.execute("INSERT INTO assistant_topic_summaries VALUES(?,?,?,?,?,?,?)", (topic_id, version, topic["revision"], summary.model_dump_json(), _json(coverage), batch.id, now))
        connection.execute("UPDATE assistant_topics SET summary_version=?,summary_state='ready',updated_at=? WHERE id=?", (version, now, topic_id))
        self._refresh_topic_fts(connection, topic_id, summary)
        connection.execute("INSERT INTO assistant_topic_embeddings(topic_id,summary_version,model_key,dimensions,vector_blob,state,error,updated_at) VALUES(?,?,'',0,NULL,'pending',NULL,?) ON CONFLICT(topic_id) DO UPDATE SET summary_version=excluded.summary_version,model_key='',dimensions=0,vector_blob=NULL,state='pending',error=NULL,updated_at=excluded.updated_at", (topic_id, version, now))

    def _obsolete(self, connection: sqlite3.Connection, batch: HistoryBatch, now: str) -> None:
        message = "冻结来源或话题版本已改变"
        if batch.error_code is not None:
            message += f"；原故障[{batch.failure_stage}/{batch.error_code}]：{batch.error_message}"
        connection.execute("UPDATE assistant_history_batches SET state='obsolete',finished_at=?,error_code='source_conflict',error_message=? WHERE id=?", (now, message, batch.id))
        if batch.kind == "incremental":
            connection.execute("UPDATE assistant_history_fragments SET process_state='pending',batch_id=NULL WHERE batch_id=? AND process_state IN ('claimed','failed')", (batch.id,))

    async def commit_batch(self, assistant_id: str, batch_id: str, proposal: HistoryBatchProposal, *, now: str) -> HistoryBatch:
        """一次发布概要、关联、标题、FTS、向量待办和片段进度。"""
        current = await self.get_batch(assistant_id, batch_id)
        if current is None:
            raise HistoryNotFound(batch_id)
        if current.state in ("committed", "obsolete"):
            return current
        # tokenizer可能初始化缓存，必须在持有SQLite写锁前完成。
        for item in proposal.topics:
            if count_tokens(item.summary.model_dump_json(), current.frozen_input.tokenizer_encoding) > 1600:
                raise HistoryValidationError("概要超过1600 token")
        def write():
            with self.connection_scope(write=True) as connection:
                batch = self._batch(self._owned(connection, "history_batches", batch_id, assistant_id))
                if batch.state in ("committed", "obsolete"):
                    return batch
                try:
                    self._validate_frozen(connection, batch)
                except HistoryConflict:
                    self._obsolete(connection, batch, now)
                    return self._batch(connection.execute("SELECT * FROM assistant_history_batches WHERE id=?", (batch.id,)).fetchone())
                if batch.state == "failed" and batch.failure_stage != "commit":
                    raise HistoryConflict("失败批次必须先按失败阶段显式重试")
                self._validate_proposal(connection, batch, proposal)
                if batch.kind == "rebuild":
                    self._commit_rebuild(connection, batch, proposal, now)
                else:
                    for item in proposal.topics:
                        if item.ref.kind == "new":
                            topic_id = str(uuid5(UUID(batch.id), item.ref.key))
                            connection.execute("INSERT INTO assistant_topics(id,assistant_id,title,scope_text,revision,summary_state,created_at,updated_at) VALUES(?,?,?,?,1,'missing',?,?)", (topic_id, assistant_id, item.title, item.scope_text, now, now))
                        else:
                            topic_id = item.ref.id
                            old = connection.execute("SELECT * FROM assistant_topics WHERE id=?", (topic_id,)).fetchone()
                            linked = {r[0] for r in connection.execute("SELECT fragment_id FROM assistant_topic_sources WHERE topic_id=?", (topic_id,))}
                            if (old["title"], old["scope_text"]) != (item.title, item.scope_text) or set(item.add_source_ids) - linked:
                                connection.execute("UPDATE assistant_topics SET title=?,scope_text=?,revision=revision+1,updated_at=? WHERE id=?", (item.title, item.scope_text, now, topic_id))
                        for source_id in item.add_source_ids:
                            connection.execute("INSERT OR IGNORE INTO assistant_topic_sources(topic_id,fragment_id,added_batch_id,revision) VALUES(?,?,?,1)", (topic_id, source_id, batch.id))
                        self._publish_summary(connection, batch, topic_id, item.summary, now)
                    for title in proposal.episode_titles:
                        connection.execute("UPDATE assistant_episodes SET title=?,title_kind='generated',title_batch_id=?,revision=revision+1 WHERE id=? AND revision=?", (title.title, batch.id, title.episode_id, title.expected_revision))
                    waiting = {d.source_id: d.topic_ids for d in proposal.deferred_sources}
                    for source in batch.frozen_input.sources:
                        state = "deferred" if source.id in waiting else "processed"
                        connection.execute("UPDATE assistant_history_fragments SET process_state=?,deferred_topic_ids_json=? WHERE id=? AND batch_id=?", (state, _json(waiting.get(source.id, [])), source.id, batch.id))
                connection.execute("UPDATE assistant_history_batches SET state='committed',result_json=?,failure_stage=NULL,error_code=NULL,error_message=NULL,finished_at=? WHERE id=?", (proposal.model_dump_json(), now, batch.id))
                return self._batch(connection.execute("SELECT * FROM assistant_history_batches WHERE id=?", (batch.id,)).fetchone())
        return await self._run(write)

    def _commit_rebuild(self, connection: sqlite3.Connection, batch: HistoryBatch, proposal: HistoryBatchProposal, now: str) -> None:
        page = batch.frozen_input.rebuild
        row = connection.execute("SELECT * FROM assistant_topic_rebuilds WHERE topic_id=?", (page.topic_id,)).fetchone()
        applied = json.loads(row["applied_batch_ids_json"])
        if batch.id in applied:
            return
        summary = proposal.topics[0].summary
        if page.next_cursor < page.total_sources:
            connection.execute("UPDATE assistant_topic_rebuilds SET cursor=?,draft_summary_json=?,applied_batch_ids_json=?,state='pending',last_error=NULL WHERE topic_id=?", (page.next_cursor, summary.model_dump_json(), _json(applied + [batch.id]), page.topic_id))
        else:
            self._publish_summary(connection, batch, page.topic_id, summary, now)
            connection.execute("DELETE FROM assistant_topic_rebuilds WHERE topic_id=?", (page.topic_id,))
            deferred = connection.execute("SELECT * FROM assistant_history_fragments WHERE process_state='deferred'").fetchall()
            for fragment in deferred:
                waiting = json.loads(fragment["deferred_topic_ids_json"])
                if all(connection.execute("SELECT summary_state FROM assistant_topics WHERE id=?", (id,)).fetchone()[0] == "ready" for id in waiting):
                    connection.execute("UPDATE assistant_history_fragments SET process_state='pending',deferred_topic_ids_json='[]',batch_id=NULL WHERE id=?", (fragment["id"],))

    async def mark_batch_running(self, assistant_id: str, batch_id: str, *, now: str) -> HistoryBatch:
        def write():
            with self.connection_scope(write=True) as connection:
                batch = self._batch(self._owned(connection, "history_batches", batch_id, assistant_id))
                if batch.state in ("prepared", "running"):
                    try:
                        self._validate_frozen(connection, batch)
                    except HistoryConflict:
                        self._obsolete(connection, batch, now)
                        return self._batch(connection.execute("SELECT * FROM assistant_history_batches WHERE id=?", (batch.id,)).fetchone())
                if batch.state == "prepared":
                    connection.execute("UPDATE assistant_history_batches SET state='running',attempt_started_at=COALESCE(attempt_started_at,?) WHERE id=?", (now, batch.id))
                return self._batch(connection.execute("SELECT * FROM assistant_history_batches WHERE id=?", (batch.id,)).fetchone())
        return await self._run(write)

    async def fail_batch(self, assistant_id: str, batch_id: str, *, stage: str, code: str, message: str, now: str, result: HistoryBatchProposal | None = None) -> HistoryBatch:
        """单独记录故障，不能把已提交概要倒退为失败。"""
        def write():
            with self.connection_scope(write=True) as connection:
                batch = self._batch(self._owned(connection, "history_batches", batch_id, assistant_id))
                if batch.state in ("committed", "obsolete"):
                    return batch
                if stage not in ("prepare", "model", "validation", "commit"):
                    raise ValueError("未知批次失败阶段")
                connection.execute("UPDATE assistant_history_batches SET state='failed',failure_stage=?,error_code=?,error_message=?,finished_at=?,result_json=COALESCE(?,result_json) WHERE id=?", (stage, code, message, now, result.model_dump_json() if result else None, batch.id))
                if batch.kind == "incremental":
                    connection.execute("UPDATE assistant_history_fragments SET process_state='failed' WHERE batch_id=? AND process_state='claimed'", (batch.id,))
                else:
                    connection.execute("UPDATE assistant_topic_rebuilds SET state='failed',last_error=? WHERE topic_id=? AND target_revision=?", (message, batch.frozen_input.rebuild.topic_id, batch.frozen_input.rebuild.target_revision))
                return self._batch(connection.execute("SELECT * FROM assistant_history_batches WHERE id=?", (batch.id,)).fetchone())
        return await self._run(write)

    async def retry_batch(self, assistant_id: str, batch_id: str, *, now: str, previous_run_stopped: bool, new_run_id: str | None = None, frozen_request_json: str | None = None) -> HistoryBatch:
        """仅模型/校验失败新增尝试；准备/提交故障保留原运行与输出。"""
        def write():
            with self.connection_scope(write=True) as connection:
                batch = self._batch(self._owned(connection, "history_batches", batch_id, assistant_id))
                if batch.state != "failed":
                    return batch
                try:
                    self._validate_frozen(connection, batch)
                except HistoryConflict:
                    self._obsolete(connection, batch, now)
                    return self._batch(connection.execute("SELECT * FROM assistant_history_batches WHERE id=?", (batch.id,)).fetchone())
                if not previous_run_stopped:
                    raise HistoryConflict("旧整理驱动尚未收口")
                if batch.failure_stage in ("model", "validation"):
                    if new_run_id is None or frozen_request_json is None or new_run_id == batch.run_id:
                        raise ValueError("模型重试必须提供新的稳定运行和冻结请求")
                    previous = BatchAttempt(attempt=batch.attempt, run_id=batch.run_id, state=batch.state, failure_stage=batch.failure_stage, error_code=batch.error_code, error_message=batch.error_message, started_at=batch.attempt_started_at, finished_at=batch.finished_at)
                    connection.execute("UPDATE assistant_history_batches SET attempt=attempt+1,run_id=?,attempt_started_at=NULL,attempts_json=?,frozen_request_json=?,result_json=NULL WHERE id=?", (new_run_id, _json([a.model_dump() for a in batch.attempts + [previous]]), frozen_request_json, batch.id))
                elif new_run_id is not None or frozen_request_json is not None:
                    raise ValueError("补准备或补提交不得更换运行")
                connection.execute("UPDATE assistant_history_batches SET state='prepared',failure_stage=NULL,error_code=NULL,error_message=NULL,finished_at=NULL WHERE id=?", (batch.id,))
                if batch.kind == "incremental":
                    connection.execute("UPDATE assistant_history_fragments SET process_state='claimed' WHERE batch_id=? AND process_state='failed'", (batch.id,))
                else:
                    connection.execute("UPDATE assistant_topic_rebuilds SET state='running',last_error=NULL WHERE topic_id=?", (batch.frozen_input.rebuild.topic_id,))
                return self._batch(connection.execute("SELECT * FROM assistant_history_batches WHERE id=?", (batch.id,)).fetchone())
        return await self._run(write)

    def _existing_operation(self, connection: sqlite3.Connection, *, operation_key: str, assistant_id: str, run_id: str, call_id: str, operation: str, arguments_hash: str) -> HistoryOperation | None:
        row = connection.execute("SELECT * FROM assistant_history_operations WHERE operation_key=?", (operation_key,)).fetchone()
        if row is None:
            return None
        old = self._operation(row)
        if (old.assistant_id, old.run_id, old.call_id, old.operation, old.arguments_hash) != (assistant_id, run_id, call_id, operation, arguments_hash):
            raise HistoryConflict("同一历史操作键不能用于不同参数或来源")
        return old

    async def get_operation(self, operation_key: str) -> HistoryOperation | None:
        """供历史工具先重放回执，再核对新操作的当前前台约束。"""
        rows = await self._run(self._read_rows, "SELECT * FROM assistant_history_operations WHERE operation_key=?", (operation_key,))
        return self._operation(rows[0]) if rows else None

    def _save_operation(self, connection: sqlite3.Connection, operation: HistoryOperation) -> HistoryOperation:
        connection.execute("INSERT INTO assistant_history_operations VALUES(?,?,?,?,?,?,?,?)", (operation.operation_key, operation.assistant_id, operation.run_id, operation.call_id, operation.operation, operation.arguments_hash, operation.receipt.model_dump_json(), operation.created_at))
        return operation

    def _foreground_turn(self, connection: sqlite3.Connection, assistant_id: str, run_id: str) -> HistoryTurn:
        row = connection.execute("SELECT * FROM assistant_turns WHERE assistant_id=? AND run_id=? AND phase='active'", (assistant_id, run_id)).fetchone()
        if row is None:
            raise HistoryConflict("历史变更只允许当前前台轮次")
        return self._turn(row)

    async def focus(self, assistant_id: str, topic_id: str | None, *, run_id: str, call_id: str, operation_key: str, arguments_hash: str, now: str) -> HistoryOperation:
        """焦点和专用回执原子落盘；重放只返回原回执。"""
        def write():
            with self.connection_scope(write=True) as connection:
                existing = self._existing_operation(connection, operation_key=operation_key, assistant_id=assistant_id, run_id=run_id, call_id=call_id, operation="focus", arguments_hash=arguments_hash)
                if existing:
                    return existing
                turn = self._foreground_turn(connection, assistant_id, run_id)
                if topic_id is not None:
                    self._owned(connection, "topics", topic_id, assistant_id)
                connection.execute("UPDATE assistant_history_state SET focus_topic_id=?,focus_turn_seq=?,focus_version=focus_version+1,revision=revision+1 WHERE assistant_id=?", (topic_id, turn.seq, assistant_id))
                version = connection.execute("SELECT focus_version FROM assistant_history_state WHERE assistant_id=?", (assistant_id,)).fetchone()[0]
                return self._save_operation(connection, HistoryOperation(operation_key=operation_key, assistant_id=assistant_id, run_id=run_id, call_id=call_id, operation="focus", arguments_hash=arguments_hash, receipt=FocusReceipt(topic_id=topic_id, focus_turn_seq=turn.seq, focus_version=version), created_at=now))
        return await self._run(write)

    async def record_operation_error(self, assistant_id: str, *, run_id: str, call_id: str, operation_key: str, operation: str, arguments_hash: str, code: str, message: str, now: str) -> HistoryOperation:
        """服务已作业务拒绝时保存严格错误回执，重试不改变历史决定。"""
        def write():
            with self.connection_scope(write=True) as connection:
                existing = self._existing_operation(connection, operation_key=operation_key, assistant_id=assistant_id, run_id=run_id, call_id=call_id, operation=operation, arguments_hash=arguments_hash)
                if existing:
                    return existing
                return self._save_operation(connection, HistoryOperation(operation_key=operation_key, assistant_id=assistant_id, run_id=run_id, call_id=call_id, operation=operation, arguments_hash=arguments_hash, receipt=HistoryErrorReceipt(code=code, message=message), created_at=now))
        return await self._run(write)

    async def apply_correction(self, assistant_id: str, command: CorrectionCommand, *, run_id: str, call_id: str, operation_key: str, arguments_hash: str, now: str) -> HistoryOperation:
        """保留用户更正证据、更新关联并使旧概要立即失效。"""
        def write():
            with self.connection_scope(write=True) as connection:
                existing = self._existing_operation(connection, operation_key=operation_key, assistant_id=assistant_id, run_id=run_id, call_id=call_id, operation="correct", arguments_hash=arguments_hash)
                if existing:
                    return existing
                turn = self._foreground_turn(connection, assistant_id, run_id)
                topic = self._owned(connection, "topics", command.topic_id, assistant_id)
                if topic["revision"] != command.expected_revision:
                    raise HistoryConflict("话题修订已变化")
                if command.source_quote not in turn.user_text:
                    raise HistoryValidationError("更正证据必须是本轮用户原文子串")
                for id in command.add_fragment_ids + command.remove_fragment_ids:
                    row = connection.execute("SELECT f.id FROM assistant_history_fragments f JOIN assistant_turns t ON t.id=f.turn_id WHERE f.id=? AND t.assistant_id=?", (id, assistant_id)).fetchone()
                    if row is None:
                        raise HistoryNotFound(id)
                linked = {r[0] for r in connection.execute("SELECT fragment_id FROM assistant_topic_sources WHERE topic_id=?", (command.topic_id,))}
                if not set(command.remove_fragment_ids) <= linked:
                    raise HistoryValidationError("只能移除当前已关联片段")
                correction_id = str(uuid4())
                revision = topic["revision"] + 1
                connection.execute("INSERT INTO assistant_history_corrections VALUES(?,?,?,?,?,?,?,?,?,?,?)", (correction_id, operation_key, turn.id, command.topic_id, command.expected_revision, command.source_quote, command.note, _json(command.add_fragment_ids), _json(command.remove_fragment_ids), revision, now))
                for id in command.remove_fragment_ids:
                    connection.execute("DELETE FROM assistant_topic_sources WHERE topic_id=? AND fragment_id=?", (command.topic_id, id))
                for id in command.add_fragment_ids:
                    connection.execute("INSERT OR IGNORE INTO assistant_topic_sources(topic_id,fragment_id,added_correction_id,revision) VALUES(?,?,?,1)", (command.topic_id, id, correction_id))
                connection.execute("UPDATE assistant_topics SET revision=?,summary_state='dirty',updated_at=? WHERE id=?", (revision, now, command.topic_id))
                self._refresh_topic_fts(connection, command.topic_id, None)
                connection.execute("DELETE FROM assistant_topic_embeddings WHERE topic_id=?", (command.topic_id,))
                connection.execute("INSERT INTO assistant_topic_rebuilds VALUES(?,?,?,0,?,NULL,'[]','pending',NULL) ON CONFLICT(topic_id) DO UPDATE SET target_revision=excluded.target_revision,source_ids_json=excluded.source_ids_json,cursor=0,pending_turn_id=excluded.pending_turn_id,draft_summary_json=NULL,applied_batch_ids_json='[]',state='pending',last_error=NULL", (command.topic_id, revision, _json(self._sorted_source_ids(connection, command.topic_id)), turn.id))
                # 正在处理该话题的旧批次马上作废，不能占住唯一活动批次。
                for row in connection.execute("SELECT * FROM assistant_history_batches WHERE assistant_id=? AND state IN ('prepared','running','failed')", (assistant_id,)).fetchall():
                    batch = self._batch(row)
                    if any(t.id == command.topic_id for t in batch.frozen_input.topics):
                        self._obsolete(connection, batch, now)
                receipt = CorrectionReceipt(correction_id=correction_id, topic_id=command.topic_id, new_revision=revision)
                return self._save_operation(connection, HistoryOperation(operation_key=operation_key, assistant_id=assistant_id, run_id=run_id, call_id=call_id, operation="correct", arguments_hash=arguments_hash, receipt=receipt, created_at=now))
        return await self._run(write)

    async def list_rebuilds(self, assistant_id: str, *, states: tuple[str, ...] = (), limit: int = 100) -> list[TopicRebuild]:
        """读取固定重建来源；尚依赖当前原文的控制行仍明确保留pending_turn_id。"""
        sql = "SELECT r.* FROM assistant_topic_rebuilds r JOIN assistant_topics t ON t.id=r.topic_id WHERE t.assistant_id=?"
        args: list = [assistant_id]
        if states:
            sql += f" AND r.state IN ({','.join('?' for _ in states)})"
            args.extend(states)
        rows = await self._run(self._read_rows, sql + " ORDER BY t.updated_at,t.id LIMIT ?", tuple(args + [limit]))
        result = []
        for row in rows:
            data = dict(row)
            data["source_ids"] = json.loads(data.pop("source_ids_json"))
            data["applied_batch_ids"] = json.loads(data.pop("applied_batch_ids_json"))
            draft = data.pop("draft_summary_json")
            data["draft_summary"] = TopicSummary.model_validate_json(draft) if draft else None
            result.append(TopicRebuild.model_validate(data))
        return result

    async def list_embeddings(self, assistant_id: str, *, states: tuple[str, ...] = ("pending",), limit: int = 16) -> list[TopicEmbedding]:
        sql = "SELECT e.* FROM assistant_topic_embeddings e JOIN assistant_topics t ON t.id=e.topic_id WHERE t.assistant_id=? AND t.summary_state='ready' AND e.summary_version=t.summary_version"
        args: list = [assistant_id]
        if states:
            sql += f" AND e.state IN ({','.join('?' for _ in states)})"
            args.extend(states)
        return [TopicEmbedding.model_validate(dict(r)) for r in await self._run(self._read_rows, sql + " ORDER BY e.updated_at,e.topic_id LIMIT ?", tuple(args + [limit]))]

    async def configure_embeddings(self, assistant_id: str, *, model_key: str | None, dimensions: int, now: str) -> None:
        """切换实际模型只标记派生索引，不触碰概要或整理模型。"""
        def write():
            if (model_key is None and dimensions != 0) or (model_key is not None and dimensions < 1):
                raise ValueError("模型配置与维度不一致")
            with self.connection_scope(write=True) as connection:
                key = model_key or ""
                for topic, version, replace, state in embedding_plan(connection, assistant_id, key, dimensions):
                    if not replace:
                        continue
                    connection.execute("INSERT INTO assistant_topic_embeddings VALUES(?,?,?,?,NULL,?,NULL,?) ON CONFLICT(topic_id) DO UPDATE SET summary_version=excluded.summary_version,model_key=excluded.model_key,dimensions=excluded.dimensions,vector_blob=NULL,state=excluded.state,error=NULL,updated_at=excluded.updated_at", (topic, version, key, dimensions, state, now))
        await self._run(write)

    async def save_embedding(self, assistant_id: str, embedding: TopicEmbedding) -> bool:
        """比较当前版本和实际模型后落盘；晚到向量直接拒绝。"""
        def write():
            with self.connection_scope(write=True) as connection:
                topic = self._owned(connection, "topics", embedding.topic_id, assistant_id)
                if topic["summary_state"] != "ready" or topic["summary_version"] != embedding.summary_version:
                    return False
                return connection.execute("UPDATE assistant_topic_embeddings SET vector_blob=?,state=?,error=?,updated_at=? WHERE topic_id=? AND summary_version=? AND model_key=? AND dimensions=?", (embedding.vector_blob, embedding.state, embedding.error, embedding.updated_at, embedding.topic_id, embedding.summary_version, embedding.model_key, embedding.dimensions)).rowcount == 1
        return await self._run(write)

    async def retry_embedding(self, assistant_id: str, topic_id: str, *, now: str) -> bool:
        def write():
            with self.connection_scope(write=True) as connection:
                topic = self._owned(connection, "topics", topic_id, assistant_id)
                if topic["summary_state"] != "ready":
                    raise HistoryConflict("失效概要不能重建向量")
                return connection.execute("UPDATE assistant_topic_embeddings SET state='pending',error=NULL,updated_at=? WHERE topic_id=? AND summary_version=? AND state='failed'", (now, topic_id, topic["summary_version"])).rowcount == 1
        return await self._run(write)

    async def set_model(self, assistant_id: str, model_id: str) -> None:
        """仅改变之后输入使用的设置，忙状态禁止切换。"""
        def write():
            with self.connection_scope(write=True) as connection:
                if connection.execute("SELECT 1 FROM assistant_turns WHERE assistant_id=? AND phase!='ended'", (assistant_id,)).fetchone():
                    raise HistoryConflict("前台忙时不能切换模型")
                if connection.execute("UPDATE assistant_history_state SET model_id=?,revision=revision+1 WHERE assistant_id=?", (model_id, assistant_id)).rowcount != 1:
                    raise HistoryNotFound(assistant_id)
        await self._run(write)
