"""同进程文件工具的路径锁与后台版本观察。"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..background.artifacts import BackgroundArtifactService


def is_managed_artifact(workspace: Path, target: Path) -> bool:
    """按后台目录结构识别本次和历史产物，Windows 路径忽略大小写。"""
    if not target.is_relative_to(workspace):
        return False
    parts = target.relative_to(workspace).parts
    return len(parts) >= 5 and tuple(os.path.normcase(parts[i]) for i in (0, 2, 4)) == (
        "jobs", "executions", "artifacts",
    )


class FileAccessGuard:
    """让受控文件工具在同一路径上串行，并记录后台本次运行读到的原字节版本。"""

    def __init__(self) -> None:
        self.artifacts: BackgroundArtifactService | None = None
        self._locks: dict[str, threading.RLock] = {}
        self._versions: dict[tuple[str, str], str] = {}
        self._mutex = threading.Lock()

    @staticmethod
    def _key(path: Path) -> str:
        resolved = str(path.resolve(strict=False))
        return os.path.normcase(resolved)

    def lock(self, path: Path) -> threading.RLock:
        key = self._key(path)
        with self._mutex:
            return self._locks.setdefault(key, threading.RLock())

    def observe(self, run_id: str, path: Path, raw: bytes) -> str:
        digest = hashlib.sha256(raw).hexdigest()
        with self._mutex:
            self._versions[(run_id, self._key(path))] = digest
        return digest

    def expected(self, run_id: str, path: Path) -> str | None:
        with self._mutex:
            return self._versions.get((run_id, self._key(path)))

    def write_keys(
        self, run_id: str, path: Path, raw: bytes, original: tuple[str, ...] | None,
    ) -> tuple[str, ...]:
        """首次提审必须有当前原稿的读取依据，后续只比对持久化的原键。"""
        with self.lock(path):
            if path.resolve() != path:
                raise ValueError("file_changed：文件路径已被重定向，请重新读取")
            if original == ():
                raise ValueError("原审批缺少文件版本依据，请重新读取并提出新调用")
            try:
                with path.open("rb") as stream:
                    current = hashlib.file_digest(stream, "sha256").hexdigest()
            except FileNotFoundError:
                current = "missing"
            if original is None:
                expected = self.expected(run_id, path)
                if current != (expected or "missing"):
                    raise ValueError("file_changed：文件未读取或自读取后已变化，请重新读取")
            keys = (json.dumps(
                ["file.write", self._key(path), current, hashlib.sha256(raw).hexdigest()],
                ensure_ascii=False, separators=(",", ":"),
            ),)
            if original is not None and keys != original:
                raise ValueError("file_changed：原审批缺少版本依据或文件、拟写内容已变化，请重新读取并提出新调用")
            return keys

    @staticmethod
    def atomic_write(path: Path, raw: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except BaseException:
            if os.path.exists(temporary):
                os.unlink(temporary)
            raise
