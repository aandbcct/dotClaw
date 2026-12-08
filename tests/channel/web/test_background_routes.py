"""后台 Web 边界回归契约。"""

from datetime import UTC, datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from dotclaw.background.models import (
    BackgroundJob, Continuity, ImmediateSchedule, JobDetail, JobLifecycle, JobListItem,
    JobPage, JobReceipt, NotificationMode, SourceEntry, SourceRef,
)
from dotclaw.channel.web.background_routes import create_job, get_job, list_jobs, update_job, _runtime_projection
from dotclaw.channel.web.background_schemas import CreateJobRequest, UpdateJobRequest
from dotclaw.channel.web.app import create_app
from dotclaw.runtime.application.ports import RunPersistenceError
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind


def _host():
    service = SimpleNamespace(
        create_job=AsyncMock(return_value=JobReceipt("job-1", 1, JobLifecycle.ACTIVE, None, "/")),
        update_job=AsyncMock(),
        get_job=AsyncMock(),
        list_jobs=AsyncMock(),
    )
    return SimpleNamespace(config=SimpleNamespace(background=SimpleNamespace(enabled=True)), background_service=service)


def _request(host):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(host=host)))


def _job():
    now = datetime(2030, 1, 1, tzinfo=UTC)
    return BackgroundJob(
        "job-1", 1, now, now, "标题", "目标", "说明", "", (), (),
        SourceRef(SourceEntry.WEB), None, ImmediateSchedule(), None, None,
        Continuity.INDEPENDENT, 1, NotificationMode.EACH, JobLifecycle.ACTIVE, now,
    )


@pytest.mark.asyncio
async def test_create_omits_unset_schedule_defaults_and_job_reads_serialize_schedule():
    host = _host()
    request = _request(host)
    body = CreateJobRequest.model_validate({
        "request_id": "request-1", "title": "标题", "objective": "目标", "instructions": "说明",
        "schedule": {"kind": "immediate"},
    })
    created = await create_job(request, body)
    assert created.id == "job-1"
    command = host.background_service.create_job.await_args.args[0]
    assert command.schedule.model_fields_set == {"kind"}

    job = _job()
    host.background_service.get_job.return_value = JobDetail(job, None, None)
    host.background_service.list_jobs.return_value = JobPage((JobListItem(**job.__dict__),), None)
    detail = await get_job(request, job.id)
    page = await list_jobs(request)
    assert detail.job.schedule == {"kind": "immediate"}
    assert page.items[0].schedule == {"kind": "immediate"}


@pytest.mark.asyncio
async def test_empty_patch_returns_http_422_before_service_call():
    host = _host()
    response = await update_job(
        _request(host), "job-1", UpdateJobRequest.model_validate({"request_id": "r1", "expected_version": 1}),
    )
    assert isinstance(response, JSONResponse)
    assert response.status_code == 422
    host.background_service.update_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_runtime_projection_rejects_run_scope_mismatch():
    host = SimpleNamespace(session_interaction=SimpleNamespace(
        snapshot_run_by_id=AsyncMock(return_value=SimpleNamespace(run=SimpleNamespace(
            scope=RunScope(RunScopeKind.BACKGROUND, "another-job", "another-execution"),
        ))),
    ))
    request = _request(host)
    execution = SimpleNamespace(run_id="run-1", job_id="job-1", id="execution-1")
    with pytest.raises(RunPersistenceError):
        await _runtime_projection(request, execution, include_raw=False)


@pytest.mark.asyncio
async def test_background_validation_errors_use_invalid_arguments_only_for_background_routes():
    app = create_app(host_factory=lambda: None)
    handler = app.exception_handlers[RequestValidationError]
    with pytest.raises(ValidationError) as validation:
        CreateJobRequest.model_validate({
            "request_id": "r1", "title": "标题", "objective": "目标", "instructions": "说明",
            "schedule": {"kind": "immediate"}, "unexpected": True,
        })
    error = RequestValidationError(validation.value.errors())
    background = await handler(SimpleNamespace(url=SimpleNamespace(path="/api/v1/background/jobs")), error)
    other = await handler(SimpleNamespace(url=SimpleNamespace(path="/api/v1/sessions")), error)
    assert json.loads(background.body)["error"]["code"] == "invalid_arguments"
    assert json.loads(other.body)["error"]["code"] == "invalid_request"
