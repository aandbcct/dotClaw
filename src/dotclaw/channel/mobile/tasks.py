"""事务和委托导航。仅开放本人明确完成，不提供通用编辑和后台控制。"""

import asyncio
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import Field

from ...personal_tasks.models import PersonalTaskFilter, PersonalTaskQuery, PersonalTaskStatus
from ..web.personal_task_schemas import (
    PersonalTaskDetailResponse, PersonalTaskListItemResponse, PersonalTaskListResponse, PersonalTaskResponse,
    ReminderSummaryResponse, to_reminder_response, to_task_response,
)
from .boundary import MobileInput, check_device
from .work import MobileWork

router = APIRouter()


class CompleteInput(MobileInput):
    status: Literal["completed"]
    expected_version: int = Field(ge=1)


@router.get("/tasks")
async def tasks(request: Request, filter: PersonalTaskFilter = PersonalTaskFilter.ACTIVE,
                offset: int = Query(default=0, ge=0, le=2**63 - 1),
                limit: int = Query(default=50, ge=1, le=100)) -> PersonalTaskListResponse:
    page = await request.app.state.host.personal_task_service.query(PersonalTaskQuery(filter, offset=offset, limit=limit))
    items = [PersonalTaskListItemResponse(
        **to_task_response(item).model_dump(), reminder_summary=ReminderSummaryResponse(
            active_count=summary.active_count, next_fire_at=summary.next_fire_at))
        for item, summary in zip(page.items, page.reminder_summaries, strict=True)]
    return PersonalTaskListResponse(items=items, timezone=page.timezone, as_of=page.as_of, total=page.total,
                                    offset=offset, limit=limit, has_more=offset + len(items) < page.total)


@router.get("/tasks/{task_id}")
async def task(request: Request, task_id: str) -> PersonalTaskDetailResponse:
    view, reminders = await request.app.state.host.personal_task_service.get_detail(task_id)
    return PersonalTaskDetailResponse(**to_task_response(view).model_dump(),
                                      reminders=[to_reminder_response(item) for item in reminders])


@router.post("/tasks/{task_id}/status")
async def complete(request: Request, task_id: str, body: CompleteInput) -> PersonalTaskResponse:
    check_device(request)
    result = await request.app.state.host.personal_task_service.change_status(
        task_id, status=PersonalTaskStatus.COMPLETED, expected_version=body.expected_version)
    return to_task_response(result)


@router.get("/tasks/{task_id}/jobs")
async def jobs(request: Request, task_id: str, before_id: str | None = Query(default=None, max_length=200),
               limit: int = Query(default=30, ge=1, le=100)) -> dict:
    work = MobileWork(request.app.state.host.assistant_history_service)
    return await asyncio.to_thread(work.jobs, task_id, before_id, limit)


@router.get("/jobs/{job_id}/executions")
async def executions(request: Request, job_id: str, before_id: str | None = Query(default=None, max_length=200),
                     limit: int = Query(default=30, ge=1, le=100)) -> dict:
    work = MobileWork(request.app.state.host.assistant_history_service)
    return await asyncio.to_thread(work.executions, job_id, before_id, limit)


@router.get("/executions/{execution_id}")
async def execution(request: Request, execution_id: str) -> dict:
    host = request.app.state.host
    work = MobileWork(host.assistant_history_service)
    item = await asyncio.to_thread(work.detail, execution_id)
    if item["state"] == "dispatched":
        detail = await host.background_service.get_execution(execution_id, include_preview=False)
        # 控制状态可能在读取期间发生变化。最后再按当前来源与权限读取投影。
        item = await asyncio.to_thread(work.detail, execution_id)
        if item["state"] == "dispatched" and detail.controls:
            item["control_hint"] = ("请在电脑处理审批" if any(control.approval_id for control in detail.controls)
                                    else "请在电脑查看可用操作")
    return item
