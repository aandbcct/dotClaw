"""冻结的感知输入只用于感知策略，真实标识由提交方映射。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ..personal_tasks.followup_models import FollowupCheckAttempt, FollowupCheckState


class AwarenessInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    check_id: str
    schema_version: Literal["awareness_v1"] = "awareness_v1"
    now: datetime
    timezone: str
    trigger_kind: Literal["event", "watch_due", "exploration"]
    event_id: str | None = None
    attention_id: str | None = None
    scheduled_at: datetime | None = None
    contact_allowed_at: datetime
    preference_version: int
    attentions: dict[str, dict]
    events: dict[str, dict]
    sources: dict[str, dict]
    related: dict[str, dict]
    tasks: dict[str, dict]
    truncated: bool
    coverage: str


@dataclass(frozen=True)
class AwarenessCheck:
    id: str
    attempt: int
    run_id: str
    state: FollowupCheckState
    input: AwarenessInput
    request: dict | None
    attempts: tuple[FollowupCheckAttempt, ...]
    notification_id: int | None
    retry_at: datetime | None
    error_code: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    trigger_kind: str
    event_id: str | None
    attention_id: str | None


@dataclass(frozen=True)
class ReviewResult:
    check: AwarenessCheck
    notification_id: int | None
