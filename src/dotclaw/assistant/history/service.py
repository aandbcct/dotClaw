"""按需召回原文与话题；只读搜索不会改变焦点或执行既有工作。"""

from __future__ import annotations

import base64
from contextvars import ContextVar
from datetime import UTC, datetime
import hashlib
import json
import logging
import sqlite3
from time import perf_counter
import zlib
from typing import Callable

import httpx
import numpy as np
from openai import OpenAIError
from pydantic import ValidationError

from ...llm.proxy import LLMProxy
from ...memory.embedding import EmbeddingCache
from ...personal_tasks.notification_access import followup_visible, withdrawn
from ...runtime.application.ports import RunRepository
from ...runtime.domain.facts import MessageRole, RunMessageKind
from ...tools.base import ToolExecutionContext
from .fragments import count_tokens
from .models import (
    CorrectionCommand, HistoryCandidate, HistoryCoverage, HistoryFocusInput, HistoryModel, HistoryReadCorrection,
    HistoryReadQuery, HistoryReadRecord, HistoryReadResult, HistoryRawHint, HistorySearchQuery, HistorySearchResult,
    HistorySourceRef, HistoryTarget, HistoryWorkRef, RawCursor, RetrievalStatus, TopicCursor, TopicEmbedding, TopicSummary,
)
from .repository import HistoryConflict, HistoryNotFound, HistoryValidationError, SqliteAssistantHistoryRepository


logger = logging.getLogger(__name__)


class HistoryBudgetTooSmall(ValueError):
    """完整必要头部与概要放不下时返回可供调用方调整的最小预算。"""
    code = "budget_too_small"

    def __init__(self, min_tokens: int):
        super().__init__(f"读取预算不足，至少需要{min_tokens} token")
        self.min_tokens = min_tokens


def encode_cursor(cursor: RawCursor | TopicCursor) -> str:
    """游标只携带目标与位置；读取时仍核对归属和版本。"""
    return base64.urlsafe_b64encode(zlib.compress(cursor.model_dump_json().encode())).decode().rstrip("=")


def decode_cursor(value: str, model: type[RawCursor] | type[TopicCursor]):
    try:
        encoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        # 外部游标限制解压大小，不能让请求提供压缩炸弹占用内存。
        decoder = zlib.decompressobj()
        decoded = decoder.decompress(encoded, 4097)
        if len(decoded) > 4096 or not decoder.eof or decoder.unused_data:
            raise ValueError("游标编码过大或不完整")
        return model.model_validate_json(decoded)
    except (ValueError, ValidationError, zlib.error) as error:
        raise HistoryConflict("历史游标无效，请重新读取") from error


