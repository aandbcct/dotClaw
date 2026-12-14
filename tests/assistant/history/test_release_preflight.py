"""发布预检只查询版本，允许 SQLite 自行恢复崩溃事务，并阻断旧活动前台。"""

import ast
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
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
async def test_hot_journal_is_rolled_back_before_checking_old_frontend(tmp_path):
    path = tmp_path / "interrupted.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA user_version=7")
        connection.execute("CREATE TABLE sample(value BLOB)")
        connection.executemany("INSERT INTO sample VALUES (?)", [(b"a" * 3000,)] * 48)
        connection.commit()

    # 限制页缓存，让未提交页实际写入主库，随后仅由隔离子进程自行退出。
    child = subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode=DELETE")
db.execute("PRAGMA cache_size=2")
db.execute("PRAGMA cache_spill=ON")
db.execute("BEGIN IMMEDIATE")
db.execute("PRAGMA user_version=10")
db.execute("UPDATE sample SET value=?", (b"b" * 3000,))
os._exit(73)
""", str(path)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert child.returncode == 73
    assert Path(str(path) + "-journal").is_file()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as readonly:
        with pytest.raises(sqlite3.OperationalError) as failure:
            readonly.execute("PRAGMA user_version")
        assert failure.value.sqlite_errorcode & 0xFF == sqlite3.SQLITE_READONLY

    with pytest.raises(RuntimeError, match="先用旧版本.*旧助理前台"):
        await preflight_history_upgrade(path, repository([run_record()]))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as restored:
        assert restored.execute("PRAGMA user_version").fetchone()[0] == 7
        assert restored.execute("SELECT count(*) FROM sample WHERE value=?", (b"a" * 3000,)).fetchone()[0] == 48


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
