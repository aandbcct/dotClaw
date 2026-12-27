from datetime import UTC, datetime, timedelta
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, uuid5

import pytest

from dotclaw.background.models import BackgroundArtifact, BackgroundConflict, SourceEntry, SourceRef
from dotclaw.background.artifacts import BackgroundArtifactService
from dotclaw.background.schemas import CreateJobInput
from dotclaw.background.service import BackgroundService
from dotclaw.background.sqlite_repository import SqliteBackgroundRepository
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository


@pytest.mark.asyncio
async def test_artifact_index_is_idempotent_while_active_and_frozen_after_settlement(tmp_path):
    path = tmp_path / "tasks.sqlite3"
    tasks = SqlitePersonalTaskRepository(path)
    await tasks.initialize(new_standalone=True)
    repository = SqliteBackgroundRepository(tasks)
    service = BackgroundService(repository, workspace_root=tmp_path)
    job = await service.create_job(CreateJobInput.model_validate({
        "title": "产物验证", "objective": "保存结果", "instructions": "写入文件",
        "schedule": {"kind": "immediate"},
    }), SourceRef(SourceEntry.WORKBENCH, None, "source-run", "source-call"), "source-run:source-call")
    now = datetime.now(UTC)
    await repository.enqueue_due_job(job.id, now, False)
    execution = await repository.claim_execution(job.id, now)
    artifact = BackgroundArtifact("artifact-1", execution.id, "summary.md", "summary.md", "text/markdown", 4, "a" * 64, now)
    assert await repository.register_artifact(artifact) == artifact
    assert await repository.register_artifact(artifact) == artifact
    assert await repository.get_artifact("artifact-1") == artifact
    assert (await repository.find_execution_by_run_id(execution.run_id)).id == execution.id
    newer = BackgroundArtifact("artifact-1", execution.id, "summary.md", "summary.md", "text/markdown", 5, "b" * 64, now + timedelta(microseconds=1))
    assert await repository.register_artifact(newer) == newer
    with pytest.raises(BackgroundConflict):
        await repository.register_artifact(artifact)
    from dotclaw.background.models import ExecutionOutcome
    await repository.settle_execution(execution.id, ExecutionOutcome.FAILED, None, "test", "settled", now, False)
    changed = BackgroundArtifact("artifact-1", execution.id, "summary.md", "summary.md", "text/markdown", 6, "c" * 64, newer.created_at + timedelta(microseconds=1))
    with pytest.raises(BackgroundConflict):
        await repository.register_artifact(changed)


@pytest.mark.asyncio
async def test_successful_ledger_receipt_is_indexed_only_when_file_hash_matches(tmp_path):
    execution_id = "execution-1"
    relative = "report.md"
    content = b"verified report"
    target = tmp_path / "jobs" / "job-1" / "executions" / execution_id / "artifacts" / relative
    target.parent.mkdir(parents=True)
    target.write_bytes(content)
    receipt = {
        "schema_version": 1,
        "artifact_id": uuid5(NAMESPACE_URL, f"dotclaw:artifact:{execution_id}:{relative}").hex,
        "execution_id": execution_id,
        "relative_path": relative,
        "display_name": relative,
        "mime_type": "text/markdown",
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    record = SimpleNamespace(
        call=SimpleNamespace(name="builtin.background.save_artifact", call_id="call-1"),
        state=SimpleNamespace(value="succeeded"),
        result=SimpleNamespace(status=SimpleNamespace(value="completed"), output=json.dumps(receipt), observed_at="2030-01-01T00:00:00Z"),
    )
    inspection = SimpleNamespace(ledger=SimpleNamespace(calls=(record,)), run=SimpleNamespace(run_id="root-run"))
    repository = SimpleNamespace(register_artifact=AsyncMock(side_effect=lambda artifact: artifact))
    service = BackgroundArtifactService(repository, tmp_path)
    execution = SimpleNamespace(id=execution_id, job_id="job-1")
    delivered, unavailable = await service.reconcile(execution, (inspection,))
    assert len(delivered) == 1
    assert not unavailable
    repository.register_artifact.assert_awaited_once()

    target.write_bytes(b"changed")
    _delivered, unavailable = await service.reconcile(execution, (inspection,))
    assert unavailable
    assert repository.register_artifact.await_count == 1


def test_save_artifact_arguments_reject_untrusted_extra_fields():
    from pydantic import ValidationError

    from dotclaw.tools.background_artifact_tool import SaveArtifactArgs

    with pytest.raises(ValidationError):
        SaveArtifactArgs.model_validate({
            "relative_path": "report.md",
            "content": "report",
            "media_type": "text/markdown",
            "execution_id": "attacker-selected",
        }, strict=True)
