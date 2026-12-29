"""后台任务 HTTP 接口与 Runtime 事实只读投影。"""

from __future__ import annotations

import asyncio
import logging
from typing import Literal
from urllib.parse import quote
from zoneinfo import ZoneInfoNotFoundError

from fastapi import APIRouter, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response

from ...background.models import (
    BackgroundConflict,
    BackgroundInvalidTransition,
    BackgroundNotFound,
    CancelStatus,
    JobQuery,
    JobLifecycle,
    SourceEntry,
    SourceRef,
    schedule_to_dict,
)
from ...common.logging_setup import exception_diagnostic
from ...background.schemas import CreateJobInput, UpdateJobInput
from ...background.handoff import HandoffInput
from ...background.work_links import BackgroundAccessDenied
from ...personal_tasks.repository import PersonalTaskStorageError
from ...runtime.application.ports import RunPersistenceError
from ...runtime.domain.events import RunEventType
from ...runtime.domain.state import Ended, Suspended, SuspendReason
from ...runtime.domain.scope import RunScope, RunScopeKind
from .background_schemas import (
    BackgroundJobListItemResponse,
    BackgroundJobResponse,
    CancelExecutionRequest,
    CancelExecutionResponse,
    ControlReceiptResponse,
    CreateJobRequest,
    DecideApprovalRequest,
    ExecutionDetailResponse,
    ExecutionPageResponse,
    JobDetailResponse,
    JobPageResponse,
    JobReceiptResponse,
    ResumeExecutionRequest,
    UpdateJobRequest,
    VersionedJobRequest,
)

logger = logging.getLogger("dotclaw.web.background")
router = APIRouter(prefix="/api/v1/background", tags=["background"])


def _error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})


def _conflict_code(error: BackgroundConflict) -> str:
    message = str(error)
    if "operation_key" in message:
        return "key_conflict"
    if "版本" in message:
        return "version_conflict"
    return "invalid_transition"


def _value_error_code(error: ValueError) -> str | None:
    message = str(error)
    if any(word in message for word in ("at 必须", "valid_until", "时区", "时刻", "时间", "首个计划时点", "安排没有可用")):
        return "invalid_time"
    if any(word in message for word in ("安排字段", "安排规则", "schedule")):
        return "unsupported_schedule"
    if any(word in message for word in ("资料", "产物", "input_ref", "constraints", "title", "objective", "instructions", "工作区")):
        return "invalid_arguments"
    return None


def _receipt(value) -> JobReceiptResponse:
    return JobReceiptResponse.model_validate(value, from_attributes=True)


async def _runtime_projection(request: Request, execution, *, include_raw: bool) -> dict[str, object]:
    try:
        observation = await request.app.state.host.session_interaction.snapshot_run_by_id(execution.run_id)
    except FileNotFoundError:
        return {"run_state": None, "control_status": None, "raw_final_text": None,
                "approval_id": None, "child_run_ids": []}
    run = observation.run
    if run.scope != RunScope(RunScopeKind.BACKGROUND, execution.job_id, execution.id):
        raise RunPersistenceError("执行记录关联的运行归属不匹配")
    mode = run.state.mode
    approval_id = mode.control_id if isinstance(mode, Suspended) and mode.reason is SuspendReason.APPROVAL else None
    child_run_ids = list(dict.fromkeys(
        value for event in observation.events
        if event.event_type is RunEventType.DELEGATION_SUBMITTED
        and isinstance(value := event.data.get("child_run_id"), str) and value
    ))
    control_status: str | None = None
    if not isinstance(mode, Ended):
        if observation.cancellation is not None:
            control_status = "cancelling"
        elif not observation.executing and not isinstance(mode, Suspended) and not observation.committing:
            control_status = "recoverable"
    final_text = None
    if include_raw and run.final_message_id is not None:
        final_message = next((item for item in observation.messages if item.message_id == run.final_message_id), None)
        final_text = final_message.content if final_message is not None else None
    return {
        "run_state": run.state.to_dict(),
        "control_status": control_status,
        "raw_final_text": final_text,
        "approval_id": approval_id,
        "child_run_ids": child_run_ids,
    }


def _storage_error(error: BaseException) -> JSONResponse:
    logger.error("background.http.storage_error diagnostic=%s", exception_diagnostic(error))
    return _error(500, "storage_error", "后台数据暂时不可读取")


