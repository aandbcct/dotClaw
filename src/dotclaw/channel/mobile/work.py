"""统一校验后台来源与关联权限。所有移动入口共用同一份安全投影。"""

from __future__ import annotations

from collections.abc import Iterable
import sqlite3

from ...assistant.history.service import AssistantHistoryService
from ...background.models import (
    BackgroundExecution, BackgroundJob, ExecutionOutcome, ExecutionState, SourceEntry, StopReason,
)
from ...background.sqlite_repository import SqliteBackgroundRepository
from ...background.work_links import attention_visible, check_visible
from .devices import MobileError

# 这些结算由仓储直接从排队状态生成，没有领取时冻结的任务快照。
_UNCLAIMED = {
    (ExecutionOutcome.EXPIRED, StopReason.EXPIRED, "valid_until"),
    (ExecutionOutcome.EXPIRED, StopReason.EXPIRED, "execution_expired"),
    (ExecutionOutcome.CANCELLED, StopReason.USER, None),
    (ExecutionOutcome.CANCELLED, StopReason.USER, "schedule_stopped"),
    (ExecutionOutcome.SUPERSEDED, None, "schedule_changed"),
    (ExecutionOutcome.SUPERSEDED, None, "definition_changed"),
    (ExecutionOutcome.FAILED, StopReason.TIMEOUT, "execution_timeout"),
    (ExecutionOutcome.INTERRUPTED, StopReason.HOST_SHUTDOWN, "host_shutdown"),
}
_OUTCOMES = {
    ExecutionOutcome.COMPLETED: "已完成", ExecutionOutcome.PARTIAL: "部分完成",
    ExecutionOutcome.FAILED: "执行失败，请在电脑查看", ExecutionOutcome.CANCELLED: "已取消",
    ExecutionOutcome.EXPIRED: "已过期", ExecutionOutcome.INTERRUPTED: "宿主中断",
    ExecutionOutcome.SUPERSEDED: "安排已变更", ExecutionOutcome.NEEDS_ATTENTION: "请在电脑查看",
}


def missing() -> MobileError:
    return MobileError(404, "not_found", "当前记录不存在或不可见")


def _card(job: BackgroundJob) -> dict:
    return {"id": job.id, "title": job.title, "lifecycle": job.lifecycle.value, "next_run_at": job.next_fire_at}


def _summary(execution: BackgroundExecution) -> str:
    if execution.state is ExecutionState.QUEUED:
        return "排队中"
    if execution.state is ExecutionState.PREPARING:
        return "正在准备"
    if execution.state is ExecutionState.DISPATCHED:
        return "等待电脑审批" if execution.approval_wait_started_at else "已派发"
    assert execution.outcome is not None
    outcome = _OUTCOMES[execution.outcome]
    if execution.job_snapshot is None:
        return "未启动 · " + ("排队超时" if execution.stop_reason is StopReason.TIMEOUT else outcome)
    if execution.result:
        return (f"{outcome} · 已完成 {len(execution.result.completed_items)} 项，"
                f"待办 {len(execution.result.remaining_items)} 项")
    return outcome


def _valid_snapshot(execution: BackgroundExecution, job: BackgroundJob) -> bool:
    # 主线解码器已比对任务 ID、执行版本和上下文版本，历史不追最新版本。
    if execution.job_snapshot:
        return execution.job_snapshot.job.source == job.source
    if execution.state is ExecutionState.QUEUED:
        return True
    return (execution.state is ExecutionState.SETTLED and execution.settled_at is not None
            and (execution.outcome, execution.stop_reason, execution.error_code) in _UNCLAIMED
            and all(value is None for value in (execution.request_json, execution.request_hash,
                    execution.started_at, execution.timeout_at, execution.result, execution.approval_wait_started_at)))


