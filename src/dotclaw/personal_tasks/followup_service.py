"""事务持续跟进业务服务。"""

from datetime import UTC, date, datetime
from typing import Callable
from uuid import uuid4
from zoneinfo import ZoneInfo

from .models import PersonalTask, PersonalTaskKind, PersonalTaskStatus, ReminderChange, TaskDeadline, TaskPlanning
from .repository import FollowupRepository, PersonalTaskVersionConflict
from .service import InvalidPersonalTaskInput
from .followup_models import (FollowupArrangementSnapshot, FollowupContactPreferenceSnapshot, FollowupMode,
    FollowupFeedbackInput, FollowupNodeKind, FollowupSetInput, FollowupSource, FollowupStatus,
    FollowupStopInput, FollowupStopReason, FollowupWaiting, FollowupProgress, FollowupReportKind, FollowupSourceKind,
    FollowupDetail, FollowupCheck, FollowupSkip, AppliedFollowupCheck, FollowupDecision, FollowupDecisionV2, FollowupNextContact, JSONValue)
from .followup_rules import make_checkpoint, task_checkpoints


class FollowupService:
    """围绕事务安排、进展和后台检查的确定性业务入口。"""

    def __init__(self, repository: FollowupRepository, *, timezone: ZoneInfo, clock: Callable[[], datetime] | None = None) -> None:
        self._repository = repository
        self._timezone = timezone
        self._clock = clock or (lambda: datetime.now(UTC))

    async def get(self, task_id: str) -> FollowupDetail:
        return await self._repository.get(task_id)

    async def get_preferences(self) -> FollowupContactPreferenceSnapshot:
        return await self._repository.get_preferences()

    async def set(self, value: FollowupSetInput, source: FollowupSource, operation_key: str) -> FollowupDetail:
        detail = await self._repository.get(value.task_id, for_update=True)
        if detail.task.version != value.expected_task_version:
            raise PersonalTaskVersionConflict(value.task_id)
        current = detail.arrangement
        if (current.version if current else None) != value.expected_followup_version:
            raise PersonalTaskVersionConflict(value.task_id)
        known = {node.id for node in (current.checkpoints if current else ())}
        if len(set(value.remove_checkpoint_ids)) != len(value.remove_checkpoint_ids):
            raise InvalidPersonalTaskInput("remove_checkpoint_ids 不能重复")
        if not set(value.remove_checkpoint_ids).issubset(known):
            raise InvalidPersonalTaskInput("要删除的跟进节点不存在")
        removable = {node.id for node in (current.checkpoints if current else ()) if node.kind in (FollowupNodeKind.PROGRESS, FollowupNodeKind.USER_TIME)}
        if not set(value.remove_checkpoint_ids).issubset(removable):
            raise InvalidPersonalTaskInput("只能删除 progress 或 user_time 节点")
        reenable = current is not None and current.status == FollowupStatus.STOPPED
        nodes = [] if reenable else [node for node in (current.checkpoints if current else ()) if node.id not in value.remove_checkpoint_ids]
        if len(value.agreement) > 2000 or len(value.source_quote) > 1000 or (value.min_contact_interval_minutes is not None and value.min_contact_interval_minutes < 1):
            raise InvalidPersonalTaskInput("约定、来源引用或联系频率无效")
        first = value.first_checkpoint
        if first is not None:
            if first.at.tzinfo is None or first.at.utcoffset() is None:
                raise InvalidPersonalTaskInput("跟进节点时间必须包含时区")
            if first.kind not in (FollowupNodeKind.PROGRESS, FollowupNodeKind.USER_TIME):
                raise InvalidPersonalTaskInput("first_checkpoint 仅支持 progress 或 user_time")
            if first.kind == FollowupNodeKind.USER_TIME and not first.explicit_time:
                raise InvalidPersonalTaskInput("user_time 节点必须标记为明确时间")
            if first.at <= self._clock().astimezone(UTC) and first.explicit_time:
                raise InvalidPersonalTaskInput("明确联系时间已过，需要重新确认")
            if len(first.purpose) > 200:
                raise InvalidPersonalTaskInput("跟进节点说明最多 200 字")
            same = next((node for node in nodes if node.kind == first.kind and node.at == first.at and node.purpose == first.purpose and node.explicit_time == first.explicit_time), None)
            if same is None:
                source_ref = source.request_id or source.input_message_id or source.run_id or operation_key
                nodes.append(make_checkpoint(first.kind, first.at, first.purpose, f"task:{value.task_id}:user:{source_ref}", first.explicit_time))
        if current is None or reenable:
            task = detail.task
            deadline = self._deadline(task.deadline_kind, task.deadline)
            event_time = self._deadline(task.event_time_kind, task.event_time)
            scheduled = self._deadline(task.scheduled_time_kind, task.scheduled_time)
            now = self._clock().astimezone(UTC)
            personal_task = PersonalTask(task.id, task.title, task.description, PersonalTaskStatus(task.status), deadline, now, now, None, task.version, TaskPlanning(PersonalTaskKind.EVENT if event_time else PersonalTaskKind.TASK, event_time, scheduled, task.time_text,
                end_time=self._deadline(task.end_time_kind, task.end_time)))
            preferences = await self._repository.get_preferences()
            generated = task_checkpoints(personal_task, now=now, timezone=self._timezone, preferences=preferences)
            nodes.extend(node for node in generated if node.kind not in (FollowupNodeKind.PROGRESS, FollowupNodeKind.USER_TIME))
            if not nodes:
                raise InvalidPersonalTaskInput("缺少截止、处理安排或明确检查时间，需要先澄清")
        if len(nodes) > 8:
            raise InvalidPersonalTaskInput("跟进节点最多 8 个")
        nodes.sort(key=lambda node: (node.at, node.id))
        arrangement = FollowupArrangementSnapshot(FollowupStatus.ACTIVE, None, value.agreement, source,
            FollowupWaiting.CHECKPOINT if nodes else FollowupWaiting.USER, tuple(nodes), min((node.at for node in nodes), default=None),
            None if reenable else (current.contact_after if current else None),
            value.min_contact_interval_minutes if "min_contact_interval_minutes" in value.model_fields_set else (current.min_contact_interval_minutes if current else None),
            0 if reenable else (current.consecutive_not_done if current else 0), (current.version + 1) if current else 1,
            FollowupMode.EXPLICIT, current.discovery_basis if current else None,
            current.next_action_reason if current else None, current.review_basis if current else None,
            current.review_count if current else 0)
        await self._repository.upsert_followup(value.task_id, arrangement, expected_task_version=value.expected_task_version, expected_followup_version=value.expected_followup_version)
        return await self._repository.get(value.task_id)

    @staticmethod
    def _deadline(kind: str | None, value: str | None) -> TaskDeadline | None:
        if kind is None:
            return None
        return TaskDeadline(kind, date.fromisoformat(value) if kind == "date" else datetime.fromisoformat(value.replace("Z", "+00:00")))

    async def stop(self, value: FollowupStopInput, source: FollowupSource, operation_key: str) -> FollowupDetail:
        detail = await self._repository.get(value.task_id, for_update=True)
        current = detail.arrangement
        if current is None or detail.task.version != value.expected_task_version or current.version != value.expected_followup_version:
            raise PersonalTaskVersionConflict(value.task_id)
        stopped = FollowupArrangementSnapshot(FollowupStatus.STOPPED, FollowupStopReason.USER_STOPPED, current.agreement, source,
            FollowupWaiting.NONE, (), None, current.contact_after, current.min_contact_interval_minutes, current.consecutive_not_done, current.version + 1,
            current.mode, current.discovery_basis, current.next_action_reason, current.review_basis, current.review_count)
        await self._repository.upsert_followup(value.task_id, stopped, expected_task_version=value.expected_task_version, expected_followup_version=value.expected_followup_version)
        return await self._repository.get(value.task_id)

    async def record_feedback(self, value: FollowupFeedbackInput, source: FollowupSource, operation_key: str) -> FollowupDetail:
        detail, _ = await self.record_feedback_with_changes(value, source, operation_key)
        return detail

    async def record_feedback_with_changes(self, value: FollowupFeedbackInput, source: FollowupSource,
                                           operation_key: str) -> tuple[FollowupDetail, tuple[ReminderChange, ...]]:
        """返回本次写入实际产生的提醒变动，避免从最终状态猜测原因。"""
        detail = await self._repository.get(value.task_id)
        current = detail.arrangement
        if current is None:
            raise InvalidPersonalTaskInput("事务尚未启用跟进")
        fields = value.model_fields_set
        summary = value.summary if "summary" in fields else (detail.progress.summary if detail.progress else value.source_quote)
        blocker = value.blocker if "blocker" in fields else (detail.progress.blocker if detail.progress else None)
        if not summary or len(summary) > 2000 or (blocker is not None and len(blocker) > 1000) or len(value.source_quote) > 1000:
            raise InvalidPersonalTaskInput("进展摘要、阻碍或来源引用长度无效")
        if value.contact_after is not None and (value.contact_after.tzinfo is None or value.contact_after.utcoffset() is None):
            raise InvalidPersonalTaskInput("contact_after 必须包含时区")
        now = self._clock().astimezone(UTC)
        if "next_contact" in fields and (source.kind not in (FollowupSourceKind.ASSISTANT_INPUT, FollowupSourceKind.WEB_INPUT) or not (source.input_message_id or source.request_id)):
            raise InvalidPersonalTaskInput("next_contact 必须来自当前真实用户输入")
        progress = FollowupProgress(str(uuid4()), 0, summary, blocker, value.report, source, value.source_quote, now, operation_key)
        changes = await self._repository.record_feedback(value.task_id, progress,
            expected_task_version=value.expected_task_version, expected_followup_version=value.expected_followup_version,
            deadline_supplied="deadline" in fields, deadline=value.deadline,
            scheduled_time_supplied="scheduled_time" in fields, scheduled_time=value.scheduled_time,
            contact_after_supplied="contact_after" in fields, contact_after=value.contact_after,
            next_contact_supplied="next_contact" in fields, next_contact=value.next_contact,
            now=now, timezone=self._timezone)
        return await self._repository.get(value.task_id), changes

    async def update_preferences(self, value: FollowupContactPreferenceSnapshot, *, expected_version: int) -> FollowupContactPreferenceSnapshot:
        try:
            datetime.strptime(value.window_start, "%H:%M")
            datetime.strptime(value.window_end, "%H:%M")
        except ValueError as error:
            raise InvalidPersonalTaskInput("联系窗口时刻必须使用 HH:MM") from error
        if value.window_start >= value.window_end:
            raise InvalidPersonalTaskInput("联系窗口必须是同一天内的 start < end")
        return await self._repository.update_preferences(value, expected_version=expected_version, now=self._clock().astimezone(UTC), timezone=self._timezone.key)

    async def prepare_check(self, task_id: str, now: datetime) -> FollowupCheck | FollowupSkip:
        return await self._repository.prepare_check(task_id, now, self._timezone.key)

    async def validate_check(self, check_id: str, attempt: int, now: datetime) -> FollowupCheck | FollowupSkip:
        return await self._repository.validate_check(check_id, attempt, now)

    async def list_due(self, *, now: datetime, limit: int = 20) -> tuple[str, ...]:
        return await self._repository.list_due(now=now, limit=limit)

    async def discover_observations(self, now: datetime, limit: int = 20) -> tuple[str, ...]:
        return await self._repository.discover_observations(now=now, limit=limit, timezone=self._timezone)

    async def bind_request(self, check_id: str, attempt: int, request_json: dict[str, JSONValue], now: datetime) -> FollowupCheck | FollowupSkip:
        return await self._repository.bind_request(check_id, attempt, request_json, now)

    async def load_check(self, check_id: str) -> FollowupCheck:
        return await self._repository.load_check(check_id)

    async def list_recoverable(self) -> tuple[FollowupCheck, ...]:
        return await self._repository.list_recoverable()

    async def mark_run_completed(self, check_id: str, attempt: int, now: datetime) -> FollowupCheck:
        return await self._repository.mark_run_completed(check_id, attempt, now)

    async def retry_check(self, check_id: str, now: datetime) -> FollowupCheck:
        return await self._repository.retry_check(check_id, now=now)

    async def retry_latest(self, task_id: str, expected_task_version: int, expected_followup_version: int, now: datetime) -> FollowupCheck:
        return await self._repository.retry_latest(task_id, expected_task_version, expected_followup_version, now)

    async def apply_check(self, check_id: str, decision: FollowupDecision | FollowupDecisionV2, now: datetime) -> AppliedFollowupCheck:
        return await self._repository.apply_check(check_id, decision, now)

    async def fail_check(self, check_id: str, error_code: str, error_message: str, now: datetime) -> FollowupCheck:
        return await self._repository.fail_check(check_id, error_code, error_message, now)
