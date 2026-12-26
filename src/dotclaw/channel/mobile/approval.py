"""移动审批只允许仍挂起、可逐项核对且属于当前助理运行的批量事务调用。"""

from __future__ import annotations

from pydantic import Field, ValidationError

from ...assistant.models import AssistantReminderRef, ReminderStatusAction, ReminderUpdateAction
from ...assistant.schemas import BatchApplyInput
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


async def card(host: ApplicationHost, observation: RunObservation) -> dict:
    """显示与提交前走同一核验流程，用户提供的数据只能作为比对条件。"""
    run = observation.run
    activity = _observation_activity(observation)
    if not activity.approval_id or not activity.approval_call_id:
        raise MobileError(409, "approval_changed", "当前运行没有待处理审批")
    call = await host.session_interaction.pending_approval_call(run, activity.approval_id)
    if not call or call.call_id != activity.approval_call_id or call.name != "builtin.assistant.batch.apply":
        raise MobileError(403, "desktop_required", "请在电脑查看并处理")
    try:
        args = BatchApplyInput.model_validate(call.arguments, strict=True)
    except ValidationError as exc:
        raise MobileError(409, "approval_changed", "原调用缺少有效提案") from exc
    proposal = await host.assistant_service.get_proposal(
        "personal", args.request_id, args.expected_version, args.proposal_hash, pending_run_id=run.run_id)
    for item in proposal.items:
        target = item.target
        if isinstance(target, AssistantReminderRef):
            view, reminders = await host.personal_task_service.get_detail(target.task_id)
            # 提醒和它所属的事务可独立变更。读卡与提交都要满足原命令的双版本条件。
            matches = (isinstance(item.command, (ReminderUpdateAction, ReminderStatusAction))
                       and view.task.version == item.command.expected_task_version
                       and any(reminder.id == target.id and reminder.version == target.version
                               for reminder in reminders))
        else:
            view = await host.personal_task_service.get(target.id)
            matches = view.task.version == target.version
        if not matches:
            raise MobileError(409, "approval_changed", "事项已变化，请在电脑核对提案")
    return {"approval_id": activity.approval_id, "call_id": call.call_id, "request_id": proposal.request_id,
            "expected_version": proposal.version, "proposal_hash": proposal.hash,
            "items": [item.model_dump(mode="json", exclude_unset=True) for item in proposal.items]}
