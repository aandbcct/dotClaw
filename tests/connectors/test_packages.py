"""离线构造发行包布局，不调用真实包管理器。"""

from dataclasses import replace
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from dotclaw.connectors import packages
from dotclaw.connectors.contracts import ConnectorError, Spec


_NPM = Spec("demo", "示例", "测试", "", "npm", package="@scope/demo@1.2.3", command="serve")
_UV = Spec("notes", "笔记", "测试", "", "uv", package="notes==1.2.3", command="notes")


@pytest.fixture
def installer(monkeypatch, tmp_path):
    calls = []

    async def run(directory, *argv):
        calls.append(argv)
        if "--ignore-scripts" in argv:
            name, version = argv[-1].rsplit("@", 1)
            package = directory / "node_modules" / name
            package.mkdir(parents=True)
            manifest = {"name": name, "version": version, "bin": {"serve": "./server.js"}}
            (package / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
            (package / "server.js").touch()
        elif "pip" in argv:
            entry = directory / ("Scripts/notes.exe" if os.name == "nt" else "bin/notes")
            entry.parent.mkdir()
            entry.touch(mode=0o755)

    monkeypatch.setattr(packages, "_tool", lambda name: tmp_path / name)
    monkeypatch.setattr(packages, "_run", run)
    return calls


async def test_scoped_package_reuse_and_update(tmp_path, installer):
    spec = replace(_NPM, args=("{key}",))
    first = await packages.prepare(tmp_path, spec)
    node, prefix = first
    assert node == str(tmp_path / "node")
    assert len(prefix) == 1 and Path(prefix[0]).is_absolute()
    assert Path(prefix[0]).name == "server.js"
    assert "--ignore-scripts" in installer[0] and installer[0][-1] == spec.package
    assert await packages.prepare(tmp_path, spec, install=False) == first
    assert len(installer) == 1
    second = await packages.prepare(tmp_path, spec, update=True)
    assert second != first and len(installer) == 2
    assert await packages.prepare(tmp_path, spec, install=False) == second


@pytest.mark.parametrize("spec", [_NPM, _UV])
async def test_stage_waits_for_approval_and_reuses_active(tmp_path, installer, spec):
    first = await packages.prepare(tmp_path, spec, stage=True)
    with pytest.raises(ConnectorError):
        await packages.prepare(tmp_path, spec, install=False)
    packages.activate(tmp_path, spec, *first)
    candidate = await packages.prepare(tmp_path, spec, update=True, stage=True)
    assert candidate != first

    # 握手或工具白名单检查失败时，重连和同版安装仍选择旧槽。
    assert await packages.prepare(tmp_path, spec, install=False) == first
    reused = await packages.prepare(tmp_path, spec, stage=True)
    assert reused == first
    packages.activate(tmp_path, spec, *reused)
    assert await packages.prepare(tmp_path, spec, install=False) == first

    command, prefix = candidate
    with pytest.raises(ConnectorError):
        packages.activate(tmp_path, spec, command, [*prefix, "unexpected"])
    with pytest.raises(ConnectorError):
        packages.activate(tmp_path, spec, command + ".other", prefix)
    assert await packages.prepare(tmp_path, spec, install=False) == first
    packages.activate(tmp_path, spec, *candidate)
    assert await packages.prepare(tmp_path, spec, install=False) == candidate


async def test_restore_tracks_atomic_slot_not_authorization_version(tmp_path, installer):
    first = await packages.prepare(tmp_path, _NPM)
    newer = replace(_NPM, package="@scope/demo@2.0.0")
    second = await packages.prepare(tmp_path, newer, update=True, stage=True)
    assert await packages.prepare(tmp_path, newer, install=False, reuse_active=True) == first
    packages.activate(tmp_path, newer, *second)
    assert await packages.prepare(tmp_path, _NPM, install=False, reuse_active=True) == second
    with pytest.raises(ConnectorError):
        await packages.prepare(tmp_path, replace(_NPM, package="different@1.0.0"), install=False, reuse_active=True)
    assert len(installer) == 2


async def test_candidate_must_match_version_and_still_exist(tmp_path, installer):
    old = await packages.prepare(tmp_path, _UV)
    newer = replace(_UV, package="notes==1.2.4")
    candidate = await packages.prepare(tmp_path, newer, update=True, stage=True)
    with pytest.raises(ConnectorError):
        packages.activate(tmp_path, _UV, *candidate)
    Path(candidate[0]).unlink()
    with pytest.raises(ConnectorError):
        packages.activate(tmp_path, newer, *candidate)
    assert await packages.prepare(tmp_path, _UV, install=False) == old


async def test_uv_isolated_and_uninstall_scoped(tmp_path, installer):
    command, prefix = await packages.prepare(tmp_path, _UV)
    assert Path(command).is_relative_to(tmp_path) and not prefix
    assert installer[0][1] == "venv"
    assert installer[1][1:4] == ("pip", "install", "--python")
    assert installer[1][-1] == _UV.package
    other = await packages.prepare(tmp_path, _NPM)
    record = tmp_path / "notes.bin"
    record.touch()
    await packages.uninstall(tmp_path, _UV)
    await packages.uninstall(tmp_path, _UV)
    assert not Path(command).exists() and record.exists()
    assert await packages.prepare(tmp_path, _NPM, install=False) == other


async def test_failed_update_preserves_active_and_hides_error(tmp_path, installer, monkeypatch):
    original = await packages.prepare(tmp_path, _NPM)
    monkeypatch.setattr(packages, "_run", AsyncMock(side_effect=OSError("private detail")))
    newer = replace(_NPM, package="@scope/demo@1.2.4")
    with pytest.raises(ConnectorError) as error:
        await packages.prepare(tmp_path, newer, update=True)
    assert "private detail" not in str(error.value)
    assert await packages.prepare(tmp_path, _NPM, install=False) == original
    with pytest.raises(ConnectorError):
        await packages.prepare(tmp_path, newer, install=False)
    packages._run.assert_awaited_once()


@pytest.mark.parametrize("spec", [
    replace(_NPM, package="demo@latest"), replace(_NPM, package="demo@1.2.3&whoami"),
    replace(_NPM, command="../other"), replace(_NPM, id="../other"),
    replace(_UV, package="notes>=1.0"), replace(_UV, package="notes==1.*"),
])
async def test_reject_before_install(tmp_path, installer, spec):
    with pytest.raises(ConnectorError):
        await packages.prepare(tmp_path, spec)
    assert not installer


async def test_missing_never_bootstraps_and_bin_cannot_escape(tmp_path, installer):
    with pytest.raises(ConnectorError):
        await packages.prepare(tmp_path, _NPM, install=False)
    assert not installer
    _, prefix = await packages.prepare(tmp_path, _NPM)
    package = Path(prefix[0]).parent
    (package.parent / "outside.js").touch()
    manifest = package / "package.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["bin"]["serve"] = "../outside.js"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ConnectorError):
        await packages.prepare(tmp_path, _NPM, install=False)
    assert len(installer) == 1
