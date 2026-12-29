"""后台工具的严格 JSON 边界模型。"""

from datetime import datetime
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _parse_rfc3339(value):
    if isinstance(value, str):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value) is None:
            raise ValueError("时间必须是带偏移的 RFC3339 字符串")
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


AwareDateTime = Annotated[datetime, BeforeValidator(_parse_rfc3339)]


class ScheduleInput(StrictModel):
    model_config = ConfigDict(extra="forbid", strict=True, json_schema_extra={
        "allOf": [
            {"if": {"properties": {"kind": {"const": "immediate"}}, "required": ["kind"]}, "then": {"not": {"anyOf": [{"required": ["at"]}, {"required": ["local_time"]}, {"required": ["timezone"]}, {"required": ["weekdays"]}, {"required": ["day"]}, {"required": ["month"]}]}}},
            {"if": {"properties": {"kind": {"const": "at"}}, "required": ["kind"]}, "then": {"required": ["at"], "not": {"anyOf": [{"required": ["local_time"]}, {"required": ["timezone"]}, {"required": ["weekdays"]}, {"required": ["day"]}, {"required": ["month"]}]}}},
            {"if": {"properties": {"kind": {"enum": ["daily", "weekly", "monthly", "yearly"]}}, "required": ["kind"]}, "then": {"required": ["local_time", "timezone"]}},
            {"if": {"properties": {"kind": {"const": "weekly"}}, "required": ["kind"]}, "then": {"required": ["weekdays"]}},
            {"if": {"properties": {"kind": {"const": "monthly"}}, "required": ["kind"]}, "then": {"required": ["day"]}},
            {"if": {"properties": {"kind": {"const": "yearly"}}, "required": ["kind"]}, "then": {"required": ["month", "day"]}},
        ]
    })
    kind: Literal["immediate", "at", "daily", "weekly", "monthly", "yearly"] = Field(description="执行安排类型：immediate 立即开始，at 为一次性绝对时刻，其余为指定时区的周期安排。")
    at: AwareDateTime | None = Field(default=None, description="at 类型的一次性 RFC3339 绝对时刻，必须带时区偏移。")
    local_time: Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")] | None = Field(default=None, description="周期安排的本地时刻，24 小时制 HH:MM。")
    timezone: str | None = Field(default=None, description="周期安排固定使用的 IANA 时区名称。")
    weekdays: list[Annotated[int, Field(ge=0, le=6)]] | None = Field(default=None, min_length=1, description="weekly 类型的星期编号列表，周一为 0、周日为 6。")
    day: Annotated[int, Field(ge=1, le=31)] | None = Field(default=None, description="monthly/yearly 类型的日；不存在的日期按日历规则跳过。")
    month: Annotated[int, Field(ge=1, le=12)] | None = Field(default=None, description="yearly 类型的月份，1 到 12。")

    @model_validator(mode="after")
    def exact_schedule(self):
        keys = {"kind"}
        expected = {
            "immediate": set(), "at": {"at"}, "daily": {"local_time", "timezone"},
            "weekly": {"local_time", "timezone", "weekdays"},
            "monthly": {"local_time", "timezone", "day"},
            "yearly": {"local_time", "timezone", "month", "day"},
        }[self.kind]
        actual = self.model_fields_set - {"kind"}
        if actual != expected:
            raise ValueError("安排字段与 kind 不匹配")
        if any(getattr(self, key) is None for key in expected):
            raise ValueError("安排字段不能为 null")
        if self.kind == "at" and self.at.tzinfo is None:
            raise ValueError("at 必须包含时区偏移")
        return self


class InputRefInput(StrictModel):
    kind: Literal["url", "file", "artifact"] = Field(description="资料来源类型；file 仅限当前工作区，artifact 必须是已登记产物。")
    value: Annotated[str, Field(min_length=1, description="资料地址、工作区路径或已登记产物 ID。")]
    label: Annotated[str, Field(max_length=200, description="供执行上下文辨识资料的可选标签。")] | None = None

    @model_validator(mode="after")
    def validate_reference(self):
        if self.kind == "url":
            parsed = urlsplit(self.value)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
                raise ValueError("URL 资料只允许不含凭据的 HTTP(S) 地址")
        return self


