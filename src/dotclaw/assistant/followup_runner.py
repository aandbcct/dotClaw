"""将冻结事务检查提交到现有 Runtime。"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Callable
from zoneinfo import ZoneInfo

from ..personal_tasks.followup_models import FollowupCheckContext, FollowupCheckState, FollowupSkip
from ..personal_tasks.followup_rules import followup_evidence_ids
from ..personal_tasks.followup_service import FollowupService
from ..runtime.application.dto import ConversationMessage, ConversationSnapshot, RunRequest, run_request_from_dict
from ..runtime.application.session_run_coordinator import SessionRunCoordinator
from ..runtime.domain.facts import MessageRole, RunOrigin, RunOriginKind
from ..runtime.domain.state import Ended, RunOutcome
from ..session.session import SessionManager
from .followup_ports import FollowupRunResult, FollowupRunStatus
from .service import ASSISTANT_AGENT_ID, ASSISTANT_SESSION_ID


class RuntimeFollowupRunner:
    """复用助理 Session 与 Runtime 协调器执行受限检查。"""

    def __init__(
        self,
        runtime: SessionRunCoordinator,
        sessions: SessionManager,
        service: FollowupService,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._runtime = runtime
        self._sessions = sessions
        self._service = service
        self._clock = clock or (lambda: datetime.now(UTC))

    async def run(self, check: FollowupCheckContext, run_id: str) -> FollowupRunResult:
        stored = await self._service.load_check(check.check_id)
        if stored.input != check or stored.run_id != run_id:
            raise ValueError("跟进检查快照与运行标识不匹配")
        if stored.state not in (FollowupCheckState.PENDING, FollowupCheckState.RUNNING):
            raise ValueError("跟进检查当前状态不允许提交运行")
        session = await self._sessions.load(ASSISTANT_SESSION_ID)
        if session is None:
            return self._busy(check.check_id)
        if session.id != ASSISTANT_SESSION_ID or session.agent_id != ASSISTANT_AGENT_ID:
            raise ValueError("固定助理 Session 身份不匹配")
        frozen = None if stored.request is None else run_request_from_dict(stored.request)
        if frozen is not None:
            self._validate_frozen_request(frozen, check, run_id)
            existing_session_id = await self._runtime.get_run_session_id(run_id)
            if existing_session_id is not None:
                runtime_run = await self._runtime.get_run(run_id)
                self._validate_runtime_run(runtime_run, stored, run_id)
                persisted = await self._runtime.get_run_result(run_id)
                if persisted is not None and persisted.state.is_ended():
                    result = persisted
                else:
                    if runtime_run.success_commit_intent is not None:
                        result = await self._runtime.try_recover_success_background(run_id)
                    else:
                        result = await self._runtime.try_abandon_background(run_id)
                    if result is None:
                        return self._busy(check.check_id)
            else:
                async def frozen_request_factory() -> RunRequest | None:
                    validated = await self._service.validate_check(
                        check.check_id,
                        _attempt_from_run_id(run_id),
                        self._clock().astimezone(UTC),
                    )
                    if isinstance(validated, FollowupSkip):
                        return None
                    if validated.input != check or validated.run_id != run_id:
                        raise ValueError("提交前的有效业务快照与冻结请求不一致")
                    return frozen

                result = await self._runtime.try_submit_background(
                    ASSISTANT_SESSION_ID,
                    frozen_request_factory,
                )
        else:
            if not session.model:
                return self._busy(check.check_id)
            result = await self._runtime.try_submit_background(
                ASSISTANT_SESSION_ID,
                lambda: self._prepare_and_bind(check, run_id),
            )
        if result is None:
            return self._busy(check.check_id)
        current = await self._service.load_check(check.check_id)
        runtime_run = await self._runtime.get_run(run_id)
        self._validate_runtime_run(runtime_run, current, run_id)
        if result.run_id != run_id:
            raise ValueError("Runtime 返回的 run_id 与跟进检查不一致")
        return self._result(check.check_id, run_id, result)

    async def inspect(self, run_id: str) -> FollowupRunResult | None:
        check_id, attempt = _check_attempt_from_run_id(run_id)
        check = await self._service.load_check(check_id)
        if check.run_id != run_id and not any(item.run_id == run_id and item.attempt == attempt for item in check.attempts):
            raise ValueError("Runtime run_id 不属于该跟进检查")
        runtime_run = await self._runtime.get_run(run_id)
        result = await self._runtime.get_run_result(run_id)
        if runtime_run is None:
            if result is not None:
                raise ValueError("Runtime 结果缺少对应持久化运行")
            return None
        self._validate_runtime_run(runtime_run, check, run_id)
        if result is None:
            return None
        if result.run_id != run_id:
            raise ValueError("Runtime 结果 run_id 不匹配")
        return self._result(check_id, run_id, result)

    async def abandon_interrupted(self, run_id: str) -> None:
        check_id, attempt = _check_attempt_from_run_id(run_id)
        check = await self._service.load_check(check_id)
        if check.run_id != run_id and not any(item.run_id == run_id and item.attempt == attempt for item in check.attempts):
            raise ValueError("Runtime run_id 不属于该跟进检查")
        self._validate_runtime_run(await self._runtime.get_run(run_id), check, run_id)
        await self._runtime.try_abandon_background(run_id)

    async def _prepare_and_bind(self, check: FollowupCheckContext, run_id: str) -> RunRequest | None:
        session = await self._sessions.load(ASSISTANT_SESSION_ID)
        if session is None:
            return None
        if session.id != ASSISTANT_SESSION_ID or session.agent_id != ASSISTANT_AGENT_ID:
            raise ValueError("固定助理 Session 身份不匹配")
        if not session.model:
            return None
        request = RunRequest(
            session_id=ASSISTANT_SESSION_ID,
            lease_id=f"followup-lease:{check.check_id}:{_attempt_from_run_id(run_id)}",
            agent_id=ASSISTANT_AGENT_ID,
            user_message=ConversationMessage(
                message_id=f"followup-input:{check.check_id}:{_attempt_from_run_id(run_id)}",
                role=MessageRole.SYSTEM,
                content=_snapshot_json(check),
                created_at=check.now.isoformat(),
            ),
            conversation=ConversationSnapshot(
                session_id=ASSISTANT_SESSION_ID,
                messages=(),
                version=session.conversation_version,
                compressed_history=None,
            ),
            run_id=run_id,
            model_id=session.model,
            origin=RunOrigin(RunOriginKind.ASSISTANT_FOLLOWUP, check.check_id),
        )
        validated = await self._service.validate_check(check.check_id, _attempt_from_run_id(run_id), self._clock().astimezone(UTC))
        if isinstance(validated, FollowupSkip):
            return None
        if validated.input != check or validated.run_id != run_id:
            raise ValueError("绑定前的有效业务快照与已冻结检查不一致")
        bound = await self._service.bind_request(
            check.check_id,
            _attempt_from_run_id(run_id),
            request.to_dict(),
            self._clock().astimezone(UTC),
        )
        if isinstance(bound, FollowupSkip):
            return None
        return request

    @staticmethod
    def _validate_frozen_request(request: RunRequest, check: FollowupCheckContext, run_id: str) -> None:
        frozen_snapshot = json.loads(request.user_message.content)
        legacy_shape = check.schema_version == 1 and "schema_version" not in frozen_snapshot
        has_allowed_evidence_refs = check.schema_version == 2 and "allowed_evidence_refs" in frozen_snapshot
        has_local_time_context = check.schema_version == 2 and "now_local" in frozen_snapshot
        if (
            request.run_id != run_id
            or request.session_id != ASSISTANT_SESSION_ID
            or request.agent_id != ASSISTANT_AGENT_ID
            or request.origin != RunOrigin(RunOriginKind.ASSISTANT_FOLLOWUP, check.check_id)
            or request.parent_run_id is not None
            or request.root_run_id is not None
            or request.delegation_task_id is not None
            or request.conversation.session_id != ASSISTANT_SESSION_ID
            or request.conversation.messages
            or request.conversation.compressed_history is not None
            or request.user_message.role is not MessageRole.SYSTEM
            or request.user_message.message_id != f"followup-input:{check.check_id}:{_attempt_from_run_id(run_id)}"
            or request.lease_id != f"followup-lease:{check.check_id}:{_attempt_from_run_id(run_id)}"
            or request.user_message.created_at != check.now.isoformat()
            or request.user_message.content != _snapshot_json(
                check,
                legacy_shape=legacy_shape,
                include_allowed_refs=has_allowed_evidence_refs,
                include_local_time_context=has_local_time_context,
            )
            or not request.model_id
        ):
            raise ValueError("持久化冻结请求与跟进检查不匹配")

    @staticmethod
    def _busy(check_id: str) -> FollowupRunResult:
        return FollowupRunResult(FollowupRunStatus.BUSY, check_id, ASSISTANT_SESSION_ID, ASSISTANT_AGENT_ID)

    @staticmethod
    def _result(check_id, run_id, result) -> FollowupRunResult:
        if isinstance(result.state.mode, Ended):
            outcome = result.state.mode.outcome
            if outcome is RunOutcome.COMPLETED:
                if result.final_message is None:
                    return FollowupRunResult(FollowupRunStatus.FAILED, check_id, ASSISTANT_SESSION_ID, ASSISTANT_AGENT_ID, run_id, error_code="missing_final_message", error_message="Runtime 成功终态缺少最终消息")
                return FollowupRunResult(FollowupRunStatus.COMPLETED, check_id, ASSISTANT_SESSION_ID, ASSISTANT_AGENT_ID, run_id, result.final_message.content)
            if outcome is RunOutcome.CANCELLED:
                return FollowupRunResult(FollowupRunStatus.CANCELLED, check_id, ASSISTANT_SESSION_ID, ASSISTANT_AGENT_ID, run_id, error_code="runtime_cancelled", error_message="后台 Runtime 检查已取消")
            return FollowupRunResult(FollowupRunStatus.FAILED, check_id, ASSISTANT_SESSION_ID, ASSISTANT_AGENT_ID, run_id, error_code=result.error.code.value if result.error else outcome.value, error_message=result.error.message if result.error else "Runtime 检查未成功")
        return FollowupRunResult(FollowupRunStatus.RECOVERABLE, check_id, ASSISTANT_SESSION_ID, ASSISTANT_AGENT_ID, run_id, error_code=result.error.code.value if result.error else None, error_message=result.error.message if result.error else None)

    @staticmethod
    def _validate_runtime_run(run, check, run_id: str) -> None:
        check_id, attempt = _check_attempt_from_run_id(run_id)
        expected_run_id = f"followup-{check_id}-{attempt}"
        if (
            run is None
            or run.run_id != expected_run_id
            or run.run_id != run_id
            or run.session_id != ASSISTANT_SESSION_ID
            or run.agent_id != ASSISTANT_AGENT_ID
            or run.origin != RunOrigin(RunOriginKind.ASSISTANT_FOLLOWUP, check_id)
        ):
            raise ValueError("Runtime 持久化运行不属于当前事务跟进检查")
        if check.id != check_id:
            raise ValueError("持久化跟进检查 ID 与 Runtime 来源不匹配")
        if check.attempt == attempt and check.request is not None:
            frozen = run_request_from_dict(check.request)
            RuntimeFollowupRunner._validate_frozen_request(frozen, check.input, run_id)
            if run.policy.model_id != frozen.model_id:
                raise ValueError("Runtime 模型与跟进冻结请求不匹配")


def _attempt_from_run_id(run_id: str) -> int:
    return _check_attempt_from_run_id(run_id)[1]


def _check_attempt_from_run_id(run_id: str) -> tuple[str, int]:
    prefix = "followup-"
    if not run_id.startswith(prefix):
        raise ValueError("Runtime run_id 不符合跟进检查格式")
    check_id, separator, attempt_text = run_id[len(prefix):].rpartition("-")
    if not separator or not check_id:
        raise ValueError("Runtime run_id 不符合跟进检查格式")
    return check_id, int(attempt_text)


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    raise TypeError(f"检查快照包含不支持的 JSON 类型：{type(value).__name__}")


def _snapshot_json(
    check: FollowupCheckContext,
    *,
    legacy_shape: bool | None = None,
    include_allowed_refs: bool | None = None,
    include_local_time_context: bool | None = None,
) -> str:
    snapshot = asdict(check)
    if legacy_shape is None:
        legacy_shape = check.schema_version == 1
    if legacy_shape:
        snapshot.pop("schema_version")
        snapshot.pop("contact_allowed_at")
        for key in ("mode", "discovery_basis", "next_action_reason", "review_basis", "review_count"):
            snapshot["arrangement"].pop(key)
    if include_allowed_refs is None:
        include_allowed_refs = check.schema_version == 2
    if include_allowed_refs:
        snapshot["allowed_evidence_refs"] = sorted(followup_evidence_ids(check))
    if include_local_time_context is None:
        include_local_time_context = check.schema_version == 2
    if include_local_time_context:
        timezone = ZoneInfo(check.timezone)
        local_now = check.now.astimezone(timezone)
        contact_allowed_at = check.contact_allowed_at
        snapshot.update({
            "now_local": local_now.isoformat(),
            "contact_allowed_local": contact_allowed_at.astimezone(timezone).isoformat(),
            "currently_allowed": contact_allowed_at <= check.now,
            "earliest_next_plan_at": (check.now.astimezone(UTC) + timedelta(seconds=60)).astimezone(timezone).isoformat(),
        })
    return json.dumps(snapshot, ensure_ascii=False, default=_json_default, separators=(",", ":"))
