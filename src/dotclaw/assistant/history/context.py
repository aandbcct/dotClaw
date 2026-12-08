"""接受输入时冻结当前段的连续近期原文；话题召回在查询阶段扩展。"""

from dataclasses import dataclass
from functools import partial
import json

from ...runtime.application.dto import ConversationMessage, InputSnapshot, ToolDefinition
from ...runtime.domain.facts import MessageRole
from .fragments import count_tokens
from .models import ContextManifest, HistoryTarget, HistoryTurn, ManifestTurn
from .repository import SqliteAssistantHistoryRepository


@dataclass(frozen=True)
class PreparedHistoryContext:
    """本轮实际冻结的输入及可审计选材清单。"""

    snapshot: InputSnapshot
    manifest: ContextManifest


class AssistantHistoryContext:
    """只读组装连续完整轮次，不切断单轮，也不截断当前输入。"""

    def __init__(self, repository: SqliteAssistantHistoryRepository) -> None:
        self._repository = repository

    async def build(
        self, assistant_id: str, episode_id: str, *, user_text: str,
        business_context: str, tokenizer_encoding: str, context_window: int,
        system_instructions: str, tools: tuple[ToolDefinition, ...] = (),
        continue_ref: HistoryTarget | None = None,
    ) -> PreparedHistoryContext:
        """按实际编码预算选取最新连续轮次，遗漏入口也计入历史预算。"""
        return await self._repository._run(partial(
            self._build, assistant_id, episode_id, user_text, business_context,
            tokenizer_encoding, context_window, system_instructions, tools, continue_ref,
        ))

    def _build(self, assistant_id: str, episode_id: str, user_text: str, business_context: str,
               tokenizer_encoding: str, context_window: int, system_instructions: str,
               tools: tuple[ToolDefinition, ...], continue_ref: HistoryTarget | None) -> PreparedHistoryContext:
        """在单个只读快照中流式统计原文，数据库与tokenizer不占用事件循环。"""
        frozen = {"notice": "接受本轮时的快照；后续工具返回的状态和版本优先", "business": json.loads(business_context)}
        if continue_ref is not None:
            frozen["continue_ref"] = continue_ref.model_dump()
        text = json.dumps(frozen, ensure_ascii=False, separators=(",", ":"))
        base_tokens = sum(count_tokens(item, tokenizer_encoding) for item in (user_text, text, system_instructions))
        base_tokens += sum(count_tokens(json.dumps(tool.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")), tokenizer_encoding) for tool in tools)
        budget = min(8192, max(0, context_window - base_tokens))
        selected: list[HistoryTurn] = []
        used = 0
        omitted: HistoryTurn | None = None
        omitted_count = omitted_tokens = 0
        with self._repository.connection_scope() as connection:
            rows = connection.execute(
                "SELECT * FROM assistant_turns WHERE assistant_id=? AND episode_id=? AND phase='ended' ORDER BY seq DESC",
                (assistant_id, episode_id),
            )
            for row in rows:
                turn = self._repository._turn(row)
                tokens = count_tokens(turn.user_text, tokenizer_encoding) + count_tokens(turn.assistant_text or "", tokenizer_encoding)
                # 有遗漏时给可展开入口预留空间，不能跳过最近长轮再取更旧消息。
                if omitted is not None or used + tokens > max(0, budget - 256):
                    omitted = omitted or turn
                    omitted_count += 1
                    omitted_tokens += tokens
                else:
                    selected.append(turn)
                    used += tokens
        if omitted is not None:
            entry = {"notice": "未载入近期原文", "read_target": {"kind": "turn", "id": omitted.id}, "read_cursor": None,
                     "first": omitted.user_text[:80], "last": (omitted.assistant_text or omitted.user_text)[-80:]}
            # 摘句可缩短，稳定读取入口始终保留。
            while count_tokens(json.dumps(entry, ensure_ascii=False), tokenizer_encoding) > 240:
                if not entry["first"] and not entry["last"]:
                    raise ValueError("原文读取入口超过历史提示预算")
                entry["first"] = entry["first"][:len(entry["first"]) // 2]
                entry["last"] = entry["last"][(len(entry["last"]) + 1) // 2:]
            frozen["omitted_recent"] = entry
        messages: list[ConversationMessage] = []
        for turn in reversed(selected):
            messages.append(ConversationMessage(turn.user_message_id, MessageRole.USER, turn.user_text, turn.accepted_at))
            if turn.assistant_text is not None:
                messages.append(ConversationMessage(f"{turn.id}:assistant", MessageRole.ASSISTANT, turn.assistant_text, turn.finished_at))
        manifest = ContextManifest(
            episode_id=episode_id,
            turns=[ManifestTurn(turn_id=turn.id, raw_revision=turn.raw_revision) for turn in reversed(selected)],
            continue_ref=continue_ref, omitted_turns=omitted_count,
            omitted_tokens=omitted_tokens,
        )
        return PreparedHistoryContext(
            InputSnapshot(tuple(messages), len(selected), assistant_context_text=json.dumps(frozen, ensure_ascii=False, separators=(",", ":"))),
            manifest,
        )
