"""复用事务数据库连接的后台任务 SQLite 适配器。"""

import asyncio
import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import NAMESPACE_URL, uuid4, uuid5
from urllib.parse import quote
from zoneinfo import ZoneInfo

from ..personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from ..personal_tasks.followup_models import FollowupContactPreferenceSnapshot
from ..personal_tasks.followup_rules import earliest_contact_at
from ..runtime.application.dto import run_request_from_dict
from ..runtime.domain.scope import RunScope, RunScopeKind
from ..runtime.domain.state import RunOutcome
from ..runtime.domain.facts import RunOriginKind
from ..scheduler.calendar_rules import due_range, next_after, validate_schedule
from .handoff import frozen, settle_pause, register_delegation, authorize_schedule, steps_for, consent_revoked
from .work_links import BackgroundAccessDenied, ActorVisibility, check_visible, authorize_links, insert_work_links
from .schemas import LinkExecutionInput, LinkExecutionReceipt, WorkLinks
from .models import ControlRequest, ControlReceipt, BackgroundJob, BackgroundJobSnapshot, BackgroundNotFound, BackgroundConflict, BackgroundInvalidTransition, JobLifecycle, ScheduleKind, Continuity, NotificationMode, InputRefKind, SourceEntry, ResultCompletion, ExecutionState, ExecutionOutcome, TriggerKind, StopReason, CancelStatus, InputRef, SourceRef, JobQuery, JobPage, JobListItem, ExecutionSummary, JobReceipt, CancelExecutionReceipt, BackgroundExecution, BackgroundArtifact, ExecutionDetail, ExecutionPage, ResultEnvelope, schedule_from_dict, schedule_to_dict


