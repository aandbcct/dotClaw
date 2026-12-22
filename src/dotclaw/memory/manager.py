"""静态知识索引与旧本地记忆检索。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from pathlib import Path
from typing import TYPE_CHECKING

from openai import OpenAIError

from .storage import MemoryStorage, MemoryChunk, SearchResult

if TYPE_CHECKING:
    from .chunker import TextChunker
    from .embedding import EmbeddingCache
    from .flush import MemoryFlushManager
    from ..llm.proxy import LLMProxy
    from ..storage.conversation import ConversationMessage as SessionMessage

logger = logging.getLogger("dotclaw.memory.manager")


class _FileIndex:
    """共用文件分块与混合检索，文件来源由调用方决定。"""

    def __init__(
        self, storage: MemoryStorage, chunker: TextChunker,
        llm_proxy: LLMProxy | None, embedding_cache: EmbeddingCache | None,
        embedding_dimensions: int, vector_weight: float, keyword_weight: float,
        max_results: int, min_score: float,
    ):
        self._storage: MemoryStorage = storage
        self._chunker: "TextChunker" = chunker
        self._llm: "LLMProxy | None" = llm_proxy
        self._cache: "EmbeddingCache | None" = embedding_cache
        self._embed_dim: int = embedding_dimensions
        self._vector_weight: float = vector_weight
        self._keyword_weight: float = keyword_weight
        self._max_results: int = max_results
        self._min_score: float = min_score

    async def _search(self, query: str, max_results: int, min_score: float) -> list[SearchResult]:
        vector_results: list[SearchResult] = []
        keyword_results: list[SearchResult] = []

        if self._llm:
            embedding: list[float] | None = await self._get_embedding(query)
            if embedding:
                vector_results = self._storage.search_vector(embedding, max_results * 2)

        keyword_results = self._storage.search_keyword(query, max_results * 2)

        vector_results = self._apply_temporal_decay(vector_results)
        keyword_results = self._apply_temporal_decay(keyword_results)

        # 加权合并
        merged: dict[str, SearchResult] = {}
        for r in vector_results:
            key: str = f"{r.path}:{r.start_line}"
            r.score = r.score * self._vector_weight
            merged[key] = r

        for r in keyword_results:
            key = f"{r.path}:{r.start_line}"
            kw_score = self._keyword_score(r.score) * self._keyword_weight
            if key in merged:
                merged[key].score += kw_score
            else:
                r.score = kw_score
                merged[key] = r

        results: list[SearchResult] = sorted(merged.values(), key=lambda r: r.score, reverse=True)
        return [r for r in results if r.score >= min_score][:max_results]

    def _apply_temporal_decay(self, results: list[SearchResult]) -> list[SearchResult]:
        return results

    def _keyword_score(self, score: float) -> float:
        # FTS5 的排名为负，越小越相关。短查询的 LIKE 命中也应能独立通过默认阈值。
        return 1.0 - 1.0 / (2.0 + abs(score)) if score < 0 else 0.5

    async def _index_file(self, file_path: Path, rel_path: str, source: str, force: bool = False) -> None:
        # 计算文件 hash
        content: str = file_path.read_text(encoding="utf-8")
        file_hash: str = hashlib.sha256(content.encode()).hexdigest()
        mtime: int = int(file_path.stat().st_mtime)
        size: int = file_path.stat().st_size

        # 检查是否需要更新
        existing: tuple | None = self._storage.get_file_state(rel_path)
        if not force and existing and existing[0] == file_hash:
            return

        # 分块
        chunks: list = self._chunker.chunk_text(content)

        # 生成 ID
        memory_chunks: list[MemoryChunk] = []
        for c in chunks:
            chunk_id: str = hashlib.sha256(
                f"{rel_path}:{c.start_line}:{c.end_line}".encode()
            ).hexdigest()[:16]
            memory_chunks.append(MemoryChunk(
                id=chunk_id,
                path=rel_path,
                start_line=c.start_line,
                end_line=c.end_line,
                text=c.text,
                embedding=None,
                hash=hashlib.sha256(c.text.encode()).hexdigest()[:16],
                source=source,
                title=getattr(c, "title", ""),
            ))

        # 批量生成向量
        if self._llm and memory_chunks:
            try:
                chunk_texts: list[str] = [c.text for c in memory_chunks]
                embeddings: list[list[float]] = await self._llm.embed(
                    chunk_texts, dimensions=self._embed_dim,
                )
                for c, emb in zip(memory_chunks, embeddings):
                    c.embedding = emb
            except (RuntimeError, OSError, OpenAIError) as e:
                logger.warning(f"Embedding 生成失败，跳过向量索引: {type(e).__name__}")

        # 写入存储
        self._storage.delete_by_path(rel_path)
        self._storage.save_chunks_batch(memory_chunks)
        self._storage.upsert_file_state(rel_path, file_hash, mtime, size)
        logger.info(f"已同步: {rel_path} ({len(memory_chunks)} chunks)")

    async def _get_embedding(self, text: str) -> list[float] | None:
        """获取单条文本的向量（含 LRU 缓存）。"""
        if not self._llm:
            return None
        if self._cache:
            cached: list[float] | None = self._cache.get(text)
            if cached is not None:
                return cached
        try:
            embeddings: list[list[float]] = await self._llm.embed(
                [text], dimensions=self._embed_dim,
            )
            emb: list[float] = embeddings[0]
        except (RuntimeError, OSError, OpenAIError) as exc:
            logger.debug("查询向量生成失败：%s", type(exc).__name__)
            return None
        if self._cache:
            self._cache.set(text, emb)
        return emb


class KnowledgeBase(_FileIndex):
    """只索引项目自带的静态知识。"""

    def __init__(
        self, project_root: Path, storage: MemoryStorage, chunker: TextChunker,
        llm_proxy: LLMProxy | None = None, embedding_cache: EmbeddingCache | None = None,
        embedding_dimensions: int = 1024, vector_weight: float = 0.7,
        keyword_weight: float = 0.3, max_results: int = 5, min_score: float = 0.1,
    ):
        super().__init__(storage, chunker, llm_proxy, embedding_cache, embedding_dimensions,
                         vector_weight, keyword_weight, max_results, min_score)
        storage.require_knowledge_only()
        self._root = project_root
        self._sync_lock = asyncio.Lock()

    async def sync(self) -> bool:
        """增量更新索引，返回是否有静态文件。"""
        async with self._sync_lock:
            directory = self._root / "skills" / "knowledge"
            files = {
                str(path.relative_to(self._root)): path
                for path in directory.glob("*.md")
                if path.is_file() and not path.is_symlink()
            }
            self._storage.remove_missing_files(set(files))
            for name, path in files.items():
                await self._index_file(path, name, "knowledge")
            return bool(files)

    async def search(self, query: str) -> str | None:
        if not await self.sync():
            return None
        results = await self._search(query, self._max_results, self._min_score)
        return "\n\n".join(f"[{r.path}] {r.snippet}" for r in results) or None

    def close(self) -> None:
        self._storage.close()


class MemoryManager(_FileIndex):
    """统一记忆检索入口"""

    def __init__(
        self,
        storage: MemoryStorage,
        chunker: "TextChunker",
        workspace: Path | None = None,
        llm_proxy: "LLMProxy | None" = None,
        flush_manager: "MemoryFlushManager | None" = None,
        embedding_cache: "EmbeddingCache | None" = None,
        embedding_dimensions: int = 1024,
        sync_on_search: bool = True,
        vector_weight: float = 0.7,
        keyword_weight: float = 0.3,
        max_results: int = 5,
        min_score: float = 0.1,
        temporal_decay_half_life_days: float = 30.0,
    ):
        super().__init__(storage, chunker, llm_proxy, embedding_cache, embedding_dimensions,
                         vector_weight, keyword_weight, max_results, min_score)
        self._flush_mgr = flush_manager
        self._sync_on_search = sync_on_search
        self._half_life: float = temporal_decay_half_life_days
        self._memory_dir: Path = (workspace or Path(".")) / "memory"
        self._syncing: bool = False  # sync 递归防护

    async def search(
        self, query: str, max_results: int = 5, min_score: float = 0.1,
    ) -> list[SearchResult]:
        """混合检索：向量 + FTS5 + 时间衰减
        MEMORY.md 由 DeepDream 主动 sync(force=True) 入库，
        search 时不再触发 sync，避免每次查询重复索引。
        """
        return await self._search(query, max_results, min_score)

    def _keyword_score(self, score: float) -> float:
        return 1.0 - abs(score) if score < -0.1 else score

    async def sync(self, force: bool = False) -> None:
        """文件变更检测 → 分块 → 批量 embedding → 写入索引

        MEMORY.md 由 DeepDream 在蒸馏后主动调用 sync(force=True) 入库，
        此处只处理 skills/knowledge 等静态知识文件的增量索引。
        """
        # todo 目前向量入库是全量重新入库，后面需要想办法增量入库
        # 递归防护
        if self._syncing:
            return
        self._syncing = True
        try:
            # 监控的文件列表：仅 skills 知识文件 + force 时加入 MEMORY.md
            monitored: list[Path] = []
            if force:
                mem_path: Path = self._memory_dir / "MEMORY.md"
                if mem_path.exists():
                    monitored.append(mem_path)
            skills_knowledge: Path = self._memory_dir.parent.parent / "skills" / "knowledge"
            if skills_knowledge.exists():
                for f in skills_knowledge.glob("*.md"):
                    monitored.append(f)

            for file_path in monitored:
                if not file_path.exists():
                    continue

                # 计算相对路径（用于 hash 比对和存储）
                rel_path: str = str(file_path.relative_to(self._memory_dir.parent.parent))

                source = "memory" if "MEMORY.md" in str(file_path) else "knowledge"
                await self._index_file(file_path, rel_path, source, force)
        finally:
            self._syncing = False

    async def flush_memory(
        self, messages: list, reason: str = "threshold",
        journal: object | None = None,
    ) -> bool:
        """触发 L2 日记忆写入"""
        success: bool = False
        if self._flush_mgr:
            success = await self._flush_mgr.flush_from_messages(
                messages=messages, reason=reason
            )
            if journal:
                journal.memory_write("daily_note", "success" if success else "error")  # type: ignore[union-attr]
        return success

    def _apply_temporal_decay(self, results: list[SearchResult]) -> list[SearchResult]:
        """对日记忆文件应用半衰期衰减（MEMORY.md 不衰减）"""
        if self._half_life <= 0:
            return results

        now: float = time.time()
        half_life_seconds: float = self._half_life * 86400  # 天 → 秒

        for r in results:
            if r.source != "memory":
                continue
            # 从文件名提取日期
            try:
                date_str: str = Path(r.path).stem  # YYYY-MM-DD
                from datetime import datetime
                dt: datetime = datetime.strptime(date_str, "%Y-%m-%d")
                age_seconds: float = now - dt.timestamp()
                decay: float = math.exp(-age_seconds * math.log(2) / half_life_seconds)
                r.score *= decay
            except (ValueError, OSError):
                pass
        return results

    @staticmethod
    def _hash_content(content: str) -> str:
        return hashlib.sha256(content.encode()).hexdigest()
