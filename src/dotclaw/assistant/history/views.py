"""助理Web的只读投影与稳定列表分页，不持有运行或业务状态副本。"""

import base64
from datetime import UTC, datetime
import json
import math
import sqlite3

from .models import HistorySourceRef, HistoryTarget, TopicCursor, TopicSummary, episode_idle_deadline
from .repository import HistoryConflict, HistoryNotFound
from .service import AssistantHistoryService, decode_cursor, encode_cursor
from ...background.work_links import attention_visible, check_visible
from ...personal_tasks.notification_access import followup_visible, historical_body, withdrawn


class AssistantHistoryViews:
    """在同一SQLite快照中投影页面所需字段，禁止泄露冻结请求和提示词。"""

    def __init__(self, history: AssistantHistoryService) -> None:
        self._history = history
        self._repository = history.repository
        self._assistant_id = history.assistant_id

    async def state(self, default_model: str) -> dict:
        return await self._repository._run(self._state, default_model)

    async def failed_batch_ids(self) -> list[str]:
        """刷新后仍能定位最近失败批次；总数仍由整理服务提供。"""
        rows = await self._repository._run(self._repository._read_rows,
            "SELECT id FROM assistant_history_batches WHERE assistant_id=? AND state='failed' ORDER BY created_at DESC,id DESC LIMIT 20", (self._assistant_id,))
        return [row[0] for row in rows]

    def _state(self, default_model: str) -> dict:
        with self._repository.connection_scope() as connection:
            state = connection.execute("SELECT * FROM assistant_history_state WHERE assistant_id=?", (self._assistant_id,)).fetchone()
            if state is None:
                raise HistoryNotFound(self._assistant_id)
            current = self._episode(connection, state["current_episode_id"]) if state["current_episode_id"] else None
            turn = connection.execute("SELECT * FROM assistant_turns WHERE assistant_id=? AND phase!='ended'", (self._assistant_id,)).fetchone()
            # 过期只改变当前页投影，真正关闭旧段、创建新段仍在接收消息的事务中完成。
            remaining_ms = None
            if turn is None and current and current["last_finished_at"]:
                remaining = episode_idle_deadline(current["last_finished_at"]) - self._history._clock()
                if remaining.total_seconds() <= 0:
                    current = None
                else:
                    remaining_ms = math.ceil(remaining.total_seconds() * 1000)
            focus = None
            if state["focus_topic_id"]:
                topic = self._repository._owned(connection, "topics", state["focus_topic_id"], self._assistant_id)
                focus = {"topic_id": topic["id"], "focus_version": state["focus_version"], "title": topic["title"],
                         "summary_state": topic["summary_state"], "read_target": {"kind": "topic", "id": topic["id"]}}
                if current:
                    topics = connection.execute("""SELECT DISTINCT s.topic_id FROM assistant_topic_sources s
                        JOIN assistant_history_fragments f ON s.fragment_id=f.id JOIN assistant_turns t ON t.id=f.turn_id
                        WHERE t.episode_id=? AND t.assistant_id=? AND t.raw_revision=f.raw_revision LIMIT 2""",
                        (current["id"], self._assistant_id)).fetchall()
                    if len(topics) == 1 and topics[0][0] == topic["id"]:
                        focus["unique_episode_id"] = current["id"]
            return {"current_episode": current, "episode_idle_remaining_ms": remaining_ms,
                    "active_turn": self._active_turn(turn) if turn else None,
                    "focus": focus, "model_id": state["model_id"] or default_model}

    @staticmethod
    def _active_turn(row: sqlite3.Row) -> dict:
        return {key: row[key] for key in ("id", "seq", "episode_id", "user_message_id", "run_id", "phase", "outcome", "accepted_at", "finished_at", "error_code", "error_message", "fragment_state")}

    def _episode(self, connection: sqlite3.Connection, episode_id: str) -> dict:
        row = self._repository._owned(connection, "episodes", episode_id, self._assistant_id)
        result = {key: row[key] for key in ("id", "title", "title_kind", "started_at", "last_finished_at", "closed_at", "revision")}
        result["turn_count"] = connection.execute("SELECT COUNT(*) FROM assistant_turns WHERE episode_id=? AND assistant_id=?", (episode_id, self._assistant_id)).fetchone()[0]
        return result

    async def episodes(self, before: str | None, limit: int) -> dict:
        return await self._repository._run(self._episodes, before, limit)

    def _episodes(self, before: str | None, limit: int) -> dict:
        with self._repository.connection_scope() as connection:
            sql = "SELECT id FROM assistant_episodes WHERE assistant_id=?"
            args = [self._assistant_id]
            if before is not None:
                cursor = self._repository._owned(connection, "episodes", before, self._assistant_id)
                sql += " AND (started_at,id)<(?,?)"
                args.extend((cursor["started_at"], cursor["id"]))
            rows = connection.execute(sql + " ORDER BY started_at DESC,id DESC LIMIT ?", (*args, limit + 1)).fetchall()
            items = [self._episode(connection, row["id"]) for row in rows[:limit]]
            return {"items": items, "next_cursor": items[-1]["id"] if len(rows) > limit else None}

    async def turns(self, episode_id: str, before_seq: int | None, limit: int) -> dict:
        return await self._repository._run(self._turns, episode_id, before_seq, limit)

    def _turns(self, episode_id: str, before_seq: int | None, limit: int) -> dict:
        with self._repository.connection_scope() as connection:
            self._repository._owned(connection, "episodes", episode_id, self._assistant_id)
            sql = "SELECT * FROM assistant_turns WHERE assistant_id=? AND episode_id=?"
            args = [self._assistant_id, episode_id]
            if before_seq is not None:
                sql += " AND seq<?"
                args.append(before_seq)
            rows = connection.execute(sql + " ORDER BY seq DESC LIMIT ?", (*args, limit + 1)).fetchall()
            items = [self._turn(connection, row) for row in reversed(rows[:limit])]
            return {"items": items, "next_cursor": rows[limit - 1]["seq"] if len(rows) > limit else None}

    def _turn(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict:
        result = {key: row[key] for key in ("id", "seq", "episode_id", "user_message_id", "user_text", "assistant_text", "accepted_at", "finished_at", "run_id", "phase", "outcome", "error_code", "error_message", "fragment_state")}
        result["assistant_text"] = self._history.project_answer(connection, row)
        if json.loads(row["context_manifest_json"]).get("exploration_reports"):
            result["requires_recheck"] = True
        notification = connection.execute(
            "SELECT n.id,n.title,n.body,n.kind FROM assistant_input_links l JOIN notifications n ON n.id=l.notification_id WHERE l.assistant_id=? AND l.input_message_id=?",
            (self._assistant_id, row["user_message_id"]),
        ).fetchone()
        if notification and notification["kind"] == "followup" and not followup_visible(
                connection, notification["id"], self._history.source_visible):
            notification = None
        if notification and (reason := withdrawn(connection, notification["id"], datetime.now(UTC))):
            notification = dict(notification) | {"title": "历史汇报 · 已失效",
                                                "body": historical_body(reason, notification["body"])}
        result["reply_to_notification"] = {"notification_id": notification["id"], "title": notification["title"], "body": notification["body"]} if notification else None
        result["work_refs"] = self._work_links(connection, self._turn_refs(connection, row["id"]))
        related = connection.execute("""WITH topic_turn(topic_id,turn_id) AS (
            SELECT x.topic_id,f.turn_id FROM assistant_topic_sources x
            JOIN assistant_history_fragments f ON f.id=x.fragment_id JOIN assistant_turns t ON t.id=f.turn_id
            WHERE t.assistant_id=:owner AND t.raw_revision=f.raw_revision
            UNION SELECT json_extract(continue_ref_json,'$.id'),id FROM assistant_turns
            WHERE assistant_id=:owner AND json_extract(continue_ref_json,'$.kind')='topic'
        ), linked(turn_id) AS (
            SELECT :turn UNION SELECT t.id FROM assistant_turns t WHERE t.assistant_id=:owner
            AND json_extract(t.continue_ref_json,'$.kind')='turn'
            AND json_extract(t.continue_ref_json,'$.id')=:turn
            UNION SELECT json_extract(t.continue_ref_json,'$.id') FROM assistant_turns t WHERE t.id=:turn
            AND json_extract(t.continue_ref_json,'$.kind')='turn'
            UNION SELECT b.turn_id FROM topic_turn a JOIN topic_turn b USING(topic_id) WHERE a.turn_id=:turn
            UNION SELECT CASE WHEN a.id=:turn THEN b.id ELSE a.id END FROM assistant_turns a
            JOIN assistant_turns b ON json_extract(a.continue_ref_json,'$.id')=b.episode_id
            WHERE json_extract(a.continue_ref_json,'$.kind')='episode' AND a.assistant_id=:owner
            AND b.assistant_id=:owner AND (a.id=:turn OR b.id=:turn))
            SELECT DISTINCT 'job' AS kind,w.entity_id AS target FROM linked l JOIN assistant_turn_work_refs w
                ON w.turn_id=l.turn_id WHERE w.kind='background_job' AND w.relation IN ('created','updated')
            UNION SELECT 'attention',a.attention_id FROM linked l JOIN assistant_turns t ON t.id=l.turn_id
                JOIN attention_inputs a ON a.input_message_id=t.user_message_id
            UNION SELECT r.kind,r.target FROM work_receipts r JOIN linked l ON l.turn_id=r.turn_id""",
            {"turn": row["id"], "owner": self._assistant_id}).fetchall()
        visible = self._history.source_visible or (lambda _c, _key: False)
        work = []
        for kind, target in related:
            if kind == "attention":
                if not attention_visible(connection, target, visible):
                    continue
            elif any(not (attention_visible(connection, a, visible) if a else check_visible(connection, f, visible))
                    for a, f in connection.execute("""SELECT attention_id,check_id FROM awareness_job_links
                        WHERE job_id=? AND execution_id IS NULL""", (target,))):
                continue
            work.append({"kind": kind, "target": target})
        if work:
            result["related_work"] = work
        if execution_id := self._unique_execution(result["work_refs"]):
            result["background_execution_id"] = execution_id
        return result

    @staticmethod
    def _turn_refs(connection: sqlite3.Connection, turn_id: str) -> list[dict]:
        return [dict(item) for item in connection.execute(
            "SELECT DISTINCT kind,entity_id FROM assistant_turn_work_refs WHERE turn_id=? ORDER BY kind,entity_id",
            (turn_id,),
        )]

    @staticmethod
    def _unique_execution(refs: list[dict]) -> str | None:
        # 列表中可能只有一个安排已有执行，不能据此替用户选择。
        executions = {ref["entity_id"] for ref in refs if ref["kind"] == "background_execution"}
        jobs = {ref["entity_id"] for ref in refs if ref["kind"] == "background_job"}
        return next(iter(executions)) if len(executions) == 1 and len(jobs) <= 1 else None

    async def background_execution_id(self, turn_id: str) -> str | None:
        """消息流和历史页面只使用已由真实业务回执投影的工作引用。"""
        def read() -> str | None:
            with self._repository.connection_scope() as connection:
                self._repository._owned(connection, "turns", turn_id, self._assistant_id)
                return self._unique_execution(self._turn_refs(connection, turn_id))
        return await self._repository._run(read)

    @staticmethod
    def _work_links(connection: sqlite3.Connection, refs: list[dict]) -> list[dict]:
        """仅在Web投影补提醒到原事务的跳转，不扩展模型核心工作引用。"""
        for ref in refs:
            if ref["kind"] == "reminder":
                reminder = connection.execute("SELECT task_id FROM task_reminders WHERE id=?", (ref["entity_id"],)).fetchone()
                ref["task_id"] = reminder[0] if reminder else None
        return refs

    async def topics(self, query: str, cursor: str | None, limit: int) -> dict:
        return await self._repository._run(self._topics, query, cursor, limit)

    def _topics(self, query: str, cursor: str | None, limit: int) -> dict:
        with self._repository.connection_scope() as connection:
            sql = "SELECT * FROM assistant_topics WHERE assistant_id=?"
            args = [self._assistant_id]
            if query:
                keyword = self._history._like(query)
                sql += " AND (title LIKE ? ESCAPE '\\' OR scope_text LIKE ? ESCAPE '\\')"
                args.extend((keyword, keyword))
            if cursor:
                if len(cursor) > 2048:
                    raise HistoryConflict("话题列表游标无效")
                try:
                    item = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
                except (ValueError, UnicodeError) as error:
                    raise HistoryConflict("话题列表游标无效") from error
                if not isinstance(item, dict) or set(item) != {"query", "id", "updated_at", "revision"} or item["query"] != query or not isinstance(item["id"], str) or not isinstance(item["updated_at"], str) or type(item["revision"]) is not int:
                    raise HistoryConflict("话题列表游标与查询不匹配")
                topic = self._repository._owned(connection, "topics", item["id"], self._assistant_id)
                if (topic["updated_at"], topic["revision"]) != (item["updated_at"], item["revision"]):
                    raise HistoryConflict("话题列表已变化，请重新读取")
                sql += " AND (updated_at,id)<(?,?)"
                args.extend((item["updated_at"], item["id"]))
            rows = connection.execute(sql + " ORDER BY updated_at DESC,id DESC LIMIT ?", (*args, limit + 1)).fetchall()
            items = [{key: row[key] for key in ("id", "title", "scope_text", "revision", "summary_version", "summary_state", "created_at", "updated_at")} for row in rows[:limit]]
            next_cursor = None
            if len(rows) > limit:
                last = rows[limit - 1]
                next_cursor = base64.urlsafe_b64encode(json.dumps({"query": query, "id": last["id"], "updated_at": last["updated_at"], "revision": last["revision"]}, ensure_ascii=False, separators=(",", ":")).encode()).decode().rstrip("=")
            return {"items": items, "next_cursor": next_cursor}

    async def topic(self, topic_id: str) -> dict:
        return await self._repository._run(self._topic, topic_id)

    def _topic(self, topic_id: str) -> dict:
        with self._repository.connection_scope() as connection:
            row = self._repository._owned(connection, "topics", topic_id, self._assistant_id)
            summary = None
            if row["summary_state"] == "ready":
                summary_row = connection.execute("SELECT content_json FROM assistant_topic_summaries WHERE topic_id=? AND version=?", (topic_id, row["summary_version"])).fetchone()
                summary = TopicSummary.model_validate_json(summary_row[0]).model_dump()
            target = HistoryTarget(kind="topic", id=topic_id)
            result = {key: row[key] for key in ("id", "title", "scope_text", "revision", "summary_version", "summary_state")}
            result["summary_version"] = row["summary_version"] if summary else None
            result.update(summary=summary, read_target=target.model_dump(),
                          coverage=self._history._coverage(connection, target, row["summary_version"] if summary else None).model_dump(),
                          work_refs=self._work_links(connection, [ref.model_dump() for ref in self._history._work_refs(connection, target)]))
            return result

    async def sources(self, topic_id: str, cursor: str | None, limit: int) -> dict:
        return await self._repository._run(self._sources, topic_id, cursor, limit)

    def _sources(self, topic_id: str, cursor: str | None, limit: int) -> dict:
        target = HistoryTarget(kind="topic", id=topic_id)
        with self._repository.connection_scope() as connection:
            topic = self._repository._owned(connection, "topics", topic_id, self._assistant_id)
            sql = "SELECT f.*,t.seq,t.episode_id,t.accepted_at,t.outcome,t.user_text,t.assistant_text FROM assistant_topic_sources s JOIN assistant_history_fragments f ON f.id=s.fragment_id JOIN assistant_turns t ON t.id=f.turn_id WHERE s.topic_id=? AND t.assistant_id=?"
            args = [topic_id, self._assistant_id]
            if cursor:
                position = decode_cursor(cursor, TopicCursor)
                if position.target != target or position.topic_revision != topic["revision"]:
                    raise HistoryConflict("话题来源游标或版本已变化")
                source = connection.execute("SELECT f.*,t.seq FROM assistant_topic_sources s JOIN assistant_history_fragments f ON f.id=s.fragment_id JOIN assistant_turns t ON t.id=f.turn_id WHERE s.topic_id=? AND f.id=?", (topic_id, position.fragment_id)).fetchone()
                if source is None or (source["seq"], source["role"], source["start_char"]) != (position.turn_seq, position.role, position.start_char):
                    raise HistoryConflict("话题来源游标位置失效")
                sql += " AND (t.seq,CASE f.role WHEN 'user' THEN 0 ELSE 1 END,f.start_char,f.id)>(?,?,?,?)"
                args.extend((position.turn_seq, 0 if position.role == "user" else 1, position.start_char, position.fragment_id))
            rows = connection.execute(sql + " ORDER BY t.seq,CASE f.role WHEN 'user' THEN 0 ELSE 1 END,f.start_char,f.id LIMIT ?", (*args, limit + 1)).fetchall()
            items = []
            for row in rows[:limit]:
                ref = HistorySourceRef(turn_id=row["turn_id"], raw_revision=row["raw_revision"], role=row["role"], start_char=row["start_char"], end_char=row["end_char"], fragment_id=row["id"])
                text = row["user_text"] if row["role"] == "user" else row["assistant_text"]
                items.append({"ref": ref.model_dump(), "episode_id": row["episode_id"], "turn_seq": row["seq"], "accepted_at": row["accepted_at"], "outcome": row["outcome"], "text": text[ref.start_char:ref.end_char]})
            next_cursor = None
            if len(rows) > limit:
                last = rows[limit - 1]
                next_cursor = encode_cursor(TopicCursor(target=target, topic_revision=topic["revision"], turn_seq=last["seq"], role=last["role"], start_char=last["start_char"], fragment_id=last["id"]))
            return {"items": items, "next_cursor": next_cursor}
