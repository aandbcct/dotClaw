"""v8 历史升级前检查旧固定前台，不能靠迁移猜测或删除未收尾工作。"""

import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3

from ...runtime.application.ports import RunRepository
from ...runtime.domain.scope import RunScope, RunScopeKind
from ..service import ASSISTANT_SESSION_ID


def _version(db_path: Path) -> int:
    # 预检只查询版本。允许 SQLite 回滚异常退出遗留的未提交事务，但不得创建新库。
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True)) as connection:
        return connection.execute("PRAGMA user_version").fetchone()[0]


async def preflight_history_upgrade(db_path: Path, runs: RunRepository) -> None:
    """只在已有数据库升级v8之前阻止旧前台及其委派后代未终结或待提交。"""
    if not db_path.is_file() or await asyncio.to_thread(_version, db_path) >= 8:
        return
    records = await runs.list_runs()
    legacy_scope = RunScope(RunScopeKind.ASSISTANT, "personal", f"chat:{ASSISTANT_SESSION_ID}")
    family = {run.run_id for run in records if run.projection_session_id == ASSISTANT_SESSION_ID or run.scope == legacy_scope}
    # 只沿已确认的旧前台关系查后代，不把后台来源引用或跟进scope当成前台。
    while True:
        descendants = {run.run_id for run in records if run.parent_run_id in family or run.root_run_id in family}
        if descendants <= family:
            break
        family.update(descendants)
    blocked = []
    for run in records:
        if run.run_id not in family:
            continue
        if (not run.state.is_ended()
                or await runs.has_pending_success_commit(run.scope, run.run_id)
                or await runs.has_pending_cancellation_commit(run.scope, run.run_id)):
            blocked.append(run.run_id)
    if blocked:
        raise RuntimeError("升级v8历史前必须先用旧版本停止或放弃旧助理前台并完成提交收尾；本次未迁移数据库。未收尾运行：" + ", ".join(blocked))
