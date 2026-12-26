"""仅在显式授权时安装内置目录指定的本地服务。"""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shutil
import sys

from .contracts import ConnectorError, Spec


_NAME = r"[a-zA-Z0-9][a-zA-Z0-9._-]*"
_PINS = {
    "npm": rf"(?:@{_NAME}/)?{_NAME}@[0-9]+\.[0-9]+\.[0-9]+",
    "uv": rf"{_NAME}==[0-9]+(?:\.[0-9]+)+",
}
_INVALID = "本地服务安装信息无效，请检查内置目录"
_MISSING = "本地服务未安装或版本不匹配，请重新安装"
_FAILED = "本地服务安装失败，请检查运行环境和网络"


def _directory(root: Path, spec: Spec) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", spec.id):
        raise ConnectorError(_INVALID)
    directory = root.resolve() / f"package-{spec.id}"
    if directory.resolve() != directory:
        raise ConnectorError(_INVALID)
    return directory


def _tool(name: str) -> Path:
    # 仅查找宿主 PATH 的绝对目录，排除当前工作目录和 Windows 批处理文件。
    filename = name + ".exe" if os.name == "nt" else name
    for folder in os.get_exec_path():
        path = Path(folder) / filename
        if path.is_absolute() and path.parent.resolve() != Path.cwd().resolve():
            if path.is_file() and os.access(path, os.X_OK):
                return path.resolve()
    raise ConnectorError("缺少本地服务运行环境，请检查 Node.js、npm 或 uv")


async def _run(directory: Path, *argv: str | Path) -> None:
    process = await asyncio.create_subprocess_exec(
        *map(str, argv), cwd=directory, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(180):
            if await process.wait():
                raise ConnectorError(_FAILED)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise


async def _install(directory: Path, spec: Spec) -> None:
    if spec.kind == "npm":
        if os.name == "nt":
            node = _tool("node")
            npm = [node, node.parent / "node_modules/npm/bin/npm-cli.js"]
        else:
            npm = [_tool("npm")]
        await _run(directory, *npm, "install", "--prefix", directory, "--ignore-scripts",
                   "--no-audit", "--no-fund", "--no-save", spec.package)
    else:
        uv = _tool("uv")
        await _run(directory, uv, "venv", "--no-project", "--python", sys.executable, directory)
        python = directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        await _run(directory, uv, "pip", "install", "--python", python, spec.package)


def _launch(directory: Path, spec: Spec) -> tuple[str, list[str]]:
    if spec.kind == "uv":
        entry = directory / (f"Scripts/{spec.command}.exe" if os.name == "nt" else f"bin/{spec.command}")
        if not entry.resolve().is_relative_to(directory) or not entry.is_file() or not os.access(entry, os.X_OK):
            raise ConnectorError(_MISSING)
        return str(entry), []

    # 直接交给 Node 运行，避免通过 .cmd 包装脚本解释用户参数。
    name, version = spec.package.rsplit("@", 1)
    package = directory / "node_modules" / name
    manifest = package / "package.json"
    if package.resolve() != package or manifest.resolve() != manifest or not manifest.is_file():
        raise ConnectorError(_MISSING)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("name") != name or data.get("version") != version:
        raise ConnectorError(_INVALID)
    bins = data.get("bin")
    if isinstance(bins, str):
        bins = {package.name: bins}
    script = bins.get(spec.command) if isinstance(bins, dict) else None
    if not isinstance(script, str) or Path(script).anchor:
        raise ConnectorError(_INVALID)
    entry = (package / script).resolve()
    if not entry.is_relative_to(package) or not entry.is_file():
        raise ConnectorError(_INVALID)
    return str(_tool("node")), [str(entry)]


def _validate(spec: Spec) -> None:
    if (spec.kind not in _PINS or not re.fullmatch(_PINS[spec.kind], spec.package)
            or not re.fullmatch(_NAME, spec.command)):
        raise ConnectorError(_INVALID)


def _slot(record: Path) -> tuple[Path, str]:
    if record.resolve() != record:
        raise ConnectorError(_INVALID)
    slot, pin = record.read_text(encoding="utf-8").splitlines()
    directory = record.parent / slot
    if slot not in ("a", "b") or directory.resolve() != directory:
        raise ConnectorError(_INVALID)
    return directory, pin


def activate(root: Path, spec: Spec, command: str, prefix: list[str]) -> None:
    """握手和工具检查通过后，仅切换与实际启动入口一致的候选槽。"""
    _validate(spec)
    try:
        home = _directory(root, spec)
        current = home / "current"
        pending = home / "pending"
        entry = Path(prefix[0] if prefix else command)
        for record in (current, pending):
            if not record.exists():
                continue
            directory, pin = _slot(record)
            if pin != spec.package or not entry.is_relative_to(directory):
                continue
            if _launch(directory, spec) != (command, prefix):
                raise ConnectorError(_INVALID)
            if record == pending:
                pending.replace(current)
            return
        raise ConnectorError(_INVALID)
    except (OSError, ValueError, RecursionError):
        raise ConnectorError(_FAILED) from None


async def prepare(
    root: Path, spec: Spec, *, update: bool = False, install: bool = True, stage: bool = False,
    reuse_active: bool = False,
) -> tuple[str, list[str]]:
    """管理层串行调用。活动安装先保留候选位置，断开更新直接切换。"""
    _validate(spec)
    try:
        home = _directory(root, spec)
        current = home / "current"
        if current.resolve() != current:
            raise ConnectorError(_INVALID)
        active = None
        if current.exists():
            active, pin = _slot(current)
            if reuse_active and not install and not update:
                # 只可复用同名包的已激活版本，绝不从磁盘记录构造安装命令。
                separator = "@" if spec.kind == "npm" else "=="
                if pin.rpartition(separator)[0] != spec.package.rpartition(separator)[0]:
                    raise ConnectorError(_INVALID)
                spec = replace(spec, package=pin)
                _validate(spec)
            if not update and pin == spec.package:
                return _launch(active, spec)
        if not install:
            raise ConnectorError(_MISSING)

        slot = "b" if active == home / "a" else "a"
        target = home / slot
        if target.resolve() != target:
            raise ConnectorError(_INVALID)
        pending = home / "pending"
        pending.unlink(missing_ok=True)
        if target.exists():
            await asyncio.to_thread(shutil.rmtree, target)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        home.mkdir(mode=0o700, exist_ok=True)
        target.mkdir(mode=0o700)
        await _install(target, spec)
        launch = _launch(target, spec)
        with pending.open("x", encoding="utf-8") as out:
            out.write(f"{slot}\n{spec.package}")
        if not stage:
            pending.replace(current)
        return launch
    except (OSError, ValueError, RecursionError):
        raise ConnectorError(_FAILED if install else _MISSING) from None


async def uninstall(root: Path, spec: Spec) -> None:
    """只清理该服务的两个安装位置及其切换记录。"""
    try:
        home = _directory(root, spec)
        if home.exists():
            await asyncio.to_thread(shutil.rmtree, home)
    except OSError:
        raise ConnectorError("清理本地服务失败，请关闭占用程序后重试") from None
