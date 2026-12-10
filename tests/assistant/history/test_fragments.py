"""真实 tokenizer 与 Unicode 切片契约；未运行。"""

from uuid import UUID, uuid5

import pytest

from dotclaw.assistant.history.fragments import count_tokens, fragment_turn


@pytest.mark.asyncio
async def test_fragments_cover_all_characters_without_role_overlap(history, make_turn):
    text = ("第一段中文🙂é\n\n第二段保留空白。\n" * 900) + "末尾约束：周五交稿。"
    turn, episode = make_turn(content=text)
    await history.accept_turn(turn, episode)
    ended = await history.project_result("personal", turn.run_id, assistant_text="回答🙂" * 2000, outcome="completed", finished_at="2026-12-08T02:00:00Z", work_refs=[])
    fragments = fragment_turn(ended)
    assert fragments == fragment_turn(ended)
    for role, original in (("user", text), ("assistant", ended.assistant_text)):
        selected = [f for f in fragments if f.role == role]
        assert selected[0].start_char == 0
        assert selected[-1].end_char == len(original)
        assert all(a.end_char == b.start_char for a, b in zip(selected, selected[1:]))
        assert "".join(original[f.start_char:f.end_char] for f in selected) == original
        for f in selected:
            assert f.tokens == count_tokens(original[f.start_char:f.end_char], ended.tokenizer_encoding) <= 1024
            assert f.id == str(uuid5(UUID(ended.id), f"{ended.raw_revision}/{role}/{f.start_char}/{f.end_char}"))


@pytest.mark.asyncio
async def test_index_error_keeps_final_raw_text(history, ended, monkeypatch):
    # 使用另一终态轮次，已有ready切片不能被替换。
    from dotclaw.assistant.history import repository
    with history.connection_scope(write=True) as connection:
        connection.execute("DELETE FROM assistant_fragment_fts")
        connection.execute("DELETE FROM assistant_history_fragments")
        connection.execute("UPDATE assistant_turns SET fragment_state='pending'")
    def broken(_turn):
        raise ValueError("tokenizer不可用")
    monkeypatch.setattr(repository, "fragment_turn", broken)
    with pytest.raises(ValueError, match="tokenizer不可用"):
        await history.index_turn("personal", ended.id)
    saved = await history.get_turn("personal", ended.id)
    assert saved.user_text == ended.user_text and saved.assistant_text == ended.assistant_text
    assert saved.fragment_state == "failed" and saved.raw_revision == 2
