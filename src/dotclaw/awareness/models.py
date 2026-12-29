"""独立关注命令、宿主依据及可重放回执。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

type Text = Annotated[str, Field(min_length=1)]


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)


class AttentionBasis(_Input):
    quote: Text | None = None
    check_id: Text | None = None

    @model_validator(mode="after")
    def one_reference(self):
        if (self.quote is None) == (self.check_id is None):
            raise ValueError("请引用本轮用户原话或一项获准的检查")
        return self


class AttentionCreate(_Input):
    until: AwareDatetime | None = Field(default=None, description="用户明确的持续观察截止时刻，保留用户当地时区偏移")
    goal: Text
    end_condition: Text
    task_id: Text | None = None
    source_ids: list[Text] = Field(default_factory=list)
    expected_at: AwareDatetime | None = None
    next_check_at: AwareDatetime | None = None
    report_at: AwareDatetime | None = None
    basis: AttentionBasis


class AttentionPatch(_Input):
    goal: Text | None = None
    end_condition: Text | None = None
    progress_summary: Text | None = None
    waiting_for: Text | None = None
    expected_result: Text | None = None
    expected_at: AwareDatetime | None = None
    next_check_at: AwareDatetime | None = None
    report_at: AwareDatetime | None = None
    source_ids: list[Text] | None = None
    task_id: Text | None = None
    status: Literal["active"] | None = None

    @model_validator(mode="after")
    def check_fields(self):
        if not self.model_fields_set:
            raise ValueError("未提供关注变更")
        for key in self.model_fields_set - {"expected_at", "next_check_at", "report_at", "task_id"}:
            if getattr(self, key) is None:
                raise ValueError(f"{key} 不能置空")
        return self


class AttentionUpdate(_Input):
    id: Text
    expected_version: int = Field(ge=1)
    patch: AttentionPatch
    basis: AttentionBasis


class AttentionClose(_Input):
    id: Text
    expected_version: int = Field(ge=1)
    reason: Text
    basis: AttentionBasis


class AttentionReceipt(_Input):
    kind: Literal["attention"] = "attention"
    id: str
    version: int
    status: Literal["active", "stopped"]
    summary: str
    input_message_id: str | None
    check_id: str | None
    reused: bool = False


@dataclass(frozen=True, kw_only=True)
class AttentionContext:
    """宿主从当前委托绑定身份、目标序号及已核准的可见范围。"""

    assistant_id: str
    run_id: str
    call_id: str
    operation_key: str
    now: datetime
    input_message_id: str | None = None
    goal_index: int | None = 0
    goal_category: str | None = None
    visible_check_ids: frozenset[str] = frozenset()
    visible_source_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, kw_only=True)
class AttentionEvidence:
    """提交方在同一事务内核对过的本次检查及其真实事件。"""

    check_id: str
    event_id: str | None
    summary: str
    now: datetime
