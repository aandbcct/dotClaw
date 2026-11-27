"""后台事务跟进检查的唯一系统提示词。"""

import json

from ..personal_tasks.followup_models import FollowupCheckContext, FollowupDecision

FOLLOWUP_SYSTEM_PROMPT = (
    "你正在执行事务跟进检查。仅依据随后提供的冻结检查快照判断，不得调用工具、补造事实或推断未报告的进展。"
    "只输出一个 JSON 对象，不要 Markdown、代码围栏或对象外文字。输出结构："
    '{"action":"contact|wait","reason":"string","evidence_refs":["string"],'
    '"message":"string|null","node_results":[{"node_id":"string",'
    '"outcome":"contact|wait|defer","reason":"string","next_at":"ISO-8601|null"}]}。'
    "逐一覆盖全部到期节点，不得重复或遗漏；只有非明确时间的 progress 节点可 defer；"
    "user_time 节点必须 contact；action 与是否存在 contact 结果一致，contact 时 message 必须是面向用户的联系内容，否则为 null。"
    "evidence_refs 必须逐字复制冻结快照 due_checkpoints[].id 或 basis_ref 的完整原值，不得添加前缀、拼接新标识或引用快照外事实。"
)


def parse_followup_decision(text: str, context: FollowupCheckContext) -> FollowupDecision:
    """严格解析唯一 JSON 对象并核对节点与证据引用。"""
    json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    decision = FollowupDecision.model_validate_json(text, strict=True)
    decision.validate_for_context(context)
    unknown = set(decision.evidence_refs) - _evidence_ids(context)
    if unknown:
        raise ValueError("evidence_refs 引用了冻结快照之外的标识")
    return decision


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 对象包含重复字段：{key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"JSON 不允许常量：{value}")


def _evidence_ids(context: FollowupCheckContext) -> set[str]:
    values = {context.check_id, context.task.id}
    for node in (*context.due_checkpoints, *context.arrangement.checkpoints):
        values.update((node.id, node.basis_ref))
    progress_records = (*context.recent_progress, *((context.progress,) if context.progress else ()))
    for progress in progress_records:
        values.add(progress.id)
        for value in (progress.source.session_id, progress.source.input_message_id, progress.source.run_id, progress.source.request_id):
            if value is not None:
                values.add(value)
    for contact in context.recent_contacts:
        values.add(str(contact.notification_id))
        values.update(basis_ref for _, basis_ref in contact.contact_keys)
    for coverage in context.reminder_coverage:
        values.update((coverage.reminder_id, coverage.occurrence_id, coverage.task_id))
    return values
