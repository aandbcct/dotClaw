"""任务和主动判断复用同一次只读取材。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from .delivery import check_target
from .port import HubError, RecallRequest

if TYPE_CHECKING:
    from .use import MemoryUse


def task_query(use: MemoryUse, data: dict, *, query: str | None = None, objects=None, raw=False) -> RecallRequest:
    """仅选取已获准的任务信息，不发送合成提示及权限字段。"""
    context = {k: use.clean(data[k]) for k in ("task", "role", "recent") if data.get(k)}
    if data.get("conditions"):
        context["conditions"] = {use.clean(k): use.clean(v) for k, v in data["conditions"].items()}
    if objects is not None or "objects" in data:
        context["objects"] = data.get("objects") if objects is None else objects
    return RecallRequest(
        query=use.clean(query or data["task"]), limit=5, raw_limit=3 if raw else 0,
        context=context, purpose="auto",
    )


def encode_batch(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def limit_batch(value: dict, max_chars: int) -> dict:
    """按完整材料缩短；多跳只与整批依据一起保留。"""
    if len(encode_batch(value)) <= max_chars:
        return value
    value["truncated"] = True
    groups = value["memories"]
    for group in (value["conversations"], groups["procedures"], groups["profile"], groups["normal"]):
        while group:
            removed = group.pop()
            if any(removed.get("memory_id") in link["basis"] for link in value.get("links", ())):
                value.pop("links")
            if len(encode_batch(value)) <= max_chars:
                return value
    return {"truncated": True}


async def task_recall(use: MemoryUse, data: dict, *, max_chars: int | None = None) -> dict:
    try:
        if "target" in data:
            check_target(use.config, data["target"])
        result = await use.recall(task_query(use, data), [], {})
    except HubError:
        return {"unavailable": True}
    return limit_batch(result, max_chars) if max_chars is not None else result
