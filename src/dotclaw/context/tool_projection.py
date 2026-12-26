"""仅对本次模型请求中的工具调用和反馈做确定性投影。"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import cast

from dotclaw.runtime.application.tool_permissions import supports_result_reference
from dotclaw.runtime.domain.facts import JSONMap, JSONValue, MessageRole, RunMessage, ToolCall
from dotclaw.trace.tool_redaction import clean_tool_output, clean_tool_value

# 只拣选实际存在的字段，不从工具名或正文推断执行结果。
_KEYS = (
    "status", "error_code", "constraint", "effect_certainty", "execution_evidence",
    "blocked_tool_name", "error_type", "ok", "success", "isError", "error",
    "revision", "site", "observation", "pending_update", "current_count",
    "operation", "action", "path", "offset", "limit", "total", "has_more", "count",
    "start", "end", "version", "id", "content_ref", "loaded", "already_loaded", "unavailable",
    "message",
)


def _dump(value: JSONValue) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _prefix(text: str, room: int) -> str:
    """预算包含 JSON 字符串引号与转义字符。"""
    text = text[:room - 2]
    while len(_dump(text)) > room:
        text = text[:len(text) // 2]
    return text


def _short(
    value: JSONValue, ref: str | None, limit: int, *, summary: bool = False, status: JSONValue = None,
) -> JSONMap:
    """保留完整的小字段；大正文仅给前缀，绝不把残缺 JSON 当作完整回执。"""
    result: JSONMap = {"truncated": True}
    if ref is not None:
        result["ref"] = ref
    if status is not None:
        result["tool_status"] = status
    source = value if isinstance(value, dict) else {"preview": value}
    remaining = limit - len(_dump(result))
    preview = None
    keys = [key for key in _KEYS if key in source]
    if not summary:
        keys.extend(key for key in source if key not in _KEYS and key not in result)
    for key in keys:
        item = source[key]
        room = remaining - len(_dump(key)) - 2
        if room < 4:
            continue
        if isinstance(item, str):
            # 状态和范围优先，避免单个长错误描述挤掉后续证据。
            if summary or (key in _KEYS and key != "message"):
                item = item[:96]
            item = _prefix(item, room)
        elif isinstance(item, list):
            prefix = []
            available = room - 2
            for entry in item:
                cost = len(_dump(entry)) + int(bool(prefix))
                if cost > available:
                    break
                prefix.append(entry)
                available -= cost
            if item and not prefix:
                if preview is None and not summary:
                    preview = {key: item}
                continue
            item = prefix
        cost = len(_dump(item))
        if cost <= room:
            result[key] = item
            remaining = room - cost
        elif preview is None and not summary:
            preview = {key: item}
    # 例如 MCP 返回的第一个元素本身就超过预算，只提供已脱敏文本片段。
    room = remaining - len(_dump("preview")) - 2
    if preview and "preview" not in result and room >= 4:
        result["preview"] = _prefix(_dump(preview), room)
    return result


def project_tool_messages(messages: tuple[RunMessage, ...], *, compact: bool = False) -> tuple[RunMessage, ...]:
    """先预留每对调用的最小反馈，再从最新调用开始分配剩余正文预算。"""
    limit, budget = (768, 6_000) if compact else (6_000, 24_000)
    results = {m.tool_call_id: m for m in messages if m.role is MessageRole.TOOL}
    calls: dict[str, ToolCall] = {}
    outputs: dict[str, str] = {}
    candidates = []
    for message in messages:
        if not message.tool_calls:
            continue
        # Provider 给同一运行的入模消息统一编号为 context-{run_id}-{sequence}。
        run_id = message.message_id.removeprefix("context-").rsplit("-", 1)[0]
        for call in message.tool_calls:
            result = results.get(call.call_id)
            if result is None:
                continue
            ref = f"{run_id}:{call.call_id}" if supports_result_reference(call.name, same_run=True) else None
            args = cast(JSONMap, clean_tool_value(call.arguments))
            if len(_dump(args)) > limit:
                args = _short(args, ref, limit)
            if call.name == "builtin.memory.lookup":
                # 档案批次只能由专用省略槽整体撤下并记录，参数仍须脱敏。
                calls[call.call_id] = replace(call, arguments=args)
                budget -= len(_dump(args))
                continue
            status = result.metadata.get("tool_status")
            text, value = clean_tool_output(result.content)
            if (call.name == "builtin.assistant.tasks.query" and isinstance(value, dict)
                    and value.get("outcome") == "succeeded" and value.get("reminder_refs") == []):
                # 列表回执的空引用不代表事务没有提醒。只改入模副本，保留原始业务回执。
                del value["reminder_refs"]
                value["message"] = "列表未查询提醒，不能据此判断有无。核对提醒请加载 builtin.assistant.tasks.get，用列表项 id 作为 task_id 查询详情。"
                text = _dump(value)
            # 片段回查只能继续指向原件，不能生成指向片段本身的无效引用。
            if call.name.startswith("builtin.results.") and isinstance(value, dict) and isinstance(value.get("ref"), str):
                ref = value["ref"]
            if len(text) > limit:
                text = _dump(_short(value, ref, limit, status=status))
            brief_args = _short(args, ref, 192, summary=True)
            brief_text = _dump(_short(value, ref, 512, summary=True, status=status))
            if len(_dump(args)) <= len(_dump(brief_args)):
                brief_args = args
            if len(text) <= len(brief_text):
                brief_text = text
            calls[call.call_id] = replace(call, arguments=brief_args)
            outputs[call.call_id] = brief_text
            minimum = len(_dump(brief_args)) + len(brief_text)
            budget -= minimum
            candidates.append((call, args, text, len(_dump(args)) + len(text) - minimum))

    for call, args, text, extra in reversed(candidates):
        if extra > budget:
            break
        calls[call.call_id] = replace(call, arguments=args)
        outputs[call.call_id] = text
        budget -= extra
    if not calls:
        return messages
    projected = []
    for message in messages:
        if message.tool_calls:
            message = replace(message, tool_calls=tuple(calls.get(c.call_id, c) for c in message.tool_calls))
        elif message.role is MessageRole.TOOL and message.tool_call_id in outputs:
            message = replace(message, content=outputs[message.tool_call_id])
        projected.append(message)
    return tuple(projected)
