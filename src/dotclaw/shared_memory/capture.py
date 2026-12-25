"""从已有运行记录重建原请求，不保存第二份正文。"""

import json

from dotclaw.runtime.domain.facts import AgentRun, RunMessage, RunMessageKind
from dotclaw.runtime.domain.tool_recovery import ToolCallLedger, ToolCallState
from dotclaw.tools.shared_memory import Change

from .port import HubError, Message, Reference, Session, WriteRequest
from .use import MemoryInputError, MemoryUse, _input, _items, _results, displayed


def pending_writes(
    run: AgentRun, messages: tuple[RunMessage, ...], ledger: ToolCallLedger | None,
) -> list[dict]:
    """只接手工具已返回的待确认操作，不接管 Runtime 的执行或审批恢复。"""
    if not ledger or ledger.pending_projection or ledger.run_id != run.run_id or ledger.scope != run.scope:
        return []
    latest = {r["request_id"]: r for r in _results(messages) if "request_id" in r}
    pending = []
    for record in ledger.calls:
        if record.call.name != "builtin.memory.change" or record.state != ToolCallState.SUCCEEDED:
            continue
        original = json.loads(record.result.output)
        value = latest.get(original["request_id"], original)
        if value["status"] == "done" or (value["status"] == "failed" and not value["retryable"]):
            continue
        pending.append({
            "request_id": original["request_id"], "call_id": record.call.call_id,
            "mode": record.call.arguments["mode"], "ref": original["ref"],
            "status": value["status"], "sent": True, "retryable": value.get("retryable", False),
        })
    return pending


def rebuild_write(
    use: MemoryUse, run: AgentRun, messages: tuple[RunMessage, ...],
    ledger: ToolCallLedger | None, pending: dict, *, require_approval: bool = False,
) -> WriteRequest:
    """只重放调用当时已见的材料，同轮后续工具不能改写原请求。"""
    if ledger:
        for record in ledger.calls:
            if record.call.call_id != pending["call_id"]:
                continue
            if record.call.name != "builtin.memory.change" or record.state != ToolCallState.SUCCEEDED:
                break
            if require_approval and record.approval_decision is not True:
                raise HubError("approval_required")
            for index, message in enumerate(messages):
                if message.message_id == record.result.message_id:
                    args = Change.model_validate(record.call.arguments)
                    request = use.build_write(run, messages[:index], args, record.idempotency_key)
                    if request.request_id != pending["request_id"]:
                        raise MemoryInputError("原请求号不匹配")
                    return request
    raise MemoryInputError("原操作记录不可用，停止补交")


def denied_spans(use: MemoryUse, run: AgentRun, messages: tuple[RunMessage, ...], ledger: ToolCallLedger):
    """只依照本人已经作出的拒批决议，定位整条维护指令。"""
    text = _input(run, messages)
    secrets = use.source_secrets(run, text)
    return sorted({
        use._locate(text, Change.model_validate(record.call.arguments).instruction, secrets=secrets)
        for record in ledger.calls
        if record.call.name == "builtin.memory.change" and record.approval_decision is False
    })


def auto_request_id(run: AgentRun) -> str:
    """登记与重放都沿用运行冻结的安装号和原始消息号。"""
    return f"{run.memory['target']['client_id']}:{run.run_id}:auto:{run.input_message_id}:{run.final_message_id}"


def build_auto(
    use: MemoryUse, run: AgentRun, messages: tuple[RunMessage, ...], *, finished_at: int,
    visible: tuple[RunMessage, ...] | None = None, denied_spans: list | None = None,
    answer_redactions: list | None = None,
) -> WriteRequest:
    """对已投影的本人轮次，只交真实输入及最终展示，忽略工具消息与草稿。"""
    user = use.user_message(run, messages)
    if denied_spans:
        user.denied_spans = [(start, end) for start, end in denied_spans]
    final = next((m for m in messages if m.message_id == run.final_message_id
                  and m.kind == RunMessageKind.FINAL_RESPONSE), None)
    if not final:
        raise MemoryInputError("未找到投影对应的最终答复")
    # 启动恢复可能早于答复登记，答复复述的原输入凭据也须继续遮蔽。
    secrets = use.source_secrets(run, _input(run, messages))
    if answer_redactions is not None:
        secrets = sorted({*secrets, *(final.content[a:b] for a, b in answer_redactions)}, key=lambda s: (-len(s), s))
    answer = use.original_content(final.content, secrets)
    refs = {item["memory_id"]: Reference(memory_id=item["memory_id"], span=item["span"])
            for item in displayed(messages if visible is None else visible, answer)}
    # 无法定位的改述只保留限制依赖，不当成对本人展示的维护目标。
    restricted = {item["memory_id"] for item in run.memory.get("previous", ())
                  if item["use"] != "normal" or item["state"] == "historical"}
    for result in _results(messages):
        restricted.update(item["memory_id"] for item in _items(result)
                          if item["use"] != "normal" or item["state"] == "historical")
        if result.get("mode") in ("quiet", "archive", "outdated"):
            restricted.update(change["memory_id"] for change in result.get("changes", ()))
    for version in sorted(restricted):
        refs.setdefault(version, Reference(memory_id=version))
    assistant = Message(
        message=f"{run.run_id}:{final.message_id}", role="assistant", actor=run.agent_id,
        at=finished_at, content=answer, references=list(refs.values()) or None,
    )
    client = use.config.client_id
    return WriteRequest(
        request_id=auto_request_id(run),
        mode="auto", source=Session(client=client, session=run.memory["session"]),
        messages=[user, assistant], wait=False,
    )