class AssistantHistoryService:
    """有界搜索、精确来源分页及带独立回执的焦点/更正入口。"""

    def __init__(self, repository: SqliteAssistantHistoryRepository, *, assistant_id: str = "personal",
                 llm: LLMProxy | None = None, embedding_dimensions: int = 1024,
                 tokenizer_encoding: str = "cl100k_base", run_repository: RunRepository | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.repository = repository
        self.assistant_id = assistant_id
        self._llm = llm
        self._dimensions = embedding_dimensions
        self._encoding = ContextVar("assistant_history_encoding", default=tokenizer_encoding)
        self._runs = run_repository
        self._clock = clock or (lambda: datetime.now(UTC))
        self._cache = EmbeddingCache()
        self.source_visible: Callable[[sqlite3.Connection, str], bool] | None = None

    def project_answer(self, connection: sqlite3.Connection, row: sqlite3.Row) -> str | None:
        """原文保留在历史账本，读取派生答复时再次核对所有输入汇报。"""
        ids = json.loads(row["context_manifest_json"]).get("exploration_reports", [])
        for key in ids:
            if not followup_visible(connection, key, self.source_visible):
                return "此回答的原始依据已不可用。"
            if withdrawn(connection, key, self._clock()):
                return "此回答的原始依据已失效，请查看当前汇报。"
        return row["assistant_text"]

    def bind_run_repository(self, repository: RunRepository) -> None:
        self._runs = repository

    def _tokens(self, value: HistoryModel) -> int:
        return count_tokens(value.model_dump_json(), self._encoding.get())

    async def _request_encoding(self, context: ToolExecutionContext | None) -> str:
        if context is None:
            return self._encoding.get()
        if self._runs is None or self._llm is None:
            raise HistoryValidationError("历史工具的运行和模型配置未绑定")
        run = await self._runs.find_run(context.agentrun_id)
        if run is None:
            raise HistoryValidationError("历史工具运行不存在")
        return self._llm.router_config.models[run.policy.model_id].tokenizer_encoding

    @staticmethod
    def _like(query: str) -> str:
        return "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

    @staticmethod
    def _fts(query: str) -> str:
        return " OR ".join('"' + token.replace('"', '""') + '"' for token in dict.fromkeys(query[i:i + 3] for i in range(len(query) - 2)))

    def _turn_filter(self, query: HistorySearchQuery, alias: str = "t") -> tuple[str, list]:
        clauses = [f"{alias}.assistant_id=?"]
        values: list = [self.assistant_id]
        if query.after:
            clauses.append(f"julianday({alias}.accepted_at)>=julianday(?)")
            values.append(query.after)
        if query.before:
            clauses.append(f"julianday({alias}.accepted_at)<julianday(?)")
            values.append(query.before)
        if query.work_ref:
            work = query.work_ref
            # 执行/产物可在后台晚到，沿job真实关联读取，不改写旧turn。
            condition = "(w.kind=? AND w.entity_id=?)"
            values.extend([work.kind, work.entity_id])
            if work.kind in ("background_job", "background_execution", "artifact"):
                if work.kind == "background_execution":
                    condition += " OR (w.kind='background_job' AND w.entity_id=(SELECT job_id FROM background_executions WHERE id=?))"
                elif work.kind == "artifact":
                    condition += " OR (w.kind='background_job' AND w.entity_id=(SELECT e.job_id FROM background_artifacts a JOIN background_executions e ON e.id=a.execution_id WHERE a.id=?))"
                else:
                    condition += " OR (w.kind='background_execution' AND w.entity_id IN (SELECT id FROM background_executions WHERE job_id=?))"
                values.append(work.entity_id)
            clauses.append(f"EXISTS(SELECT 1 FROM assistant_turn_work_refs w WHERE w.turn_id={alias}.id AND ({condition}))")
        return " AND ".join(clauses), values

    def _topic_filter(self, query: HistorySearchQuery) -> tuple[str, list]:
        if query.after is None and query.before is None and query.work_ref is None:
            return "p.assistant_id=?", [self.assistant_id]
        clause, values = self._turn_filter(query)
        return "p.assistant_id=? AND EXISTS(SELECT 1 FROM assistant_topic_sources s JOIN assistant_history_fragments f ON f.id=s.fragment_id JOIN assistant_turns t ON t.id=f.turn_id WHERE s.topic_id=p.id AND " + clause + ")", [self.assistant_id] + values

    def _work_refs(self, connection: sqlite3.Connection, target: HistoryTarget) -> list[HistoryWorkRef]:
        if target.kind == "topic":
            predicate = "w.turn_id IN (SELECT f.turn_id FROM assistant_topic_sources s JOIN assistant_history_fragments f ON f.id=s.fragment_id WHERE s.topic_id=?)"
        elif target.kind == "episode":
            predicate = "w.turn_id IN (SELECT id FROM assistant_turns WHERE episode_id=?)"
        else:
            predicate = "w.turn_id=?"
        rows = connection.execute(f"SELECT DISTINCT w.kind,w.entity_id FROM assistant_turn_work_refs w WHERE {predicate} ORDER BY w.kind,w.entity_id LIMIT 21", (target.id,)).fetchall()
        refs = [HistoryWorkRef(kind=r[0], entity_id=r[1]) for r in rows]
        for ref in tuple(refs):
            if ref.kind == "background_job":
                for row in connection.execute("SELECT e.id,a.id AS artifact_id FROM background_executions e LEFT JOIN background_artifacts a ON a.execution_id=e.id WHERE e.job_id=? ORDER BY e.created_at DESC,e.id,a.id LIMIT 20", (ref.entity_id,)):
                    refs.append(HistoryWorkRef(kind="background_execution", entity_id=row["id"]))
                    if row["artifact_id"]:
                        refs.append(HistoryWorkRef(kind="artifact", entity_id=row["artifact_id"]))
        return list({(r.kind, r.entity_id): r for r in refs}.values())[:20]

    def _raw_candidate(self, connection: sqlite3.Connection, turn: sqlite3.Row, *, fragment: sqlite3.Row | None = None, query: str = "") -> HistoryCandidate:
        role = fragment["role"] if fragment else ("user" if query in turn["user_text"] else "assistant")
        text = turn["user_text"] if role == "user" else (self.project_answer(connection, turn) or "")
        start = fragment["start_char"] if fragment else max(0, text.find(query))
        end = fragment["end_char"] if fragment else min(len(text), start + 300)
        if end <= start:
            role, text, start, end = "user", turn["user_text"], 0, min(300, len(turn["user_text"]))
        ref = HistorySourceRef(turn_id=turn["id"], raw_revision=turn["raw_revision"], role=role, start_char=start, end_char=end, fragment_id=fragment["id"] if fragment else None)
        cursor = RawCursor(target=HistoryTarget(kind="turn", id=turn["id"]), through_seq=turn["seq"], next_seq=turn["seq"], role=role, char_offset=start, raw_revision=turn["raw_revision"])
        organized = turn["fragment_state"] == "ready" and not connection.execute("SELECT 1 FROM assistant_history_fragments WHERE turn_id=? AND process_state!='processed' LIMIT 1", (turn["id"],)).fetchone()
        target = HistoryTarget(kind="turn", id=turn["id"])
        return HistoryCandidate(kind="raw", id=turn["id"], read_target=target, read_cursor=encode_cursor(cursor), title=None,
            excerpt=text[start:min(end, start + 300)], source_refs=[ref], summary_version=None, summary_state=None,
            updated_at=turn["accepted_at"], work_refs=self._work_refs(connection, target), organized=bool(organized))

    def _topic_candidate(self, connection: sqlite3.Connection, topic: sqlite3.Row, query: HistorySearchQuery) -> HistoryCandidate:
        summary = None
        if topic["summary_state"] == "ready":
            row = connection.execute("SELECT content_json FROM assistant_topic_summaries WHERE topic_id=? AND version=?", (topic["id"], topic["summary_version"])).fetchone()
            summary = TopicSummary.model_validate_json(row[0])
        clause, values = self._turn_filter(query)
        sources = connection.execute("SELECT f.*,t.accepted_at FROM assistant_topic_sources s JOIN assistant_history_fragments f ON f.id=s.fragment_id JOIN assistant_turns t ON t.id=f.turn_id WHERE s.topic_id=? AND " + clause + " ORDER BY t.seq DESC,f.order_in_turn LIMIT 3", (topic["id"], *values)).fetchall()
        refs = [HistorySourceRef(turn_id=r["turn_id"], raw_revision=r["raw_revision"], role=r["role"], start_char=r["start_char"], end_char=r["end_char"], fragment_id=r["id"]) for r in sources]
        excerpt = "；".join(i.text for i in summary.items()) if summary else topic["scope_text"]
        if (query.after or query.before) and sources:
            excerpt = f"命中原文时间：{sources[0]['accepted_at']}；当前概要：" + excerpt
        target = HistoryTarget(kind="topic", id=topic["id"])
        return HistoryCandidate(kind="topic", id=topic["id"], read_target=target, read_cursor=None, title=topic["title"], excerpt=excerpt[:300], source_refs=refs,
            summary_version=topic["summary_version"] if summary else None, summary_state=topic["summary_state"], updated_at=topic["updated_at"], work_refs=self._work_refs(connection, target), organized=True)

    def _keyword_routes(self, query: HistorySearchQuery) -> tuple[list[list[HistoryCandidate]], bool]:
        routes: list[list[HistoryCandidate]] = []
        truncated = False
        with self.repository.connection_scope() as connection:
            if query.kind != "raw":
                clause, values = self._topic_filter(query)
                if not query.query:
                    sql = "SELECT p.* FROM assistant_topics p WHERE " + clause + " ORDER BY p.updated_at DESC,p.id LIMIT 21"
                elif len(query.query) >= 3:
                    sql = "SELECT p.* FROM assistant_topic_fts JOIN assistant_topics p ON p.id=assistant_topic_fts.topic_id WHERE assistant_topic_fts MATCH ? AND " + clause + " ORDER BY bm25(assistant_topic_fts),p.updated_at DESC,p.id LIMIT 21"
                    values.insert(0, self._fts(query.query))
                else:
                    sql = "SELECT p.* FROM assistant_topic_fts x JOIN assistant_topics p ON p.id=x.topic_id WHERE (x.title LIKE ? ESCAPE '\\' OR x.scope_text LIKE ? ESCAPE '\\' OR x.summary_text LIKE ? ESCAPE '\\') AND " + clause + " ORDER BY instr(x.title||x.scope_text||x.summary_text,?),p.updated_at DESC,p.id LIMIT 21"
                    values = [self._like(query.query)] * 3 + values + [query.query]
                rows = connection.execute(sql, values).fetchall()
                truncated |= len(rows) > 20
                routes.append([self._topic_candidate(connection, row, query) for row in rows[:20]])
            if query.kind != "topic":
                clause, values = self._turn_filter(query)
                if not query.query:
                    rows = connection.execute("SELECT t.* FROM assistant_turns t WHERE " + clause + " ORDER BY t.accepted_at DESC,t.id LIMIT 21", values).fetchall()
                    routes.append([self._raw_candidate(connection, row) for row in rows[:20]])
                    truncated |= len(rows) > 20
                else:
                    if len(query.query) >= 3:
                        rows = connection.execute("SELECT f.* FROM assistant_fragment_fts JOIN assistant_history_fragments f ON f.id=assistant_fragment_fts.fragment_id JOIN assistant_turns t ON t.id=f.turn_id WHERE assistant_fragment_fts MATCH ? AND " + clause + " ORDER BY bm25(assistant_fragment_fts),t.accepted_at DESC,t.id,f.order_in_turn LIMIT 21", [self._fts(query.query)] + values).fetchall()
                    else:
                        rows = connection.execute("SELECT f.* FROM assistant_fragment_fts x JOIN assistant_history_fragments f ON f.id=x.fragment_id JOIN assistant_turns t ON t.id=f.turn_id WHERE x.text LIKE ? ESCAPE '\\' AND " + clause + " ORDER BY instr(x.text,?),t.accepted_at DESC,t.id,f.order_in_turn LIMIT 21", [self._like(query.query)] + values + [query.query]).fetchall()
                    route = []
                    for fragment in rows[:20]:
                        turn = connection.execute("SELECT * FROM assistant_turns WHERE id=?", (fragment["turn_id"],)).fetchone()
                        route.append(self._raw_candidate(connection, turn, fragment=fragment))
                    routes.append(route)
                    truncated |= len(rows) > 20
                    missing = connection.execute("SELECT t.* FROM assistant_turns t WHERE t.fragment_state!='ready' AND (t.user_text LIKE ? ESCAPE '\\' OR t.assistant_text LIKE ? ESCAPE '\\') AND " + clause + " ORDER BY t.accepted_at DESC,t.id LIMIT 21", [self._like(query.query)] * 2 + values).fetchall()
                    routes.append([self._raw_candidate(connection, row, query=query.query) for row in missing[:20]])
                    truncated |= len(missing) > 20
        return routes, truncated

    @staticmethod
    def vector(values: list[float], dimensions: int) -> np.ndarray:
        """索引与查询共同拒绝维度不符、非有限和零向量。"""
        vector = np.asarray(values, dtype=np.float32)
        norm = float(np.linalg.norm(vector))
        if vector.shape != (dimensions,) or not np.isfinite(vector).all() or not np.isfinite(norm) or norm == 0:
            raise ValueError("嵌入向量维度、数值或范数无效")
        return vector

    async def embed(self, text: str, model: str) -> list[float]:
        key = f"{model}:{self._dimensions}:{text}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        values = await self._llm.embed([text], model=model, purpose="embedding", dimensions=self._dimensions)
        if len(values) != 1:
            raise ValueError("嵌入返回条数不一致")
        self.vector(values[0], self._dimensions)
        self._cache.set(key, values[0])
        return values[0]

    async def index_pending(self, *, limit: int = 16) -> dict[str, int]:
        """只接续当前概要向量，不调用整理模型；failed项等待显式重试。"""
        if not 1 <= limit <= 16:
            raise ValueError("单批向量索引必须在1至16项之间")
        models = self._llm.models_for_purpose("embedding") if self._llm else ()
        model = models[0] if models else None
        now = self._clock().astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        await self.repository.configure_embeddings(self.assistant_id, model_key=model, dimensions=self._dimensions if model else 0, now=now)
        if model is None:
            return {"ready": 0, "failed": 0, "obsolete": 0}
        pending = await self.repository.list_embeddings(self.assistant_id, limit=limit)
        current = []
        texts = []
        for item in pending:
            summary = await self.repository.get_summary(self.assistant_id, item.topic_id)
            topic = await self.repository.get_topic(self.assistant_id, item.topic_id)
            if summary is not None and topic.summary_version == item.summary_version:
                current.append(item)
                texts.append(summary.model_dump_json())
        if not current:
            return {"ready": 0, "failed": 0, "obsolete": 0}
        try:
            vectors = await self._llm.embed(texts, model=model, purpose="embedding", dimensions=self._dimensions)
            if len(vectors) != len(current):
                raise ValueError("概要嵌入返回条数不一致")
            blobs = [self.vector(vector, self._dimensions).tobytes() for vector in vectors]
        except (httpx.HTTPError, OpenAIError, RuntimeError, ValueError) as error:
            for item in current:
                await self.repository.save_embedding(self.assistant_id, item.model_copy(update={"state": "failed", "error": str(error), "updated_at": now}))
            logger.warning("历史概要向量索引失败 model=%s error=%s", model, type(error).__name__)
            return {"ready": 0, "failed": len(current), "obsolete": 0}
        ready = 0
        for item, blob in zip(current, blobs):
            ready += await self.repository.save_embedding(self.assistant_id, TopicEmbedding(topic_id=item.topic_id, summary_version=item.summary_version, model_key=model, dimensions=self._dimensions, vector_blob=blob, state="ready", error=None, updated_at=now))
        return {"ready": ready, "failed": 0, "obsolete": len(current) - ready}

    def _semantic_route(self, query: HistorySearchQuery, model: str, vector: list[float]) -> tuple[list[HistoryCandidate], bool]:
        started = perf_counter()
        needle = self.vector(vector, self._dimensions)
        needle /= np.linalg.norm(needle)
        best: list[tuple[float, sqlite3.Row]] = []
        seen = 0
        with self.repository.connection_scope() as connection:
            clause, values = self._topic_filter(query)
            rows = connection.execute("SELECT p.*,e.vector_blob FROM assistant_topics p JOIN assistant_topic_embeddings e ON e.topic_id=p.id AND e.summary_version=p.summary_version WHERE p.summary_state='ready' AND e.state='ready' AND e.model_key=? AND e.dimensions=? AND " + clause, [model, self._dimensions] + values)
            while block := rows.fetchmany(64):
                for row in block:
                    candidate = self.vector(np.frombuffer(row["vector_blob"], dtype=np.float32).tolist(), self._dimensions)
                    score = float(np.dot(candidate, needle) / np.linalg.norm(candidate))
                    best.append((score, row))
                    seen += 1
                best.sort(key=lambda pair: pair[1]["id"])
                best.sort(key=lambda pair: pair[1]["updated_at"], reverse=True)
                best.sort(key=lambda pair: pair[0], reverse=True)
                del best[20:]
            result = [self._topic_candidate(connection, row, query) for _, row in best]
            logger.debug("历史向量检索 model=%s scanned=%s seconds=%.4f", model, seen, perf_counter() - started)
            return result, seen > 20

    async def search(self, query: HistorySearchQuery, context: ToolExecutionContext | None = None) -> HistorySearchResult:
        token = self._encoding.set(await self._request_encoding(context))
        try:
            return await self._search(query)
        finally:
            self._encoding.reset(token)

    async def _search(self, query: HistorySearchQuery) -> HistorySearchResult:
        if not query.query.strip():
            query = query.model_copy(update={"query": ""})
        routes, truncated = await self.repository._run(self._keyword_routes, query)
        status = RetrievalStatus(mode="keyword_only", embedding="not_used" if not query.query or query.kind == "raw" else "not_configured", error_code=None, error_message=None)
        models = self._llm.models_for_purpose("embedding") if self._llm else ()
        if query.query and query.kind != "raw" and models:
            try:
                values = await self.embed(query.query, models[0])
                route, cut = await self.repository._run(self._semantic_route, query, models[0], values)
                routes.append(route)
                truncated |= cut
                status = RetrievalStatus(mode="hybrid", embedding="ready", error_code=None, error_message=None)
            except (httpx.HTTPError, OpenAIError, RuntimeError, ValueError) as error:
                logger.warning("历史语义检索失败 model=%s error=%s", models[0], type(error).__name__)
                status = RetrievalStatus(mode="keyword_only", embedding="failed", error_code="embedding_failed", error_message=str(error))
        candidates: dict[tuple[str, str], HistoryCandidate] = {}
        scores: dict[tuple[str, str], float] = {}
        for route in routes:
            route_seen = set()
            for rank, item in enumerate(route, 1):
                key = item.kind, item.id
                if key in route_seen:
                    continue
                route_seen.add(key)
                candidates.setdefault(key, item)
                scores[key] = scores.get(key, 0) + 1 / (60 + rank)
        keys = sorted(candidates, key=lambda k: k[1])
        keys.sort(key=lambda k: candidates[k].updated_at, reverse=True)
        keys.sort(key=lambda k: scores[k], reverse=True)
        truncated |= len(keys) > query.limit
        result = HistorySearchResult(items=[candidates[k] for k in keys[:query.limit]], truncated=truncated, retrieval_status=status)
        while result.items and self._tokens(result) > 4096:
            result.items.pop()
            result.truncated = True
        return result

    def _coverage(self, connection: sqlite3.Connection, target: HistoryTarget, summary_version: int | None) -> HistoryCoverage:
        if target.kind == "topic":
            sql = "SELECT f.id,f.process_state FROM assistant_topic_sources s JOIN assistant_history_fragments f ON f.id=s.fragment_id WHERE s.topic_id=?"
        elif target.kind == "episode":
            sql = "SELECT f.id,f.process_state FROM assistant_history_fragments f JOIN assistant_turns t ON t.id=f.turn_id WHERE t.episode_id=?"
        else:
            sql = "SELECT id,process_state FROM assistant_history_fragments WHERE turn_id=?"
        coverage = set()
        if summary_version is not None:
            row = connection.execute("SELECT source_fragment_ids_json FROM assistant_topic_summaries WHERE topic_id=? AND version=?", (target.id, summary_version)).fetchone()
            coverage = set(json.loads(row[0]))
        linked = covered = pending = failed = 0
        for row in connection.execute(sql, (target.id,)):
            linked += 1
            covered += row[0] in coverage
            pending += row[1] in ("pending", "claimed", "deferred")
            failed += row[1] == "failed"
        unorganized = connection.execute("SELECT count(*) FROM assistant_turns t WHERE t.assistant_id=? AND t.phase='ended' AND (t.fragment_state!='ready' OR EXISTS(SELECT 1 FROM assistant_history_fragments f WHERE f.turn_id=t.id AND f.process_state!='processed'))", (self.assistant_id,)).fetchone()[0]
        return HistoryCoverage(linked_fragments=linked, covered_fragments=covered, pending_fragments=pending, failed_fragments=failed, global_unorganized_turns=unorganized, scope=target.kind)

    def _read(self, query: HistoryReadQuery) -> HistoryReadResult:
        target = query.target
        with self.repository.connection_scope() as connection:
            table = {"topic": "topics", "turn": "turns", "episode": "episodes"}[target.kind]
            owner = self.repository._owned(connection, table, target.id, self.assistant_id)
            summary = None
            version = state = None
            if target.kind == "topic":
                state = owner["summary_state"]
                if state == "ready":
                    version = owner["summary_version"]
                    raw = connection.execute("SELECT content_json FROM assistant_topic_summaries WHERE topic_id=? AND version=?", (target.id, version)).fetchone()
                    summary = TopicSummary.model_validate_json(raw[0])
            result = HistoryReadResult(target=target, topic_revision=owner["revision"] if target.kind == "topic" else None, summary=summary, summary_version=version, summary_state=state, corrections=[], records=[], work_refs=[], coverage=self._coverage(connection, target, version), next_cursor=None)
            if self._tokens(result) > query.max_tokens:
                raise HistoryBudgetTooSmall(self._tokens(result))
            cursor = None
            if query.cursor:
                cursor = decode_cursor(query.cursor, TopicCursor if target.kind == "topic" else RawCursor)
                if cursor.target != target:
                    raise HistoryConflict("游标不属于此历史目标")
            if target.kind == "topic":
                if cursor is not None and cursor.topic_revision != owner["revision"]:
                    raise HistoryConflict("话题来源已变化，请重新读取")
                if state == "dirty":
                    corrections = connection.execute("SELECT c.*,t.user_text,t.raw_revision FROM assistant_history_corrections c JOIN assistant_turns t ON t.id=c.turn_id WHERE c.topic_id=? ORDER BY c.created_at DESC,c.id DESC", (target.id,))
                    for row in corrections:
                        start = row["user_text"].index(row["source_quote"])
                        correction = HistoryReadCorrection(id=row["id"], source_ref=HistorySourceRef(turn_id=row["turn_id"], raw_revision=row["raw_revision"], role="user", start_char=start, end_char=start + len(row["source_quote"])), note=row["note"])
                        result.corrections.append(correction)
                        if self._tokens(result) > max(0, query.max_tokens - 512):
                            result.corrections.pop()
                            break
                if cursor is None:
                    # 导航只在首屏占预算；续页仍按原游标推进，不重复挤占原文。
                    turns = connection.execute("SELECT DISTINCT t.id,t.seq,t.raw_revision,length(t.user_text) AS chars,substr(t.user_text,1,80) AS first,substr(t.user_text,-80) AS last FROM assistant_topic_sources s JOIN assistant_history_fragments f ON f.id=s.fragment_id JOIN assistant_turns t ON t.id=f.turn_id WHERE s.topic_id=? AND f.role='user' ORDER BY t.seq DESC LIMIT 2", (target.id,))
                    for turn in turns:
                        size = 80
                        while size:
                            first = turn["first"][:size]
                            last = turn["last"][-size:] if turn["chars"] > 80 else None
                            read_target = HistoryTarget(kind="turn", id=turn["id"])
                            first_ref = HistorySourceRef(turn_id=turn["id"], raw_revision=turn["raw_revision"], role="user", start_char=0, end_char=len(first))
                            last_ref = HistorySourceRef(turn_id=turn["id"], raw_revision=turn["raw_revision"], role="user", start_char=turn["chars"] - len(last), end_char=turn["chars"]) if last else None
                            tail_cursor = encode_cursor(RawCursor(target=read_target, through_seq=turn["seq"], next_seq=turn["seq"], role="user", char_offset=last_ref.start_char, raw_revision=turn["raw_revision"])) if last_ref else None
                            result.raw_hints.append(HistoryRawHint(read_target=read_target, first=first, first_ref=first_ref, last=last, last_ref=last_ref, last_read_cursor=tail_cursor))
                            navigation = json.dumps([hint.model_dump() for hint in result.raw_hints], ensure_ascii=False, separators=(",", ":"))
                            if count_tokens(navigation, self._encoding.get()) <= 768 and self._tokens(result) <= query.max_tokens - 512:
                                break
                            result.raw_hints.pop()
                            size //= 2
                fragments = connection.execute("SELECT f.*,t.seq,t.episode_id,t.accepted_at,t.outcome,t.user_text,t.assistant_text FROM assistant_topic_sources s JOIN assistant_history_fragments f ON f.id=s.fragment_id JOIN assistant_turns t ON t.id=f.turn_id WHERE s.topic_id=? ORDER BY t.seq,CASE f.role WHEN 'user' THEN 0 ELSE 1 END,f.start_char,f.id", (target.id,))
                found_cursor = cursor is None
                row = fragments.fetchone()
                while row is not None:
                    following = fragments.fetchone()
                    start = row["start_char"]
                    if not found_cursor:
                        if row["id"] != cursor.fragment_id:
                            row = following
                            continue
                        if (row["seq"], row["role"]) != (cursor.turn_seq, cursor.role) or not start <= cursor.start_char < row["end_char"]:
                            raise HistoryConflict("话题游标位置失效")
                        start = cursor.start_char
                        found_cursor = True
                    next_position = TopicCursor(target=target, topic_revision=owner["revision"], turn_seq=row["seq"], role=row["role"], start_char=start, fragment_id=row["id"])
                    after = TopicCursor(target=target, topic_revision=owner["revision"], turn_seq=following["seq"], role=following["role"], start_char=following["start_char"], fragment_id=following["id"]) if following is not None else None
                    if not self._append_record(result, row, row["role"], start, row["end_char"], query.max_tokens, next_position, after, row["id"]):
                        break
                    row = following
                else:
                    if not found_cursor:
                        raise HistoryConflict("话题游标来源已不存在")
                    result.next_cursor = None
            else:
                if target.kind == "turn":
                    predicate, params = "t.id=?", [target.id]
                else:
                    predicate, params = "t.episode_id=?", [target.id]
                through = cursor.through_seq if cursor else connection.execute("SELECT max(t.seq) FROM assistant_turns t WHERE " + predicate, params).fetchone()[0]
                if through is not None:
                    if cursor:
                        row = connection.execute("SELECT t.* FROM assistant_turns t WHERE " + predicate + " AND t.seq=?", params + [cursor.next_seq]).fetchone()
                        if row is None or row["raw_revision"] != cursor.raw_revision or cursor.next_seq > through:
                            raise HistoryConflict("原文游标版本或轮次已变化")
                        text = row["user_text"] if cursor.role == "user" else self.project_answer(connection, row)
                        if text is None or cursor.char_offset >= len(text):
                            raise HistoryConflict("原文游标字符位置失效")
                    rows = connection.execute("SELECT t.* FROM assistant_turns t WHERE " + predicate + " AND t.seq<=? AND t.seq>=? ORDER BY t.seq", params + [through, cursor.next_seq if cursor else 0])
                    stopped = False
                    row = rows.fetchone()
                    while row is not None:
                        following = rows.fetchone()
                        row = dict(row) | {"assistant_text": self.project_answer(connection, row)}
                        for role in ("user", "assistant"):
                            text = row["user_text"] if role == "user" else row["assistant_text"]
                            if not text:
                                continue
                            if cursor and row["seq"] == cursor.next_seq and cursor.role == "assistant" and role == "user":
                                continue
                            start = cursor.char_offset if cursor and row["seq"] == cursor.next_seq and role == cursor.role else 0
                            position = RawCursor(target=target, through_seq=through, next_seq=row["seq"], role=role, char_offset=start, raw_revision=row["raw_revision"])
                            if role == "user" and row["assistant_text"]:
                                after = RawCursor(target=target, through_seq=through, next_seq=row["seq"], role="assistant", char_offset=0, raw_revision=row["raw_revision"])
                            elif following is not None:
                                after = RawCursor(target=target, through_seq=through, next_seq=following["seq"], role="user", char_offset=0, raw_revision=following["raw_revision"])
                            else:
                                after = None
                            if not self._append_record(result, row, role, start, len(text), query.max_tokens, position, after):
                                stopped = True
                                break
                        if stopped:
                            break
                        row = following
                    if not stopped:
                        result.next_cursor = None
            # 工作引用占同一输出预算；实际状态仍由既有get/list工具读取。
            for work in self._work_refs(connection, target):
                result.work_refs.append(work)
                if self._tokens(result) > query.max_tokens:
                    result.work_refs.pop()
                    break
            return result

    def _append_record(self, result: HistoryReadResult, row: sqlite3.Row, role: str, start: int, end: int, budget: int,
                       cursor: RawCursor | TopicCursor, following: RawCursor | TopicCursor | None, fragment_id: str | None = None) -> bool:
        text = row["user_text"] if role == "user" else row["assistant_text"]
        turn_id = row["turn_id"] if fragment_id else row["id"]
        def position(offset: int) -> str:
            key = "start_char" if isinstance(cursor, TopicCursor) else "char_offset"
            return encode_cursor(cursor.model_copy(update={key: offset}))
        def record(stop: int) -> HistoryReadRecord:
            # 只有完整片段才附其ID；片段内部页面用精确原文偏移定位。
            return HistoryReadRecord(ref=HistorySourceRef(turn_id=turn_id, raw_revision=row["raw_revision"], role=role, start_char=start, end_char=stop, fragment_id=fragment_id if start == row["start_char"] and stop == row["end_char"] else None) if fragment_id else HistorySourceRef(turn_id=turn_id, raw_revision=row["raw_revision"], role=role, start_char=start, end_char=stop), episode_id=row["episode_id"], turn_seq=row["seq"], accepted_at=row["accepted_at"], outcome=row["outcome"], text=text[start:stop])
        continuation = encode_cursor(following) if following else None
        result.records.append(record(end))
        result.next_cursor = continuation
        if self._tokens(result) <= budget:
            return True
        result.records.pop()
        result.next_cursor = position(start)
        # 为下一页预留游标后再拟合正文，避免返回超限JSON。
        low, high = start, end - 1
        while low < high:
            mid = (low + high + 1) // 2
            result.records.append(record(mid))
            result.next_cursor = position(mid) if mid < end else continuation
            fits = self._tokens(result) <= budget
            result.records.pop()
            if fits:
                low = mid
            else:
                high = mid - 1
        if low == start:
            result.next_cursor = position(start)
            if not result.records:
                if result.summary is not None and self._tokens(result) <= budget:
                    return False
                probe = result.model_copy(deep=True)
                probe.records.append(record(start + 1))
                raise HistoryBudgetTooSmall(self._tokens(probe))
            return False
        result.records.append(record(low))
        result.next_cursor = position(low) if low < end else continuation
        return low == end

    async def read(self, query: HistoryReadQuery, context: ToolExecutionContext | None = None) -> HistoryReadResult:
        token = self._encoding.set(await self._request_encoding(context))
        try:
            return await self.repository._run(self._read, query)
        finally:
            self._encoding.reset(token)

    async def _validate_execution(self, context: ToolExecutionContext) -> None:
        if not context.agentrun_id or not context.tool_call_id or not context.idempotency_key or not context.input_message_id or self._runs is None:
            raise HistoryValidationError("历史变更缺少可信运行、用户输入和稳定操作键")
        run = await self._runs.find_run(context.agentrun_id)
        if run is None or (run.input_message_id, run.agent_id) != (context.input_message_id, context.agent_id) or run.scope != context.scope:
            raise HistoryValidationError("历史变更来源与实际运行不一致")
        messages = await self._runs.load_messages(run.scope, run.run_id)
        message = next((m for m in messages if m.message_id == context.input_message_id), None)
        if message is None or message.role is not MessageRole.USER or message.kind is not RunMessageKind.USER_INPUT:
            raise HistoryValidationError("历史变更必须引用已保存用户输入")
        turn = await self.repository.find_turn(self.assistant_id, run_id=run.run_id)
        if turn is None or (turn.user_message_id, turn.user_text) != (message.message_id, message.content):
            raise HistoryValidationError("历史变更没有匹配的前台原文")

    async def _operation(self, operation: str, arguments: HistoryFocusInput | CorrectionCommand, context: ToolExecutionContext):
        # 回执先于当前运行/目标版本校验；旧键重放不能被后续变化阻断。
        digest = hashlib.sha256(json.dumps(arguments.model_dump(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        old = await self.repository.get_operation(context.idempotency_key or "")
        if old is not None:
            if (old.assistant_id, old.run_id, old.call_id, old.operation, old.arguments_hash) != (self.assistant_id, context.agentrun_id, context.tool_call_id, operation, digest):
                raise HistoryConflict("同一历史操作键参数或来源不一致")
            return old
        await self._validate_execution(context)
        now = self._clock().astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        values = dict(run_id=context.agentrun_id, call_id=context.tool_call_id, operation_key=context.idempotency_key, arguments_hash=digest, now=now)
        try:
            if operation == "focus":
                return await self.repository.focus(self.assistant_id, arguments.topic_id, **values)
            return await self.repository.apply_correction(self.assistant_id, arguments, **values)
        except (HistoryNotFound, HistoryConflict, HistoryValidationError) as error:
            code = "not_found" if isinstance(error, HistoryNotFound) else "version_conflict" if isinstance(error, HistoryConflict) else "invalid_arguments"
            return await self.repository.record_operation_error(self.assistant_id, operation=operation, code=code, message=str(error), **values)

    async def focus(self, arguments: HistoryFocusInput, context: ToolExecutionContext) -> dict:
        operation = await self._operation("focus", arguments, context)
        result = {"receipt": operation.receipt.model_dump()}
        if operation.receipt.kind == "error":
            return result
        result["topic"] = None
        if operation.receipt.topic_id:
            result["topic"] = await self.repository._run(self._focus_topic, operation.receipt.topic_id)
        return result

    def _focus_topic(self, topic_id: str) -> dict:
        """状态与概要在同一快照读取，避免更正竞争时把旧正文标成有效。"""
        with self.repository.connection_scope() as connection:
            topic = self.repository._owned(connection, "topics", topic_id, self.assistant_id)
            summary = None
            if topic["summary_state"] == "ready":
                row = connection.execute("SELECT content_json FROM assistant_topic_summaries WHERE topic_id=? AND version=?", (topic_id, topic["summary_version"])).fetchone()
                summary = TopicSummary.model_validate_json(row[0])
            return {"id": topic_id, "title": topic["title"], "scope_text": topic["scope_text"],
                "summary": summary.model_dump() if summary else None, "summary_version": topic["summary_version"] if summary else None,
                "summary_state": topic["summary_state"], "read_target": {"kind": "topic", "id": topic_id}}

    async def correct(self, command: CorrectionCommand, context: ToolExecutionContext) -> dict:
        operation = await self._operation("correct", command, context)
        return {"receipt": operation.receipt.model_dump()}
