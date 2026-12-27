"""PA5 运行策略和迁移重放回归。"""

from __future__ import annotations

import json
import sqlite3
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import BaseModel

from dotclaw.runtime.domain.scope import ExecutionBinding, RunScope, RunScopeKind
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.decorator import ToolPolicy
from dotclaw.tools.policy import PolicyDecision, PolicyEngine, PolicyScope
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.registry import ToolRegistry
from dotclaw.tools.function_handler import FunctionToolHandler
from dotclaw.tools.decorator import get_tool_meta, tool
from dotclaw.runtime.migrate_storage import migrate


_calls: list[str] = []


class _PathInput(BaseModel):
    path: str


@tool(name="regression.write", description="测试写工具", policy=ToolPolicy.WORKSPACE_WRITE, args_model=_PathInput)
async def _write(args, context):
    _calls.append(args.path)


def _executor(child_rules: dict[str, str]) -> ToolExecutor:
    registry = ToolRegistry()
    registry.register(FunctionToolHandler(_write, get_tool_meta(_write)))
    executor = ToolExecutor(
        registry,
        policy_engine=PolicyEngine(PolicyScope(
            global_rules={ToolPolicy.WORKSPACE_WRITE.value: PolicyDecision.ALLOW},
            workspace_root=".",
        )),
        agent_policy_resolver=lambda _agent_id: child_rules,
    )
    return executor


@pytest.mark.parametrize(
    ("ceiling", "child", "approved", "denied", "approval_required"),
    [
        ("deny", "allow", True, True, False),
        ("ask", "allow", False, False, True),
        ("allow", "allow", True, False, True),
    ],
)
async def test_delegated_policy_ceiling_cannot_be_relaxed(ceiling, child, approved, denied, approval_required):
    _calls.clear()
    executor = _executor({ToolPolicy.WORKSPACE_WRITE.value: child})
    binding = ExecutionBinding(
        ".", None, ("regression.write",), (), False,
        ((ToolPolicy.WORKSPACE_WRITE.value, ceiling),),
    )
    assert ExecutionBinding.from_dict(binding.to_dict()) == binding
    context = ToolExecutionContext(
        agentrun_id="child-run", scope=RunScope(RunScopeKind.BACKGROUND, "job", "execution"),
        execution_binding=binding, agent_id="child", available_tool_names=("regression.write",),
    )
    preflight = await executor.preflight_for_runtime("regression.write", {"path": "report.txt"}, context)
    assert preflight.approval_required is approval_required
    if approved and approval_required:
        missing = await executor.execute_for_runtime("regression.write", {"path": "report.txt"}, context, approved=True)
        assert missing.is_error and not _calls
        context = replace(context, approval_operation_keys=preflight.approval_operation_keys)
    result = await executor.execute_for_runtime("regression.write", {"path": "report.txt"}, context, approved=approved)
    assert result.is_error is denied
    assert _calls == ([] if denied or (approval_required and not approved) else [str(Path.cwd() / "report.txt")])


def test_execution_binding_reads_legacy_payload_without_policy_ceiling():
    payload = {
        "workspace_root": None, "artifact_root": None, "allowed_tool_names": [],
        "credential_refs": [], "file_guard_required": False,
    }
    assert ExecutionBinding.from_dict(payload).policy_ceiling == ()


def test_migration_replay_ignores_mutated_business_database_bytes(tmp_path: Path):
    fixture = Path(__file__).parent / "fixtures" / "pa5_legacy" / "data" / "session-success"
    sessions = tmp_path / "sessions"
    shutil.copytree(fixture, sessions / "session-success")
    runtime = tmp_path / "runtime"
    database = tmp_path / "business.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE evidence (value TEXT)")
        connection.execute("INSERT INTO evidence VALUES ('initial')")
    config = tmp_path / "config.yaml"
    config.write_text(
        f"session:\n  directory: {sessions.as_posix()}\nruntime:\n  directory: {runtime.as_posix()}\n"
        f"personal_tasks:\n  database_path: {database.as_posix()}\n",
        encoding="utf-8",
    )

    migrate(str(config), apply=True)
    manifest = json.loads((runtime / "migration_manifest.json").read_text(encoding="utf-8"))
    assert manifest["database_files"][database.name]
    with sqlite3.connect(database) as connection:
        connection.execute("INSERT INTO evidence VALUES ('normal business activity')")

    assert migrate(str(config), apply=True)["run_count"] == 1
