"""静态知识索引与混合检索。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from openai import OpenAIError

from ..operations.usage_context import embedding_scope
from .storage import MemoryStorage, MemoryChunk, SearchResult

if TYPE_CHECKING:
    from .chunker import TextChunker
    from .embedding import EmbeddingCache
    from ..llm.proxy import LLMProxy

logger = logging.getLogger("dotclaw.memory.manager")


class KnowledgeBase:
    """只索引项目自带的静态知识。"""

    def __init__(
        self, project_root: Path, storage: MemoryStorage, chunker: TextChunker,
        llm_proxy: LLMProxy | None = None, embedding_cache: EmbeddingCache | None = None,
        embedding_dimensions: int = 1024, vector_weight: float = 0.7,
        keyword_weight: float = 0.3, max_results: int = 5, min_score: float = 0.1,
    ):
        storage.require_knowledge_only()
        self._root = project_root
        self._sync_lock = asyncio.Lock()

        self._storage: MemoryStorage = storage
        self._chunker: "TextChunker" = chunker
        self._llm: "LLMProxy | None" = llm_proxy
        self._cache: "EmbeddingCache | None" = embedding_cache
        self._embed_dim: int = embedding_dimensions
        self._vector_weight: float = vector_weight
        self._keyword_weight: float = keyword_weight
        self._max_results: int = max_results
        self._min_score: float = min_score

    async def search(self, query: str) -> str | None:
        if not await self.sync():
            return None
        vector_results: list[SearchResult] = []

        if self._llm:
            embedding: list[float] | None = await self._get_embedding(query)
            if embedding:
                vector_results = self._storage.search_vector(embedding, self._max_results * 2)

        keyword_results = self._storage.search_keyword(query, self._max_results * 2)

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
        matches = [r for r in results if r.score >= self._min_score][:self._max_results]
        return "\n\n".join(f"[{r.path}] {r.snippet}" for r in matches) or None

    def _keyword_score(self, score: float) -> float:
        # FTS5 的排名为负，越小越相关。短查询的 LIKE 命中也应能独立通过默认阈值。
        return 1.0 - 1.0 / (2.0 + abs(score)) if score < 0 else 0.5

    async def _index_file(self, file_path: Path, rel_path: str) -> None:
        # 计算文件 hash
        content: str = file_path.read_text(encoding="utf-8")
        file_hash: str = hashlib.sha256(content.encode()).hexdigest()
        mtime: int = int(file_path.stat().st_mtime)
        size: int = file_path.stat().st_size

        # 检查是否需要更新
        existing: tuple | None = self._storage.get_file_state(rel_path)
        if existing and existing[0] == file_hash:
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
                source="knowledge",
                title=getattr(c, "title", ""),
            ))

        # 批量生成向量
        if self._llm and memory_chunks:
            try:
                chunk_texts: list[str] = [c.text for c in memory_chunks]
                with embedding_scope("knowledge_index"):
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
            with embedding_scope("knowledge_search"):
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
                await self._index_file(path, name)
            return bool(files)

    def close(self) -> None:
        self._storage.close()
