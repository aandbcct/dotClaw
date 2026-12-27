"""仅在当前调用链传递可信归属和评测开关，不持有账本或触发初始化。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..runtime.application.execution import RunExecutionView
    from ..runtime.domain.facts import AgentRun


@dataclass(frozen=True)
class UsageScope:
    """运行归属来自执行事实，独立工作仅传入发起业务和可核实的批次。"""

    scope_kind: str | None = None
    origin: str | None = None
    run_id: str | None = None
    root_run_id: str | None = None
    business_ref: str | None = None
    embedding_kind: str | None = None

    @classmethod
    def from_run(cls, run: AgentRun | RunExecutionView) -> UsageScope:
        origin = run.origin
        # 委派来源是工具调用号，不能冒充后台执行号或历史批次。
        return cls(run.scope.kind.value, origin.kind.value, run.run_id,
                   run.root_run_id or run.run_id,
                   None if origin.kind == "delegation" else origin.reference_id)

    def purpose(self, route: str) -> str:
        if route in ("context_compaction", "embedding"):
            return route
        if self.origin == "assistant_history":
            return "history"
        if self.origin == "assistant_followup":
            return "followup"
        return {"session": "workbench", "assistant": "assistant", "background": "background"}.get(
            self.scope_kind, "unassigned"
        )


current_usage: ContextVar[UsageScope] = ContextVar("current_usage", default=UsageScope())
usage_suspended: ContextVar[bool] = ContextVar("usage_suspended", default=False)


@contextmanager
def usage_scope(scope: UsageScope) -> Iterator[None]:
    token = current_usage.set(scope)
    try:
        yield
    finally:
        current_usage.reset(token)


def embedding_scope(kind: str) -> AbstractContextManager[None]:
    """保留发起运行和业务引用，额外区分向量索引与检索。"""
    return usage_scope(replace(current_usage.get(), embedding_kind=kind))


@contextmanager
def suspend_usage() -> Iterator[None]:
    """评测允许回退到真实端口，仍不能记入安装的个人用量。"""
    token = usage_suspended.set(True)
    try:
        yield
    finally:
        usage_suspended.reset(token)
