"""全部样本从临时空目录创建，绝不从个人安装复制资料。"""

import json
import shutil
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from dotclaw.awareness.schema import migrate_v11
from dotclaw.operations.inventory import Installation
from dotclaw.operations.schema import migrate_v13
from dotclaw.personal_tasks.calendar_schema import migrate_v12
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


@pytest.fixture(autouse=True)
def offline_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture
def installation(tmp_path: Path) -> Installation:
    root = tmp_path / "project"
    root.mkdir()
    path = root / "config.yaml"
    path.write_text("session:\n  directory: ../sessions\nbackground:\n  workspace_root: ../workspace\n"
                    "skills:\n  directory: ../skills\n", encoding="utf-8")
    return Installation.read(path)


@pytest.fixture
def v12(installation: Installation) -> SqlitePersonalTaskRepository:
    timezone = ZoneInfo(installation.timezone)
    store = SqlitePersonalTaskRepository(installation.database, timezone)
    store._initialize_to_v10_sync()
    with closing(store._connect()) as db:
        migrate_v11(db, installation.database)
        migrate_v12(db, timezone)
    return store


@pytest.fixture
def current(v12: SqlitePersonalTaskRepository) -> SqlitePersonalTaskRepository:
    with closing(v12._connect()) as db:
        migrate_v13(db)
    return v12


@pytest.fixture
def legacy_source(installation):
    """提供可恢复的旧运行和原始角色，迁移时从真实角色计划冻结上下文槽位。"""
    fixture = Path(__file__).parents[1] / "runtime_v2/fixtures/pa5_legacy/data/session-ordinary"
    source = installation.sessions / fixture.name
    shutil.copytree(fixture, source)
    path = source / "agent_runs" / "run-ordinary" / "run.json"
    run = json.loads(path.read_bytes())
    run["policy"]["policy_data"]["system_prompt"] = "迁移样本"
    path.write_text(json.dumps(run), encoding="utf-8")
    template = Path(__file__).parents[2] / ".dotclaw/agentConfig/default.yaml"
    card = installation.root / ".dotclaw/agentConfig/fixture-agent.yaml"
    card.parent.mkdir(parents=True, exist_ok=True)
    card.write_text(template.read_text(encoding="utf-8").replace("agent_id: default", "agent_id: fixture-agent"),
                    encoding="utf-8")
    return source
