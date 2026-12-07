import asyncio
from pathlib import Path

from dotclaw.runtime.domain.scope import ExecutionBinding, RunScope, RunScopeKind
from dotclaw.tools.base import ToolExecutionContext, ToolResult
from dotclaw.tools.builtin.file_tool import write_text
from dotclaw.tools.file_access_guard import FileAccessGuard


def test_file_guard_observes_raw_bytes_per_run_and_uses_atomic_write(tmp_path: Path):
    guard = FileAccessGuard()
    target = tmp_path / "result.txt"
    raw = b"legacy\xff bytes"
    target.write_bytes(raw)
    expected = guard.observe("run-a", target, raw)
    assert expected == guard.expected("run-a", target)
    assert guard.expected("run-b", target) is None
    updated = b"new bytes"
    guard.atomic_write(target, updated)
    assert target.read_bytes() == updated


def test_background_write_requires_current_run_read_and_rejects_changed_file(tmp_path: Path):
    target = tmp_path / "workspace.txt"
    target.write_bytes(b"initial")
    guard = FileAccessGuard()
    context = ToolExecutionContext(
        agentrun_id="run-1",
        scope=RunScope(RunScopeKind.BACKGROUND, "job-1", "execution-1"),
        execution_binding=ExecutionBinding(str(tmp_path), str(tmp_path / "artifacts"), ("builtin.files.write_text",), (), True),
        file_access_guard=guard,
    )
    denied = asyncio.run(write_text(str(target), "first", context=context))
    assert isinstance(denied, ToolResult) and denied.is_error
    assert target.read_bytes() == b"initial"

    guard.observe("run-1", target, target.read_bytes())
    target.write_bytes(b"external edit")
    changed = asyncio.run(write_text(str(target), "overwrite", context=context))
    assert isinstance(changed, ToolResult) and changed.is_error and "file_changed" in changed.output
    assert target.read_bytes() == b"external edit"
