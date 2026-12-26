"""后台产物的账本核验、索引补交付与安全读取。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from uuid import NAMESPACE_URL, uuid5

from .models import BackgroundArtifact, BackgroundExecution
from .repository import BackgroundRepository
from .runtime_adapter import RunInspection


class BackgroundArtifactService:
    """只把成功工具账本中可核验的回执补入 SQLite 索引。"""

    def __init__(self, repository: BackgroundRepository, workspace_root: Path):
        self._repository = repository
        self._workspace_root = workspace_root.resolve()

    @property
    def workspace_root(self) -> Path:
        """供普通文件工具识别托管目录。"""
        return self._workspace_root

    async def resolve_execution(self, root_run_id: str) -> BackgroundExecution:
        execution = await self._repository.find_execution_by_run_id(root_run_id)
        if execution is None:
            raise ValueError("后台工具的根运行未绑定后台执行")
        return execution

    def artifact_root_for(self, execution: BackgroundExecution) -> Path:
        root = self._workspace_root / "jobs" / execution.job_id / "executions" / execution.id / "artifacts"
        if root.resolve() != root:
            raise ValueError("后台产物目录被重定向")
        return root

    async def registered_digest(self, path: Path) -> str:
        """按实际文件定位登记记录，返回供文件锁内核对的摘要。"""
        parts = path.relative_to(self._workspace_root).parts
        execution_id = parts[3]
        relative = "/".join(parts[5:])
        artifact_id = uuid5(NAMESPACE_URL, f"dotclaw:artifact:{execution_id}:{relative}").hex
        artifact = await self._repository.get_artifact(artifact_id)
        execution = await self._repository.load_execution_record(execution_id)
        if (artifact is None or execution is None or artifact.execution_id != execution_id
                or self.artifact_root_for(execution) / artifact.relative_path != path):
            raise ValueError("后台产物未登记或路径与登记记录不符")
        return artifact.sha256

    @staticmethod
    def build_receipt(execution_id: str, relative_path: str, mime_type: str, raw: bytes) -> dict[str, object]:
        relative = PurePosixPath(relative_path)
        if not relative.parts or relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError("后台产物相对路径无效")
        if mime_type not in {"text/markdown", "text/plain", "application/json", "text/csv", "text/html"} or len(raw) > 10 * 1024 * 1024:
            raise ValueError("后台产物类型或大小无效")
        return {
            "schema_version": 1,
            "artifact_id": uuid5(NAMESPACE_URL, f"dotclaw:artifact:{execution_id}:{relative.as_posix()}").hex,
            "execution_id": execution_id,
            "relative_path": relative.as_posix(),
            "display_name": relative.name,
            "mime_type": mime_type,
            "size_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }

    async def reconcile(self, execution: BackgroundExecution, inspections: tuple[RunInspection, ...]) -> tuple[tuple[BackgroundArtifact, ...], bool]:
        selected: dict[str, tuple[tuple[str, str, str], BackgroundArtifact, Path]] = {}
        unavailable = False
        for inspection in inspections:
            ledger = inspection.ledger
            if ledger is None:
                continue
            for call in ledger.calls:
                if call.call.name not in {"builtin.background.save_artifact", "builtin.sandbox.export"} or call.state.value != "succeeded" or call.result is None or call.result.status.value != "completed":
                    continue
                try:
                    payload = json.loads(call.result.output)
                    if isinstance(payload, dict) and payload.get("execution_id") != execution.id:
                        continue
                    artifact, path = self._decode_receipt(execution, payload, call.result.observed_at)
                except (json.JSONDecodeError, ValueError):
                    unavailable = True
                    continue
                order = (call.result.observed_at, inspection.run.run_id, call.call.call_id)
                if artifact.id not in selected or order > selected[artifact.id][0]:
                    selected[artifact.id] = (order, artifact, path)
        indexed: list[BackgroundArtifact] = []
        for _order, artifact, path in selected.values():
            try:
                raw = path.read_bytes()
            except OSError:
                unavailable = True
                continue
            if len(raw) != artifact.size_bytes or hashlib.sha256(raw).hexdigest() != artifact.sha256:
                unavailable = True
                continue
            indexed.append(await self._repository.register_artifact(artifact))
        return tuple(indexed), unavailable

    async def read(self, artifact_id: str) -> tuple[BackgroundArtifact, bytes] | None:
        artifact = await self._repository.get_artifact(artifact_id)
        if artifact is None:
            return None
        execution = await self._repository.load_execution_record(artifact.execution_id)
        if execution is None:
            raise RuntimeError("后台产物索引引用了不存在的执行")
        path = self._artifact_path(execution.job_id, execution.id, artifact.relative_path)
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise ValueError("artifact_unavailable") from error
        if len(raw) != artifact.size_bytes or hashlib.sha256(raw).hexdigest() != artifact.sha256:
            raise ValueError("artifact_unavailable")
        return artifact, raw

    def _decode_receipt(self, execution: BackgroundExecution, value: object, observed_at: str) -> tuple[BackgroundArtifact, Path]:
        keys = {"schema_version", "artifact_id", "execution_id", "relative_path", "display_name", "mime_type", "size_bytes", "sha256"}
        if not isinstance(value, dict) or set(value) != keys or type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise ValueError("后台产物回执字段无效")
        if any(not isinstance(value[key], str) or not value[key] for key in ("artifact_id", "execution_id", "relative_path", "display_name", "mime_type", "sha256")) or type(value["size_bytes"]) is not int or value["size_bytes"] < 0:
            raise ValueError("后台产物回执类型无效")
        if value["execution_id"] != execution.id:
            raise ValueError("后台产物回执不属于根执行")
        relative = PurePosixPath(value["relative_path"])
        if not relative.parts or relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError("后台产物相对路径无效")
        if value["display_name"] != relative.name or value["mime_type"] not in {"text/markdown", "text/plain", "application/json", "text/csv", "text/html"} or value["size_bytes"] > 10 * 1024 * 1024 or len(value["sha256"]) != 64 or any(char not in "0123456789abcdef" for char in value["sha256"]):
            raise ValueError("后台产物回执内容无效")
        expected_id = uuid5(NAMESPACE_URL, f"dotclaw:artifact:{execution.id}:{relative.as_posix()}").hex
        if value["artifact_id"] != expected_id:
            raise ValueError("后台产物标识与执行及路径不符")
        path = self._artifact_path(execution.job_id, execution.id, value["relative_path"])
        artifact = BackgroundArtifact(value["artifact_id"], execution.id, relative.as_posix(), value["display_name"], value["mime_type"], value["size_bytes"], value["sha256"], datetime.fromisoformat(observed_at.replace("Z", "+00:00")).astimezone(UTC))
        return artifact, path

    def _artifact_path(self, job_id: str, execution_id: str, relative_path: str) -> Path:
        root = self._workspace_root / "jobs" / job_id / "executions" / execution_id / "artifacts"
        if root.resolve() != root:
            raise ValueError("后台产物目录被重定向")
        relative = PurePosixPath(relative_path)
        if not relative.parts or relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise ValueError("后台产物相对路径无效")
        path = root / Path(*relative.parts)
        if not path.is_relative_to(root) or path.resolve() != path:
            raise ValueError("后台产物路径超出执行目录")
        return path
