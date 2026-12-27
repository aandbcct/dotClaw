"""同进程文件工具的路径锁与运行版本观察。"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from contextlib import ExitStack, contextmanager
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
    """让受控文件工具在同一路径上串行，并记录本次运行读到的原字节版本。"""

    def __init__(self) -> None:
        self.artifacts: BackgroundArtifactService | None = None
        self._locks: dict[str, threading.RLock] = {}
        # 摘要可供移动和删除核对，改写内容还需读过这一版本的正文。
        self._versions: dict[tuple[str, str], tuple[str, bool]] = {}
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
        self.observe_digest(run_id, path, digest, content_read=True)
        return digest

    def observe_digest(self, run_id: str, path: Path, digest: str, *, content_read: bool = False) -> None:
        key = (run_id, self._key(path))
        with self._mutex:
            self._versions[key] = (digest, content_read or self._versions.get(key) == (digest, True))

    def expected(self, run_id: str, path: Path, *, require_content: bool = True) -> str | None:
        with self._mutex:
            version = self._versions.get((run_id, self._key(path)))
        return version[0] if version and (version[1] or not require_content) else None

    def forget(self, run_id: str, path: Path) -> None:
        with self._mutex:
            self._versions.pop((run_id, self._key(path)), None)

    def write_keys(
        self, run_id: str, path: Path, raw: bytes, original: tuple[str, ...] | None,
    ) -> tuple[str, ...]:
        """兼容已有 UTF-8 写入调用及四元审批键。"""
        return prepare_file_keys(
            "builtin.files.write_text", {"path": str(path), "content": raw.decode()}, self, run_id, original,
        )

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


MAX_FILE_SIZE = 10 * 1024 * 1024


def check_path(path: Path) -> None:
    if path.is_symlink() or path.is_junction() or path.resolve() != path:
        raise ValueError("file_changed：文件路径已被重定向，请重新读取")


def read_bytes(path: Path) -> bytes:
    if not path.is_file():
        raise ValueError("路径不是普通文件或文件不存在")
    with path.open("rb") as stream:
        raw = stream.read(MAX_FILE_SIZE + 1)
    if len(raw) > MAX_FILE_SIZE:
        raise ValueError(f"文件过大，超过限制 {MAX_FILE_SIZE} bytes")
    return raw


@contextmanager
def locked_file_change(
    name: str, args: dict[str, object], guard: FileAccessGuard | None,
    run_id: str, original: tuple[str, ...] | None,
):
    """审批和执行使用同一份字节快照，执行方在退出锁前提交变更。"""
    path = Path(str(args["path"])).absolute()
    destination = Path(str(args["destination"])).absolute() if name in (
        "builtin.files.move", "builtin.files.copy",
    ) else None
    paths = [path] if destination is None else [path, destination]
    with ExitStack() as stack:
        if guard:
            for target in sorted(paths, key=guard._key):
                stack.enter_context(guard.lock(target))
        for target in paths:
            check_path(target)
            if target == target.parent:
                raise ValueError("不能修改文件系统根目录")
        if destination is not None and destination.exists():
            raise ValueError("目标已存在，禁止覆盖")
        operation = name.removeprefix("builtin.files.")
        before = "missing"
        raw = None
        if operation == "make_directory":
            if path.exists():
                raise ValueError("目标已存在")
        elif operation == "delete" and path.is_dir():
            if next(path.iterdir(), None) is not None:
                raise ValueError("禁止删除非空目录")
            stat = path.stat()
            before = f"directory:{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}"
        elif path.exists() or operation != "write_text":
            if operation in ("move", "copy", "delete"):
                if not path.is_file():
                    raise ValueError("源路径必须是普通文件")
                with path.open("rb") as stream:
                    before = hashlib.file_digest(stream, "sha256").hexdigest()
            else:
                raw = read_bytes(path)
                before = hashlib.sha256(raw).hexdigest()
        if guard and original is None and operation not in ("copy", "make_directory") and not path.is_dir():
            expected = guard.expected(run_id, path, require_content=operation not in ("move", "delete"))
            if before != (expected or "missing"):
                raise ValueError("file_changed：文件未读取或自读取后已变化，请重新读取")

        if operation == "write_text":
            content = args.get("content")
            if not isinstance(content, str) or args.get("content_ref") is not None:
                raise ValueError("content 和 content_ref 必须且只能提供一个，引用需先解析")
            raw = ((raw or b"") if args.get("append") else b"") + content.encode()
        elif operation == "edit":
            old, new = args.get("old_text"), args.get("new_text")
            if not isinstance(old, str) or not isinstance(new, str):
                raise ValueError("必须提供 old_text 和 new_text")
            assert raw is not None
            text = raw.decode()
            if not old or text.find(old) < 0 or text.find(old) != text.rfind(old):
                raise ValueError("old_text 必须非空且在原文中唯一匹配")
            raw = text.replace(old, new, 1).encode()
        elif operation not in ("move", "copy", "delete", "make_directory"):
            raise ValueError("未知文件变更操作")

        kind = "file.write" if operation == "write_text" else f"file.{operation}"
        details = [kind, FileAccessGuard._key(path), before]
        if raw is not None:
            details.append(hashlib.sha256(raw).hexdigest())
        if destination is not None:
            details.extend([FileAccessGuard._key(destination), "missing"])
        keys = (json.dumps(details, ensure_ascii=False, separators=(",", ":")),)
        if original is not None and keys != original:
            raise ValueError("file_changed：原审批缺少版本依据或文件、拟写内容已变化，请重新读取并提出新调用")
        yield keys, path, destination, raw, before


def prepare_file_keys(
    name: str, args: dict[str, object], guard: FileAccessGuard, run_id: str,
    original: tuple[str, ...] | None,
) -> tuple[str, ...]:
    with locked_file_change(name, args, guard, run_id, original) as (keys, *_):
        return keys
