"""仅限当前安装本机请求的维护读接口。所有失败也禁止缓存或回显请求内容。"""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

from ...operations.diagnostics import diagnostic
from ...operations.inventory import MaintenanceError
from ...operations.service import Operations
from ...runtime.application.ports import RunPersistenceError
from .operations_access import maintenance_access


def _error(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code}}, status_code=status, headers={"Cache-Control": "no-store"})


class MaintenanceRoute(APIRoute):
    """在参数解析前鉴权，拒绝任意路径、重复键和字段表达式。"""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()
        fields = {arg.alias for arg in self.dependant.query_params}

        async def protected(request: Request) -> Response:
            if not maintenance_access(request):
                return _error(403, "local_only")
            if (set(request.query_params) - fields or len(request.query_params.multi_items()) != len(request.query_params)):
                return _error(422, "invalid_arguments")
            if getattr(request.app.state.host, "operations", None) is None:
                return _error(503, "operations_unavailable")
            try:
                result = await handler(request)
            except (RequestValidationError, ValueError):
                return _error(422, "invalid_arguments")
            except LookupError:
                return _error(404, "not_found")
            except (OSError, sqlite3.Error, RunPersistenceError, MaintenanceError):
                return _error(503, "storage_unavailable")
            result.headers["Cache-Control"] = "no-store"
            return result

        return protected


router = APIRouter(prefix="/api/v1/operations", route_class=MaintenanceRoute)
Filter = Annotated[str | None, Query(min_length=1, max_length=256)]
Limit = Annotated[int, Query(ge=1, le=100)]
RunKey = Annotated[str, Path(min_length=1, max_length=256)]


def _service(request: Request) -> Operations:
    return request.app.state.host.operations


@router.get("/health")
def health(request: Request) -> dict:
    """按当前时间读取，不等待新巡检。"""
    return _service(request).health()


@router.get("/incidents/{notification_id}")
def incident(request: Request, notification_id: Annotated[int, Path(ge=1, le=2**63 - 1)]) -> dict:
    """旧通知只定位原故障实例。"""
    return _service(request).incident(notification_id)


@router.get("/backup-status")
def backup_status(request: Request) -> dict:
    """网页仅展示上次校验回执，禁止指定文件或启动切换。"""
    return _service(request).backup_status()


@router.get("/runs")
def runs(request: Request, start: datetime | None = None, end: datetime | None = None,
         purpose: Filter = None, model: Filter = None, error_code: Filter = None,
         cursor: Filter = None, limit: Limit = 30) -> dict:
    """可见的运行摘要，按开始时间与运行号倒序。"""
    return _service(request).diagnostics.list_runs(start=start, end=end, purpose=purpose, model=model,
                                                   error_code=error_code, cursor=cursor, limit=limit)


@router.get("/runs/{run_id}")
async def run(request: Request, run_id: RunKey) -> dict:
    """详情只显示安全状态，不包含原始模型内容。"""
    return await _service(request).diagnostics.detail(run_id)


@router.get("/runs/{run_id}/diagnostic")
async def export(request: Request, run_id: RunKey) -> Response:
    """预览和保存分别重验当前权限，不创建缓存文件。"""
    result = await _service(request).diagnostics.detail(run_id)
    return Response(diagnostic(result), media_type="application/json")


@router.get("/usage")
def usage(request: Request, start: datetime | None = None, end: datetime | None = None,
          purpose: Filter = None, provider: Filter = None, model: Filter = None, run_id: Filter = None,
          root_run_id: Filter = None, group_by: str = "purpose", cursor: Filter = None, limit: Limit = 30) -> dict:
    """覆盖率与金额按可见筛选集计算，不受页大小影响。"""
    return _service(request).diagnostics.usage_view(
        start=start, end=end, purpose=purpose, provider=provider, model=model, run_id=run_id,
        root_run_id=root_run_id, group_by=group_by, cursor=cursor, limit=limit)