WorkId = Annotated[str, Field(pattern=r"\S")]


class WorkLinks(StrictModel):
    attention_ids: list[WorkId] = Field(default_factory=list, description="明确引用的关注 ID，可省略。")
    origin_check_id: WorkId | None = Field(default=None, description="触发委托的判断 ID，不能使用事件或采集 ID。")

    @model_validator(mode="after")
    def normalize_links(self):
        self.attention_ids = sorted(set(self.attention_ids))
        return self


class LinkExecutionInput(WorkLinks):
    job_id: WorkId
    execution_id: WorkId

    @model_validator(mode="after")
    def require_link(self):
        if not self.attention_ids and self.origin_check_id is None:
            raise ValueError("单轮绑定至少需要一个关注或判断")
        return self


class LinkExecutionReceipt(StrictModel):
    job_id: WorkId
    execution_id: WorkId
    attention_ids: list[WorkId]
    origin_check_id: WorkId | None
    added_count: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_receipt(self):
        count = len(self.attention_ids) + int(self.origin_check_id is not None)
        if not count or self.added_count > count or self.attention_ids != sorted(set(self.attention_ids)):
            raise ValueError("单轮绑定幂等回执无效")
        return self


class CreateJobFields(StrictModel):
    title: Annotated[str, Field(min_length=1, max_length=200, description="后台任务标题。")]
    objective: Annotated[str, Field(min_length=1, max_length=4000, description="希望任务达成的目标。")]
    instructions: Annotated[str, Field(min_length=1, max_length=32000, description="每次执行使用的具体操作指令。")]
    schedule: ScheduleInput = Field(description="一次性或周期安排；周期时区保存后固定。")
    expected_output: Annotated[str, Field(max_length=8000, description="期望输出形式，可留空。")] = ""
    constraints: list[Annotated[str, Field(max_length=2000)]] = Field(default_factory=list, max_length=32, description="给执行者的工作指令，不改变系统权限。")
    input_refs: list[InputRefInput] = Field(default_factory=list, max_length=64, description="输入资料引用，不扩大或限定工作区权限。")
    task_id: str | None = Field(default=None, description="可选关联事务 ID；不提供不影响任务独立运行。")
    valid_until: AwareDateTime | None = Field(default=None, description="任务硬截止时刻；超过后不再启动后续执行。")
    occurrence_ttl_seconds: Annotated[int, Field(gt=0, description="单轮执行最长存活秒数，超时后结束该轮。")] | None = None
    continuity: Literal["independent", "continue"] = Field(default="independent", description="独立模式每轮新上下文；continue 从上轮输出开启新上下文，不复用旧运行工具或槽缓存。")
    notification_mode: Literal["each", "silent"] = Field(default="each", description="each 为每次完成创建通知；silent 不推送，但仍保留站内通知记录。")

    @model_validator(mode="after")
    def valid_until_is_aware(self):
        if self.valid_until is not None and self.valid_until.tzinfo is None:
            raise ValueError("valid_until 必须包含时区偏移")
        return self


class CreateJobInput(CreateJobFields, WorkLinks):
    """只有前台工具可以在创建时指定工作归属。"""

    part: Annotated[str, Field(min_length=1, max_length=200, description="个人助理必填该分项对应的本轮原文，如查车。重试沿用同一原文。")] | None = None

    @field_validator("attention_ids", "origin_check_id", mode="before")
    @classmethod
    def empty_link(cls, value, info):
        if info.field_name == "attention_ids" and value is None:
            return []
        if info.field_name == "origin_check_id" and value == "":
            return None
        return value


