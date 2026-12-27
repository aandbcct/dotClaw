"""日历只读投影、约束及本地日程的输入输出。"""

from dataclasses import dataclass
from datetime import UTC, datetime
import re
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from .models import PersonalTask


class CalendarModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True, serialize_by_alias=True)


def parse_instant(value: str | datetime) -> datetime:
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", value):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("需要带偏移的 RFC3339 时刻")
    return value.astimezone(UTC)


Instant = Annotated[datetime, BeforeValidator(parse_instant)]


class Interval(CalendarModel):
    start: Instant
    end: Instant

    @model_validator(mode="after")
    def validate_order(self):
        if self.start >= self.end:
            raise ValueError("结束必须晚于开始")
        return self

    def intersect(self, other: "Interval") -> "Interval | None":
        start, end = max(self.start, other.start), min(self.end, other.end)
        return Interval(start=start, end=end) if start < end else None


class WeeklyWindow(CalendarModel):
    weekday: int = Field(ge=1, le=7)
    start: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(pattern=r"^(([01]\d|2[0-3]):[0-5]\d|24:00)$")
    mode: Literal["allow", "block", "prefer", "avoid"]

    @model_validator(mode="after")
    def validate_order(self):
        if self.start >= self.end:
            raise ValueError("时间窗口需同日且结束更晚，跨夜请按日拆分")
        return self


class WeekSettings(CalendarModel):
    timezone: str
    windows: list[WeeklyWindow]

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("时区须使用有效的 IANA 名称") from exc
        return value


class CalendarPreferences(WeekSettings):
    kind: Literal["calendar_preferences"] = "calendar_preferences"
    version: int = Field(ge=1)


class CalendarPreferencesSet(WeekSettings):
    expected_version: int = Field(ge=1)


class CalendarQuery(CalendarModel):
    from_: Instant = Field(alias="from")
    until: Instant
    include_ended: bool = False
    sources: list[str] = Field(default_factory=list, description="要求核对的外部来源；未接通时明确报告覆盖缺失。")


class Constraints(CalendarModel):
    from_: Instant | None = Field(default=None, alias="from")
    until: Instant | None = None
    duration_minutes: int | None = Field(default=None, gt=0, le=31 * 25 * 60)
    windows: list[Interval] = Field(default_factory=list)
    prefer: list[Interval] = Field(default_factory=list)
    avoid: list[Interval] = Field(default_factory=list)
    deadline: Instant | None = None
    related_task_id: str | None = None
    sources: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_order(self):
        if self.from_ and self.until and self.until <= self.from_:
            raise ValueError("可排范围结束必须晚于开始")
        return self


class Coverage(CalendarModel):
    source: str
    from_: Instant = Field(alias="from")
    until: Instant
    as_of: Instant
    status: Literal["complete", "partial", "unavailable", "denied"]


@dataclass(frozen=True)
class BusySource:
    """B 的只读、脱敏投影。无标题、凭据或远端写入接口。"""
    coverage: Coverage
    version: str
    busy: tuple[Interval, ...]


@dataclass(frozen=True)
class CalendarSnapshot:
    tasks: tuple[PersonalTask, ...]
    timezone: ZoneInfo
    as_of: datetime
    preferences: CalendarPreferences
    reports: tuple[PersonalTask, ...] = ()
    sources: tuple[BusySource, ...] = ()


class CalendarTime(CalendarModel):
    kind: Literal["date", "datetime"]
    value: str


class CalendarItem(CalendarModel):
    task_id: str
    version: int
    title: str
    kind: Literal["task", "event"]
    status: Literal["pending", "in_progress", "completed", "cancelled"]
    start: CalendarTime | None
    end: CalendarTime | None
    deadline: CalendarTime | None
    busy: bool
    estimated: bool
    related_task_id: str | None
    reason: str | None = None


class CalendarProjection(CalendarModel):
    timezone: str
    as_of: Instant
    coverage: list[Coverage]
    uncertain: list[CalendarItem]


class CalendarRange(CalendarProjection):
    kind: Literal["calendar_range"] = "calendar_range"
    items: list[CalendarItem]
    deadlines: list[CalendarItem]


class Candidate(Interval):
    reasons: list[str]


class CalendarSlots(CalendarProjection):
    kind: Literal["calendar_slots"] = "calendar_slots"
    subject: str | None = None
    subject_task_id: str | None = None
    subject_version: int | None = None
    busy: list[Interval]
    free: list[Interval]
    candidates: list[Candidate]
    reasons: list[str]


class CalendarChange(CalendarModel):
    task_id: str
    title: str
    before: Interval | None
    after: Interval | None
    before_version: int | None = None
    after_version: int | None = None
    reason: str | None = None


class Conflict(Interval):
    task_id: str
    title: str
    version: int | None
    target_id: str
    target_version: int | None


class CalendarCheck(CalendarModel):
    timezone: str | None = None
    linked_versions: dict[str, int] = Field(default_factory=dict)
    kind: Literal["calendar_check"] = "calendar_check"
    changes: list[CalendarChange] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)
    alternatives: list[Interval] = Field(default_factory=list)
    impacts: list[str] = Field(default_factory=list)
    versions: dict[str, int] = Field(default_factory=dict)
    source_versions: dict[str, str] = Field(default_factory=dict)


Decision = Literal["accept_change", "accept_overlap", "accept_risk", "abandon"]


class CalendarReview(CalendarModel):
    timezone: str | None = None
    request_id: str
    version: int
    display_digest: str
    origin: Literal["tool", "web"]
    run_id: str | None
    summary: str
    changes: list[CalendarChange]
    conflicts: list[Conflict]
    risks: list[str]
    impacts: list[str] = Field(default_factory=list)
    alternatives: list[Interval]
    decisions: list[Decision]
    reselect: Literal["tasks.create", "tasks.update", "followups.feedback"] | None = None


class CalendarReceipt(CalendarModel):
    operation: Literal["tasks.create", "tasks.update", "tasks.status", "followups.feedback", "plans.apply", "batch.apply"] | None = None
    timezone: str | None = None
    impacts: list[str] = Field(default_factory=list)
    receipt_id: str
    summary: str
    changes: list[CalendarChange]
    can_undo: bool


class CalendarReceipts(CalendarModel):
    kind: Literal["calendar_receipts"] = "calendar_receipts"
    items: list[CalendarReceipt]
