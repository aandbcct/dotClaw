"""受工作区权限约束的目录列举与文本检索。"""

from __future__ import annotations

import fnmatch
import os
from contextlib import nullcontext
from io import StringIO
from itertools import islice
from pathlib import Path

from .base import ToolContext
from .file_access_guard import MAX_FILE_SIZE, check_path, is_managed_artifact, read_bytes

MAX_ENTRIES = 5000
MAX_SEARCH_BYTES = 32 * 1024 * 1024


def workspace_root(context: ToolContext) -> Path | None:
    binding = context.execution_binding
    if binding and binding.workspace_root:
        return Path(binding.workspace_root).resolve()
    return context.workspace_root


def managed(path: Path, root: Path | None, context: ToolContext) -> bool:
    # 冻结工作区和托管索引根可能不同，不能通过较大的工作区绕开历史摘要。
    guard = context.file_access_guard
    if guard and guard.artifacts and is_managed_artifact(guard.artifacts.workspace_root, path):
        return True
    return root is not None and is_managed_artifact(root, path)


def check_resource(path: Path, root: Path | None, context: ToolContext, *, change: bool = False) -> None:
    check_path(path)
    if root and (not path.is_relative_to(root) or managed(path, root, context) or (change and path == root)):
        raise PermissionError("禁止越界、修改工作区根或直接操作托管产物")


def _visible(entry: Path, root: Path | None, context: ToolContext) -> bool:
    return (
        not entry.is_symlink() and not entry.is_junction()
        and (context.entry_allowed is None or context.entry_allowed(entry))
        and not managed(entry, root, context)
    )


def list_entries(path: Path, context: ToolContext, offset: int, limit: int) -> str:
    root = workspace_root(context)
    check_resource(path, root, context)
    names = []
    for entry in sorted(path.iterdir()):
        if not _visible(entry, root, context):
            continue
        if offset:
            offset -= 1
            continue
        if len(names) == limit:
            names.append("（还有更多条目，请增加 offset）")
            break
        names.append(f"  {entry.name}" + ("/" if entry.is_dir() else ""))
    return "\n".join(names) if names else "(空目录)"


def scan(
    path: Path, context: ToolContext, limit: int, *,
    pattern: str = "*", query: str | None = None,
) -> str:
    root = workspace_root(context)
    guard = context.file_access_guard
    pending = [path]
    remaining = MAX_ENTRIES
    budget = MAX_SEARCH_BYTES
    results = []
    truncated = False
    while pending:
        directory = pending.pop()
        check_resource(directory, root, context)
        # Path.iterdir 在部分版本会先读完整个目录，直接限制底层枚举。
        with os.scandir(directory) as entries:
            batch = [Path(item.path) for item in islice(entries, remaining + 1)]
        if len(batch) > remaining:
            truncated = True
            batch.pop()
        remaining -= len(batch)
        for entry in sorted(batch):
            if not _visible(entry, root, context):
                continue
            relative = entry.relative_to(path).as_posix()
            if entry.is_dir():
                pending.append(entry)
            if query is None:
                if fnmatch.fnmatch(entry.name, pattern):
                    results.append(relative)
            elif entry.is_file():
                with guard.lock(entry) if guard else nullcontext():
                    check_resource(entry, root, context)
                    size = entry.stat().st_size
                    if size > MAX_FILE_SIZE or size > budget:
                        truncated = True
                        continue
                    raw = read_bytes(entry)
                    budget -= len(raw)
                    try:
                        text = raw.decode()
                    except UnicodeDecodeError:
                        # 搜索范围仅包括 UTF-8 文本。
                        continue
                    if query not in text:
                        continue
                    if guard and context.agentrun_id:
                        guard.observe(context.agentrun_id, entry, raw)
                    for number, line in enumerate(StringIO(text, newline=None), 1):
                        position = line.find(query)
                        if position >= 0:
                            start = max(0, position - 100)
                            snippet = line[start:start + 500].rstrip("\n")
                            results.append(f"{relative}:{number}: {snippet}")
                            if len(results) == limit:
                                break
            if len(results) == limit:
                return "\n".join([*results, "（已达结果上限）"])
        if not remaining and pending:
            truncated = True
            break
    if truncated:
        results.append("（达到扫描数量或字节限制，结果不完整）")
    return "\n".join(results) if results else "(无匹配)"