class UpdateJobInput(StrictModel):
    model_config = ConfigDict(extra="forbid", strict=True, json_schema_extra={
        "anyOf": [{"required": [name]} for name in ("title", "objective", "instructions", "expected_output", "constraints", "input_refs", "task_id", "schedule", "valid_until", "occurrence_ttl_seconds", "continuity", "notification_mode")],
        "allOf": [{"not": {"properties": {name: {"type": "null"}}, "required": [name]}} for name in ("title", "objective", "instructions", "expected_output", "constraints", "input_refs", "schedule", "continuity", "notification_mode")],
    })
    title: Annotated[str, Field(min_length=1, max_length=200, description="替换任务标题。")] | None = None
    objective: Annotated[str, Field(min_length=1, max_length=4000, description="替换任务目标。")] | None = None
    instructions: Annotated[str, Field(min_length=1, max_length=32000, description="替换每轮执行指令。")] | None = None
    expected_output: Annotated[str, Field(max_length=8000, description="替换期望输出形式，可使用空字符串清除。")] | None = None
    constraints: list[Annotated[str, Field(max_length=2000)]] | None = Field(default=None, description="整体替换工作指令，不改变系统权限。")
    input_refs: list[InputRefInput] | None = Field(default=None, description="整体替换资料引用，不改变工作区权限。")
    task_id: str | None = Field(default=None, description="关联事务 ID；显式 null 清除关联。")
    schedule: ScheduleInput | None = Field(default=None, description="整体替换未来安排，不会取消已领取执行。")
    valid_until: AwareDateTime | None = Field(default=None, description="任务硬截止时刻；显式 null 表示不设截止。")
    occurrence_ttl_seconds: Annotated[int, Field(gt=0, description="每轮最长存活秒数。")] | None = Field(default=None, description="显式 null 表示不设单轮 TTL。")
    continuity: Literal["independent", "continue"] | None = Field(default=None, description="独立模式不继承上轮内容；continue 只交接上轮输出至新上下文。")
    notification_mode: Literal["each", "silent"] | None = Field(default=None, description="silent 仅关闭推送，仍创建站内通知记录。")

    @model_validator(mode="after")
    def nonempty_patch(self):
        if not self.model_fields_set:
            raise ValueError("至少提供一个修改字段")
        nullable = {"task_id", "valid_until", "occurrence_ttl_seconds"}
        for field in self.model_fields_set - nullable:
            if getattr(self, field) is None:
                raise ValueError(f"{field} 不接受 null")
        if self.constraints is not None and len(self.constraints) > 32:
            raise ValueError("constraints 最多 32 项")
        if self.input_refs is not None and len(self.input_refs) > 64:
            raise ValueError("input_refs 最多 64 项")
        if self.valid_until is not None and self.valid_until.tzinfo is None:
            raise ValueError("valid_until 必须包含时区偏移")
        return self


class JobListInput(StrictModel):
    lifecycle: Literal["active", "stopped", "finished", "expired", "archived"] | None = None
    task_id: str | None = None
    before_id: str | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 30


class JobIdInput(StrictModel):
    job_id: Annotated[str, Field(min_length=1, description="后台任务 ID。")]


class VersionedJobInput(JobIdInput):
    expected_version: Annotated[int, Field(ge=1, description="读取任务时返回的当前版本，用于拒绝过期修改。")]


class ExecutionIdInput(StrictModel):
    execution_id: Annotated[str, Field(min_length=1, description="后台执行 ID。")]


class ExecutionListInput(StrictModel):
    job_id: Annotated[str, Field(min_length=1, description="后台任务 ID。")]
    before_id: str | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 30


class ResultEnvelopeInput(StrictModel):
    schema_version: Literal[1]
    completion: Literal["completed", "partial", "blocked"]
    answer: Annotated[str, Field(max_length=64000)]
    completed_items: list[Annotated[str, Field(max_length=2000)]] = Field(max_length=64)
    remaining_items: list[Annotated[str, Field(max_length=2000)]] = Field(max_length=64)
    conclusions: list[Annotated[str, Field(max_length=2000)]] = Field(max_length=64)
    artifact_ids: list[Annotated[str, Field(min_length=1)]] = Field(max_length=64)
    made_progress: bool
