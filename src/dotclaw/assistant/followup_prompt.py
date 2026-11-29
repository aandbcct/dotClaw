"""按冻结检查快照版本解析事务跟进决定。"""

import json

from ..personal_tasks.followup_models import (
    FollowupCheckContext,
    FollowupDecisionV1,
    FollowupDecisionV2,
)
from ..personal_tasks.followup_rules import followup_evidence_ids

FOLLOWUP_SYSTEM_PROMPT_V1 = (
    "你正在执行事务跟进检查。仅依据随后提供的冻结检查快照判断，不得调用工具、补造事实或推断未报告的进展。"
    "只输出一个 JSON 对象，不要 Markdown、代码围栏或对象外文字。输出结构："
    '{"action":"contact|wait","reason":"string","evidence_refs":["string"],'
    '"message":"string|null","node_results":[{"node_id":"string",'
    '"outcome":"contact|wait|defer","reason":"string","next_at":"ISO-8601|null"}]}。'
    "逐一覆盖全部到期节点，不得重复或遗漏；只有非明确时间的 progress 节点可 defer；"
    "user_time 节点必须 contact；action 与是否存在 contact 结果一致，contact 时 message 必须是联系内容，否则为 null。"
)
FOLLOWUP_SYSTEM_PROMPT_V2 = (
    "你正在执行事务跟进检查。只依据冻结快照判断，不得调用工具、补造事实或推断未报告的进展。"
    "只输出一个 JSON 对象，不要 Markdown 或对象外文字。结构："
    '{"action":"contact|wait","reason":"string","evidence_refs":["string"],'
    '"message":"string|null","node_results":[{"node_id":"string",'
    '"outcome":"contact|wait","reason":"string"}],'
    '"next_plan":null|{"at":"带偏移的未来 ISO 时间","purpose":"最多200字","basis_ref":"快照依据"},'
    '"waiting_reason":"非空，最多500字"}。'
    "逐一覆盖全部到期节点，不得重复或遗漏；user_time 必须 contact；v2 不支持 defer。"
    "action 与联系结果一致；contact 时提供 message，否则 message 为 null。"
)
FOLLOWUP_SYSTEM_PROMPT = FOLLOWUP_SYSTEM_PROMPT_V1


def followup_system_prompt(schema_version: int) -> str:
    """返回冻结快照对应的提示词契约。"""
    if schema_version == 1:
        return FOLLOWUP_SYSTEM_PROMPT_V1
    if schema_version == 2:
        return FOLLOWUP_SYSTEM_PROMPT_V2
    raise ValueError(f"不支持的跟进快照版本：{schema_version}")


def parse_followup_decision(text: str, context: FollowupCheckContext) -> FollowupDecisionV1 | FollowupDecisionV2:
    """严格按冻结快照版本解析决定并校验依据。"""
    json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if context.schema_version == 1:
        decision = FollowupDecisionV1.model_validate_json(text, strict=True)
    elif context.schema_version == 2:
        decision = FollowupDecisionV2.model_validate_json(text, strict=True)
        decision.validate_for_context(context)
    else:
        raise ValueError(f"不支持的跟进快照版本：{context.schema_version}")
    unknown = set(decision.evidence_refs) - followup_evidence_ids(context)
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
