"""移动审批只允许仍挂起、可逐项核对且属于当前助理运行的批量事务调用。"""

from __future__ import annotations

from pydantic import Field, ValidationError

from ...assistant.schemas import BatchApplyInput
from ...assistant.sqlite_repository import AssistantRequestConflict
from ...bootstrap.application_host import ApplicationHost
from ...runtime.application.run_watch_service import RunObservation
from ..web.activity import _observation_activity
from .boundary import MobileInput
from .devices import MobileError


class Decision(MobileInput):
    approval_id: str = Field(min_length=1, max_length=200)
    call_id: str = Field(min_length=1, max_length=200)
    request_id: str = Field(min_length=1, max_length=200)
    expected_version: int = Field(ge=1)
    proposal_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    approved: bool


async def pending_batch(host: ApplicationHost, observation: RunObservation,
                        approval_id: str, call_id: str | None) -> BatchApplyInput | None:
    """日历可在上一轮展示、本轮申请执行。仅凭工具名不能把它当作本轮提案。"""
    call = await host.session_interaction.pending_approval_call(observation.run, approval_id)
    if not call or call.call_id != call_id or call.name != "builtin.assistant.batch.apply":
        return None
    try:
        args = BatchApplyInput.model_validate(call.arguments, strict=True)
    except ValidationError:
        return None
    if await host.assistant_service.is_current_batch_proposal(observation.run.run_id, args.request_id):
        return args
    return None


async def card(host: ApplicationHost, observation: RunObservation) -> dict:
    """显示与提交前走同一核验流程，用户提供的数据只能作为比对条件。"""
    run = observation.run
    activity = _observation_activity(observation)
    if not activity.approval_id or not activity.approval_call_id:
        raise MobileError(409, "approval_changed", "当前运行没有待处理审批")
    args = await pending_batch(host, observation, activity.approval_id, activity.approval_call_id)
    if args is None:
        raise MobileError(403, "desktop_required", "请在电脑查看并处理")
    try:
        proposal = await host.assistant_service.get_proposal(
            "personal", args.request_id, args.expected_version, args.proposal_hash, pending_run_id=run.run_id)
    except AssistantRequestConflict as exc:
        raise MobileError(409, "approval_changed", "事项已变化，请在电脑核对提案") from exc
    return {"approval_id": activity.approval_id, "call_id": activity.approval_call_id, "request_id": proposal.request_id,
            "expected_version": proposal.version, "proposal_hash": proposal.hash,
            "items": [item.model_dump(mode="json", exclude_unset=True) for item in proposal.items]}
