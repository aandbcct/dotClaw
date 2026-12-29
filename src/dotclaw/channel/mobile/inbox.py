"""从站内事实投影手机动态，保留原渠道认领规则和唯一已读时间。"""

import asyncio
from datetime import UTC, datetime
from hashlib import sha256
import sqlite3
from typing import Annotated

from fastapi import APIRouter, Path, Query, Request
from pydantic import Field

from ...personal_tasks.notification_access import followup_visible, historical_body, withdrawn
from ...personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from .boundary import MobileInput, check_device
from .devices import MobileError
from .work import MobileWork, missing

router = APIRouter()
NotificationId = Annotated[int, Path(ge=1, le=2**63 - 1)]


class ReadInput(MobileInput):
    expected_revision: str = Field(min_length=1, max_length=128)


def _item(work: MobileWork, c: sqlite3.Connection, row: sqlite3.Row) -> dict | None:
    """先确认可见性，再构造用户能读到的内容，禁止透传后台通知原始错误。"""
    kind = row["kind"]
    key = row["id"]
    revision = str(key)
    execution_id = row["background_execution_id"]
    if kind == "background":
        execution = work.execution(c, execution_id)
        if not execution:
            return None
        event = row["background_event_key"]
        revision = sha256(f"{execution_id}/{event}".encode()).hexdigest()
        title, body = execution["title"], execution["summary"]
    elif kind in {"reminder", "recovery_summary", "followup"}:
        if kind == "followup" and not followup_visible(c, key, work.visible):
            return None
        title, body = row["title"], row["body"]
        if kind == "followup" and (reason := withdrawn(c, key, datetime.now(UTC))):
            title, body = "历史汇报 · 已失效", historical_body(reason, body)
    else:
        # 新增本机通知类别需要先明确其移动可见性。
        return None
    # 旧汇报丢失依据时只保留原文，不能重建到事务的联系。
    members = [] if kind == "followup" and row["followup_check_id"] is None else c.execute(
        """SELECT task_id, title_snapshot, missed, overdue FROM notification_members
           WHERE notification_id=? ORDER BY task_id""", (key,)).fetchall()
    if kind == "recovery_summary":
        missed = sum(member["missed"] for member in members)
        overdue = sum(member["overdue"] for member in members)
        body = f"离线期间有 {missed} 件事务错过提醒，目前有 {overdue} 件事务已逾期"
    return {"id": key, "kind": kind, "revision": revision, "created_at": row["created_at"],
            "read_at": row["read_at"], "title": title, "body": body, "background_execution_id": execution_id,
            "task_ids": [member["task_id"] for member in members],
            "members": [{"task_id": member["task_id"], "title": member["title_snapshot"]} for member in members]}


def _page(work: MobileWork, before_id: int | None, limit: int) -> dict:
    items = []
    with work.repository.connection_scope() as c:
        # 仅预读一条可见记录来判断是否还有下一页，不遍历已读的整段历史。
        rows = c.execute("SELECT * FROM notifications WHERE ? IS NULL OR id<? ORDER BY id DESC",
                         (before_id, before_id))
        for row in rows:
            item = _item(work, c, row)
            if item is not None:
                items.append(item)
                if len(items) > limit:
                    break
        # 未读数只查归属和权限，不取全库正文，也不包含其他线的本机通知。
        unread = c.execute("""SELECT count(*) FROM notifications WHERE read_at IS NULL
                              AND kind IN ('reminder','recovery_summary')""").fetchone()[0]
        for key, kind, execution_id in c.execute("""SELECT id,kind,background_execution_id
                FROM notifications WHERE read_at IS NULL AND kind IN ('followup','background')"""):
            if (followup_visible(c, key, work.visible) if kind == "followup" else work.execution(c, execution_id)):
                unread += 1
    return {"items": items[:limit], "next_before_id": items[limit - 1]["id"] if len(items) > limit else None,
            "unread_count": unread}


def _detail(work: MobileWork, key: int, revision: str | None = None) -> dict:
    with work.repository.connection_scope(write=revision is not None) as c:
        row = c.execute("SELECT * FROM notifications WHERE id=?", (key,)).fetchone()
        item = _item(work, c, row) if row else None
        if item is None:
            raise missing()
        if revision is not None:
            if item["revision"] != revision:
                raise MobileError(409, "notification_changed", "通知已更新，请查看新内容")
            item["read_at"] = SqlitePersonalTaskRepository.mark_read_in_connection(c, key, datetime.now(UTC))
        return item


@router.get("/notifications")
async def notifications(request: Request, before_id: int | None = Query(default=None, ge=1, le=2**63 - 1),
                        limit: int = Query(default=30, ge=1, le=100)) -> dict:
    work = MobileWork(request.app.state.host.assistant_history_service)
    return await asyncio.to_thread(_page, work, before_id, limit)


@router.get("/notifications/{notification_id}")
async def notification(request: Request, notification_id: NotificationId) -> dict:
    work = MobileWork(request.app.state.host.assistant_history_service)
    return await asyncio.to_thread(_detail, work, notification_id)


@router.post("/notifications/{notification_id}/read")
async def read(request: Request, notification_id: NotificationId, body: ReadInput) -> dict:
    work = MobileWork(request.app.state.host.assistant_history_service)
    check_device(request)
    return await asyncio.to_thread(_detail, work, notification_id, body.expected_revision)


@router.get("/reports/{notification_id}")
async def report(request: Request, notification_id: NotificationId) -> dict:
    """保留可见原文、当时依据与当前结论，剔除采集错误、投递账本和来源内部标识。"""
    report = await asyncio.to_thread(request.app.state.host.report_service.resolve_report, notification_id)
    result = {key: report[key] for key in ("notification_id", "title", "body", "created_at", "summary",
                                           "suggestion", "basis_status", "superseded_by_id")}
    current = report["current"]
    result["can_reply"] = True
    result["current"] = ({key: current[key] for key in ("summary", "created_at", "relation_kind")}
                         if current else None)
    result["events"] = [{"observed_at": event["observed_at"], "fields": event["fields"]}
                        for event in report["events"]]
    result["attentions"] = [{key: item[key] for key in ("goal", "progress_summary", "status")}
                            for item in report["attentions"]]
    return result