class SqliteBackgroundRepository:
    def __init__(self, personal_tasks: SqlitePersonalTaskRepository):
        self._tasks = personal_tasks
        self._visible: ActorVisibility | None = None

    def bind_visibility(self, visible: ActorVisibility) -> None:
        self._visible = visible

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
        return JobReceipt(job.id, job.version, job.lifecycle, job.next_fire_at,
                          f"/?workspace=background&job={quote(job.id, safe='')}")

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

    async def create_job(self, job: BackgroundJob, operation_key: str, payload_hash: str, *, links: WorkLinks | None = None, actor: str | None = None) -> tuple[JobReceipt, bool]:
        return await asyncio.to_thread(self._create_job, job, operation_key, payload_hash, links=links, actor=actor)

    async def replay_operation(self, operation_key: str, action: Literal["create", "update", "stop_schedule", "archive", "cancel_execution"], payload_hash: str, *, links: WorkLinks | None = None, actor: str | None = None) -> JobReceipt | CancelExecutionReceipt | None:
        return await asyncio.to_thread(self._replay_operation, operation_key, action, payload_hash, links=links, actor=actor)

    def _replay_operation(self, operation_key: str, action: Literal["create", "update", "stop_schedule", "archive", "cancel_execution"], payload_hash: str, *, links: WorkLinks | None = None, actor: str | None = None) -> JobReceipt | CancelExecutionReceipt | None:
        with self._tasks._connection_scope(snapshot=True) as connection:
            if links is not None:
                authorize_links(connection, links, actor, self._visible)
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

    def _create_job(self, job: BackgroundJob, operation_key: str, payload_hash: str, *, links: WorkLinks | None = None, actor: str | None = None) -> tuple[JobReceipt, bool]:
        with self._tasks._connection_scope(write=True) as connection:
            if links is not None:
                authorize_links(connection, links, actor, self._visible)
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
            if links is not None:
                insert_work_links(connection, job.id, None, links)
            if job.source.entry is SourceEntry.ASSISTANT:
                register_delegation(connection, job, links)
            receipt = self._receipt(job)
            response = {"id": receipt.id, "version": receipt.version, "lifecycle": receipt.lifecycle.value, "next_fire_at": self._stamp(receipt.next_fire_at), "href": receipt.href}
            connection.execute("INSERT INTO background_operations VALUES(?,?,?,?,?)", (operation_key, "create", payload_hash, self._json("value", response), self._stamp(now)))
            return receipt, False

    async def link_execution(self, command: LinkExecutionInput, operation_key: str, payload_hash: str,
                             *, actor: str) -> LinkExecutionReceipt:
        return await asyncio.to_thread(self._link_execution, command, operation_key, payload_hash, actor)

    def _link_execution(self, command: LinkExecutionInput, operation_key: str, payload_hash: str,
                        actor: str) -> LinkExecutionReceipt:
        with self._tasks._connection_scope(write=True) as connection:
            authorize_links(connection, command, actor, self._visible)
            old = connection.execute("""SELECT action,payload_hash,response_json FROM background_operations
                WHERE operation_key=?""", (operation_key,)).fetchone()
            body = command.model_dump(mode="json")
            if old:
                if old["action"] != "link_execution" or old["payload_hash"] != payload_hash:
                    raise BackgroundConflict("operation_key 已用于不同操作")
                receipt = LinkExecutionReceipt.model_validate(self._unwrap(old["response_json"], "value"))
                if receipt.model_dump(exclude={"added_count"}) != body:
                    raise ValueError("单轮绑定回执与请求不符")
                return receipt
            added = insert_work_links(connection, command.job_id, command.execution_id, command)
            receipt = LinkExecutionReceipt(**body, added_count=added)
            connection.execute("INSERT INTO background_operations VALUES(?,?,?,?,?)", (
                operation_key, "link_execution", payload_hash, self._json("value", receipt.model_dump()),
                self._stamp(datetime.now(UTC))))
            return receipt

    async def get_job(self, job_id: str) -> BackgroundJob | None:
        return await asyncio.to_thread(self._get_job, job_id)

    def _hidden_jobs(self, c: sqlite3.Connection) -> set[str]:
        if c.execute("PRAGMA user_version").fetchone()[0] < 14:
            return set()
        links = c.execute("""SELECT DISTINCT l.job_id,l.check_id FROM awareness_job_links l
            JOIN followup_checks f ON f.id=l.check_id WHERE l.execution_id IS NULL AND f.exploration_id IS NOT NULL""")
        return {job for job, check in links if not check_visible(c, check,
            lambda db, key: self._visible is not None and self._visible(db, "personal-assistant", key))}

    def _get_job(self, job_id: str) -> BackgroundJob | None:
        with self._tasks._connection_scope(snapshot=True) as connection:
            row = connection.execute("SELECT * FROM background_jobs WHERE id=?", (job_id,)).fetchone()
            return self._decode_job(row) if row and job_id not in self._hidden_jobs(connection) else None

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

    async def artifact_exists_for_execution(self, execution_id: str, artifact_id: str) -> bool:
        return await asyncio.to_thread(self._artifact_exists_for_execution, execution_id, artifact_id)

    def _artifact_exists_for_execution(self, execution_id: str, artifact_id: str) -> bool:
        with self._tasks._connection_scope(snapshot=True) as connection:
            return connection.execute(
                "SELECT 1 FROM background_artifacts WHERE execution_id=? AND id=?",
                (execution_id, artifact_id),
            ).fetchone() is not None

    async def find_execution_by_run_id(self, root_run_id: str) -> BackgroundExecution | None:
        return await asyncio.to_thread(self._find_execution_by_run_id, root_run_id)

    def _find_execution_by_run_id(self, root_run_id: str) -> BackgroundExecution | None:
        with self._tasks._connection_scope(snapshot=True) as connection:
            row = connection.execute("SELECT * FROM background_executions WHERE run_id=?", (root_run_id,)).fetchone()
            return self._decode_execution(row) if row else None

    async def get_artifact(self, artifact_id: str) -> BackgroundArtifact | None:
        return await asyncio.to_thread(self._get_artifact, artifact_id)

    def _get_artifact(self, artifact_id: str) -> BackgroundArtifact | None:
        with self._tasks._connection_scope(snapshot=True) as connection:
            row = connection.execute("SELECT * FROM background_artifacts WHERE id=?", (artifact_id,)).fetchone()
            if row:
                job = connection.execute("SELECT job_id FROM background_executions WHERE id=?", (row["execution_id"],)).fetchone()
                if job[0] not in self._hidden_jobs(connection):
                    return self._decode_artifact(row)
            return None

    async def register_artifact(self, artifact: BackgroundArtifact) -> BackgroundArtifact:
        return await asyncio.to_thread(self._register_artifact, artifact)

    def _register_artifact(self, artifact: BackgroundArtifact) -> BackgroundArtifact:
        with self._tasks._connection_scope(write=True) as connection:
            run = connection.execute("SELECT state FROM background_executions WHERE id=?", (artifact.execution_id,)).fetchone()
            if run is None:
                raise BackgroundNotFound(artifact.execution_id)
            current = connection.execute("SELECT * FROM background_artifacts WHERE id=?", (artifact.id,)).fetchone()
            same_path = connection.execute("SELECT id FROM background_artifacts WHERE execution_id=? AND relative_path=?", (artifact.execution_id, artifact.relative_path)).fetchone()
            if same_path is not None and same_path["id"] != artifact.id:
                raise BackgroundConflict("同一执行路径对应了不同产物标识")
            if current is not None:
                stored = self._decode_artifact(current)
                if stored.execution_id != artifact.execution_id:
                    raise BackgroundConflict("产物标识已绑定到其他执行")
                if stored == artifact:
                    return stored
                if artifact.created_at <= stored.created_at:
                    raise BackgroundConflict("较旧或同一时刻的产物证据不能覆盖当前版本")
                if run["state"] not in {"preparing", "dispatched"}:
                    raise BackgroundConflict("非活动执行不能更改产物版本")
                connection.execute("UPDATE background_artifacts SET relative_path=?,display_name=?,mime_type=?,size_bytes=?,sha256=?,created_at=? WHERE id=? AND execution_id=?",
                    (artifact.relative_path, artifact.display_name, artifact.mime_type, artifact.size_bytes, artifact.sha256, self._stamp(artifact.created_at), artifact.id, artifact.execution_id))
            else:
                if run["state"] not in {"preparing", "dispatched"}:
                    raise BackgroundConflict("非活动执行不能新增产物版本")
                connection.execute("INSERT INTO background_artifacts(id,execution_id,relative_path,display_name,mime_type,size_bytes,sha256,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (artifact.id, artifact.execution_id, artifact.relative_path, artifact.display_name, artifact.mime_type, artifact.size_bytes, artifact.sha256, self._stamp(artifact.created_at)))
            return artifact

    @classmethod
    def _decode_artifact(cls, row: sqlite3.Row) -> BackgroundArtifact:
        if (not isinstance(row["id"], str) or not isinstance(row["execution_id"], str)
                or not isinstance(row["relative_path"], str) or not isinstance(row["display_name"], str)
                or not isinstance(row["mime_type"], str) or row["mime_type"] not in {"text/markdown", "text/plain", "application/json", "text/csv", "text/html"}
                or type(row["size_bytes"]) is not int or row["size_bytes"] < 0
                or not isinstance(row["sha256"], str) or len(row["sha256"]) != 64
                or any(char not in "0123456789abcdef" for char in row["sha256"])):
            raise ValueError("后台产物记录字段无效")
        return BackgroundArtifact(row["id"], row["execution_id"], row["relative_path"], row["display_name"], row["mime_type"], row["size_bytes"], row["sha256"], cls._date(row["created_at"]))

    async def list_jobs(self, query: JobQuery) -> JobPage:
        return await asyncio.to_thread(self._list_jobs, query)

    def _list_jobs(self, query: JobQuery) -> JobPage:
        with self._tasks._connection_scope(snapshot=True) as connection:
            clauses, params = [], []
            hidden = self._hidden_jobs(connection)
            if hidden:
                clauses.append("j.id NOT IN (SELECT value FROM json_each(?))")
                params.append(json.dumps(sorted(hidden)))
            if query.lifecycle is not None:
                clauses.append("j.lifecycle=?"); params.append(query.lifecycle.value)
            else:
                clauses.append("j.lifecycle!='archived'")
            if query.task_id is not None:
                clauses.append("j.task_id=?"); params.append(query.task_id)
            if query.before_id:
                cursor = connection.execute(f"SELECT j.created_at,j.id FROM background_jobs j WHERE j.id=? AND {' AND '.join(clauses)}", (query.before_id, *params)).fetchone()
                if cursor is None:
                    raise BackgroundNotFound(query.before_id)
                clauses.append("(j.created_at<? OR (j.created_at=? AND j.id<?))")
                params.extend((cursor["created_at"], cursor["created_at"], cursor["id"]))
            rows = connection.execute(
                "SELECT j.*,e.id AS latest_execution_id,e.state AS latest_execution_state,"
                "e.outcome AS latest_execution_outcome,e.created_at AS latest_execution_created_at "
                "FROM background_jobs j LEFT JOIN background_executions e ON e.id=("
                "SELECT x.id FROM background_executions x WHERE x.job_id=j.id ORDER BY x.created_at DESC,x.id DESC LIMIT 1) "
                f"WHERE {' AND '.join(clauses)} ORDER BY j.created_at DESC,j.id DESC LIMIT ?",
                (*params, query.limit + 1),
            ).fetchall()
            page = rows[:query.limit]
            items = []
            for row in page:
                job = self._decode_job(row)
                latest = ExecutionSummary(row["latest_execution_id"], ExecutionState(row["latest_execution_state"]),
                    ExecutionOutcome(row["latest_execution_outcome"]) if row["latest_execution_outcome"] else None,
                    self._date(row["latest_execution_created_at"])) if row["latest_execution_id"] else None
                items.append(JobListItem(**job.__dict__, latest_execution=latest))
            return JobPage(tuple(items), page[-1]["id"] if len(rows) > query.limit else None)

    async def update_job(self, job: BackgroundJob, expected_version: int, operation_key: str, payload_hash: str, action: Literal["update", "stop_schedule", "archive"], consent_run: str | None = None) -> tuple[JobReceipt, bool]:
        return await asyncio.to_thread(self._update_job, job, expected_version, operation_key, payload_hash, action, consent_run)

    def _update_job(self, job: BackgroundJob, expected_version: int, operation_key: str, payload_hash: str, action: Literal["update", "stop_schedule", "archive"], consent_run: str | None = None) -> tuple[JobReceipt, bool]:
        with self._tasks._connection_scope(write=True) as connection:
            old = connection.execute("SELECT action,payload_hash,response_json FROM background_operations WHERE operation_key=?", (operation_key,)).fetchone()
            if old:
                if old["action"] != action or old["payload_hash"] != payload_hash:
                    raise BackgroundConflict("operation_key 已用于不同操作")
                return self._decode_receipt(old["response_json"]), True
            current = connection.execute("SELECT * FROM background_jobs WHERE id=?", (job.id,)).fetchone()
            if current is None:
                raise BackgroundNotFound(job.id)
            if frozen(connection, "job", job.id):
                raise BackgroundConflict("该工作已冻结")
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
            if action == "update" and job.source.entry is SourceEntry.ASSISTANT and (time_changed or content_changed):
                if job.schedule.kind.value not in ("immediate", "at"):
                    turn = connection.execute("""SELECT * FROM assistant_turns
                        WHERE run_id=? AND assistant_id='personal' AND phase='active'""", (consent_run,)).fetchone()
                    if not turn or prior.title not in turn["user_text"]:
                        raise BackgroundAccessDenied("变更周期安排需要本轮点名确认目标、范围和终点")
                    authorize_schedule(connection, job, turn)
                elif prior.schedule.kind.value not in ("immediate", "at"):
                    raise BackgroundConflict("请停止周期安排后另行委托本次工作")
            if action == "update" and (time_changed or content_changed):
                connection.execute("""UPDATE work_controls SET version=version+1,progress_version=progress_version+1,
                    generation=?,steps=? WHERE job_id=?""", (job.context_epoch, json.dumps(steps_for(job.instructions)), job.id))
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
                now = datetime.now(UTC)
                queued_rows = connection.execute("SELECT * FROM background_executions WHERE job_id=? AND state='queued'", (job.id,)).fetchall()
                for queued_row in queued_rows:
                    self._settle_in_transaction(connection, queued_row, ExecutionOutcome.CANCELLED, None, None, None, now, False, StopReason.USER)
            elif action == "update" and time_changed:
                now = datetime.now(UTC)
                queued_rows = connection.execute("SELECT * FROM background_executions WHERE job_id=? AND state='queued'", (job.id,)).fetchall()
                for queued_row in queued_rows:
                    self._settle_in_transaction(connection, queued_row, ExecutionOutcome.SUPERSEDED, None, "schedule_changed", "安排已变更，本轮未启动", now, False)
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
                execution = connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
                self._settle_in_transaction(connection, execution, ExecutionOutcome.CANCELLED, None, None, None, datetime.now(UTC), False, StopReason.USER)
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
            if job_id in self._hidden_jobs(connection) or connection.execute("SELECT 1 FROM background_jobs WHERE id=?", (job_id,)).fetchone() is None:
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
            if row is None or row["job_id"] in self._hidden_jobs(connection):
                return None
            detail = self._execution_detail(self._decode_execution(row), self._artifacts(connection, execution_id))
            latest = connection.execute(
                "SELECT * FROM background_control_requests WHERE execution_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
                (execution_id,),
            ).fetchone()
            return replace(detail, last_control=self._control(latest).receipt) if latest else detail

    @classmethod
    def _upsert_execution_notification(cls, connection: sqlite3.Connection, execution_id: str, title: str, body: str, now: datetime, timezone: ZoneInfo, *, deliver: bool, event_key: str) -> None:
        previous = connection.execute(
            "SELECT background_event_key FROM notifications WHERE background_execution_id=?", (execution_id,),
        ).fetchone()
        if previous is not None and previous[0] == event_key:
            return
        stamp = cls._stamp(now)
        deliver_at = None
        if deliver:
            row = connection.execute("SELECT window_start,window_end,version FROM assistant_contact_preferences WHERE id=1").fetchone()
            preferences = FollowupContactPreferenceSnapshot(row["window_start"], row["window_end"], row["version"])
            deliver_at = cls._stamp(earliest_contact_at(
                now, timezone=timezone, preferences=preferences, contact_after=None,
                last_contact=None, min_contact_interval_minutes=None, explicit_user_time_due=False,
            ))
        connection.execute(
            "INSERT INTO notifications(kind,background_execution_id,deliver_after,created_at,title,body,background_event_key) "
            "VALUES('background',?,?,?,?,?,?) ON CONFLICT(background_execution_id) DO UPDATE SET "
            "deliver_after=excluded.deliver_after,title=excluded.title,body=excluded.body,created_at=excluded.created_at,"
            "read_at=NULL,background_event_key=excluded.background_event_key "
            "WHERE notifications.background_event_key IS NOT excluded.background_event_key",
            (execution_id, deliver_at, stamp, title, body, event_key),
        )

    def _settle_in_transaction(
        self,
        connection: sqlite3.Connection,
        execution: sqlite3.Row,
        outcome: ExecutionOutcome,
        result: ResultEnvelope | None,
        error_code: str | None,
        error_message: str | None,
        now: datetime,
        blocked: bool,
        stop_reason: StopReason | None = None,
    ) -> BackgroundExecution:
        current = self._decode_execution(execution)
        if current.state is ExecutionState.SETTLED:
            if (current.outcome, current.result, current.error_code, current.error_message) != (outcome, result, error_code, error_message):
                raise BackgroundConflict("执行已有不同终态，拒绝覆盖")
            return current
        if result is not None:
            if outcome not in {ExecutionOutcome.COMPLETED, ExecutionOutcome.PARTIAL, ExecutionOutcome.NEEDS_ATTENTION}:
                raise ValueError("该执行 outcome 不允许携带结构化结果")
            if len(set(result.artifact_ids)) != len(result.artifact_ids):
                raise ValueError("结果包含重复产物 ID")
            registered = {row[0] for row in connection.execute("SELECT id FROM background_artifacts WHERE execution_id=?", (current.id,))}
            if any(artifact_id not in registered for artifact_id in result.artifact_ids):
                raise ValueError("结果引用未登记或不属于当前执行的产物")
        result_json = None if result is None else self._json("value", {
            "schema_version": result.schema_version,
            "completion": result.completion.value,
            "answer": result.answer,
            "completed_items": list(result.completed_items),
            "remaining_items": list(result.remaining_items),
            "conclusions": list(result.conclusions),
            "artifact_ids": list(result.artifact_ids),
            "made_progress": result.made_progress,
        })
        stamp = self._stamp(now)
        connection.execute(
            "UPDATE background_executions SET state='settled',outcome=?,stop_reason=coalesce(stop_reason,?),result_json=?,error_code=?,error_message=?,settled_at=?,updated_at=? WHERE id=? AND state!='settled'",
            (outcome.value, stop_reason.value if stop_reason else None, result_json, error_code, error_message, stamp, stamp, current.id),
        )
        connection.execute(
            "UPDATE background_control_requests SET status='stale',reason='执行已结算',updated_at=? "
            "WHERE execution_id=? AND status IN ('pending','claimed')", (stamp, current.id),
        )
        job_row = connection.execute("SELECT * FROM background_jobs WHERE id=?", (current.job_id,)).fetchone()
        job = self._decode_job(job_row)
        if blocked:
            if job.blocked_execution_id not in {None, current.id}:
                raise BackgroundConflict("任务已被另一执行阻塞")
            connection.execute("UPDATE background_jobs SET blocked_execution_id=?,updated_at=? WHERE id=?", (current.id, stamp, job.id))
        else:
            lifecycle = job.lifecycle
            next_fire_at = job.next_fire_at
            if job.lifecycle is JobLifecycle.ACTIVE:
                if outcome is ExecutionOutcome.EXPIRED and job.schedule.kind in {ScheduleKind.IMMEDIATE, ScheduleKind.AT}:
                    lifecycle, next_fire_at = JobLifecycle.EXPIRED, None
                elif job.valid_until is not None and job.valid_until <= now:
                    lifecycle, next_fire_at = JobLifecycle.EXPIRED, None
                elif (job.schedule.kind in {ScheduleKind.IMMEDIATE, ScheduleKind.AT}
                      and outcome is not ExecutionOutcome.SUPERSEDED
                      and (current.state is not ExecutionState.QUEUED or outcome is ExecutionOutcome.CANCELLED)
                      and connection.execute(
                          "SELECT 1 FROM background_executions WHERE job_id=? AND state IN ('queued','preparing','dispatched') LIMIT 1",
                          (job.id,),
                      ).fetchone() is None):
                    lifecycle = JobLifecycle.FINISHED
            if lifecycle is not job.lifecycle or next_fire_at != job.next_fire_at:
                connection.execute(
                    "UPDATE background_jobs SET lifecycle=?,next_fire_at=?,updated_at=? WHERE id=?",
                    (lifecycle.value, self._stamp(next_fire_at), stamp, job.id),
                )
        final_job = self._decode_job(connection.execute("SELECT * FROM background_jobs WHERE id=?", (job.id,)).fetchone())
        notification_title = f"后台任务完成：{final_job.title}"
        if outcome in {ExecutionOutcome.FAILED, ExecutionOutcome.INTERRUPTED, ExecutionOutcome.NEEDS_ATTENTION}:
            notification_title = f"后台任务需要处理：{final_job.title}"
        elif outcome is ExecutionOutcome.CANCELLED:
            notification_title = f"后台任务已取消：{final_job.title}"
        elif outcome is ExecutionOutcome.PARTIAL:
            notification_title = f"后台任务部分完成：{final_job.title}"
        elif outcome is ExecutionOutcome.EXPIRED:
            notification_title = f"后台任务已过期：{final_job.title}"
        notification_body = result.answer if result is not None else (error_message or outcome.value)
        if outcome is not ExecutionOutcome.SUPERSEDED:
            mode = current.job_snapshot.job.notification_mode if current.job_snapshot is not None else final_job.notification_mode
            self._upsert_execution_notification(connection, current.id, notification_title, notification_body, now, self._tasks._timezone,
                                               event_key=f"settled:{outcome.value}",
                                               deliver=(mode is not NotificationMode.SILENT
                                                        and not (outcome is ExecutionOutcome.CANCELLED
                                                                and (stop_reason or current.stop_reason) is StopReason.USER)))
        settle_pause(connection, current.job_id)
        settled = connection.execute("SELECT * FROM background_executions WHERE id=?", (current.id,)).fetchone()
        return self._decode_execution(settled)

    async def load_execution_record(self, execution_id: str) -> BackgroundExecution | None:
        return await asyncio.to_thread(self._load_execution_record, execution_id)

    def _load_execution_record(self, execution_id: str) -> BackgroundExecution | None:
        with self._tasks._connection_scope(snapshot=True) as connection:
            row = connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
            return self._decode_execution(row) if row else None

    async def list_unsettled_executions(self) -> tuple[BackgroundExecution, ...]:
        return await asyncio.to_thread(self._list_unsettled_executions)

    def _list_unsettled_executions(self) -> tuple[BackgroundExecution, ...]:
        with self._tasks._connection_scope(snapshot=True) as connection:
            rows = connection.execute("SELECT * FROM background_executions WHERE state!='settled' ORDER BY created_at,id").fetchall()
            return tuple(self._decode_execution(row) for row in rows)

    async def list_due_job_ids(self, now: datetime) -> tuple[str, ...]:
        return await asyncio.to_thread(self._list_due_job_ids, now)

    def _list_due_job_ids(self, now: datetime) -> tuple[str, ...]:
        stamp = self._stamp(now)
        with self._tasks._connection_scope(snapshot=True) as connection:
            rows = connection.execute(
                "SELECT id FROM background_jobs WHERE lifecycle='active' AND NOT EXISTS (SELECT 1 FROM work_controls w WHERE w.job_id=background_jobs.id AND w.state!='assistant') AND ((next_fire_at IS NOT NULL AND next_fire_at<=?) OR (valid_until IS NOT NULL AND valid_until<=?)) ORDER BY next_fire_at,id",
                (stamp, stamp),
            ).fetchall()
            return tuple(row[0] for row in rows)

    async def latest_failure_execution(self, job_id: str, context_epoch: int) -> ExecutionDetail | None:
        return await asyncio.to_thread(self._latest_failure_execution, job_id, context_epoch)

    def _latest_failure_execution(self, job_id: str, context_epoch: int) -> ExecutionDetail | None:
        with self._tasks._connection_scope(snapshot=True) as connection:
            row = connection.execute(
                "SELECT * FROM background_executions WHERE job_id=? AND context_epoch=? AND state='settled' AND outcome IN ('failed','interrupted','needs_attention') ORDER BY settled_at DESC,id DESC LIMIT 1",
                (job_id, context_epoch),
            ).fetchone()
            return self._execution_detail(self._decode_execution(row), self._artifacts(connection, row["id"])) if row else None

    async def enqueue_due_job(self, job_id: str, now: datetime, startup: bool) -> BackgroundExecution | None:
        return await asyncio.to_thread(self._enqueue_due_job, job_id, now, startup)

    def _enqueue_due_job(self, job_id: str, now: datetime, startup: bool) -> BackgroundExecution | None:
        from ..scheduler.calendar_rules import due_range

        stamp = self._stamp(now)
        with self._tasks._connection_scope(write=True) as connection:
            job_row = connection.execute("SELECT * FROM background_jobs WHERE id=?", (job_id,)).fetchone()
            if job_row is None or frozen(connection, "job", job_id):
                return None
            job = self._decode_job(job_row)
            if job.lifecycle is not JobLifecycle.ACTIVE:
                return None
            if connection.execute("PRAGMA user_version").fetchone()[0] >= 14 and consent_revoked(connection, job_id):
                connection.execute("UPDATE background_jobs SET lifecycle='stopped',next_fire_at=NULL,version=version+1 WHERE id=?", (job_id,))
                return None
            if job.valid_until is not None and job.valid_until <= now:
                connection.execute("UPDATE background_jobs SET lifecycle='expired',next_fire_at=NULL,updated_at=? WHERE id=? AND lifecycle='active'", (stamp, job_id))
                queued = connection.execute("SELECT * FROM background_executions WHERE job_id=? AND state='queued'", (job_id,)).fetchone()
                if queued is not None:
                    self._settle_in_transaction(connection, queued, ExecutionOutcome.EXPIRED, None, "valid_until", "任务已超过有效期限", now, False, StopReason.EXPIRED)
                    queued = connection.execute("SELECT * FROM background_executions WHERE id=?", (queued["id"],)).fetchone()
                    return self._decode_execution(queued)
                active = connection.execute(
                    "SELECT 1 FROM background_executions WHERE job_id=? AND state IN ('preparing','dispatched') LIMIT 1", (job_id,),
                ).fetchone()
                if (active is not None or job.next_fire_at is None or job.next_fire_at >= job.valid_until
                        or job.next_fire_at > now):
                    return None
                first, last, _ = due_range(schedule_to_dict(job.schedule), job.next_fire_at,
                                           min(now, job.valid_until - timedelta(microseconds=1)))
                if job.schedule.kind is ScheduleKind.IMMEDIATE:
                    trigger = TriggerKind.IMMEDIATE
                elif job.schedule.kind is ScheduleKind.AT:
                    trigger = TriggerKind.CATCHUP if startup else TriggerKind.SCHEDULED
                elif last > first:
                    trigger = TriggerKind.COALESCED
                else:
                    trigger = TriggerKind.CATCHUP if startup else TriggerKind.SCHEDULED
                execution_id = uuid4().hex
                run_id = uuid5(NAMESPACE_URL, f"dotclaw-background-v1:{execution_id}").hex
                connection.execute(
                    "INSERT INTO background_executions(id,job_id,job_version,context_epoch,created_at,updated_at,trigger_kind,scheduled_first_at,scheduled_last_at,state,run_id) VALUES(?,?,?,?,?,?,?,?,?,'queued',?)",
                    (execution_id, job.id, job.version, job.context_epoch, stamp, stamp, trigger.value,
                     self._stamp(first), self._stamp(last), run_id),
                )
                queued = connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
                self._settle_in_transaction(connection, queued, ExecutionOutcome.EXPIRED, None,
                    "valid_until", "任务已超过有效期限，未启动本次触发", now, False, StopReason.EXPIRED)
                return self._decode_execution(connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone())
            if job.next_fire_at is None or job.next_fire_at > now:
                return None
            schedule = schedule_to_dict(job.schedule)
            first, last, following = due_range(schedule, job.next_fire_at, now)
            if schedule["kind"] == "immediate":
                trigger = TriggerKind.IMMEDIATE
            elif last > first:
                trigger = TriggerKind.COALESCED
            elif startup:
                trigger = TriggerKind.CATCHUP
            else:
                trigger = TriggerKind.SCHEDULED
            queued = connection.execute("SELECT * FROM background_executions WHERE job_id=? AND state='queued'", (job_id,)).fetchone()
            if queued is not None:
                trigger = TriggerKind.COALESCED
                connection.execute(
                    "UPDATE background_executions SET scheduled_last_at=?,trigger_kind='coalesced',updated_at=? WHERE id=? AND state='queued'",
                    (self._stamp(last), stamp, queued["id"]),
                )
                execution_id = queued["id"]
            else:
                execution_id = uuid4().hex
                run_id = uuid5(NAMESPACE_URL, f"dotclaw-background-v1:{execution_id}").hex
                connection.execute(
                    "INSERT INTO background_executions(id,job_id,job_version,context_epoch,created_at,updated_at,trigger_kind,scheduled_first_at,scheduled_last_at,state,run_id) VALUES(?,?,?,?,?,?,?,?,?,'queued',?)",
                    (execution_id, job_id, job.version, job.context_epoch, stamp, stamp, trigger.value, self._stamp(first), self._stamp(last), run_id),
                )
            connection.execute("UPDATE background_jobs SET next_fire_at=?,updated_at=? WHERE id=? AND lifecycle='active'", (self._stamp(following), stamp, job_id))
            row = connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
            return self._decode_execution(row)

    async def claim_execution(self, job_id: str, now: datetime) -> BackgroundExecution | None:
        return await asyncio.to_thread(self._claim_execution, job_id, now)

    def _claim_execution(self, job_id: str, now: datetime) -> BackgroundExecution | None:
        stamp = self._stamp(now)
        with self._tasks._connection_scope(write=True) as connection:
            job_row = connection.execute("SELECT * FROM background_jobs WHERE id=?", (job_id,)).fetchone()
            queued = connection.execute("SELECT * FROM background_executions WHERE job_id=? AND state='queued'", (job_id,)).fetchone()
            if job_row is None or queued is None or frozen(connection, "job", job_id):
                return None
            job = self._decode_job(job_row)
            active = connection.execute("SELECT 1 FROM background_executions WHERE job_id=? AND state IN ('preparing','dispatched') LIMIT 1", (job_id,)).fetchone()
            if active is not None or job.blocked_execution_id is not None:
                return None
            state_reason: tuple[ExecutionOutcome, str, StopReason | None] | None = None
            if job.lifecycle is JobLifecycle.STOPPED or (connection.execute("PRAGMA user_version").fetchone()[0] >= 14 and consent_revoked(connection, job_id)):
                state_reason = (ExecutionOutcome.CANCELLED, "schedule_stopped", StopReason.USER)
            elif job.lifecycle is JobLifecycle.EXPIRED or (job.valid_until is not None and job.valid_until <= now):
                state_reason = (ExecutionOutcome.EXPIRED, "valid_until", StopReason.EXPIRED)
            elif job.lifecycle is not JobLifecycle.ACTIVE or (queued["job_version"], queued["context_epoch"]) != (job.version, job.context_epoch):
                state_reason = (ExecutionOutcome.SUPERSEDED, "definition_changed", None)
            if state_reason is not None:
                outcome, code, reason = state_reason
                if job.valid_until is not None and job.valid_until <= now and job.lifecycle is JobLifecycle.ACTIVE:
                    connection.execute("UPDATE background_jobs SET lifecycle='expired',next_fire_at=NULL,updated_at=? WHERE id=?", (stamp, job_id))
                self._settle_in_transaction(connection, queued, outcome, None, code, "领取时任务状态已变化，未启动本轮", now, False, reason)
                return self._decode_execution(connection.execute("SELECT * FROM background_executions WHERE id=?", (queued["id"],)).fetchone())

            deadline = job.valid_until
            if job.occurrence_ttl_seconds is not None:
                occurrence_deadline = queued["scheduled_last_at"]
                parsed = datetime.fromisoformat(occurrence_deadline.replace("Z", "+00:00")) + timedelta(seconds=job.occurrence_ttl_seconds)
                deadline = min(deadline, parsed) if deadline is not None else parsed
            if deadline is not None and now >= deadline:
                self._settle_in_transaction(connection, queued, ExecutionOutcome.EXPIRED, None, "execution_expired", "本轮已超过有效期限，未启动", now, False, StopReason.EXPIRED)
                return self._decode_execution(connection.execute("SELECT * FROM background_executions WHERE id=?", (queued["id"],)).fetchone())

            previous_id = None
            if job.continuity is Continuity.CONTINUE:
                candidates = connection.execute(
                    "SELECT * FROM background_executions WHERE job_id=? AND context_epoch=? AND state='settled' AND outcome IN ('completed','partial') AND result_json IS NOT NULL ORDER BY settled_at DESC,id DESC",
                    (job_id, job.context_epoch),
                ).fetchall()
                for candidate in candidates:
                    previous = self._decode_execution(candidate)
                    if previous.result is not None and previous.result.made_progress:
                        previous_id = previous.id
                        break
            task_row = connection.execute("SELECT title FROM personal_tasks WHERE id=?", (job.task_id,)).fetchone() if job.task_id is not None else None
            snapshot = BackgroundJobSnapshot(job, task_row["title"] if task_row else None)
            snapshot_json = json.dumps(snapshot.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            connection.execute(
                "UPDATE background_executions SET state='preparing',job_snapshot_json=?,previous_execution_id=?,effective_deadline=?,updated_at=? WHERE id=? AND state='queued'",
                (snapshot_json, previous_id, self._stamp(deadline), stamp, queued["id"]),
            )
            return self._decode_execution(connection.execute("SELECT * FROM background_executions WHERE id=?", (queued["id"],)).fetchone())

    async def save_execution_request(self, execution_id: str, request_json: str, request_hash: str) -> BackgroundExecution:
        return await asyncio.to_thread(self._save_execution_request, execution_id, request_json, request_hash)

    def _save_execution_request(self, execution_id: str, request_json: str, request_hash: str) -> BackgroundExecution:
        request = run_request_from_dict(json.loads(request_json))
        digest = hashlib.sha256(request_json.encode("utf-8")).hexdigest()
        if digest != request_hash:
            raise ValueError("冻结请求 hash 与规范正文不匹配")
        with self._tasks._connection_scope(write=True) as connection:
            row = connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
            if row is None:
                raise BackgroundNotFound(execution_id)
            current = self._decode_execution(row)
            expected_scope = RunScope(RunScopeKind.BACKGROUND, current.job_id, current.id)
            if request.run_id != current.run_id or request.scope != expected_scope or request.origin.kind is not RunOriginKind.SCHEDULED or request.origin.reference_id != current.id:
                raise ValueError("冻结请求与后台执行归属不一致")
            if current.request_json is not None:
                if current.request_json == request_json and current.request_hash == request_hash:
                    return current
                raise BackgroundConflict("执行已保存不同的冻结请求")
            if frozen(connection, "job", current.job_id):
                raise BackgroundConflict("已接管的工作不能准备或派发")
            if current.state is not ExecutionState.PREPARING or current.job_snapshot is None:
                raise BackgroundInvalidTransition("仅准备中的执行可以保存冻结请求")
            connection.execute(
                "UPDATE background_executions SET request_json=?,request_hash=?,updated_at=? WHERE id=? AND state='preparing' AND request_json IS NULL",
                (request_json, request_hash, self._stamp(datetime.now(UTC)), execution_id),
            )
            return self._decode_execution(connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone())

    async def mark_execution_dispatched(self, execution_id: str, started_at: datetime, timeout_at: datetime) -> BackgroundExecution:
        return await asyncio.to_thread(self._mark_execution_dispatched, execution_id, started_at, timeout_at)

    def _mark_execution_dispatched(self, execution_id: str, started_at: datetime, timeout_at: datetime) -> BackgroundExecution:
        with self._tasks._connection_scope(write=True) as connection:
            row = connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
            if row is None:
                raise BackgroundNotFound(execution_id)
            current = self._decode_execution(row)
            if current.state is ExecutionState.DISPATCHED:
                if current.started_at == started_at and current.timeout_at == timeout_at:
                    return current
                raise BackgroundConflict("执行已使用不同时间完成派发提交")
            if frozen(connection, "job", current.job_id):
                raise BackgroundConflict("已接管的工作不能准备或派发")
            if current.state is not ExecutionState.PREPARING or current.request_json is None or current.request_hash is None:
                raise BackgroundInvalidTransition("派发前必须存在准备态冻结请求")
            stamp = self._stamp(started_at)
            connection.execute(
                "UPDATE background_executions SET state='dispatched',started_at=?,timeout_at=?,updated_at=? WHERE id=? AND state='preparing' AND request_json IS NOT NULL",
                (stamp, self._stamp(timeout_at), stamp, execution_id),
            )
            return self._decode_execution(connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone())

    async def request_execution_cancel(self, execution_id: str, reason: StopReason, now: datetime) -> BackgroundExecution:
        return await asyncio.to_thread(self._request_execution_cancel, execution_id, reason, now)

    def _request_execution_cancel(self, execution_id: str, reason: StopReason, now: datetime) -> BackgroundExecution:
        with self._tasks._connection_scope(write=True) as connection:
            row = connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
            if row is None:
                raise BackgroundNotFound(execution_id)
            current = self._decode_execution(row)
            if current.state is ExecutionState.SETTLED:
                return current
            if current.state is ExecutionState.QUEUED:
                outcome, code, message = {
                    StopReason.USER: (ExecutionOutcome.CANCELLED, None, None),
                    StopReason.EXPIRED: (ExecutionOutcome.EXPIRED, "execution_expired", "本轮已超过有效期限，未启动"),
                    StopReason.TIMEOUT: (ExecutionOutcome.FAILED, "execution_timeout", "本轮执行超过时限"),
                    StopReason.HOST_SHUTDOWN: (ExecutionOutcome.INTERRUPTED, "host_shutdown", "宿主关闭前未启动本轮"),
                }[reason]
                return self._settle_in_transaction(connection, row, outcome, None, code, message, now, False, reason)
            stamp = self._stamp(now)
            connection.execute(
                "UPDATE background_executions SET stop_reason=coalesce(stop_reason,?),cancel_requested_at=coalesce(cancel_requested_at,?),updated_at=? WHERE id=? AND state IN ('preparing','dispatched')",
                (reason.value, stamp, stamp, execution_id),
            )
            return self._decode_execution(connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone())

    async def settle_execution(
        self,
        execution_id: str,
        outcome: ExecutionOutcome,
        result: ResultEnvelope | None,
        error_code: str | None,
        error_message: str | None,
        now: datetime,
        blocked: bool,
    ) -> BackgroundExecution:
        return await asyncio.to_thread(self._settle_execution, execution_id, outcome, result, error_code, error_message, now, blocked)

    def _settle_execution(
        self,
        execution_id: str,
        outcome: ExecutionOutcome,
        result: ResultEnvelope | None,
        error_code: str | None,
        error_message: str | None,
        now: datetime,
        blocked: bool,
    ) -> BackgroundExecution:
        with self._tasks._connection_scope(write=True) as connection:
            row = connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
            if row is None:
                raise BackgroundNotFound(execution_id)
            return self._settle_in_transaction(connection, row, outcome, result, error_code, error_message, now, blocked)

    async def record_execution_attention(self, execution_id: str, title: str, body: str, now: datetime, *, event_key: str) -> None:
        return await asyncio.to_thread(self._record_execution_attention, execution_id, title, body, now, event_key=event_key)

    def _record_execution_attention(self, execution_id: str, title: str, body: str, now: datetime, *, event_key: str) -> None:
        with self._tasks._connection_scope(write=True) as connection:
            row = connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
            if row is None:
                raise BackgroundNotFound(execution_id)
            current = self._decode_execution(row)
            if current.state is ExecutionState.SETTLED:
                return
            self._upsert_execution_notification(connection, execution_id, title, body, now,
                                                self._tasks._timezone,
                                                event_key=event_key, deliver=current.job_snapshot.job.notification_mode is not NotificationMode.SILENT)

    @staticmethod
    def _control(row: sqlite3.Row) -> ControlRequest:
        receipt = ControlReceipt(row["request_id"], row["execution_id"], row["status"], row["reason"])
        return ControlRequest(receipt, row["run_id"], row["action"], row["approval_id"], row["target_version"],
                              None if row["approved"] is None else bool(row["approved"]), row["payload_hash"], SqliteBackgroundRepository._date(row["created_at"]))

    @classmethod
    def _existing_control(cls, connection, request_id, approval_id, payload_hash) -> ControlReceipt | None:
        row = connection.execute("SELECT * FROM background_control_requests WHERE request_id=?", (request_id,)).fetchone()
        if row is None and approval_id is not None:
            row = connection.execute("SELECT * FROM background_control_requests WHERE approval_id=?", (approval_id,)).fetchone()
        if row is None:
            return None
        if row["payload_hash"] != payload_hash:
            raise BackgroundConflict("请求标识或审批已有不同决定或目标版本")
        return cls._control(row).receipt

    async def replay_control(self, request_id: str, approval_id: str | None, payload_hash: str) -> ControlReceipt | None:
        def read():
            with self._tasks._connection_scope(snapshot=True) as connection:
                return self._existing_control(connection, request_id, approval_id, payload_hash)
        return await asyncio.to_thread(read)

    async def submit_control(self, request: ControlRequest) -> ControlReceipt:
        def write():
            receipt = request.receipt
            with self._tasks._connection_scope(write=True) as connection:
                existing = self._existing_control(connection, receipt.request_id, request.approval_id, request.payload_hash)
                if existing is not None:
                    return existing
                row = connection.execute("SELECT state,cancel_requested_at FROM background_executions WHERE id=?",
                                         (receipt.execution_id,)).fetchone()
                if row is None:
                    raise BackgroundNotFound(receipt.execution_id)
                if row["state"] != "dispatched" or row["cancel_requested_at"] is not None:
                    raise BackgroundConflict("执行已结束或正在停止")
                if connection.execute(
                    "SELECT 1 FROM background_control_requests WHERE execution_id=? AND status IN ('pending','claimed')",
                    (receipt.execution_id,),
                ).fetchone():
                    raise BackgroundConflict("执行已有待处理请求")
                stamp = self._stamp(request.created_at)
                connection.execute(
                    "INSERT INTO background_control_requests(request_id,execution_id,run_id,action,approval_id,target_version,"
                    "approved,payload_hash,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,'pending',?,?)",
                    (receipt.request_id, receipt.execution_id, request.run_id, request.action, request.approval_id,
                     request.target_version, request.approved, request.payload_hash, stamp, stamp),
                )
                return receipt
        return await asyncio.to_thread(write)

    async def active_control(self, execution_id: str) -> ControlRequest | None:
        def read():
            with self._tasks._connection_scope() as connection:
                row = connection.execute(
                    "SELECT * FROM background_control_requests WHERE execution_id=? AND status IN ('pending','claimed')",
                    (execution_id,),
                ).fetchone()
                return self._control(row) if row else None
        return await asyncio.to_thread(read)

    async def update_control(self, request: ControlRequest, status: str, reason: str | None = None) -> bool:
        def write():
            with self._tasks._connection_scope(write=True) as connection:
                return connection.execute(
                    "UPDATE background_control_requests SET status=?,reason=?,updated_at=? "
                    "WHERE request_id=? AND execution_id=? AND target_version=? AND status=?",
                    (status, reason, self._stamp(datetime.now(UTC)), request.receipt.request_id,
                     request.receipt.execution_id, request.target_version, request.receipt.status),
                ).rowcount == 1
        return await asyncio.to_thread(write)

    async def set_wait(self, execution_id: str, started: datetime | None, now: datetime) -> BackgroundExecution:
        """只在等待区间切换时更新预算，硬截止不变。"""
        def write():
            with self._tasks._connection_scope(write=True) as connection:
                row = connection.execute("SELECT * FROM background_executions WHERE id=?", (execution_id,)).fetchone()
                current = self._decode_execution(row)
                if current.state is ExecutionState.SETTLED or (current.approval_wait_started_at is None) == (started is None):
                    return current
                timeout = current.timeout_at
                if started is None and timeout is not None:
                    timeout += max(now - current.approval_wait_started_at, timedelta())
                connection.execute(
                    "UPDATE background_executions SET approval_wait_started_at=?,timeout_at=?,updated_at=? WHERE id=?",
                    (self._stamp(started), self._stamp(timeout), self._stamp(now), execution_id),
                )
                return replace(current, approval_wait_started_at=started, timeout_at=timeout, updated_at=now)
        return await asyncio.to_thread(write)

    async def mark_auto_resume(self, execution_id: str, version: str) -> bool:
        def write():
            with self._tasks._connection_scope(write=True) as connection:
                return connection.execute(
                    "UPDATE background_executions SET auto_resume_version=? WHERE id=? AND state='dispatched' "
                    "AND cancel_requested_at IS NULL AND auto_resume_version IS NOT ?", (version, execution_id, version),
                ).rowcount == 1
        return await asyncio.to_thread(write)

    async def blocked_executions(self) -> tuple[BackgroundExecution, ...]:
        def read():
            with self._tasks._connection_scope() as connection:
                return tuple(self._decode_execution(row) for row in connection.execute(
                    "SELECT e.* FROM background_jobs j JOIN background_executions e ON j.blocked_execution_id=e.id "
                    "AND e.job_id=j.id WHERE e.state='settled'"))
        return await asyncio.to_thread(read)

    async def clear_block(self, job_id: str, execution_id: str, now: datetime) -> None:
        def write():
            with self._tasks._connection_scope(write=True) as connection:
                connection.execute(
                    "UPDATE background_jobs SET blocked_execution_id=NULL,updated_at=? WHERE id=? AND blocked_execution_id=?",
                    (self._stamp(now), job_id, execution_id),
                )
                settle_pause(connection, job_id)
        await asyncio.to_thread(write)

    def _artifacts(self, connection: sqlite3.Connection, execution_id: str) -> tuple[BackgroundArtifact, ...]:
        rows = connection.execute("SELECT id,execution_id,relative_path,display_name,mime_type,size_bytes,sha256,created_at FROM background_artifacts WHERE execution_id=? ORDER BY relative_path", (execution_id,)).fetchall()
        return tuple(BackgroundArtifact(row["id"], row["execution_id"], row["relative_path"], row["display_name"], row["mime_type"], row["size_bytes"], row["sha256"], self._date(row["created_at"])) for row in rows)

    @classmethod
    def _decode_execution(cls, row: sqlite3.Row) -> BackgroundExecution:
        result = cls._unwrap(row["result_json"], "value") if row["result_json"] else None
        if result is not None:
            if not isinstance(result, dict):
                raise ValueError("后台执行结果 JSON 无效")
            from .schemas import ResultEnvelopeInput

            validated = ResultEnvelopeInput.model_validate(result, strict=True)
            result = ResultEnvelope(ResultCompletion(validated.completion), validated.answer, tuple(validated.completed_items), tuple(validated.remaining_items), tuple(validated.conclusions), tuple(validated.artifact_ids), validated.made_progress)
        snapshot = BackgroundJobSnapshot.from_dict(json.loads(row["job_snapshot_json"])) if row["job_snapshot_json"] else None
        if snapshot is not None:
            validate_schedule(schedule_to_dict(snapshot.job.schedule))
            if (snapshot.job.id, snapshot.job.version, snapshot.job.context_epoch) != (row["job_id"], row["job_version"], row["context_epoch"]):
                raise ValueError("后台执行冻结任务快照与版本绑定不一致")
        if (row["request_json"] is None) != (row["request_hash"] is None):
            raise ValueError("后台执行请求正文与 hash 必须同时存在")
        if row["request_json"] is not None:
            request = run_request_from_dict(json.loads(row["request_json"]))
            if (
                hashlib.sha256(row["request_json"].encode("utf-8")).hexdigest() != row["request_hash"]
                or request.run_id != row["run_id"]
                or request.scope != RunScope(RunScopeKind.BACKGROUND, row["job_id"], row["id"])
                or request.origin.kind is not RunOriginKind.SCHEDULED
                or request.origin.reference_id != row["id"]
            ):
                raise ValueError("后台执行冻结请求身份或 hash 无效")
        state = ExecutionState(row["state"])
        if state is ExecutionState.DISPATCHED and (snapshot is None or row["request_json"] is None or row["started_at"] is None):
            raise ValueError("已派发后台执行缺少冻结提交事实")
        if state is ExecutionState.PREPARING and (snapshot is None or row["started_at"] is not None or row["settled_at"] is not None):
            raise ValueError("准备中后台执行的冻结边界无效")
        if state is ExecutionState.PREPARING and row["timeout_at"] is not None:
            raise ValueError("准备中后台执行不能包含运行超时")
        if state is ExecutionState.QUEUED and (snapshot is not None or row["request_json"] is not None or row["started_at"] is not None or row["timeout_at"] is not None):
            raise ValueError("排队后台执行不能包含准备或派发事实")
        if state is ExecutionState.SETTLED and (row["settled_at"] is None or row["outcome"] is None):
            raise ValueError("已结算后台执行缺少终态事实")
        if state is not ExecutionState.SETTLED and (row["settled_at"] is not None or row["outcome"] is not None):
            raise ValueError("未结算后台执行不能包含终态事实")
        if state is not ExecutionState.SETTLED and result is not None:
            raise ValueError("未结算后台执行不能包含结果正文")
        return BackgroundExecution(
            row["id"], row["job_id"], row["job_version"], row["context_epoch"],
            cls._date(row["created_at"]), cls._date(row["updated_at"]), TriggerKind(row["trigger_kind"]),
            cls._date(row["scheduled_first_at"]), cls._date(row["scheduled_last_at"]), state, row["run_id"],
            row["request_json"], row["request_hash"], snapshot, row["previous_execution_id"],
            cls._date(row["effective_deadline"]), cls._date(row["timeout_at"]),
            cls._date(row["started_at"]), cls._date(row["settled_at"]), ExecutionOutcome(row["outcome"]) if row["outcome"] else None,
            StopReason(row["stop_reason"]) if row["stop_reason"] else None, result,
            row["error_code"], row["error_message"], cls._date(row["cancel_requested_at"]),
            cls._date(row["approval_wait_started_at"]), row["auto_resume_version"],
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
