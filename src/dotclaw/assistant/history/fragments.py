"""冻结 tokenizer 下按 Unicode 字符偏移切片，不复制原文权威。"""

from collections.abc import Callable
from uuid import UUID, uuid5

import tiktoken

from .models import HistoryFragment, HistoryTurn


def count_tokens(text: str, encoding: str) -> int:
    """用模型冻结的实际编码计数，错误由调用方明确记录。"""
    return len(tiktoken.get_encoding(encoding).encode(text, disallowed_special=()))


def fragment_turn(turn: HistoryTurn, *, counter: Callable[[str, str], int] = count_tokens) -> list[HistoryFragment]:
    """仅切终态，全部字符连续覆盖，优先完整段落且每片不超过1024 token。"""
    if turn.phase != "ended":
        raise ValueError("只能切分终态原文")
    fragments: list[HistoryFragment] = []
    for role, text in (("user", turn.user_text), ("assistant", turn.assistant_text)):
        # 报告派生答复不能进入没有来源权限的全文索引、话题摘要和向量。
        if not text or role == "assistant" and turn.context_manifest.exploration_reports:
            continue
        start = 0
        while start < len(text):
            end = len(text)
            tokens = counter(text[start:end], turn.tokenizer_encoding)
            if tokens > 1024:
                # 字符窗口先有界缩小，再检查段落；每次计数均使用真实 tokenizer。
                width = min(len(text) - start, 4096)
                while counter(text[start:start + width], turn.tokenizer_encoding) > 1024:
                    width //= 2
                    if width == 0:
                        raise ValueError("单个字符无法放入切片预算")
                end = start + width
                paragraph = text.rfind("\n\n", start + 1, end)
                if paragraph >= 0:
                    end = paragraph + 2
                tokens = counter(text[start:end], turn.tokenizer_encoding)
            fragments.append(HistoryFragment(
                id=str(uuid5(UUID(turn.id), f"{turn.raw_revision}/{role}/{start}/{end}")),
                turn_id=turn.id, raw_revision=turn.raw_revision, role=role,
                start_char=start, end_char=end, tokens=tokens, order_in_turn=len(fragments),
            ))
            start = end
    return fragments
