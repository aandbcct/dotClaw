"""检查桌面发行入口的签名边界，不初始化打包器或访问发布渠道。"""

import json
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from scripts.build_windows import update_arguments


def test_no_channel_is_an_unsigned_local_build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOTCLAW_UPDATE_URL", raising=False)
    monkeypatch.delenv("DOTCLAW_UPDATE_PUBKEY", raising=False)
    assert update_arguments() == []


def test_channel_rejects_missing_keys_and_insecure_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOTCLAW_UPDATE_PUBKEY", raising=False)
    monkeypatch.delenv("TAURI_SIGNING_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("DOTCLAW_UPDATE_URL", "https://updates.invalid/latest.json")
    with pytest.raises(ValueError, match="PUBKEY"):
        update_arguments()
    monkeypatch.setenv("DOTCLAW_UPDATE_PUBKEY", "fixture-public-key")
    with pytest.raises(ValueError, match="PRIVATE_KEY"):
        update_arguments()
    monkeypatch.setenv("TAURI_SIGNING_PRIVATE_KEY", "not-a-real-key")
    flag, config = update_arguments()
    assert flag == "--config"
    assert json.loads(config)["bundle"]["createUpdaterArtifacts"]
    assert json.loads(config)["plugins"]["updater"]["requireSignedVersion"]
    assert "not-a-real-key" not in config
    for endpoint in ["http://updates.invalid/manifest", "https://user:secret@updates.invalid/manifest"]:
        monkeypatch.setenv("DOTCLAW_UPDATE_URL", endpoint)
        with pytest.raises(ValueError, match="HTTPS"):
            update_arguments()


def test_installer_and_webview_only_use_local_assets() -> None:
    desktop = Path(__file__).resolve().parents[2] / "desktop"
    config = json.loads((desktop / "tauri.conf.json").read_text(encoding="utf-8"))
    assert config["bundle"]["resources"] == ["runtime/"]
    assert config["bundle"]["windows"]["nsis"]["installMode"] == "currentUser"
    assert config["plugins"]["deep-link"]["desktop"]["schemes"] == ["dotclaw"]
    assert config["build"] == {"frontendDist": "../frontend/dist"}
    [capability] = config["app"]["security"]["capabilities"]
    assert capability["windows"] == ["main"]
    assert set(capability["permissions"]) == {"core:event:allow-listen", "core:event:allow-unlisten"}


def test_private_runtime_covers_gui_and_windows_dependencies() -> None:
    """界面和 Windows 直接依赖必须随私有环境分发，不能借用开发机已装的包。"""
    root = Path(__file__).resolve().parents[2]
    extras = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    pins = {}
    for line in (root / "desktop/requirements.txt").read_text(encoding="utf-8").splitlines():
        name, version = line.split()[0].split("==")
        pins[canonicalize_name(name)] = version
    for value in extras["gui"] + extras["windows"]:
        dependency = Requirement(value)
        if dependency.marker and not dependency.marker.evaluate({"sys_platform": "win32"}):
            continue
        version = pins.get(canonicalize_name(dependency.name))
        assert version is not None, f"私有运行环境缺少 {dependency.name}"
        assert version in dependency.specifier, f"{dependency.name}=={version} 不满足 {value}"
