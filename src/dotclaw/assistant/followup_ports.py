"""后台检查运行和原生通知投递的边界协议。"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from ..personal_tasks.followup_models import FollowupCheckContext
from ..awareness.review_input import AwarenessInput


class FollowupBindingMismatch(ValueError):
    """冻结输入或运行身份不一致，不允许自动换一次尝试重新运行。"""


class FollowupRunStatus(StrEnum):
    """一次受限后台运行的可观察状态。"""

    BUSY = "busy"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    RECOVERABLE = "recoverable"


@dataclass(frozen=True)
class FollowupRunResult:
    """与助理归属和检查关联的运行观察结果。"""

    status: FollowupRunStatus
    check_id: str
    assistant_id: str
    agent_id: str
    run_id: str | None = None
    final_text: str | None = None
    error_code: str | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        if self.status == FollowupRunStatus.BUSY:
            if self.run_id is not None or self.final_text is not None:
                raise ValueError("busy 不能携带其他运行的结果")
        elif self.run_id is None:
            raise ValueError("非 busy 运行结果必须包含 run_id")
        if self.status == FollowupRunStatus.COMPLETED:
            if self.final_text is None:
                raise ValueError("completed 必须提供原始最终文本")
        elif self.final_text is not None:
            raise ValueError("只有 completed 可以提供最终文本")


class FollowupRunPort(Protocol):
    """在独立跟进运行中执行、观察或放弃后台判断。"""

    async def run(self, check: FollowupCheckContext | AwarenessInput, run_id: str) -> FollowupRunResult: ...

    async def inspect(self, run_id: str) -> FollowupRunResult | None: ...

    async def abandon_interrupted(self, run_id: str) -> None: ...


class NativeNotificationPort(Protocol):
    """将已生成通知交给原生系统；返回仅表示适配包接受。"""

    def deliver(self, notification_id: int, title: str, body: str, url: str) -> None: ...

    def close(self) -> None: ...
