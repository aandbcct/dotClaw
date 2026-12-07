"""复用事务数据库连接的后台任务 SQLite 适配器。"""

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from typing import Literal

from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from .models import BackgroundJob, BackgroundNotFound, BackgroundConflict, JobLifecycle, Continuity, NotificationMode, InputRefKind, SourceEntry, ResultCompletion, ExecutionState, ExecutionOutcome, TriggerKind, StopReason, CancelStatus, InputRef, SourceRef, JobQuery, JobPage, JobReceipt, CancelExecutionReceipt, BackgroundExecution, BackgroundArtifact, ExecutionDetail, ExecutionPage, ResultEnvelope, schedule_from_dict, schedule_to_dict


class SqliteBackgroundRepository:
    def __init__(self, personal_tasks: SqlitePersonalTaskRepository):
        self._tasks = personal_tasks

    @staticmethod
    def _stamp(value: datetime | None) -> str | None:
        return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z") if value else None

    @staticmethod
    def _date(value: str | None) -> datetime | None:
        if value is None:
            return None
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("数据库中的时间缺少时区")
        return parsed.astimezone(UTC)

    @staticmethod
    def _json(kind: str, value) -> str:
        return json.dumps({"schema_version": 1, "items": value} if kind == "items" else {"schema_version": 1, "value": value}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    @staticmethod
    def _unwrap(raw: str, kind: str):
        value = json.loads(raw)
        expected = {"schema_version", "items" if kind == "items" else "value"}
        if not isinstance(value, dict) or set(value) != expected or type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise ValueError("后台任务 JSON 容器无效")
        return value["items" if kind == "items" else "value"]

    @classmethod
    def _encode_job(cls, job: BackgroundJob) -> tuple:
        return (
            job.id, job.version, cls._stamp(job.created_at), cls._stamp(job.updated_at), job.title,
            job.objective, job.instructions, job.expected_output,
            cls._json("items", list(job.constraints)),
            cls._json("items", [{"kind": item.kind.value, "value": item.value, "label": item.label} for item in job.input_refs]),
            cls._json("value", {"entry": job.source.entry.value, "session_id": job.source.session_id, "run_id": job.source.run_id, "call_id": job.source.call_id}),
            job.task_id, cls._json("value", schedule_to_dict(job.schedule)), cls._stamp(job.valid_until), job.occurrence_ttl_seconds,
            job.continuity.value, job.context_epoch, job.notification_mode.value, job.lifecycle.value,
            cls._stamp(job.next_fire_at), job.blocked_execution_id,
        )

    @classmethod
    def _receipt(cls, job: BackgroundJob) -> JobReceipt:
        return JobReceipt(job.id, job.version, job.lifecycle, job.next_fire_at, f"/background/jobs/{job.id}")

    @classmethod
    def _decode_receipt(cls, raw: str) -> JobReceipt:
        value = cls._unwrap(raw, "value")
        if not isinstance(value, dict) or set(value) != {"id", "version", "lifecycle", "next_fire_at", "href"}:
            raise ValueError("后台任务幂等回执无效")
        if not isinstance(value["id"], str) or type(value["version"]) is not int or not isinstance(value["lifecycle"], str) or not isinstance(value["href"], str) or (value["next_fire_at"] is not None and not isinstance(value["next_fire_at"], str)):
            raise ValueError("后台任务幂等回执字段无效")
        return JobReceipt(value["id"], value["version"], JobLifecycle(value["lifecycle"]), cls._date(value["next_fire_at"]), value["href"])

    @classmethod
    def _decode_job(cls, row: sqlite3.Row) -> BackgroundJob:
        from ..scheduler.calendar_rules import validate_schedule
        from .schemas import InputRefInput

        constraints = cls._unwrap(row["constraints_json"], "items")
        refs = cls._unwrap(row["input_refs_json"], "items")
        source = cls._unwrap(row["source_json"], "value")
        schedule = cls._unwrap(row["schedule_json"], "value")
        if not isinstance(constraints, list) or any(not isinstance(item, str) for item in constraints):
            raise ValueError("后台任务约束存储无效")
        if len(constraints) > 32 or any(len(item) > 2000 for item in constraints):
            raise ValueError("后台任务约束超出限制")
        if not isinstance(refs, list) or any(not isinstance(ref, dict) or set(ref) != {"kind", "value", "label"} for ref in refs):
            raise ValueError("后台任务资料存储无效")
        if len(refs) > 64:
            raise ValueError("后台任务资料超出限制")
        if not isinstance(source, dict) or set(source) != {"entry", "session_id", "run_id", "call_id"}:
            raise ValueError("后台任务来源存储无效")
        refs = [InputRefInput.model_validate(ref, strict=True) for ref in refs]
        validate_schedule(schedule)
        schedule_value = schedule_from_dict(schedule)
        if source["entry"] not in {"workbench", "assistant", "web"} or any(source[key] is not None and not isinstance(source[key], str) for key in ("session_id", "run_id", "call_id")):
            raise ValueError("后台任务来源字段无效")
        if (source["entry"] == "web" and any(source[key] is not None for key in ("session_id", "run_id", "call_id"))) or ((source["run_id"] is None) != (source["call_id"] is None)):
            raise ValueError("后台任务来源引用不一致")
        if type(row["version"]) is not int or row["version"] < 1 or type(row["context_epoch"]) is not int or row["context_epoch"] < 1:
            raise ValueError("后台任务版本或上下文 epoch 无效")
        if row["occurrence_ttl_seconds"] is not None and (type(row["occurrence_ttl_seconds"]) is not int or row["occurrence_ttl_seconds"] <= 0):
            raise ValueError("后台任务 TTL 无效")
        if any(not isinstance(row[key], str) for key in ("id", "title", "objective", "instructions", "expected_output", "continuity", "notification_mode", "lifecycle")):
            raise ValueError("后台任务文本字段类型无效")
        if row["task_id"] is not None and not isinstance(row["task_id"], str):
            raise ValueError("后台任务 task_id 类型无效")
        if not (1 <= len(row["title"]) <= 200 and 1 <= len(row["objective"]) <= 4000 and 1 <= len(row["instructions"]) <= 32000 and len(row["expected_output"]) <= 8000):
            raise ValueError("后台任务内容超出限制")
        return BackgroundJob(
            row["id"], row["version"], cls._date(row["created_at"]), cls._date(row["updated_at"]),
            row["title"], row["objective"], row["instructions"], row["expected_output"], tuple(constraints),
            tuple(InputRef(InputRefKind(item.kind), item.value, item.label) for item in refs), SourceRef(SourceEntry(source["entry"]), source["session_id"], source["run_id"], source["call_id"]), row["task_id"], schedule_value,
            cls._date(row["valid_until"]), row["occurrence_ttl_seconds"], Continuity(row["continuity"]),
            row["context_epoch"], NotificationMode(row["notification_mode"]), JobLifecycle(row["lifecycle"]),
            cls._date(row["next_fire_at"]), row["blocked_execution_id"],
        )

    async def create_job(self, job: BackgroundJob, operation_key: str, payload_hash: str) -> tuple[JobReceipt, bool]:
        return await asyncio.to_thread(self._create_job, job, operation_key, payload_hash)

    async def replay_operation(self, operation_key: str, action: Literal["create", "update", "stop_schedule", "archive", "cancel_execution"], payload_hash: str) -> JobReceipt | CancelExecutionReceipt | None:
        return await asyncio.to_thread(self._replay_operation, operation_key, action, payload_hash)

    def _replay_operation(self, operation_key: str, action: Literal["create", "update", "stop_schedule", "archive", "cancel_execution"], payload_hash: str) -> JobReceipt | CancelExecutionReceipt | None:
        with self._tasks._connection_scope(snapshot=True) as connection:
            row = connection.execute("SELECT action,payload_hash,response_json FROM background_operations WHERE operation_key=?", (operation_key,)).fetchone()
            if row is None:
                return None
            if row["action"] != action or row["payload_hash"] != payload_hash:
                raise BackgroundConflict("operation_key 已用于不同操作")
            if action == "cancel_execution":
                value = self._unwrap(row["response_json"], "value")
                if not isinstance(value, dict) or set(value) != {"execution_id", "run_id", "status", "outcome"}:
                    raise ValueError("取消幂等回执无效")
                return CancelExecutionReceipt(value["execution_id"], value["run_id"], CancelStatus(value["status"]), ExecutionOutcome(value["outcome"]) if value["outcome"] else None)
            return self._decode_receipt(row["response_json"])

    def _create_job(self, job: BackgroundJob, operation_key: str, payload_hash: str) -> tuple[JobReceipt, bool]:
        with self._tasks._connection_scope(write=True) as connection:
            old = connection.execute("SELECT action,payload_hash,response_json FROM background_operations WHERE operation_key=?", (operation_key,)).fetchone()
            if old:
                if old["action"] != "create" or old["payload_hash"] != payload_hash:
                    raise BackgroundConflict("operation_key 已用于不同操作")
                return self._decode_receipt(old["response_json"]), True
            from ..scheduler.calendar_rules import next_after
            now = datetime.now(UTC)
            schedule = schedule_to_dict(job.schedule)
            next_fire_at = now if schedule["kind"] == "immediate" else next_after(schedule, now)
            if next_fire_at is None or job.valid_until is not None and job.valid_until <= next_fire_at:
                raise ValueError("安排在保存时已无有效的未来时点")
            job = replace(job, created_at=now, updated_at=now, next_fire_at=next_fire_at)
            connection.execute("INSERT INTO background_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", self._encode_job(job))
            receipt = self._receipt(job)
            response = {"id": receipt.id, "version": receipt.version, "lifecycle": receipt.lifecycle.value, "next_fire_at": self._stamp(receipt.next_fire_at), "href": receipt.href}
            connection.execute("INSERT INTO background_operations VALUES(?,?,?,?,?)", (operation_key, "create", payload_hash, self._json("value", response), self._stamp(now)))
            return receipt, False

    async def get_job(self, job_id: str) -> BackgroundJob | None:
        return await asyncio.to_thread(self._get_job, job_id)

    def _get_job(self, job_id: str) -> BackgroundJob | None:
        with self._tasks._connection_scope(snapshot=True) as connection:
            row = connection.execute("SELECT * FROM background_jobs WHERE id=?", (job_id,)).fetchone()
            return self._decode_job(row) if row else None

    async def get_task_title(self, task_id: str | None) -> str | None:
        if task_id is None:
            return None
        return await asyncio.to_thread(self._get_task_title, task_id)

    def _get_task_title(self, task_id: str) -> str | None:
        with self._tasks._connection_scope(snapshot=True) as connection:
            row = connection.execute("SELECT title FROM personal_tasks WHERE id=?", (task_id,)).fetchone()
            return row["title"] if row else None

    async def artifact_exists(self, artifact_id: str) -> bool:
        return await asyncio.to_thread(self._artifact_exists, artifact_id)

    def _artifact_exists(self, artifact_id: str) -> bool:
        with self._tasks._connection_scope(snapshot=True) as connection:
            return connection.execute("SELECT 1 FROM background_artifacts WHERE id=?", (artifact_id,)).fetchone() is not None

    async def list_jobs(self, query: JobQuery) -> JobPage:
        return await asyncio.to_thread(self._list_jobs, query)

    def _list_jobs(self, query: JobQuery) -> JobPage:
        with self._tasks._connection_scope(snapshot=True) as connection:
            clauses, params = [], []
            if query.lifecycle is not None:
                clauses.append("lifecycle=?"); params.append(query.lifecycle.value)
            else:
                clauses.append("lifecycle!='archived'")
            if query.task_id is not None:
                clauses.append("task_id=?"); params.append(query.task_id)
            if query.before_id:
                cursor = connection.execute(f"SELECT created_at,id FROM background_jobs WHERE id=? AND {' AND '.join(clauses)}", (query.before_id, *params)).fetchone()
                if cursor is None:
                    raise BackgroundNotFound(query.before_id)
                clauses.append("(created_at<? OR (created_at=? AND id<?))")
                params.extend((cursor["created_at"], cursor["created_at"], cursor["id"]))
            rows = connection.execute(f"SELECT * FROM background_jobs WHERE {' AND '.join(clauses)} ORDER BY created_at DESC,id DESC LIMIT ?", (*params, query.limit + 1)).fetchall()
            page = rows[:query.limit]
            return JobPage(tuple(self._decode_job(row) for row in page), page[-1]["id"] if len(rows) > query.limit else None)

    async def update_job(self, job: BackgroundJob, expected_version: int, operation_key: str, payload_hash: str, action: Literal["update", "stop_schedule", "archive"]) -> tuple[JobReceipt, bool]:
        return await asyncio.to_thread(self._update_job, job, expected_version, operation_key, payload_hash, action)

    def _update_job(self, job: BackgroundJob, expected_version: int, operation_key: str, payload_hash: str, action: Literal["update", "stop_schedule", "archive"]) -> tuple[JobReceipt, bool]:
        with self._tasks._connection_scope(write=True) as connection:
            old = connection.execute("SELECT action,payload_hash,response_json FROM background_operations WHERE operation_key=?", (operation_key,)).fetchone()
            if old:
                if old["action"] != action or old["payload_hash"] != payload_hash:
                    raise BackgroundConflict("operation_key 已用于不同操作")
                return self._decode_receipt(old["response_json"]), True
            current = connection.execute("SELECT * FROM background_jobs WHERE id=?", (job.id,)).fetchone()
            if current is None:
                raise BackgroundNotFound(job.id)
            if current["version"] != expected_version:
                raise BackgroundConflict("任务版本冲突")
            prior = self._decode_job(current)
            if action == "update" and (prior.lifecycle is not JobLifecycle.ACTIVE or prior.blocked_execution_id):
                raise BackgroundConflict("当前任务状态或阻塞执行不允许修改")
            if action == "stop_schedule" and prior.lifecycle not in {JobLifecycle.ACTIVE, JobLifecycle.STOPPED}:
                raise BackgroundConflict("当前任务状态不允许停止安排")
            if action == "archive":
                if prior.lifecycle not in {JobLifecycle.STOPPED, JobLifecycle.FINISHED, JobLifecycle.EXPIRED} or prior.blocked_execution_id:
                    raise BackgroundConflict("当前任务不能归档")
                if connection.execute("SELECT 1 FROM background_executions WHERE job_id=? AND state IN ('queued','preparing','dispatched') LIMIT 1", (job.id,)).fetchone():
                    raise BackgroundConflict("仍有排队或活动执行，不能归档")
            time_changed = (job.schedule != prior.schedule or job.valid_until != prior.valid_until or job.occurrence_ttl_seconds != prior.occurrence_ttl_seconds)
            content_changed = job.context_epoch != prior.context_epoch
            active_execution = connection.execute("SELECT 1 FROM background_executions WHERE job_id=? AND state IN ('preparing','dispatched') LIMIT 1", (job.id,)).fetchone()
            if action == "update" and active_execution and prior.schedule.kind.value in {"immediate", "at"} and (content_changed or time_changed):
                raise BackgroundConflict("单次执行已领取；请新建任务以更改目标或安排")
            if action == "stop_schedule" and prior.lifecycle is JobLifecycle.STOPPED:
                receipt = self._receipt(prior)
                response = self._json("value", {"id": receipt.id, "version": receipt.version, "lifecycle": receipt.lifecycle.value, "next_fire_at": self._stamp(receipt.next_fire_at), "href": receipt.href})
                connection.execute("INSERT INTO background_operations VALUES(?,?,?,?,?)", (operation_key, action, payload_hash, response, self._stamp(datetime.now(UTC))))
                return receipt, False
            values = self._encode_job(job)
            if action == "update":
                columns = ["version", "updated_at", "title", "objective", "instructions", "expected_output", "constraints_json", "input_refs_json", "source_json", "task_id", "schedule_json", "valid_until", "occurrence_ttl_seconds", "continuity", "context_epoch", "notification_mode"]
                updates = [values[1], values[3], *values[4:18]]
                if job.version == prior.version:
                    updates[1] = current["updated_at"]
                if time_changed:
                    columns.append("next_fire_at")
                    updates.append(values[19])
            elif action == "stop_schedule":
                columns = ["version", "updated_at", "lifecycle", "next_fire_at"]
                updates = [values[1], values[3], JobLifecycle.STOPPED.value, None]
            else:
                columns = ["version", "updated_at", "lifecycle"]
                updates = [values[1], values[3], JobLifecycle.ARCHIVED.value]
            connection.execute(
                f"UPDATE background_jobs SET {','.join(f'{column}=?' for column in columns)} WHERE id=? AND version=?",
                (*updates, job.id, expected_version),
            )
            if action == "stop_schedule":
                now = self._stamp(datetime.now(UTC))
                connection.execute("UPDATE background_executions SET state='settled',outcome='cancelled',stop_reason='user',settled_at=?,updated_at=? WHERE job_id=? AND state='queued'", (now, now, job.id))
            elif action == "update" and time_changed:
                now = self._stamp(datetime.now(UTC))
                connection.execute("UPDATE background_executions SET state='settled',outcome='superseded',settled_at=?,updated_at=? WHERE job_id=? AND state='queued'", (now, now, job.id))
            elif action == "update":
                connection.execute("UPDATE background_executions SET job_version=?,context_epoch=?,updated_at=? WHERE job_id=? AND state='queued'", (job.version, job.context_epoch, self._stamp(job.updated_at), job.id))
            stored_job = self._decode_job(connection.execute("SELECT * FROM background_jobs WHERE id=?", (job.id,)).fetchone())
            receipt = self._receipt(stored_job)
            response = self._json("value", {"id": receipt.id, "version": receipt.version, "lifecycle": receipt.lifecycle.value, "next_fire_at": self._stamp(receipt.next_fire_at), "href": receipt.href})
            connection.execute("INSERT INTO background_operations VALUES(?,?,?,?,?)", (operation_key, action, payload_hash, response, self._stamp(datetime.now(UTC))))
            return receipt, False

    async def record_cancel(self, execution_id: str, operation_key: str, payload_hash: str) -> CancelExecutionReceipt:
        return await asyncio.to_thread(self._record_cancel, execution_id, operation_key, payload_hash)

    def _record_cancel(self, execution_id: str, operation_key: str, payload_hash: str) -> CancelExecutionReceipt:
        with self._tasks._connection_scope(write=True) as connection:
            old = connection.execute("SELECT action,payload_hash,response_json FROM background_operations WHERE operation_key=?", (operation_key,)).fetchone()
            if old:
                if old["action"] != "cancel_execution" or old["payload_hash"] != payload_hash:
                    raise BackgroundConflict("operation_key 已用于不同操作")
                value = self._unwrap(old["response_json"], "value")
                if not isinstance(value, dict) or set(value) != {"execution_id", "run_id", "status", "outcome"}:
                    raise ValueError("取消幂等回执无效")
                return CancelExecutionReceipt(value["execution_id"], value["run_id"], CancelStatus(value["status"]), ExecutionOutcome(value["outcome"]) if value["outcome"] else None)
            row = connection.execute("SELECT id,run_id,state,outcome FROM background_executions WHERE id=?", (execution_id,)).fetchone()
            if row is None:
                raise BackgroundNotFound(execution_id)
            now = self._stamp(datetime.now(UTC))
            if row["state"] == "queued":
                connection.execute("UPDATE background_executions SET state='settled',outcome='cancelled',stop_reason='user',settled_at=?,updated_at=? WHERE id=? AND state='queued'", (now, now, execution_id))
                receipt = CancelExecutionReceipt(execution_id, row["run_id"], CancelStatus.ALREADY_TERMINAL, ExecutionOutcome.CANCELLED)
            elif row["state"] == "settled":
                receipt = CancelExecutionReceipt(execution_id, row["run_id"], CancelStatus.ALREADY_TERMINAL, ExecutionOutcome(row["outcome"]) if row["outcome"] else None)
            else:
                connection.execute("UPDATE background_executions SET stop_reason=coalesce(stop_reason,'user'),cancel_requested_at=coalesce(cancel_requested_at,?),updated_at=? WHERE id=? AND state IN ('preparing','dispatched')", (now, now, execution_id))
                receipt = CancelExecutionReceipt(execution_id, row["run_id"], CancelStatus.REQUESTED, None)
            payload = {"execution_id": receipt.execution_id, "run_id": receipt.run_id, "status": receipt.status.value, "outcome": receipt.outcome.value if receipt.outcome else None}
            connection.execute("INSERT INTO background_operations VALUES(?,?,?,?,?)", (operation_key, "cancel_execution", payload_hash, self._json("value", payload), now))
            return receipt

    async def list_executions(self, job_id: str, before_id: str | None, limit: int) -> ExecutionPage:
        return await asyncio.to_thread(self._list_executions, job_id, before_id, limit)

    def _list_executions(self, job_id: str, before_id: str | None, limit: int) -> ExecutionPage:
        with self._tasks._connection_scope(snapshot=True) as connection:
            if connection.execute("SELECT 1 FROM background_jobs WHERE id=?", (job_id,)).fetchone() is None:
                raise BackgroundNotFound(job_id)
            clauses, params = ["job_id=?"], [job_id]
            if before_id:
                cursor = connection.execute("SELECT created_at,id FROM background_executions WHERE id=? AND job_id=?", (before_id, job_id)).fetchone()
                if cursor is None:
                    raise BackgroundNotFound(before_id)
                clauses.append("(created_at<? OR (created_at=? AND id<?))")
                params.extend((cursor["created_at"], cursor["created_at"], cursor["id"]))
            rows = connection.execute(f"SELECT * FROM background_executions WHERE {' AND '.join(clauses)} ORDER BY created_at DESC,id DESC LIMIT ?", (*params, limit + 1)).fetchall()
            page = rows[:limit]
            return ExecutionPage(tuple(self._execution_detail(self._decode_execution(row), self._artifacts(connection, row["id"])) for row in page), page[-1]["id"] if len(rows) > limit else None)

    async def get_execution(self, execution_id: str) -> ExecutionDetail | None:
        return await asyncio.to_thread(self._get_execution, execution_id)

    def _get_execution(self, execution_id: str) -> ExecutionDetail | None:
        with self._tasks._connection_scope(snapshot=True) as connection:
            row = connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
            return self._execution_detail(self._decode_execution(row), self._artifacts(connection, execution_id)) if row else None

    def _artifacts(self, connection: sqlite3.Connection, execution_id: str) -> tuple[BackgroundArtifact, ...]:
        rows = connection.execute("SELECT id,execution_id,relative_path,display_name,mime_type,size_bytes,sha256,created_at FROM background_artifacts WHERE execution_id=? ORDER BY relative_path", (execution_id,)).fetchall()
        return tuple(BackgroundArtifact(row["id"], row["execution_id"], row["relative_path"], row["display_name"], row["mime_type"], row["size_bytes"], row["sha256"], self._date(row["created_at"])) for row in rows)

    @classmethod
    def _decode_execution(cls, row: sqlite3.Row) -> BackgroundExecution:
        result = cls._unwrap(row["result_json"], "value") if row["result_json"] else None
        if isinstance(result, dict):
            from .schemas import ResultEnvelopeInput

            validated = ResultEnvelopeInput.model_validate(result, strict=True)
            result = ResultEnvelope(ResultCompletion(validated.completion), validated.answer, tuple(validated.completed_items), tuple(validated.remaining_items), tuple(validated.conclusions), tuple(validated.artifact_ids), validated.made_progress)
        elif result is not None and not isinstance(result, str):
            raise ValueError("后台执行结果 JSON 无效")
        snapshot = cls._unwrap(row["job_snapshot_json"], "value") if row["job_snapshot_json"] else None
        if snapshot is not None and not isinstance(snapshot, dict):
            raise ValueError("后台执行任务快照无效")
        return BackgroundExecution(
            row["id"], row["job_id"], row["job_version"], row["context_epoch"],
            cls._date(row["created_at"]), cls._date(row["updated_at"]), TriggerKind(row["trigger_kind"]),
            cls._date(row["scheduled_first_at"]), cls._date(row["scheduled_last_at"]), ExecutionState(row["state"]), row["run_id"],
            row["request_json"], row["request_hash"], snapshot, row["previous_execution_id"],
            cls._date(row["effective_deadline"]), cls._date(row["timeout_at"]),
            cls._date(row["started_at"]), cls._date(row["settled_at"]), ExecutionOutcome(row["outcome"]) if row["outcome"] else None,
            StopReason(row["stop_reason"]) if row["stop_reason"] else None, result,
            row["error_code"], row["error_message"], cls._date(row["cancel_requested_at"]),
        )

    @staticmethod
    def _execution_detail(execution: BackgroundExecution, artifacts: tuple[BackgroundArtifact, ...]) -> ExecutionDetail:
        return ExecutionDetail(
            execution.id, execution.job_id, execution.job_version, execution.context_epoch,
            execution.created_at, execution.updated_at, execution.trigger_kind,
            execution.scheduled_first_at, execution.scheduled_last_at, execution.state, execution.run_id,
            execution.previous_execution_id, execution.effective_deadline, execution.timeout_at,
            execution.started_at, execution.settled_at, execution.outcome, execution.stop_reason,
            execution.result, execution.error_code, execution.error_message, execution.cancel_requested_at,
            artifacts,
        )
