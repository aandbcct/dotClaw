"""沙箱的文件边界。只读入已许可的普通文件，只新建声明过的结果。"""

from __future__ import annotations

import hashlib
import ntpath
import os
import stat
from collections.abc import Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath

from ..capability import CapabilityBroker
from ..decorator import ToolPolicy
from ..file_access_guard import FileAccessGuard, is_managed_artifact
from ..policy import PolicyDecision, PolicyEngine, PolicyScope

INPUT_LIMIT = 16 * 1024 * 1024
OUTPUT_LIMIT = 10 * 1024 * 1024
TEXT_TYPES = {".csv": "text/csv", ".json": "application/json", ".txt": "text/plain", ".md": "text/markdown"}
MEDIA_TYPES = {
    **TEXT_TYPES,
    ".png": "image/png", ".jpg": "image/jpeg", ".pdf": "application/pdf",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def relative_file(value: str, *, flat: bool = False) -> Path:
    """输入可含子目录，导出只能使用跨平台有效的单一文件名。"""
    parts = value.replace("\\", "/").split("/")
    if (not value or len(value) > 240 or PureWindowsPath(value).anchor or PurePosixPath(value).anchor
            or (flat and len(parts) != 1)
            or any(part in {"", ".", ".."} or part.endswith((" ", ".")) or ntpath.isreserved(part)
                   or any(ch in '<>:"|?*' or ord(ch) < 32 for ch in part) for part in parts)):
        raise ValueError("无效的工作区相对路径或输出文件名")
    return Path(*parts)


def require_file_policy(
    target: Path, profile: ToolPolicy, scopes: Sequence[PolicyScope], broker: CapabilityBroker, engine: PolicyEngine,
) -> PolicyDecision:
    """对同一个绝对目标逐一应用现行和冻结策略，拒绝路径重定向。"""
    decision = PolicyDecision.ALLOW
    for scope in scopes:
        request = broker._file_request(profile, str(target), scope.workspace_root, "path")
        root = Path(scope.workspace_root).expanduser().resolve()
        if (request.escaped or not target.is_relative_to(root) or request.absolute_path != str(target)
                or request.normalized_path != target.relative_to(root).as_posix() or target.resolve() != target):
            raise PermissionError("文件路径发生重定向")
        outcome = engine.evaluate([request], scope)
        if outcome.decision is PolicyDecision.DENY:
            raise PermissionError("文件违反工作区资源策略")
        if outcome.decision is PolicyDecision.ASK:
            decision = PolicyDecision.ASK
    return decision


def read_regular(source: Path, limit: int) -> bytes:
    """限长打开同一文件，拒绝重定向、硬链接、管道及读取中发生的替换。"""
    before = source.lstat()
    if (source.resolve(strict=True) != source or not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1 or before.st_size > limit):
        raise ValueError("输入文件类型、链接或大小不符合要求")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(source, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened) or opened.st_nlink != 1:
            raise PermissionError("文件版本已变化")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if (len(data) != before.st_size or after.st_size != len(data) or before.st_mtime_ns != after.st_mtime_ns
            or source.resolve() != source or not os.path.samestat(source.lstat(), after) or after.st_nlink != 1):
        raise PermissionError("文件版本已变化")
    return data


def input_snapshot(
    source: Path, guard: FileAccessGuard, limit: int, expected: str | None,
) -> bytes:
    """在共享文件锁内取得实际送入容器的字节，禁止绕过后台产物登记。"""
    if any(is_managed_artifact(root, source) for root in source.parents):
        raise PermissionError("不允许从托管产物目录直接导入")
    with guard.lock(source):
        data = read_regular(source, limit)
        if expected is not None and hashlib.sha256(data).hexdigest() != expected:
            raise PermissionError("输入内容与授权版本不符")
        return data


def publish(target: Path, data: bytes, guard: FileAccessGuard) -> None:
    """只在本任务结果目录排他新建，写入失败不留下半个文件。"""
    with guard.lock(target):
        if target.resolve() != target:
            raise PermissionError("结果目录被重定向")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.parent.resolve(strict=True) != target.parent:
            raise PermissionError("结果目录被重定向")
        stream = target.open("xb")
        try:
            with stream:
                stream.write(data)
        except OSError:
            target.unlink()
            raise
