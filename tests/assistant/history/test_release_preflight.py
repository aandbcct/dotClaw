"""发布预检只读、阻断旧活动前台；仅编写，未运行。"""

import ast
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.assistant.history.release import preflight_history_upgrade
from dotclaw.bootstrap.session_interaction import SessionInteractionService, ReservedAssistantSessionError
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.runtime.domain.state import AgentRunState, Created, Ended, RunOutcome


def fixture_database(path, version=7):
    with sqlite3.connect(path) as connection:
        connection.execute(f"PRAGMA user_version={version}")


def run_record(run_id="old-front", *, ended=False, parent=None, root=None, kind=RunScopeKind.ASSISTANT, context="chat:personal-assistant", projection="personal-assistant"):
    return SimpleNamespace(run_id=run_id, projection_session_id=projection,
        scope=RunScope(kind, "personal" if kind is RunScopeKind.ASSISTANT else run_id, context),
        parent_run_id=parent, root_run_id=root,
        state=AgentRunState(Ended(RunOutcome.COMPLETED) if ended else Created()))


def repository(records, *, success=False, cancellation=False):
    return SimpleNamespace(list_runs=AsyncMock(return_value=tuple(records)),
        has_pending_success_commit=AsyncMock(return_value=success),
        has_pending_cancellation_commit=AsyncMock(return_value=cancellation))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["active", "success_commit", "cancel_commit"])
async def test_old_frontend_blocks_upgrade_without_changing_database(tmp_path, mode):
    path = tmp_path / "v7.sqlite3"
    fixture_database(path)
    runs = repository([run_record(ended=mode != "active")], success=mode == "success_commit", cancellation=mode == "cancel_commit")
    with pytest.raises(RuntimeError, match="先用旧版本.*旧助理前台"):
        await preflight_history_upgrade(path, runs)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 7
        assert connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []


@pytest.mark.asyncio
async def test_unfinished_delegation_descendant_blocks_old_frontend_release(tmp_path):
    path = tmp_path / "v7.sqlite3"
    fixture_database(path)
    root = run_record(ended=True)
    child = run_record("child", parent=root.run_id, root=root.run_id, context="child-context", projection=None)
    with pytest.raises(RuntimeError, match="child"):
        await preflight_history_upgrade(path, repository([root, child]))


@pytest.mark.asyncio
async def test_followup_background_and_workbench_do_not_block_history_upgrade(tmp_path):
    path = tmp_path / "v7.sqlite3"
    fixture_database(path)
    records = [run_record(ended=True),
        run_record("followup", context="followup:check", projection=None),
        run_record("background", kind=RunScopeKind.BACKGROUND, context="execution", projection=None),
        run_record("workbench", kind=RunScopeKind.SESSION, context="workbench", projection="workbench")]
    await preflight_history_upgrade(path, repository(records))


@pytest.mark.asyncio
async def test_fresh_or_already_v8_database_does_not_scan_old_runtime(tmp_path):
    path = tmp_path / "data.sqlite3"
    runs = repository([run_record()])
    await preflight_history_upgrade(path, runs)
    assert not path.exists()
    fixture_database(path, 8)
    await preflight_history_upgrade(path, runs)
    runs.list_runs.assert_not_awaited()


def test_host_calls_release_preflight_before_database_and_session_mutations():
    path = Path(__file__).parents[3] / "src/dotclaw/bootstrap/application_host.py"
    module = ast.parse(path.read_text(encoding="utf-8"))
    host = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == "ApplicationHost")
    initialize = next(node for node in host.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "initialize")
    calls = [node for node in ast.walk(initialize) if isinstance(node, ast.Call)]
    preflight = next(node.lineno for node in calls if isinstance(node.func, ast.Name) and node.func.id == "preflight_history_upgrade")
    database = next(node.lineno for node in calls if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "task_repository" and node.func.attr == "initialize")
    session_write = next(node.lineno for node in calls if isinstance(node.func, ast.Attribute) and node.func.attr == "bind_missing_models")
    assert preflight < database and preflight < session_write


@pytest.mark.asyncio
async def test_normal_session_adapter_rejects_reserved_id_before_reading_files():
    manager = SimpleNamespace(load=AsyncMock())
    service = SessionInteractionService(manager, SimpleNamespace(), SimpleNamespace(), chat_models=("model",))
    with pytest.raises(ReservedAssistantSessionError):
        await service.submit("personal-assistant", "不能重建旧入口")
    with pytest.raises(ReservedAssistantSessionError):
        await service.switch_model("personal-assistant", "model")
    manager.load.assert_not_awaited()