@router.get("/jobs", response_model=JobPageResponse)
async def list_jobs(
    request: Request,
    lifecycle: Literal["active", "stopped", "finished", "expired", "archived"] | None = None,
    task_id: str | None = None,
    before_id: str | None = None,
    limit: int = Query(default=30, ge=1, le=100),
):
    try:
        page = await request.app.state.host.background_service.list_jobs(
            JobQuery(JobLifecycle(lifecycle) if lifecycle else None, task_id, before_id, limit)
        )
        return JobPageResponse(items=[BackgroundJobListItemResponse.model_validate(
            {**item.__dict__, "schedule": schedule_to_dict(item.schedule)}, from_attributes=True,
        ) for item in page.items],
                               next_before_id=page.next_before_id)
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except (OSError, PersonalTaskStorageError, RunPersistenceError) as error:
        return _storage_error(error)
    except ValueError as error:
        return _storage_error(error)


@router.post("/jobs", response_model=JobReceiptResponse)
async def create_job(request: Request, body: CreateJobRequest):
    host = request.app.state.host
    if not host.config.background.enabled:
        return _error(503, "background_disabled", "后台任务功能已关闭")
    command = CreateJobInput.model_validate(
        body.model_dump(mode="python", exclude={"request_id"}, exclude_unset=True), strict=True,
    )
    try:
        result = await host.background_service.create_job(command, SourceRef(SourceEntry.WEB), f"web:{body.request_id}")
        return _receipt(result)
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except BackgroundConflict as error:
        return _error(409, _conflict_code(error), str(error))
    except BackgroundInvalidTransition as error:
        return _error(409, "invalid_transition", str(error))
    except ZoneInfoNotFoundError as error:
        return _error(422, "invalid_time", str(error))
    except ValueError as error:
        code = _value_error_code(error)
        if code is not None:
            return _error(422, code, str(error))
        return _storage_error(error)
    except (OSError, PersonalTaskStorageError, RunPersistenceError) as error:
        return _storage_error(error)


@router.get("/jobs/{job_id}", response_model=JobDetailResponse)
async def get_job(request: Request, job_id: str):
    try:
        detail = await request.app.state.host.background_service.get_job(job_id)
        return JobDetailResponse(job=BackgroundJobResponse.model_validate(
            {**detail.job.__dict__, "schedule": schedule_to_dict(detail.job.schedule)}, from_attributes=True,
        ),
            latest_execution=detail.latest_execution, task_title=detail.task_title)
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except (OSError, PersonalTaskStorageError, RunPersistenceError, ValueError) as error:
        return _storage_error(error)


@router.patch("/jobs/{job_id}", response_model=JobReceiptResponse)
async def update_job(request: Request, job_id: str, body: UpdateJobRequest):
    host = request.app.state.host
    if not host.config.background.enabled:
        return _error(503, "background_disabled", "后台任务功能已关闭")
    if not (body.model_fields_set - {"request_id", "expected_version"}):
        return _error(422, "invalid_arguments", "至少提供一个修改字段")
    command = UpdateJobInput.model_validate(
        body.model_dump(mode="python", exclude={"request_id", "expected_version"}, exclude_unset=True), strict=True,
    )
    try:
        result = await host.background_service.update_job(job_id, command, body.expected_version, f"web:{body.request_id}")
        return _receipt(result)
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except BackgroundConflict as error:
        return _error(409, _conflict_code(error), str(error))
    except BackgroundInvalidTransition as error:
        return _error(409, "invalid_transition", str(error))
    except ZoneInfoNotFoundError as error:
        return _error(422, "invalid_time", str(error))
    except ValueError as error:
        code = _value_error_code(error)
        return _error(422, code, str(error)) if code else _storage_error(error)
    except (OSError, PersonalTaskStorageError, RunPersistenceError) as error:
        return _storage_error(error)


@router.post("/jobs/{job_id}/stop", response_model=JobReceiptResponse)
async def stop_schedule(request: Request, job_id: str, body: VersionedJobRequest):
    try:
        result = await request.app.state.host.background_service.stop_schedule(job_id, body.expected_version, f"web:{body.request_id}")
        return _receipt(result)
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except BackgroundConflict as error:
        return _error(409, _conflict_code(error), str(error))
    except BackgroundInvalidTransition as error:
        return _error(409, "invalid_transition", str(error))
    except (OSError, PersonalTaskStorageError, RunPersistenceError, ValueError) as error:
        return _storage_error(error)


@router.post("/jobs/{job_id}/archive", response_model=JobReceiptResponse)
async def archive_job(request: Request, job_id: str, body: VersionedJobRequest):
    host = request.app.state.host
    if not host.config.background.enabled:
        return _error(503, "background_disabled", "后台任务功能已关闭")
    try:
        result = await host.background_service.archive_job(job_id, body.expected_version, f"web:{body.request_id}")
        return _receipt(result)
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except BackgroundConflict as error:
        return _error(409, _conflict_code(error), str(error))
    except BackgroundInvalidTransition as error:
        return _error(409, "invalid_transition", str(error))
    except (OSError, PersonalTaskStorageError, RunPersistenceError, ValueError) as error:
        return _storage_error(error)


