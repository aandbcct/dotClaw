"""通知与网页投递事实。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from .followup_models import FollowupNodeKind


@dataclass(frozen=True)
class NotificationMember:
    task_id: str
    title_snapshot: str
    missed: bool
    overdue: bool
    current_status: str | None = None
    current_is_overdue: bool | None = None


@dataclass(frozen=True)
class NotificationDelivery:
    notification_id: int
    channel: str
    claim_id: str
    status: Literal["attempted", "accepted", "failed", "skipped"]
    attempted_at: datetime
    reported_at: datetime | None
    error: str | None
    attempt_count: int = 1


@dataclass(frozen=True)
class Notification:
    id: int
    kind: Literal["reminder", "recovery_summary", "followup", "background", "operations"]
    occurrence_id: str | None
    created_at: datetime
    read_at: datetime | None
    title: str
    body: str
    members: tuple[NotificationMember, ...]
    deliveries: tuple[NotificationDelivery, ...] = ()
    followup_check_id: str | None = None
    contact_keys: tuple[tuple[FollowupNodeKind, str], ...] = ()
    superseded_at: datetime | None = None
    background_execution_id: str | None = None
    deliver_after: datetime | None = None
    background_job_id: str | None = None
    strategy: Literal["task", "awareness"] | None = None
    purpose: Literal["question", "report", "correction"] | None = None
    attention_ids: tuple[str, ...] = ()
    event_ids: tuple[str, ...] = ()
    basis_status: Literal["available", "unavailable"] | None = None
    superseded_by_id: int | None = None
    can_reply: bool = False

    @property
    def check_id(self) -> str | None:
        return self.followup_check_id


@dataclass(frozen=True)
class NotificationPage:
    items: tuple[Notification, ...]
    next_before_id: int | None
    unread_count: int
    watermark: int


@dataclass(frozen=True)
class NotificationChanges:
    items: tuple[Notification, ...]
    next_after_id: int
    has_more: bool
    unread_count: int
    watermark: int


@dataclass(frozen=True)
class NotificationCapabilities:
    system_channel: Literal["windows", "browser"]
    native_enabled: bool
    native_error: str | None = None


@dataclass(frozen=True)
class NotificationInputLink:
    input_message_id: str
    assistant_id: str
    notification_id: int | None
    created_at: datetime
    notification: Notification | None


@dataclass(frozen=True)
class FollowupNotificationPage:
    items: tuple[Notification, ...]
    next_after_id: int
    next_before_id: int | None
    has_more: bool
