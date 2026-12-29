"""为助理模型上下文生成有界的业务状态摘要。"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .models import AssistantInputRef, RequestFollowupIntent
from .service import ASSISTANT_ID
from ..personal_tasks.notification_models import Notification
from .sqlite_repository import SqliteAssistantRepository
from ..personal_tasks.followup_repository import SqliteFollowupRepository
from ..personal_tasks.repository import PersonalTaskNotFound
from ..personal_tasks.notification_service import NotificationService

if TYPE_CHECKING:
    from ..awareness.reports import ReportService
    from .history.models import HistoryTarget


class AssistantContextReader:
    """读取当前输入时间、未结请求、跟进事实和最近展示快照。"""

    def __init__(
        self,
        repository: SqliteAssistantRepository,
        timezone: ZoneInfo,
        scheduler_enabled: bool,
        notification_service: NotificationService | None = None,
        reports: ReportService | None = None,
    ) -> None:
        self._repository = repository
        self._timezone = timezone
        self._scheduler_enabled = scheduler_enabled
        self._notification_service = notification_service
        self._reports = reports

    async def read(self, assistant_id: str, run_id: str, message_id: str, created_at: datetime, *,
                   reply_notification: Notification | None = None, user_text: str = "",
                   continue_ref: HistoryTarget | None = None) -> str:
        """返回版本化 JSON；数量和页内顺序严格保持有界。"""
        input_ref = AssistantInputRef(run_id=run_id, message_id=message_id, created_at=created_at)
        if assistant_id != ASSISTANT_ID:
            raise ValueError("助理上下文只允许读取个人助理归属")
        requests, request_total = await self._repository.list_requests(
            assistant_id,
            keyword="",
            offset=0,
            limit=10,
            statuses=("awaiting_input", "awaiting_confirmation"),
            calendar_origin="tool",
        )
        result_sets = await self._repository.list_recent_result_sets(assistant_id, limit=3)
        input_notification = reply_notification
        reports = None
        if self._reports:
            explicit = reply_notification.id if reply_notification and reply_notification.kind == "followup" else None
            reports = await asyncio.to_thread(self._reports.context, user_text, created_at, explicit, continue_ref)
            # 事件汇报和失联的历史原文不能被旧跟进工具当成事务反馈。
            if explicit and reports["explicit"]["strategy"] != "task":
                input_notification = None
        pending_contacts = ()
        if self._notification_service is not None:
            pending_contacts = await self._notification_service.list_pending_followup_contacts(
                assistant_id=assistant_id,
                created_after=input_ref.created_at - timedelta(days=7),
                limit=3,
            )
        if input_notification is not None:
            pending_contacts = tuple(item for item in pending_contacts if item.id != input_notification.id)
        linked_task_ids: list[str] = [member.task_id for member in input_notification.members] if input_notification is not None else []
        linked_task_ids.extend(member.task_id for item in pending_contacts for member in item.members)
        for request in requests:
            if request.kind != "followup":
                continue
            intent = request.payload.intent_args
            if not isinstance(intent, RequestFollowupIntent):
                raise ValueError("followup 请求动作与 kind 不匹配")
            intent_task_id = intent.task_id
            linked_task_ids.extend(request.payload.selected_task_ids)
            if intent_task_id is not None:
                linked_task_ids.append(intent_task_id)
        followup_items = []
        followup_repository = SqliteFollowupRepository(self._repository.db_path)
        for task_id in list(dict.fromkeys(linked_task_ids))[:10]:
            try:
                detail = await followup_repository.get(task_id)
            except PersonalTaskNotFound:
                continue
            arrangement = detail.arrangement
            followup_items.append({
                "task_id": detail.task.id,
                "title": detail.task.title,
                "status": detail.task.status,
                "task_version": detail.task.version,
                "progress_summary": detail.progress.summary if detail.progress else None,
                "blocker": detail.progress.blocker if detail.progress else None,
                "progress_sequence": detail.progress.sequence if detail.progress else 0,
                "agreement": arrangement.agreement if arrangement else None,
                "followup_status": arrangement.status.value if arrangement else None,
                "followup_version": arrangement.version if arrangement else None,
                "followup_mode": (arrangement.mode.value if hasattr(arrangement.mode, "value") else arrangement.mode) if arrangement else None,
                "waiting": arrangement.waiting.value if arrangement else None,
                "next_check_at": _timestamp(arrangement.next_check_at) if arrangement and arrangement.next_check_at else None,
                "recent_error": detail.recent_error,
            })
        input_local = input_ref.created_at.astimezone(self._timezone)
        input_date = input_local.date()
        weekdays = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
        payload = {
            "schema_version": 1,
            "time": {
                "now_utc": _timestamp(datetime.now(UTC)),
                "business_timezone": self._timezone.key,
                "input_created_at": _timestamp(input_ref.created_at),
                "input_local": input_local.isoformat(timespec="seconds"),
                "date_weekday_reference": [
                    {
                        "date": (input_date + timedelta(days=offset)).isoformat(),
                        "weekday": weekdays[(input_date + timedelta(days=offset)).weekday()],
                        "days_from_input": offset,
                    }
                    for offset in range(14)
                ],
            },
            "requests": {
                "items": [
                    {
                        "id": request.id,
                        "kind": request.kind,
                        "summary": request.summary,
                        "status": request.status,
                        "version": request.version,
                        "updated_at": _timestamp(request.updated_at),
                        "planning_stage": request.payload.planning_stage,
                        "missing_fields": request.payload.missing_fields,
                        "event_ids": request.payload.selected_task_ids if request.payload.planning_stage else [],
                        **({"calendar": {"operation": request.payload.calendar_review.operation,
                                         "reason": request.payload.calendar_review.reason,
                                         "unplaced": len(request.payload.calendar_review.unplaced),
                                         "conflicts": len(request.payload.calendar_review.check.conflicts)}}
                           if request.payload.calendar_review else {}),
                    }
                    for request in requests
                ],
                "total": request_total,
                "has_more": request_total > len(requests),
            },
            "followups": {
                "items": followup_items,
                "scope": "仅包含当前输入关联通知或未结跟进澄清请求明确关联的事务",
            },
            "input_notification": {
                "id": input_notification.id,
                "kind": input_notification.kind,
                "title": input_notification.title,
                "body": input_notification.body,
                "task_ids": [member.task_id for member in input_notification.members],
                "contact_keys": [[kind.value, basis] for kind, basis in input_notification.contact_keys],
            } if input_notification is not None else None,
            "pending_contacts": [
                {
                    "notification_id": notification.id,
                    "created_at": _timestamp(notification.created_at),
                    "title": notification.title,
                    "body": notification.body,
                    "read_at": _timestamp(notification.read_at) if notification.read_at else None,
                    "members": [
                        next(item for item in followup_items if item["task_id"] == member.task_id)
                        for member in notification.members
                        if any(item["task_id"] == member.task_id for item in followup_items)
                    ],
                }
                for notification in pending_contacts
            ],
            "result_sets": [
                {
                    "id": result_set.id,
                    "created_at": _timestamp(result_set.created_at),
                    "total": len(result_set.items),
                    "items": [
                        {
                            "id": item.id,
                            "title": item.title,
                            "version": item.version,
                        }
                        for item in result_set.items[:20]
                    ],
                    "has_more": len(result_set.items) > 20,
                }
                for result_set in result_sets
            ],
            "scheduler": {"enabled": self._scheduler_enabled},
        }
        if reports and (reports["explicit"] or reports["recent"]):
            payload["reports"] = reports
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
