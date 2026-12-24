"""独立知识库只使用合成项目，绝不挂载日常索引。"""

from hashlib import sha256
from unittest.mock import AsyncMock, patch

import pytest

from dotclaw.memory.chunker import TextChunker
from dotclaw.memory.manager import KnowledgeBase
from dotclaw.memory.storage import MemoryChunk, MemoryStorage


async def test_knowledge_isolated_from_mixed_index(tmp_path):
    directory = tmp_path / "skills" / "knowledge"
    directory.mkdir(parents=True)
    note = directory / "manual.md"
    note.write_text("旧版说明书", encoding="utf-8")
    workspace = tmp_path / "workspace"
    private = workspace / "memory" / "MEMORY.md"
    private.parent.mkdir(parents=True)
    private.write_text("私有合成记录", encoding="utf-8")
    old_db = tmp_path / "old.db"
    old_storage = MemoryStorage(old_db)
    try:
        # 旧库同时含工作区私人记录和项目手册，保留真实存储格式做隔离反例。
        old_storage.save_chunks_batch([
            MemoryChunk("old", "memory/MEMORY.md", 0, 1, private.read_text("utf-8"), None, "a", "memory"),
            MemoryChunk("doc", "skills/knowledge/manual.md", 0, 1, note.read_text("utf-8"), None, "b", "knowledge"),
        ])
        assert old_storage.search_keyword("私有合成记录")
        assert old_storage.search_keyword("旧版说明书")
    finally:
        old_storage.close()
    original = sha256(old_db.read_bytes()).digest()
    copy = tmp_path / "renamed.db"
    copy.write_bytes(old_db.read_bytes())
    mixed = MemoryStorage(copy)
    try:
        with pytest.raises(ValueError, match="历史记忆"):
            KnowledgeBase(tmp_path, mixed, TextChunker())
        assert mixed.search_keyword("私有合成记录")
    finally:
        mixed.close()

    note.write_text("新版说明书包含路由设置", encoding="utf-8")
    (directory / "draft.txt").write_text("隐藏草稿", encoding="utf-8")
    (directory / "nested").mkdir()
    (directory / "nested" / "extra.md").write_text("嵌套文件", encoding="utf-8")
    db = tmp_path / "knowledge.db"
    knowledge = KnowledgeBase(tmp_path, MemoryStorage(db), TextChunker())
    try:
        assert "新版说明书" in await knowledge.search("说明书")
        assert "manual.md" in await knowledge.search("路由")
        for query in ("私有合成记录", "旧版说明书", "隐藏草稿", "嵌套文件"):
            assert await knowledge.search(query) is None
    finally:
        knowledge.close()
    assert sha256(old_db.read_bytes()).digest() == original

    note.unlink()
    (directory / "other.md").write_text("其他资料", encoding="utf-8")
    storage = MemoryStorage(db)
    knowledge = KnowledgeBase(tmp_path, storage, TextChunker())
    try:
        assert await knowledge.search("新版说明书") is None
        assert storage.get_file_state(str(note.relative_to(tmp_path))) is None
        assert "其他资料" in await knowledge.search("其他资料")
    finally:
        knowledge.close()


async def test_knowledge_incremental_embedding_and_removal(tmp_path):
    llm = AsyncMock()
    llm.embed.side_effect = lambda texts, dimensions: [[1.0, 0.0] for _ in texts]
    storage = MemoryStorage(tmp_path / "knowledge.db")
    knowledge = KnowledgeBase(tmp_path, storage, TextChunker(), llm, embedding_dimensions=2)
    try:
        assert await knowledge.search("空目录") is None
        llm.embed.assert_not_awaited()
        directory = tmp_path / "skills" / "knowledge"
        directory.mkdir(parents=True)
        note = directory / "manual.md"
        note.write_text("第一版", encoding="utf-8")
        await knowledge.sync()
        await knowledge.sync()
        llm.embed.assert_awaited_once_with(["第一版"], dimensions=2)
        note.write_text("第二版", encoding="utf-8")
        assert "第二版" in await knowledge.search("语义匹配")
        assert llm.embed.await_count == 3
        note.unlink()
        assert await knowledge.search("语义匹配") is None
        assert not storage.search_vector([1.0, 0.0])
    finally:
        knowledge.close()


async def test_knowledge_without_embedding_route(tmp_path):
    directory = tmp_path / "skills" / "knowledge"
    directory.mkdir(parents=True)
    (directory / "guide.md").write_text("配置合成网关", encoding="utf-8")
    llm = AsyncMock()
    llm.embed.side_effect = RuntimeError("无可用 embedding 模型")
    knowledge = KnowledgeBase(tmp_path, MemoryStorage(tmp_path / "knowledge.db"), TextChunker(), llm)
    try:
        assert "配置合成网关" in await knowledge.search("合成网关")
    finally:
        knowledge.close()


async def test_corrupt_optional_knowledge_does_not_block_host(live):
    live.config.shared_memory = None
    index = live.config.knowledge.get_db_path(live.root)
    index.parent.mkdir(parents=True)
    damaged = b"bad file " * 50
    index.write_bytes(damaged)
    live.model.steps.append("独立业务正常。")
    with patch("dotclaw.bootstrap._host_components.logger.warning") as warning:
        async with live.open() as host:
            assert host._knowledge_base is None
            result = await live.assistant(host, "请回答合成问题")
            assert result.final_message and "独立业务正常" in result.final_message.content
        warning.assert_called_once()
        assert "静态知识索引损坏" in warning.call_args.args[0]
    assert index.read_bytes() == damaged
    assert not live.calls


async def test_host_rejects_mixed_knowledge_without_changing_database(live):
    live.config.shared_memory = None
    index = live.config.knowledge.get_db_path(live.root)
    storage = MemoryStorage(index)
    try:
        storage.save_chunks_batch([
            MemoryChunk("private", "memory/MEMORY.md", 0, 1, "私有合成记录", None, "a", "memory"),
        ])
    finally:
        storage.close()
    original = index.read_bytes()
    with pytest.raises(ValueError, match="历史记忆"):
        async with live.open():
            pytest.fail("混合库不应启动")
    assert index.read_bytes() == original
