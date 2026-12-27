"""J05、J10–J13。通过实际命令分派和本机临时目录验证离线维护。"""

import json
import shutil
import sqlite3
import tomllib
from contextlib import closing
from pathlib import Path

import pytest

from dotclaw.bootstrap.storage_lock import acquire_storage
from dotclaw.operations import backup
from dotclaw.operations.__main__ import main
from dotclaw.operations.inventory import PROGRAM, Installation, MaintenanceError, digest

ROOT = Path(__file__).parents[2]


def test_packaged_version_matches_source():
    # 桌面发行物只复制 Python 源码，不依赖安装元数据或项目文件。
    with (ROOT / "pyproject.toml").open("rb") as stream:
        assert PROGRAM == tomllib.load(stream)["project"]["version"]


def _command(capsys, config, *args, expected=0):
    assert main(["--config", str(config), *map(str, args)]) == expected
    output = capsys.readouterr()
    assert "private" not in output.out + output.err
    result = json.loads(output.out)
    assert result["checked_at"]
    return result


def test_doctor_has_no_default_creation_or_secret_output(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    assert _command(capsys, config, "doctor", expected=1)["blockers"] == ["config_missing"]
    assert not list(tmp_path.iterdir())
    for bad in ("session: [private", "runtime: {directory: ''}", "llm: private", "null"):
        config.write_text(bad, encoding="utf-8")
        assert _command(capsys, config, "doctor", expected=1)["next"] == "check_config"
    config.write_text("tools:\n  policy:\n    rules:\n      private: private\n", encoding="utf-8")
    result = _command(capsys, config, "doctor", expected=1)
    assert result["blockers"] == ["business_missing"]
    assert {c["component"] for c in result["checks"] if c["state"] == "disabled"} == {"memory", "model"}
    assert list(tmp_path.iterdir()) == [config]
    router = tmp_path / "model_router_config.yaml"
    router.write_text("providers: {demo: {api_key: private}}\nmodels: {chat: {provider: demo}}", encoding="utf-8")
    result = _command(capsys, config, "doctor", expected=1)
    assert result["blockers"] == ["router_invalid"] and result["next"] == "check_config"


def test_doctor_checks_chat_routes_without_expanding_credentials(installation, current, capsys, monkeypatch):
    from dotclaw.common import utils

    def forbidden(*args):
        pytest.fail("诊断不展开凭据")

    monkeypatch.setattr(utils, "expand_env_vars", forbidden)
    path = installation.root / "model_router_config.yaml"
    valid = ("providers: {demo: {driver: openai_chat_completions, api_key: '${SECRET}'}}\n"
             "models: {chat: {provider: demo, status: active}}\n"
             "purposes: {chat: {priority: [{model: chat}]}}\n")
    for bad in (valid.replace("{model: chat}", "private"), valid.replace("active", "disabled"),
                valid.replace("api_key:", "rate_limit: 1, api_key:"),
                valid.replace("api_key:", "circuit_breaker: null, api_key:"),
                valid.replace("api_key:", "rate_limit: {requests_per_minute: '5'}, api_key:"),
                valid.replace("api_key:", "circuit_breaker: {failure_threshold: '1'}, api_key:"),
                valid.replace("api_key:", "circuit_breaker: {cooldown_seconds: .inf}, api_key:"),
                valid.replace("api_key:", "circuit_breaker: {half_open_max: false}, api_key:"),
                valid.replace("{model: chat}", "{model: unknown}")):
        path.write_text(bad, encoding="utf-8")
        assert _command(capsys, installation.config_path, "doctor", expected=1)["blockers"] == ["router_invalid"]
    path.write_text(valid.replace("api_key:", "rate_limit: {requests_per_minute: 0}, "
                                  "circuit_breaker: {failure_threshold: 0, cooldown_seconds: 0.5, half_open_max: 1}, "
                                  "api_key:"), encoding="utf-8")
    result = _command(capsys, installation.config_path, "doctor")
    assert {"component": "model", "state": "configured_unverified"} in result["checks"]


def test_maintenance_commands_are_separate_and_reversible(installation, current, tmp_path, capsys):
    path = installation.config_path
    saved = tmp_path / "saved"
    staged = tmp_path / "staged"
    before = digest(installation.database)
    assert _command(capsys, path, "doctor")["exclusive"] is False
    assert _command(capsys, path, "backup", "inspect")["estimated_bytes"] > 0
    with acquire_storage(installation.database):
        assert _command(capsys, path, "backup", "create", "--to", saved, expected=1)["blockers"] == ["storage_in_use"]
    assert not saved.exists()
    created = _command(capsys, path, "backup", "create", "--to", saved)
    (installation.state / "verified.json").unlink()
    checked = _command(capsys, path, "backup", "verify", "--from", saved, "--register")
    restored = _command(capsys, path, "restore", "stage", "--from", saved, "--to", staged)
    assert restored["snapshot_id"] == checked["snapshot_id"] == created["snapshot_id"]
    assert restored["version_match"] and restored["target_schema"] == 13 and restored["same_installation"]
    assert restored["impact"] == "isolated_only" and "confirm" not in restored
    assert restored["mapping"]["business"] == {
        "target": str(installation.database), "staged": "data/business", "action": "replace"}
    assert restored["mapping"]["cards"]["action"] == "keep_current"
    assert restored["unfinished"]["pending"]["delivery"] == 0 and not restored["unfinished"]["reconciled"]
    assert before == digest(installation.database)
    review = _command(capsys, path, "restore", "review", "--staged", staged)
    changed = _command(capsys, path, "restore", "activate", "--staged", staged, "--confirm", review["confirm"])
    undo = _command(capsys, path, "restore", "review", "--rollback", changed["change"])
    _command(capsys, path, "restore", "rollback", "--change", changed["change"], "--confirm", undo["confirm"])


def test_desktop_mapping_uses_only_non_secret_binding(tmp_path, capsys, monkeypatch):
    resources = tmp_path / "resources"
    root = tmp_path / "desktop"
    workspace = tmp_path / "workspace"
    resources.mkdir()
    root.mkdir()
    template = resources / "config.example.yaml"
    shutil.copyfile(ROOT / "config.example.yaml", template)
    (root / "workspace.txt").write_text(str(workspace), encoding="utf-8")
    protected = root / "profile.bin"
    protected.write_bytes(b"private")
    original = Path.open

    def guard(self, *args, **kwargs):
        assert self != protected
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    install = Installation.read(template, desktop_root=root)
    assert install.database == root / "data/personal-assistant.sqlite3"
    assert install.sessions == root / "data/sessions"
    assert install.jobs == workspace / "dotclaw-background/jobs"
    assert install.config_path is None
    result = _command(capsys, template, "--desktop-root", root, "doctor", expected=1)
    assert result["blockers"] == ["business_missing"]
    assert not install.database.exists()


def test_incomplete_media_database_cannot_be_published(installation, current, tmp_path):
    path = installation.mutable["assistant_media"]
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE items(id,revision,original,parsed,turns)")
    with acquire_storage(installation.database) as owner, pytest.raises(MaintenanceError, match="media_schema"):
        backup.create(installation, tmp_path / "backup", owner)
    assert not (tmp_path / "backup").exists()


def test_session_and_assistant_media_are_isolated_sqlite_snapshots(installation, current, tmp_path):
    paths = [installation.sessions / "one/media.sqlite3", installation.mutable["assistant_media"]]
    for path in paths:
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE items(id TEXT PRIMARY KEY,name TEXT NOT NULL,revision INTEGER NOT NULL,
                       turns TEXT NOT NULL,notice TEXT NOT NULL,updated INTEGER NOT NULL,original BLOB,parsed TEXT)""")
            db.execute("INSERT INTO items VALUES('i','样本',2,'[]','',1,?,NULL)", (b"sample",))
            db.commit()
    with closing(sqlite3.connect(paths[0])) as db, acquire_storage(installation.database) as owner:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("INSERT INTO items VALUES('j','样本',3,'[]','',2,?,NULL)", (b"sample-2",))
        db.commit()
        result = backup.create(installation, tmp_path / "backup", owner)
    assert result["validation"]["counts"]["media"] == 3
    assert not any(name.endswith(("-shm", "-wal", "-journal")) for name in result["members"])
    staged = tmp_path / "staged"
    backup.stage(installation, tmp_path / "backup", staged)
    (staged / "data/assistant_media").write_bytes(b"broken")
    with pytest.raises(MaintenanceError, match="manifest_mismatch"):
        backup.verify(staged)
