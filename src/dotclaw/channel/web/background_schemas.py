"""后台任务 HTTP 严格请求与只读响应模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ...background.schemas import CreateJobFields, UpdateJobInput


class CreateJobRequest(CreateJobFields):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: str = Field(min_length=1)


class UpdateJobRequest(UpdateJobInput):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: str = Field(min_length=1)
    expected_version: int = Field(ge=1)


class VersionedJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: str = Field(min_length=1)
    expected_version: int = Field(ge=1)


class CancelExecutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: str = Field(min_length=1)


class InputRefResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    kind: str
    value: str
    label: str | None


class SourceRefResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    entry: str
    session_id: str | None
    run_id: str | None
    call_id: str | None


class ExecutionSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    state: str
    outcome: str | None
    created_at: datetime


class BackgroundJobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    version: int
    created_at: datetime
    updated_at: datetime
    title: str
    objective: str
    instructions: str
    expected_output: str
    constraints: list[str]
    input_refs: list[InputRefResponse]
    source: SourceRefResponse
    task_id: str | None
    schedule: dict[str, object]
    valid_until: datetime | None
    occurrence_ttl_seconds: int | None
    continuity: str
    context_epoch: int
    notification_mode: str
    lifecycle: str
    next_fire_at: datetime | None
    blocked_execution_id: str | None


class BackgroundJobListItemResponse(BackgroundJobResponse):
    latest_execution: ExecutionSummaryResponse | None


class JobReceiptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    version: int
    lifecycle: str
    next_fire_at: datetime | None
    href: str


class JobDetailResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job: BackgroundJobResponse
    latest_execution: ExecutionSummaryResponse | None
    task_title: str | None


class JobPageResponse(BaseModel):
    items: list[BackgroundJobListItemResponse]
    next_before_id: str | None


class BackgroundArtifactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    execution_id: str
    relative_path: str
    display_name: str
    mime_type: str
    size_bytes: int
    sha256: str
    created_at: datetime


class ResultEnvelopeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    schema_version: Literal[1]
    completion: Literal["completed", "partial", "blocked"]
    answer: str
    completed_items: list[str]
    remaining_items: list[str]
    conclusions: list[str]
    artifact_ids: list[str]
    made_progress: bool


class ResumeExecutionRequest(CancelExecutionRequest):
    target_version: str = Field(min_length=1)


class DecideApprovalRequest(ResumeExecutionRequest):
    approved: bool


class ControlReceiptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    request_id: str
    execution_id: str
    status: Literal["pending", "claimed", "applied", "stale", "failed"]
    reason: str | None


class ExecutionControlResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    action: Literal["approval", "resume"]
    run_id: str
    target_version: str
    summary: str
    expires_at: datetime | None
    approval_id: str | None
    call_id: str | None
    target_path: str | None
    preview: str | None


class ExecutionDetailResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    job_id: str
    job_version: int
    context_epoch: int
    created_at: datetime
    updated_at: datetime
    trigger_kind: str
    scheduled_first_at: datetime
    scheduled_last_at: datetime
    state: str
    run_id: str
    previous_execution_id: str | None
    effective_deadline: datetime | None
    timeout_at: datetime | None
    started_at: datetime | None
    settled_at: datetime | None
    outcome: str | None
    stop_reason: str | None
    result: ResultEnvelopeResponse | None
    error_code: str | None
    error_message: str | None
    cancel_requested_at: datetime | None
    artifacts: list[BackgroundArtifactResponse]
    run_state: dict[str, object] | None = None
    control_status: Literal["cancelling", "recoverable"] | None = None
    raw_final_text: str | None = None
    approval_id: str | None = None
    child_run_ids: list[str] = Field(default_factory=list)
    controls: list[ExecutionControlResponse] = Field(default_factory=list)
    control_reason: str | None = None
    last_control: ControlReceiptResponse | None = None


class ExecutionPageResponse(BaseModel):
    items: list[ExecutionDetailResponse]
    next_before_id: str | None


class CancelExecutionResponse(BaseModel):
    execution_id: str
    run_id: str
    status: Literal["requested", "already_terminal"]
    outcome: str | None