@router.get("/jobs/{job_id}/executions", response_model=ExecutionPageResponse)
async def list_executions(
    request: Request,
    job_id: str,
    before_id: str | None = None,
    limit: int = Query(default=30, ge=1, le=100),
):
    host = request.app.state.host
    try:
        page = await host.background_service.list_executions(job_id, before_id, limit)
        items = []
        for item in page.items:
            projection = await _runtime_projection(request, item, include_raw=item.error_code == "invalid_result")
            items.append(ExecutionDetailResponse.model_validate({**item.__dict__, **projection}))
        return ExecutionPageResponse(items=items, next_before_id=page.next_before_id)
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except (OSError, PersonalTaskStorageError, RunPersistenceError, ValueError) as error:
        return _storage_error(error)


@router.get("/executions/{execution_id}", response_model=ExecutionDetailResponse)
async def get_execution(request: Request, execution_id: str):
    try:
        detail = await request.app.state.host.background_service.get_execution(execution_id, include_preview=True)
        if detail is None:
            return _error(404, "not_found", "执行不存在")
        projection = await _runtime_projection(request, detail, include_raw=detail.error_code == "invalid_result")
        return ExecutionDetailResponse.model_validate({**detail.__dict__, **projection})
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except (OSError, PersonalTaskStorageError, RunPersistenceError, ValueError) as error:
        return _storage_error(error)


@router.post("/executions/{execution_id}/approvals/{approval_id}", status_code=202, response_model=ControlReceiptResponse)
async def decide_approval(request: Request, execution_id: str, approval_id: str, body: DecideApprovalRequest):
    try:
        return await request.app.state.host.background_service.request_approval(
            execution_id, approval_id, body.request_id, body.approved, body.target_version,
        )
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except BackgroundConflict as error:
        return _error(409, _conflict_code(error), str(error))
    except (OSError, PersonalTaskStorageError, RunPersistenceError, ValueError) as error:
        return _storage_error(error)


@router.post("/executions/{execution_id}/resume", status_code=202, response_model=ControlReceiptResponse)
async def resume_execution(request: Request, execution_id: str, body: ResumeExecutionRequest):
    try:
        return await request.app.state.host.background_service.request_resume(
            execution_id, body.request_id, body.target_version,
        )
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except BackgroundConflict as error:
        return _error(409, _conflict_code(error), str(error))
    except (OSError, PersonalTaskStorageError, RunPersistenceError, ValueError) as error:
        return _storage_error(error)


@router.post("/executions/{execution_id}/cancel", response_model=CancelExecutionResponse)
async def cancel_execution(request: Request, execution_id: str, body: CancelExecutionRequest):
    try:
        receipt = await request.app.state.host.background_service.cancel_execution(execution_id, f"web:{body.request_id}")
        code = 202 if receipt.status is CancelStatus.REQUESTED else 200
        return JSONResponse(status_code=code, content=jsonable_encoder(CancelExecutionResponse.model_validate(receipt, from_attributes=True)))
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except BackgroundConflict as error:
        return _error(409, _conflict_code(error), str(error))
    except (OSError, PersonalTaskStorageError, RunPersistenceError, ValueError) as error:
        return _storage_error(error)


@router.get("/artifacts/{artifact_id}/download")
async def download_artifact(request: Request, artifact_id: str):
    try:
        item = await request.app.state.host.background_artifact_service.read(artifact_id)
        if item is None:
            return _error(404, "not_found", "产物不存在")
        artifact, content = item
        filename = quote(artifact.display_name, safe="")
        return Response(content=content, media_type=artifact.mime_type, headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
            "X-Content-Type-Options": "nosniff",
        })
    except ValueError as error:
        if str(error) == "artifact_unavailable":
            return _error(409, "file_changed", "产物文件与已登记版本不一致")
        return _storage_error(error)
    except (OSError, PersonalTaskStorageError, RunPersistenceError) as error:
        return _storage_error(error)


@router.get("/work/{kind}/{target}")
async def get_work(request: Request, kind: Literal["job", "attention"], target: str):
    try:
        return await asyncio.to_thread(request.app.state.host.background_service.handoff.detail, kind, target)
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except BackgroundAccessDenied as error:
        return _error(403, "access_denied", str(error))


@router.post("/work/control")
async def control_work(request: Request, body: HandoffInput):
    try:
        return await request.app.state.host.background_service.control_work(body)
    except BackgroundInvalidTransition as error:
        return _error(409, "invalid_transition", str(error))
    except BackgroundNotFound as error:
        return _error(404, "not_found", str(error))
    except BackgroundAccessDenied as error:
        return _error(403, "access_denied", str(error))
    except BackgroundConflict as error:
        return _error(409, _conflict_code(error), str(error))