class MobileWork:
    """在原个人库同一读取快照里按权限筛选，再分页和计数。"""

    def __init__(self, history: AssistantHistoryService) -> None:
        self.repository = history.repository
        self.visible = history.source_visible

    def _links_visible(self, c: sqlite3.Connection, job_id: str, execution_id: str | None) -> bool:
        for attention, check in c.execute("""SELECT attention_id,check_id FROM awareness_job_links
                WHERE job_id=? AND (execution_id IS NULL OR execution_id=?)""", (job_id, execution_id)):
            if self.visible is None:
                return False
            if attention and not attention_visible(c, attention, self.visible):
                return False
            if check and not check_visible(c, check, self.visible):
                return False
        return True

    def job(self, c: sqlite3.Connection, job_id: str) -> BackgroundJob | None:
        row = c.execute("""SELECT j.* FROM background_jobs j JOIN assistant_turns t
            ON t.run_id=json_extract(j.source_json,'$.value.run_id') AND t.assistant_id='personal'
            WHERE j.id=? AND json_extract(j.source_json,'$.value.entry')='assistant'""", (job_id,)).fetchone()
        if not row or not self._links_visible(c, job_id, None):
            return None
        job = SqliteBackgroundRepository._decode_job(row)
        return job if job.source.entry is SourceEntry.ASSISTANT else None

    def execution(self, c: sqlite3.Connection, execution_id: str, job: BackgroundJob | None = None) -> dict | None:
        row = c.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
        if not row:
            return None
        job = job or self.job(c, row["job_id"])
        if not job or row["job_id"] != job.id or not self._links_visible(c, job.id, execution_id):
            return None
        execution = SqliteBackgroundRepository._decode_execution(row)
        if not _valid_snapshot(execution, job):
            raise MobileError(503, "inconsistent_execution", "执行资料异常，请在电脑核对")
        source = execution.job_snapshot.job if execution.job_snapshot else job
        return {"id": execution.id, "job_id": job.id, "title": source.title, "state": execution.state.value,
                "outcome": execution.outcome, "scheduled_at": execution.scheduled_first_at,
                "summary": _summary(execution),
                "control_hint": "请在电脑处理审批" if execution.approval_wait_started_at and not execution.outcome else None}

    def filter_turns(self, turns: list[dict]) -> None:
        """保留原文与已核对的关联，不让任意工具引用成为后台执行的读取凭证。"""
        with self.repository.connection_scope() as c:
            for item in turns:
                item.pop("error_message")
                item.pop("background_execution_id", None)
                refs = []
                for ref in item["work_refs"]:
                    kind, target = ref["kind"], ref["entity_id"]
                    if (kind in {"personal_task", "reminder"}
                            or kind == "background_job" and self.job(c, target)
                            or kind == "background_execution" and self.execution(c, target)):
                        refs.append(ref)
                item["work_refs"] = refs

    @staticmethod
    def _page(records: Iterable[dict | None], limit: int) -> dict:
        items = []
        for record in records:
            if record is None:
                continue
            if len(items) == limit:
                return {"items": items, "next_before_id": items[-1]["id"]}
            items.append(record)
        return {"items": items, "next_before_id": None}

    def jobs(self, task_id: str, before: str | None, limit: int) -> dict:
        with self.repository.connection_scope() as c:
            if not c.execute("SELECT 1 FROM personal_tasks WHERE id=?", (task_id,)).fetchone():
                raise missing()
            if before:
                prior = self.job(c, before)
                if not prior or prior.task_id != task_id:
                    raise missing()
            rows = c.execute("""SELECT id FROM background_jobs WHERE task_id=? AND lifecycle!='archived'
                AND (? IS NULL OR (created_at,id)<(SELECT created_at,id FROM background_jobs WHERE id=?))
                ORDER BY created_at DESC,id DESC""", (task_id, before, before))
            return self._page((_card(job) for row in rows if (job := self.job(c, row[0]))), limit)

    def executions(self, job_id: str, before: str | None, limit: int) -> dict:
        with self.repository.connection_scope() as c:
            job = self.job(c, job_id)
            if not job or before and not self.execution(c, before, job):
                raise missing()
            rows = c.execute("""SELECT id FROM background_executions WHERE job_id=?
                AND (? IS NULL OR (created_at,id)<(SELECT created_at,id FROM background_executions WHERE id=?))
                ORDER BY created_at DESC,id DESC""", (job_id, before, before))
            return {"job": _card(job), **self._page((self.execution(c, row[0], job) for row in rows), limit)}

    def detail(self, execution_id: str) -> dict:
        with self.repository.connection_scope() as c:
            item = self.execution(c, execution_id)
            if item is None:
                raise missing()
            return item
