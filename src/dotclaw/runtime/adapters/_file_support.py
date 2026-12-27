"""文件仓储共享的 JSON 解析与原子写入工具。"""

from __future__ import annotations

import json
import os
import tempfile
import time
from enum import IntEnum, StrEnum
from hashlib import sha256
from pathlib import Path

from ...common.utils import validate_path_segment
from ..application.ports import RunPersistenceError
from ..domain.facts import JSONMap, JSONValue, require_json_map


_IS_WINDOWS = os.name == "nt"


class StoragePersistenceError(RunPersistenceError):
    """文件读取、解析或原子写入失败。"""


class StorageFormatVersion(IntEnum):
    """运行文件容器和控制载荷的存储格式版本。"""

    RUN_CONTAINER = 5
    CONTROL_PAYLOAD = 5


class RunStorageFileName(StrEnum):
    """单个运行目录中使用的固定文件名。"""

    RUN = "run.json"
    EVENTS = "events.jsonl"
    MESSAGES = "messages.json"
    CHECKPOINT = "checkpoint.json"
    CANCELLATION = "cancellation.json"
    CANCEL_COMMIT = "cancel_commit.json"
    SUCCESS_COMMIT = "success_commit.json"
    """成功提交期间临时存在的可恢复事务意图记录。"""
    TOOL_CALLS = "tool_calls.json"


class SessionStorageFileName(StrEnum):
    """Session 目录中由新仓储负责的固定文件名。"""

    CONVERSATION = "conversation.json"


def migration_ready(sessions: Path, runtime: Path, *, original: tuple[Path, Path] | None = None) -> bool:
    """宿主和离线副本共用迁移准入。仅比对清单里的路径文本，绝不跟随它打开文件。"""
    manifest = runtime / "migration_manifest.json"
    if not manifest.is_file():
        return not sessions.is_dir() or not any(
            folder.is_dir() and (folder / "agent_runs").exists() for folder in sessions.iterdir()
        )
    value = json.loads(manifest.read_text(encoding="utf-8"))
    return (isinstance(value, dict) and value.get("schema_version") == 1 and value.get("status") == "complete"
            and isinstance(value.get("run_hashes"), dict) and isinstance(value.get("approval_hashes"), dict)
            and all(isinstance(value.get(key), str) and value[key] for key in ("source_root", "target_root"))
            and (original is None or (value["source_root"], value["target_root"]) == tuple(map(str, original))))


def migration_deletion(manifest_digest: str, session_id: str, run_id: str) -> JSONMap:
    """将一次终态删除与原迁移清单、会话和运行绑定，不复制会话内容。"""
    binding = json.dumps([manifest_digest, session_id, run_id]).encode()
    return {"session_id": session_id, "run_id": run_id, "binding": sha256(binding).hexdigest()}


def load_json_map(path: Path) -> JSONMap:
    """读取 JSON 对象文件并校验根节点类型。"""
    # Windows的CRT读取共享占用可能只有errno13，不能据此当作文件不存在。
    # 只短暂重试目标权限错误；真实权限不足仍在固定上限后抛原异常。
    try:
        for attempt in range(5):
            try:
                raw_text: str = path.read_text(encoding="utf-8")
                break
            except PermissionError as error:
                winerror = getattr(error, "winerror", None)
                retryable = _IS_WINDOWS and (winerror in (5, 32, 33) or (winerror is None and error.errno == 13))
                if not retryable or attempt == 4:
                    raise
                time.sleep(0.005 * (attempt + 1))
        decoded_value: JSONValue = json.loads(raw_text)
        return require_json_map(decoded_value)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        raise StoragePersistenceError(str(error)) from error


def write_json_atomic(path: Path, payload: JSONMap) -> None:
    """在同目录创建临时文件后原子替换目标 JSON 文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized_payload: str = json.dumps(payload, ensure_ascii=False, indent=2)
    file_descriptor: int
    temporary_path_text: str
    file_descriptor, temporary_path_text = tempfile.mkstemp(
        prefix=f".{path.stem}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary_path: Path = Path(temporary_path_text)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as temporary_file:
            temporary_file.write(serialized_payload)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        # Windows 的短暂共享占用不改变原子替换协议；各次尝试复用同一完整临时文件。
        for attempt in range(5):
            try:
                temporary_path.replace(path)
                break
            except PermissionError as error:
                if not _IS_WINDOWS or getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 4:
                    raise
                time.sleep(0.005 * (attempt + 1))
    except BaseException as error:
        if temporary_path.exists():
            temporary_path.unlink()
        if isinstance(error, (OSError, UnicodeError)):
            raise StoragePersistenceError(str(error)) from error
        raise


def write_text_atomic(path: Path, text: str) -> None:
    """将完整文本写入同目录临时文件后原子替换目标文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_path_text = tempfile.mkstemp(
        prefix=f".{path.stem}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary_path = Path(temporary_path_text)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8", newline="\n") as temporary_file:
            temporary_file.write(text)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        for attempt in range(5):
            try:
                temporary_path.replace(path)
                break
            except PermissionError as error:
                if not _IS_WINDOWS or getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 4:
                    raise
                time.sleep(0.005 * (attempt + 1))
    except BaseException as error:
        if temporary_path.exists():
            temporary_path.unlink()
        if isinstance(error, (OSError, UnicodeError)):
            raise StoragePersistenceError(str(error)) from error
        raise
