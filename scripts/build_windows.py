"""在 Windows x64 项目环境中构建独立应用，无需终端用户安装 Python 或 Node。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT / "desktop"
CACHE = ROOT / ".venv"
PYTHON_ZIP = "https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip"
PYTHON_HASH = "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"
ENCODING = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
ENCODING_HASH = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"


def fetch(url: str, expected: str) -> Path:
    """复用本地下载，解包之前检查上游发布的 SHA-256。"""
    target = CACHE / url.rsplit("/", 1)[1]
    if not target.exists():
        with urllib.request.urlopen(url, timeout=60) as response, target.with_suffix(".part").open("wb") as output:
            shutil.copyfileobj(response, output)
        target.with_suffix(".part").replace(target)
    if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
        raise ValueError(f"文件校验失败，请移除后重新下载：{target}")
    return target


def stage(target: Path) -> None:
    """只复制发布清单中的资源，排除开发环境、用户配置和运行时目录。"""
    interpreter = target / ".venv" / "Scripts"
    with zipfile.ZipFile(fetch(PYTHON_ZIP, PYTHON_HASH)) as archive:
        archive.extractall(interpreter)
    (interpreter / "python314._pth").write_text(
        "python314.zip\n.\nLib/site-packages\nimport site\n", encoding="ascii",
    )
    site = interpreter / "Lib" / "site-packages"
    wheels = CACHE / "wheels"
    wheels.mkdir(exist_ok=True)
    requirements = [
        sys.executable, "-m", "pip", "--disable-pip-version-check",
    ]
    locked = [
        "--require-hashes", "--python-version", "3.14", "--only-binary=:all:",
        "-r", str(DESKTOP / "requirements.txt"),
    ]
    subprocess.run([*requirements, "download", *locked, "-d", str(wheels)], check=True)
    subprocess.run([
        *requirements, "install", *locked, "--no-index", "--find-links", str(wheels),
        "--no-compile", "--target", str(site),
    ], check=True)
    # pip 生成的命令入口含构建解释器路径。私有环境只通过 python.exe -m 启动。
    for command in (site / "bin").iterdir():
        command.unlink()
    (site / "bin").rmdir()
    for command in ("pythonwin/Pythonwin.exe", "win32/pythonservice.exe"):
        (site / command).unlink()
    source = ROOT / "src" / "dotclaw"
    for module in source.rglob("*.py"):
        destination = site / "dotclaw" / module.relative_to(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(module, destination)
    # Windows 通知依赖 C++ 运行库，使用 VS 允许随应用分发的 x64 CRT。
    vswhere = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
    installation = subprocess.check_output([
        vswhere, "-latest", "-products", "*", "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
        "-property", "installationPath", "-utf8",
    ], encoding="utf-8").strip()
    crt = sorted((Path(installation) / "VC/Redist/MSVC").glob("14.*/x64/Microsoft.VC*.CRT"))
    if not crt:
        raise FileNotFoundError("需要 Visual Studio 的 x64 VC++ 可分发运行库")
    for dll in crt[-1].glob("*.dll"):
        shutil.copyfile(dll, interpreter / dll.name)
    # tiktoken 约定的缓存文件名由下载地址生成，内容另以 SHA-256 校验。
    tokens = target / "tokens"
    tokens.mkdir()
    shutil.copyfile(fetch(ENCODING, ENCODING_HASH), tokens / hashlib.sha1(ENCODING.encode()).hexdigest())
    shutil.copyfile(ROOT / "config.example.yaml", target / "config.example.yaml")
    cards = target / "agents"
    cards.mkdir()
    tracked = subprocess.check_output(
        ["git", "ls-files", ".dotclaw/agentConfig/*.yaml"], cwd=ROOT, encoding="utf-8",
    ).splitlines()
    for name in tracked:
        shutil.copyfile(ROOT / name, cards / Path(name).name)
    if not (cards / "personal-assistant.yaml").exists():
        raise FileNotFoundError("安装资源缺少固定助理角色")
    (target / "runtime.json").write_text(json.dumps({"python": "3.14.11", "arch": "x64"}), encoding="utf-8")


def update_arguments() -> list[str]:
    """只有明确指定可信渠道并配齐签名材料时才生成更新包。"""
    endpoint = os.environ.get("DOTCLAW_UPDATE_URL")
    public_key = os.environ.get("DOTCLAW_UPDATE_PUBKEY")
    if endpoint is None and public_key is None:
        return []
    parsed = urlsplit(endpoint or "")
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("DOTCLAW_UPDATE_URL 必须是无登录信息的 HTTPS 地址")
    if not public_key or "TAURI_SIGNING_PRIVATE_KEY" not in os.environ:
        raise ValueError("请为更新渠道提供 DOTCLAW_UPDATE_PUBKEY 和 TAURI_SIGNING_PRIVATE_KEY")
    return ["--config", json.dumps({
        "bundle": {"createUpdaterArtifacts": True},
        "plugins": {"updater": {"pubkey": public_key, "requireSignedVersion": True}},
    })]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-only", action="store_true", help="仅准备安装资源，供本地调试使用")
    args = parser.parse_args()
    if Path(sys.executable).resolve() != (CACHE / "Scripts/python.exe").resolve():
        raise SystemExit("请使用本工作树的 .venv\\Scripts\\python.exe")
    updater = [] if args.runtime_only else update_arguments()
    os.environ.setdefault("CARGO_BUILD_JOBS", "1")
    os.environ.setdefault("RAYON_NUM_THREADS", "1")
    os.environ.setdefault("GOMAXPROCS", "1")
    output = DESKTOP / "runtime"
    with tempfile.TemporaryDirectory(dir=DESKTOP, prefix="build-") as directory:
        staging = Path(directory) / "runtime"
        stage(staging)
        if output.exists():
            if output.resolve() != DESKTOP.resolve() / "runtime" or (
                any(output.iterdir()) and not (output / "runtime.json").is_file()
            ):
                raise ValueError("拒绝覆盖非本脚本生成的 runtime 目录")
            shutil.rmtree(output)
        staging.replace(output)
    if args.runtime_only:
        return
    frontend = ROOT / "frontend"
    subprocess.run(["npm.cmd", "ci", "--no-audit", "--no-fund"], cwd=frontend, check=True)
    subprocess.run(["npm.cmd", "run", "build"], cwd=frontend, check=True)
    subprocess.run([
        "node", frontend / "node_modules/@tauri-apps/cli/tauri.js", "build", "--bundles", "nsis",
        *updater, "--", "--locked",
    ], cwd=DESKTOP, check=True)


if __name__ == "__main__":
    main()
