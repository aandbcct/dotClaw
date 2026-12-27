"""有界历史整理：数据库保留批次事实，既有Runtime持有唯一模型驱动。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from dataclasses import replace
import json
import logging
import sqlite3
from time import perf_counter
from uuid import uuid4

from pydantic import ValidationError

from ...operations.usage_context import UsageScope, usage_scope
from ...personal_tasks.repository import PersonalTaskStorageError
from ...runtime.application.dto import ConversationMessage, InputSnapshot, RunRequest, run_request_from_dict
from ...runtime.application.ports import RunRepository
from ...runtime.application.run_coordinator import RunCoordinator
from ...runtime.domain.facts import MessageRole, RunOrigin, RunOriginKind
from ...runtime.domain.scope import ExecutionBinding, RunProfile, RunScope, RunScopeKind
from ...runtime.domain.state import Created, RunOutcome
from .fragments import count_tokens
from .models import (
    BatchEpisode, BatchSource, BatchTopic, CorrectionNote, FrozenBatchInput,
    HistoryBatch, HistorySearchQuery, HistorySourceRef, HistoryTarget,
    HistoryWorkRef, RebuildInput, TopicRebuild, TopicSummary, parse_batch_output,
)
from .prompts import PROMPT_VERSION, organizer_prompt
from .repository import HistoryConflict, HistoryNotFound, HistoryValidationError, SqliteAssistantHistoryRepository
from .service import AssistantHistoryService


logger = logging.getLogger(__name__)


def _stamp(value: datetime | str) -> str:
    # 运行结束时间可能带 UTC 偏移，历史记录统一保存为 Z 格式。
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


class AssistantHistoryOrganizer:
    """单助理择批、准备、结果补交、显式重试及dirty话题滚动重建。"""

    def __init__(self, repository: SqliteAssistantHistoryRepository, service: AssistantHistoryService, *,
                 coordinator: RunCoordinator, run_repository: RunRepository, agent_id: str,
                 preferred_model: str, model_settings: Callable[[str], tuple[str, int]],
                 assistant_id: str = "personal", clock: Callable[[], datetime] | None = None,
                 admission_lock: asyncio.Lock | None = None) -> None:
        self._repository = repository
        self._history = service
        self._coordinator = coordinator
        self._runs = run_repository
        self._agent_id = agent_id
        self._preferred_model = preferred_model
        self._model_settings = model_settings
        self._assistant_id = assistant_id
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = asyncio.Lock()
        self._admission_lock = admission_lock or asyncio.Lock()
        self._accepting = True

    @property
    def scope(self) -> RunScope:
        return RunScope(RunScopeKind.ASSISTANT, self._assistant_id, "history-organizer")

    @property
    def foreground_scope(self) -> RunScope:
        return RunScope(RunScopeKind.ASSISTANT, self._assistant_id, "foreground")

    def stop_accepting(self) -> None:
        """关闭屏障首先停止择批，已登记驱动继续由Runtime收尾。"""
        self._accepting = False

    def _source(self, connection: sqlite3.Connection, fragment_id: str) -> BatchSource:
        row = connection.execute("SELECT f.*,t.seq,t.assistant_id,t.episode_id,t.outcome,t.user_text,t.assistant_text FROM assistant_history_fragments f JOIN assistant_turns t ON t.id=f.turn_id WHERE f.id=? AND t.assistant_id=? AND t.phase='ended' AND t.fragment_state='ready'", (fragment_id, self._assistant_id)).fetchone()
        if row is None:
            raise HistoryConflict("冻结片段尚未就绪或不存在")
        text = row["user_text"] if row["role"] == "user" else row["assistant_text"]
        notes = []
        if row["role"] == "user":
            for correction in connection.execute("SELECT * FROM assistant_history_corrections WHERE turn_id=? ORDER BY created_at,id", (row["turn_id"],)):
                start = text.index(correction["source_quote"])
                end = start + len(correction["source_quote"])
                if row["start_char"] < end and row["end_char"] > start:
                    notes.append(CorrectionNote(correction_id=correction["id"], topic_id=correction["topic_id"], source_quote=correction["source_quote"], note=correction["note"]))
        ref = HistorySourceRef(turn_id=row["turn_id"], raw_revision=row["raw_revision"], role=row["role"], start_char=row["start_char"], end_char=row["end_char"], fragment_id=fragment_id)
        return BatchSource(id=fragment_id, ref=ref, content=text[row["start_char"]:row["end_char"]], turn_seq=row["seq"], episode_id=row["episode_id"], turn_outcome=row["outcome"], correction_notes=notes)

    @staticmethod
    def _source_cost(source: BatchSource, encoding: str) -> int:
        notes = json.dumps([n.model_dump() for n in source.correction_notes], ensure_ascii=False, separators=(",", ":")) if source.correction_notes else ""
        return count_tokens(source.content, encoding) + count_tokens(notes, encoding)

    def _pack(self, sources: list[BatchSource], budget: int, encoding: str, *, prefix: bool = False) -> list[BatchSource]:
        result = []
        used = 0
        for source in sources:
            cost = self._source_cost(source, encoding)
            if used + cost > budget:
                if prefix:
                    break
                continue
            result.append(source)
            used += cost
        return result

    def _seed(self, encoding: str, now: datetime) -> tuple[list[BatchSource], list[BatchSource], int, TopicRebuild | None]:
        """只读选择确定来源，不以最大轮次水位跳过未处理片段。"""
        with self._repository.connection_scope() as connection:
            cutoff = connection.execute("SELECT COALESCE(MAX(seq),0) FROM assistant_turns WHERE assistant_id=?", (self._assistant_id,)).fetchone()[0]
            row = connection.execute("SELECT r.* FROM assistant_topic_rebuilds r JOIN assistant_topics t ON t.id=r.topic_id WHERE t.assistant_id=? AND r.state='pending' AND r.pending_turn_id IS NULL ORDER BY t.updated_at,t.id LIMIT 1", (self._assistant_id,)).fetchone()
            if row is not None:
                rebuild = TopicRebuild(topic_id=row["topic_id"], target_revision=row["target_revision"], source_ids=json.loads(row["source_ids_json"]), cursor=row["cursor"], pending_turn_id=row["pending_turn_id"], draft_summary=TopicSummary.model_validate_json(row["draft_summary_json"]) if row["draft_summary_json"] else None, applied_batch_ids=json.loads(row["applied_batch_ids_json"]), state=row["state"], last_error=row["last_error"])
                sources = [self._source(connection, id) for id in rebuild.source_ids[rebuild.cursor:rebuild.cursor + 64]]
                packed = self._pack(sources, 4096, encoding, prefix=True)
                # 最小来源仍超限时保留一个，持久记录失败，不能每tick重复缩小。
                return packed or sources[:1], [], cutoff, rebuild
            pending = connection.execute("SELECT COALESCE(SUM(f.tokens),0) FROM assistant_history_fragments f JOIN assistant_turns t ON t.id=f.turn_id WHERE t.assistant_id=? AND f.process_state='pending'", (self._assistant_id,)).fetchone()[0]
            finished = connection.execute("SELECT finished_at FROM assistant_turns WHERE assistant_id=? AND phase='ended' ORDER BY seq DESC LIMIT 1", (self._assistant_id,)).fetchone()
            if not pending or finished is None:
                return [], [], cutoff, None
            idle = (now - datetime.fromisoformat(finished[0].replace("Z", "+00:00"))).total_seconds()
            if pending < 4096 and idle < 60:
                return [], [], cutoff, None
            ids = [r[0] for r in connection.execute("SELECT f.id FROM assistant_history_fragments f JOIN assistant_turns t ON t.id=f.turn_id WHERE t.assistant_id=? AND t.phase='ended' AND t.fragment_state='ready' AND f.process_state='pending' ORDER BY t.seq,f.order_in_turn LIMIT 64", (self._assistant_id,))]
            sources = [self._source(connection, id) for id in ids]
            sources = self._pack(sources, 4096, encoding, prefix=True) or sources[:1]
            if not sources:
                return [], [], cutoff, None
            turns = [r[0] for r in connection.execute("SELECT id FROM assistant_turns WHERE assistant_id=? AND phase='ended' AND seq<? ORDER BY seq DESC LIMIT 2", (self._assistant_id, sources[0].turn_seq))]
            overlap = []
            for turn_id in turns:
                # 只读取每个前序轮次尾部候选，不为1024 token衔接重读超长轮全文。
                overlap.extend(self._source(connection, r[0]) for r in connection.execute("SELECT id FROM assistant_history_fragments WHERE turn_id=? ORDER BY order_in_turn DESC LIMIT 4", (turn_id,)))
            overlap = self._pack(overlap, 1024, encoding)
            overlap.sort(key=lambda s: (s.turn_seq, 0 if s.ref.role == "user" else 1, s.ref.start_char))
            return sources, overlap, cutoff, None

    def _work_refs(self, sources: list[BatchSource]) -> list[HistoryWorkRef]:
        refs = {}
        with self._repository.connection_scope() as connection:
            for turn_id in dict.fromkeys(s.ref.turn_id for s in sources):
                for ref in self._history._work_refs(connection, HistoryTarget(kind="turn", id=turn_id)):
                    refs[(ref.kind, ref.entity_id)] = ref
        return list(refs.values())[:20]

    @staticmethod
    def probes(sources: list[BatchSource]) -> list[str]:
        """最多四个确定性首尾探针，先取不同轮次用户片段，再补回答。"""
        probes = []
        turns = set()
        for role in ("user", "assistant"):
            for source in sources:
                if source.ref.role != role or source.ref.turn_id in turns:
                    continue
                turns.add(source.ref.turn_id)
                content = source.content
                probe = content if len(content) <= 320 else content[:160] + content[-160:]
                if probe.strip():
                    probes.append(probe)
                if len(probes) == 4:
                    return probes
        return probes

    async def _retrieve(self, sources: list[BatchSource], overlap: list[BatchSource], cutoff: int, encoding: str) -> tuple[list[str], list[BatchSource]]:
        refs = await self._repository._run(self._work_refs, sources)
        probes = self.probes(sources)
        queries = [HistorySearchQuery(query=text) for text in probes[:2 if refs else 4]]
        queries.extend(HistorySearchQuery(query="", work_ref=ref) for ref in refs[:4 - len(queries)])
        topic_ids = []
        fragment_ids = []
        for query in queries:
            result = await self._history.search(query)
            for candidate in result.items:
                if candidate.kind == "topic":
                    topic_ids.append(candidate.id)
                else:
                    fragment_ids.extend(ref.fragment_id for ref in candidate.source_refs if ref.fragment_id is not None)
        excluded = {s.id for s in sources + overlap}
        def collect():
            backfill = []
            with self._repository.connection_scope() as connection:
                for rank, id in enumerate(dict.fromkeys(fragment_ids)):
                    if id in excluded:
                        continue
                    source = self._source(connection, id)
                    if source.turn_seq > cutoff:
                        continue
                    assigned = connection.execute("SELECT 1 FROM assistant_topic_sources WHERE fragment_id=? LIMIT 1", (id,)).fetchone() is not None
                    backfill.append((assigned, rank, source))
                backfill.sort(key=lambda value: (value[0], value[1]))
                packed = self._pack([item[2] for item in backfill], 1024, encoding)
                # 精确关联补充候选；不因检索相似直接修改归属。
                for source in sources + overlap + packed:
                    topic_ids.extend(r[0] for r in connection.execute("SELECT topic_id FROM assistant_topic_sources WHERE fragment_id=? ORDER BY topic_id", (source.id,)))
            return list(dict.fromkeys(topic_ids)), packed
        return await self._repository._run(collect)

    @staticmethod
    def _user_confirmed_view(connection: sqlite3.Connection, summary: TopicSummary) -> TopicSummary:
        """新批次只接收直接用户来源的已确认项，不改写旧概要。"""
        confirmed = []
        for item in summary.confirmed:
            roles = [connection.execute("SELECT role FROM assistant_history_fragments WHERE id=?", (id,)).fetchone() for id in item.source_ids]
            if all(row is not None and row[0] == "user" for row in roles):
                confirmed.append(item)
        return summary.model_copy(update={"confirmed": confirmed})

    def _input(self, sources: list[BatchSource], overlap: list[BatchSource], backfill: list[BatchSource], topic_ids: list[str],
               cutoff: int, model: str, encoding: str, rebuild: TopicRebuild | None) -> FrozenBatchInput:
        with self._repository.connection_scope() as connection:
            topics = []
            topic_tokens = 0
            for id in topic_ids:
                if len(topics) == 6:
                    break
                row = self._repository._owned(connection, "topics", id, self._assistant_id)
                summary = None
                if row["summary_state"] == "ready":
                    value = connection.execute("SELECT content_json FROM assistant_topic_summaries WHERE topic_id=? AND version=?", (id, row["summary_version"])).fetchone()
                    summary = self._user_confirmed_view(connection, TopicSummary.model_validate_json(value[0]))
                topic = BatchTopic(id=id, revision=row["revision"], summary_version=row["summary_version"] if summary else None, summary_state=row["summary_state"], title=row["title"], scope_text=row["scope_text"], summary=summary)
                cost = count_tokens(topic.model_dump_json(), encoding)
                if topic_tokens + cost > 4096:
                    continue
                topics.append(topic)
                topic_tokens += cost
            episodes = []
            if rebuild is None:
                for id in dict.fromkeys(s.episode_id for s in sources):
                    row = self._repository._owned(connection, "episodes", id, self._assistant_id)
                    episodes.append(BatchEpisode(id=id, revision=row["revision"], title=row["title"]))
            refs = {(ref.kind, ref.entity_id): ref for ref in self._work_refs(sources + overlap + backfill)}
            for topic in topics:
                if topic.summary:
                    for ref in topic.summary.related_work:
                        refs[(ref.kind, ref.entity_id)] = ref
            if rebuild and rebuild.draft_summary:
                for ref in rebuild.draft_summary.related_work:
                    refs[(ref.kind, ref.entity_id)] = ref
            page = RebuildInput(topic_id=rebuild.topic_id, target_revision=rebuild.target_revision, cursor=rebuild.cursor, next_cursor=rebuild.cursor + len(sources), total_sources=len(rebuild.source_ids), prior_draft=self._user_confirmed_view(connection, rebuild.draft_summary) if rebuild.draft_summary else None) if rebuild else None
            return FrozenBatchInput(kind="rebuild" if rebuild else "incremental", sources=sources, overlap_sources=overlap, backfill_sources=backfill,
                topics=topics, work_refs=list(refs.values()), episodes=episodes, cutoff_seq=cutoff, model_id=model, tokenizer_encoding=encoding, prompt_version=PROMPT_VERSION, rebuild=page)

    @staticmethod
    def _model_input(frozen: FrozenBatchInput) -> str:
        """旧状态与只读资料在前，本批待整合原文最后呈现。"""
        data = frozen.model_dump()
        sources = data.pop("sources")
        data["sources"] = sources
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    def _request(self, batch_id: str, run_id: str, frozen: FrozenBatchInput, now: datetime) -> RunRequest:
        return RunRequest(scope=self.scope, lease_id=str(uuid4()), agent_id=self._agent_id,
            user_message=ConversationMessage(str(uuid4()), MessageRole.USER, self._model_input(frozen), _stamp(now)),
            input_snapshot=InputSnapshot((), 0), profile=RunProfile(("identity", "conversation", "run_messages"), organizer_prompt(frozen), 1, False),
            projection_session_id=None, execution_binding=ExecutionBinding(None, None, (), (), False),
            run_id=run_id, model_id=frozen.model_id, origin=RunOrigin(RunOriginKind.ASSISTANT_HISTORY, batch_id))

    def _input_budget(self, frozen: FrozenBatchInput, encoding: str, window: int, *, request: RunRequest | None = None) -> tuple[bool, int]:
        tokens = count_tokens(request.profile.system_instructions, encoding) + count_tokens(request.user_message.content, encoding) if request is not None else count_tokens(organizer_prompt(frozen), encoding) + count_tokens(self._model_input(frozen), encoding)
        valid = tokens <= min(12000, window)
        valid &= sum(self._source_cost(s, encoding) for s in frozen.sources) <= 4096
        valid &= sum(self._source_cost(s, encoding) for s in frozen.overlap_sources) <= 1024
        valid &= sum(self._source_cost(s, encoding) for s in frozen.backfill_sources) <= 1024
        valid &= sum(count_tokens(t.model_dump_json(), encoding) for t in frozen.topics) <= 4096
        return valid, tokens

    async def _freeze(self, now: datetime) -> tuple[HistoryBatch | None, str | None]:
        state = await self._repository.get_state(self._assistant_id)
        model = state.model_id or self._preferred_model
        try:
            encoding, window = self._model_settings(model)
        except KeyError as error:
            raise HistoryValidationError(f"历史整理模型配置不存在：{model}") from error
        sources, overlap, cutoff, rebuild = await self._repository._run(self._seed, encoding, now)
        if not sources:
            return None, None
        selected_sources = list(sources)
        batch_id, run_id = str(uuid4()), str(uuid4())
        # 冻结前的检索属于本批次，此时运行尚未创建。
        with usage_scope(UsageScope("assistant", "assistant_history", business_ref=batch_id)):
            topic_ids, backfill = ([rebuild.topic_id], []) if rebuild else await self._retrieve(sources, overlap, cutoff, encoding)
        error = None
        while True:
            frozen = await self._repository._run(self._input, sources, overlap, backfill, topic_ids, cutoff, model, encoding, rebuild)
            fits, tokens = self._input_budget(frozen, encoding, window)
            if fits:
                break
            if topic_ids and rebuild is None:
                topic_ids.pop()
            elif backfill:
                backfill.pop()
            elif overlap:
                overlap.pop()
            elif len(sources) > 1:
                sources.pop()
            else:
                error = f"最小整理输入需要{tokens} token，可用上限{min(12000, window)}；不能丢弃来源或更正说明"
                break
        if error and count_tokens(organizer_prompt(frozen), encoding) >= min(12000, window):
            # 仅系统说明已超窗口时，本次选中的所有来源都无法执行；合并记录一次配置失败。
            sources = selected_sources
            frozen = await self._repository._run(self._input, sources, overlap, backfill, topic_ids, cutoff, model, encoding, rebuild)
        request = self._request(batch_id, run_id, frozen, now)
        encoded = json.dumps(request.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        run_request_from_dict(json.loads(encoded))
        return HistoryBatch(id=batch_id, assistant_id=self._assistant_id, kind=frozen.kind, run_id=run_id, frozen_input=frozen, frozen_request_json=encoded, created_at=_stamp(now)), error

    async def _foreground_busy(self) -> bool:
        turns = await self._repository.list_turns(self._assistant_id, phases=("preparing", "active"), limit=1)
        return bool(turns or await self._runs.list_active_runs(self.foreground_scope))

    async def _raw_pending(self) -> None:
        """启动/tick只补pending索引，已知failed由用户显式重试。"""
        def pending():
            with self._repository.connection_scope() as connection:
                return [row[0] for row in connection.execute("SELECT id FROM assistant_turns WHERE assistant_id=? AND phase='ended' AND fragment_state='pending' ORDER BY seq LIMIT 20", (self._assistant_id,))]
        for id in await self._repository._run(pending):
            try:
                await self._repository.index_turn(self._assistant_id, id)
            except (OSError, RuntimeError, ValueError, sqlite3.Error, PersonalTaskStorageError):
                logger.exception("历史原文索引失败 turn_id=%s", id)

    async def _settle_orphan_scope(self) -> bool:
        """更正作废批次后仍等待旧驱动，不能仅凭SQL释放占用就并行调用模型。"""
        def recent():
            with self._repository.connection_scope() as connection:
                row = connection.execute("SELECT run_id FROM assistant_history_batches WHERE assistant_id=? ORDER BY created_at DESC,id DESC LIMIT 1", (self._assistant_id,)).fetchone()
                return row[0] if row else None
        latest = await self._repository._run(recent)
        if latest and self._coordinator.is_run_driving(latest):
            return False
        for run in await self._runs.list_active_runs(self.scope):
            if self._coordinator.is_run_driving(run.run_id):
                return False
            if await self._runs.has_pending_success_commit(run.scope, run.run_id):
                await self._coordinator.recover_success_commit(run.run_id)
                run = await self._runs.find_run(run.run_id)
            if run is not None and isinstance(run.state.mode, Created):
                batch = await self._repository.get_batch(self._assistant_id, run.origin.reference_id)
                # prepare部分落盘失败必须保留原Created，以同ID显式补准备。
                if batch is None or (batch.state in ("failed", "obsolete") and batch.failure_stage == "prepare"):
                    return False
                if batch.state == "obsolete":
                    messages = await self._runs.load_messages(run.scope, run.run_id)
                    if not any(message.message_id == run.input_message_id for message in messages):
                        return False
            if run is not None and not run.state.is_ended():
                await self._coordinator.abandon_run(run.run_id)
            if await self._runs.list_active_runs(self.scope):
                return False
        return True

    async def _advance(self, batch: HistoryBatch, *, allow_start: bool, now: datetime) -> HistoryBatch:
        """只读取/补交已有事实；Created首次驱动由现有协调器登记。"""
        run = await self._runs.find_run(batch.run_id)
        if run and (run.scope != self.scope or run.origin != RunOrigin(RunOriginKind.ASSISTANT_HISTORY, batch.id)):
            raise HistoryConflict("整理批次与实际运行来源不一致")
        if run and self._coordinator.is_run_driving(run.run_id):
            return batch
        if run and await self._runs.has_pending_success_commit(run.scope, run.run_id):
            await self._coordinator.recover_success_commit(run.run_id)
            run = await self._runs.find_run(batch.run_id)
        if run is None or isinstance(run.state.mode, Created):
            if not allow_start or not self._accepting:
                return batch
            # Created也重新prepare以补齐可能缺失的初始消息/检查点，指纹由Runtime核对。
            try:
                request = run_request_from_dict(json.loads(batch.frozen_request_json))
                await self._coordinator.prepare_run(request)
            except (OSError, RuntimeError, ValueError, sqlite3.Error, PersonalTaskStorageError) as error:
                return await self._repository.fail_batch(self._assistant_id, batch.id, stage="prepare", code="prepare_failed", message=str(error), now=_stamp(now))
            # 模型开始前再次核对前台占用，准备本身不消耗一次模型调用。
            async with self._admission_lock:
                if await self._foreground_busy() or not self._accepting:
                    return batch
                batch = await self._repository.mark_batch_running(self._assistant_id, batch.id, now=_stamp(now))
                if batch.state == "running":
                    self._coordinator.schedule_prepared(batch.run_id)
            return batch
        if not run.state.is_ended():
            await self._coordinator.abandon_run(run.run_id)
            run = await self._runs.find_run(run.run_id)
            if run is None or not run.state.is_ended() or await self._runs.list_active_runs(self.scope):
                return batch
            return await self._repository.fail_batch(self._assistant_id, batch.id, stage="model", code="interrupted",
                message=f"未取得模型整理结果，原文已保留。可重试整理，若持续失败请查看运行日志（{run.run_id}）。",
                now=_stamp(run.ended_at or now))
        result = await self._coordinator.get_run_result(run.run_id)
        if result is None or not result.state.is_ended():
            # 运行还有持久提交/取消收尾占用时，不把摘要终态当作已完整落盘。
            return batch
        if result.state.mode.outcome is not RunOutcome.COMPLETED or result.final_message is None:
            return await self._repository.fail_batch(self._assistant_id, batch.id, stage="model", code="model_failed", message=result.error.message if result.error else "整理运行未产生成功最终输出", now=_stamp(run.ended_at or now))
        try:
            proposal = parse_batch_output(result.final_message.content, batch.frozen_input)
        except ValueError as error:
            return await self._repository.fail_batch(self._assistant_id, batch.id, stage="validation", code="invalid_output", message=str(error), now=_stamp(now))
        try:
            commit_started = perf_counter()
            return await self._repository.commit_batch(self._assistant_id, batch.id, proposal, now=_stamp(now))
        except (HistoryValidationError, ValidationError) as error:
            return await self._repository.fail_batch(self._assistant_id, batch.id, stage="validation", code="invalid_output", message=str(error), now=_stamp(now))
        except (OSError, sqlite3.Error, PersonalTaskStorageError) as error:
            # 已成功的模型输出仍在Runtime，补提交绝不能换attempt或再次调用模型。
            return await self._repository.fail_batch(self._assistant_id, batch.id, stage="commit", code="commit_failed", message=str(error), result=proposal, now=_stamp(now))
        finally:
            logger.info("history_batch_commit batch_id=%s run_id=%s seconds=%.4f", batch.id, batch.run_id, perf_counter() - commit_started)

    async def _advance_existing(self, now: datetime) -> bool:
        batches = await self._repository.list_batches(self._assistant_id, states=("prepared", "running"), limit=1)
        if not batches:
            return False
        await self._advance(batches[0], allow_start=not await self._foreground_busy(), now=now)
        return True

    async def tick(self, now: datetime | None = None) -> dict:
        """轻量推进；模型由Runtime驱动，查询候选与向量网络不占协调锁。"""
        now = now or self._clock()
        if not self._accepting:
            return await self.status()
        await self._raw_pending()
        async with self._lock:
            existed = await self._advance_existing(now)
            can_select = not existed and not await self._foreground_busy() and await self._settle_orphan_scope()
        if can_select:
            # 搜索可能调用embedding，冻结输入在锁外完成，再以数据库版本领取。
            try:
                batch, error = await self._freeze(now)
            except HistoryConflict:
                batch, error = None, None
            if batch is not None:
                async with self._lock:
                    active = await self._repository.list_batches(self._assistant_id, states=("prepared", "running"), limit=1)
                    if self._accepting and not active and not await self._foreground_busy() and await self._settle_orphan_scope():
                        try:
                            batch = await self._repository.claim_batch(batch)
                        except HistoryConflict:
                            batch = None
                        if batch is not None:
                            if error:
                                await self._repository.fail_batch(self._assistant_id, batch.id, stage="validation", code="input_budget_exceeded", message=error, now=_stamp(now))
                            else:
                                await self._advance(batch, allow_start=True, now=now)
        await self._history.index_pending()
        return await self.status()

    async def recover(self) -> dict:
        """启动先修原文与已有运行/提交，再接续pending向量；不新建模型尝试。"""
        await self._raw_pending()
        async with self._lock:
            await self._advance_existing(self._clock())
            active = await self._repository.list_batches(self._assistant_id, states=("prepared", "running"), limit=1)
            if not active:
                await self._settle_orphan_scope()
        await self._history.index_pending()
        return await self.status()

    async def retry(self, batch_id: str) -> dict:
        """显式重试按故障阶段保留或新建尝试，不能与旧驱动并行。"""
        now = self._clock()
        async with self._lock:
            batch = await self._repository.get_batch(self._assistant_id, batch_id)
            if batch is None:
                raise HistoryNotFound(batch_id)
            if batch.state == "obsolete":
                run = await self._runs.find_run(batch.run_id)
                if run is not None and isinstance(run.state.mode, Created):
                    if not self._accepting or self._coordinator.is_run_driving(run.run_id):
                        raise HistoryConflict("旧整理驱动或宿主关闭屏障尚未收口")
                    # 只显式补齐Created的原消息/检查点后放弃，不登记过期模型。
                    await self._coordinator.prepare_run(run_request_from_dict(json.loads(batch.frozen_request_json)))
                    await self._coordinator.abandon_run(run.run_id)
                return await self.get_status(batch_id)
            if batch.state != "failed":
                return await self.get_status(batch_id)
            if not self._accepting:
                raise HistoryConflict("宿主正在关闭，不能重试整理")
            if self._coordinator.is_run_driving(batch.run_id):
                raise HistoryConflict("旧整理驱动尚未收口")
            run = await self._runs.find_run(batch.run_id)
            if run and await self._runs.has_pending_success_commit(run.scope, run.run_id):
                await self._coordinator.recover_success_commit(run.run_id)
                run = await self._runs.find_run(batch.run_id)
            if run and not run.state.is_ended() and not isinstance(run.state.mode, Created):
                await self._coordinator.abandon_run(run.run_id)
                run = await self._runs.find_run(batch.run_id)
                if run is not None and not run.state.is_ended():
                    raise HistoryConflict("旧整理运行仍未收口")
            active = await self._repository.list_batches(self._assistant_id, states=("prepared", "running"), limit=1)
            if active:
                raise HistoryConflict("已有其他整理批次")
            values = {}
            failure_stage = batch.failure_stage
            if batch.failure_stage in ("model", "validation"):
                frozen_request = run_request_from_dict(json.loads(batch.frozen_request_json))
                # 旧批次把资料也标成了系统指令。新尝试保留冻结的提示词和正文，只修正输入角色。
                request = replace(frozen_request, run_id=str(uuid4()), lease_id=str(uuid4()),
                    user_message=replace(frozen_request.user_message, role=MessageRole.USER,
                                         message_id=str(uuid4()), created_at=_stamp(now)))
                values = {"new_run_id": request.run_id, "frozen_request_json": json.dumps(request.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))}
            batch = await self._repository.retry_batch(self._assistant_id, batch.id, now=_stamp(now), previous_run_stopped=True, **values)
            if batch.state == "prepared":
                try:
                    if failure_stage == "commit":
                        fits = True
                    else:
                        encoding, window = self._model_settings(batch.frozen_input.model_id)
                        fits, _ = self._input_budget(batch.frozen_input, encoding, window, request=run_request_from_dict(json.loads(batch.frozen_request_json)))
                except (KeyError, ValueError) as error:
                    await self._repository.fail_batch(self._assistant_id, batch.id, stage="prepare", code="model_configuration_error", message=str(error), now=_stamp(now))
                    return await self.get_status(batch_id)
                if not fits:
                    await self._repository.fail_batch(self._assistant_id, batch.id, stage="validation", code="input_budget_exceeded", message="冻结输入仍超过当前模型预算，不能启动模型", now=_stamp(now))
                else:
                    await self._advance(batch, allow_start=not await self._foreground_busy(), now=now)
        return await self.get_status(batch_id)

    async def status(self) -> dict:
        def read():
            with self._repository.connection_scope() as connection:
                pending = connection.execute("SELECT count(*) FROM assistant_history_fragments f JOIN assistant_turns t ON t.id=f.turn_id WHERE t.assistant_id=? AND f.process_state IN ('pending','claimed')", (self._assistant_id,)).fetchone()[0]
                failed = connection.execute("SELECT count(*) FROM assistant_history_batches WHERE assistant_id=? AND state='failed'", (self._assistant_id,)).fetchone()[0]
                active = connection.execute("SELECT id FROM assistant_history_batches WHERE assistant_id=? AND state IN ('prepared','running')", (self._assistant_id,)).fetchone()
                failed_index = connection.execute("SELECT id FROM assistant_turns WHERE assistant_id=? AND fragment_state='failed' ORDER BY seq LIMIT 20", (self._assistant_id,)).fetchall()
                failed_count = connection.execute("SELECT count(*) FROM assistant_turns WHERE assistant_id=? AND fragment_state='failed'", (self._assistant_id,)).fetchone()[0]
                return {"pending": pending, "failed": failed, "running_batch_id": active[0] if active else None, "index_failed_turn_ids": [r[0] for r in failed_index], "index_failed_count": failed_count}
        status = await self._repository._run(read)
        status.update(blocked_batch_id=None, blocked_reason=None)
        for run in await self._runs.list_active_runs(self.scope):
            if isinstance(run.state.mode, Created) and run.origin.reference_id:
                batch = await self._repository.get_batch(self._assistant_id, run.origin.reference_id)
                partial = batch is not None and batch.failure_stage == "prepare"
                if batch and batch.state == "obsolete" and not partial:
                    messages = await self._runs.load_messages(run.scope, run.run_id)
                    partial = not any(message.message_id == run.input_message_id for message in messages)
                if batch and batch.state in ("failed", "obsolete") and partial:
                    reason = "prepare部分持久化失败，需使用该批次retry补齐原运行" if batch.state == "failed" else "过期整理的prepare未完整落盘，需retry仅补准备并收口原运行"
                    status.update(blocked_batch_id=batch.id, blocked_reason=reason)
                    break
        return status

    async def get_status(self, batch_id: str) -> dict:
        """只投影状态、尝试、用量及错误，不向Web泄露完整冻结模型输入。"""
        batch = await self._repository.get_batch(self._assistant_id, batch_id)
        if batch is None:
            raise HistoryNotFound(batch_id)
        run = await self._runs.find_run(batch.run_id)
        usage = None
        if run is not None:
            stats = run.statistics
            usage = {"duration_ms": stats.duration_ms, "llm_call_count": stats.llm_call_count,
                     "tokens_in": stats.tokens_in or None, "tokens_out": stats.tokens_out or None}
        return {"id": batch.id, "kind": batch.kind, "state": batch.state, "attempt": batch.attempt, "run_id": batch.run_id,
            "attempt_started_at": batch.attempt_started_at, "attempts": [a.model_dump() for a in batch.attempts],
            "failure_stage": batch.failure_stage, "error_code": batch.error_code, "error_message": batch.error_message,
            "created_at": batch.created_at, "finished_at": batch.finished_at, "usage": usage}

    async def retry_turn_index(self, turn_id: str) -> dict:
        turn = await self._repository.index_turn(self._assistant_id, turn_id, retry_failed=True)
        return {"id": turn.id, "fragment_state": turn.fragment_state, "fragment_error": turn.fragment_error}

    async def retry_topic_index(self, topic_id: str) -> dict:
        changed = await self._repository.retry_embedding(self._assistant_id, topic_id, now=_stamp(self._clock()))
        return {"topic_id": topic_id, "pending": changed}

    async def shutdown(self) -> None:
        """宿主先停止择批并关闭Runtime，再只收敛已登记批次的持久结果。"""
        self.stop_accepting()
        async with self._lock:
            batches = await self._repository.list_batches(self._assistant_id, states=("prepared", "running"), limit=1)
            for batch in batches:
                await self._advance(batch, allow_start=False, now=self._clock())
