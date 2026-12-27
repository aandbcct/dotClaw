"""事务跟进 Web 请求与主动消息响应模型。"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from ...assistant.schemas import FollowupPreferencesUpdateInput


class StrictFollowupRequest(BaseModel):
    """拒绝 Web 入参中的未声明字段和隐式类型转换。"""

    model_config = ConfigDict(extra="forbid", strict=True)


class FollowupCheckpointRequest(StrictFollowupRequest):
    """HTTP 中用 JSON 字符串表达节点时刻。"""

    kind: Literal["progress", "user_time"]
    at: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
    purpose: str
    explicit_time: bool


class DateDeadlineRequest(StrictFollowupRequest):
    """HTTP 日期截止的 JSON 形状。"""

    kind: Literal["date"]
    value: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


class DateTimeDeadlineRequest(StrictFollowupRequest):
    """HTTP 时刻截止的 JSON 形状。"""

    kind: Literal["datetime"]
    value: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")


TaskDeadlineRequest = Annotated[DateDeadlineRequest | DateTimeDeadlineRequest, Field(discriminator="kind")]


class FollowupSetRequest(StrictFollowupRequest):
    """设置跟进时携带 Web 幂等请求标识。"""

    request_id: str = Field(min_length=1, max_length=100)
    task_id: str = Field(min_length=1)
    expected_task_version: int = Field(ge=1, strict=True)
    expected_followup_version: int | None
    agreement: str
    first_checkpoint: FollowupCheckpointRequest | None = None
    remove_checkpoint_ids: list[str] = Field(default_factory=list)
    min_contact_interval_minutes: int | None = Field(default=None, ge=1, strict=True)
    source_quote: str


class FollowupNextContactRequest(StrictFollowupRequest):
    """明确下一次联系的时刻与目的。"""

    at: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
    purpose: str = Field(min_length=1, max_length=200)


class FollowupFeedbackRequest(StrictFollowupRequest):
    """提交进展时保留未提供字段与显式空值的区别。"""

    review_id: str | None = None
    review_version: int | None = Field(default=None, ge=1)

    request_id: str = Field(min_length=1, max_length=100)
    task_id: str = Field(min_length=1)
    expected_task_version: int = Field(ge=1, strict=True)
    expected_followup_version: int = Field(ge=1, strict=True)
    report: Literal["updated", "not_done", "completed", "cancelled"]
    source_quote: str
    summary: str | None = None
    blocker: str | None = None
    contact_after: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
    next_contact: FollowupNextContactRequest | None = None
    scheduled_time: TaskDeadlineRequest | None = None
    deadline: TaskDeadlineRequest | None = None


class FollowupStopRequest(StrictFollowupRequest):
    """停止跟进时携带 Web 幂等请求标识。"""

    request_id: str = Field(min_length=1, max_length=100)
    task_id: str = Field(min_length=1)
    expected_task_version: int = Field(ge=1, strict=True)
    expected_followup_version: int = Field(ge=1, strict=True)
    source_quote: str


class FollowupRetryRequest(StrictFollowupRequest):
    """重试最新失败检查的版本与幂等标识。"""

    request_id: str = Field(min_length=1, max_length=100)
    task_id: str = Field(min_length=1)
    expected_task_version: int = Field(ge=1, strict=True)
    expected_followup_version: int = Field(ge=1, strict=True)


class ContactPreferencesRequest(FollowupPreferencesUpdateInput):
    """修改联系时段时携带 Web 幂等请求标识。"""

    request_id: str = Field(min_length=1, max_length=100)


class FollowupTaskRef(StrictFollowupRequest):
    """主动消息关联的事务标题快照。"""

    id: str
    title: str


class FollowupDeliverySummary(StrictFollowupRequest):
    """主动消息的投递状态摘要。"""

    attempted: int = Field(ge=0)
    accepted: int = Field(ge=0)
    failed: int = Field(ge=0)
    skipped: int = Field(ge=0)


class FollowupMessageResponse(StrictFollowupRequest):
    """仅用于主动跟进消息列表，不改写普通对话消息。"""

    id: int = Field(ge=1)
    kind: Literal["followup"]
    created_at: datetime
    body: str
    task_refs: list[FollowupTaskRef]
    read_at: datetime | None
    superseded_at: datetime | None
    delivery_summary: FollowupDeliverySummary
    check_id: str | None
    strategy: Literal["task", "awareness"] | None
    purpose: Literal["question", "report", "correction"] | None
    attention_ids: list[str]
    event_ids: list[str]
    basis_status: Literal["available", "unavailable"] | None
    superseded_by_id: int | None
    deliver_after: datetime | None
    can_reply: bool


class FollowupMessagesResponse(StrictFollowupRequest):
    """主动消息的稳定游标分页。"""

    items: list[FollowupMessageResponse]
    next_after_id: int | None = None
    next_before_id: int | None = None
