"""撤权只改变当前投影，不能改写原检查、操作回执或用户进展。"""

import json
import sqlite3
from unittest.mock import Mock

from dotclaw.assistant.followup_prompt import parse_followup_decision
from dotclaw.assistant.models import FollowupCheckData, FollowupDetailData
from dotclaw.assistant.schemas import FollowupGetInput, FollowupStopToolInput, FollowupWebOperation
from dotclaw.assistant.service import ASSISTANT_AGENT_ID, AssistantService
from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository
from dotclaw.personal_tasks.followup_models import FollowupCheck, FollowupCheckContextV3, FollowupCheckState, JSONValue
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.runtime.application.ports import RunRepository
from tests.assistant.test_service import RunRepository as UserRuns, add_user_run, make_context
from .test_runtime_review import DUE, ZONE, _report, _seed


def _assistant(path, store, actors):
    service = AssistantService(path, timezone=ZONE, repository=SqliteAssistantRepository(path), clock=lambda: DUE)
    runs = UserRuns()
    add_user_run(runs)
    service.bind_run_repository(Mock(spec_set=RunRepository, find_run=runs.find_run, load_messages=runs.load_messages))
    service.bind_review_store(store, lambda c, actor, source: c.in_transaction and actor in actors and source == "s")
    return service


async def test_projection_rechecks_tool_replay_web_results_and_read_without_changing_receipt(tmp_path):
    path = tmp_path / "assistant.sqlite3"
    store, followups, task, _, _ = await _seed(path, task=True)
    assert task is not None
    check = await followups.prepare_check(task, DUE)
    assert isinstance(check, FollowupCheck) and isinstance(check.input, FollowupCheckContextV3)
    assert check.run_id is not None and check.task_id == task
    await followups.bind_request(check.id, check.attempt, {"run_id": check.run_id}, DUE)
    await followups.mark_run_completed(check.id, check.attempt, DUE)
    output = _report(check) | {"waiting_reason": "面试通过，等待确认"}
    applied = await followups.apply_check(check.id, parse_followup_decision(json.dumps(output), check.input), DUE)
    actors = {ASSISTANT_AGENT_ID}
    assistant = _assistant(path, store, actors)
    context = make_context()
    query = FollowupGetInput(task_id=task)
    before = await assistant.get_followup(query, context)
    assert isinstance(before.data, FollowupDetailData) and before.data.detail.task.id == task
    assert before.data.detail.recent_contacts[0].notification_id == applied.notification_id
    context.agent_id = "another-agent"
    assert "面试通过" not in (await assistant.get_followup(query, context)).model_dump_json()
    context.agent_id = ASSISTANT_AGENT_ID
    command = FollowupStopToolInput(task_id=task, expected_task_version=check.task_version,
        expected_followup_version=check.followup_version+1, source_quote="请记录一个事项")
    saved = await assistant.stop_followup(command, context)
    assert "面试通过" in saved.model_dump_json()
    with sqlite3.connect(path) as c:
        raw = c.execute("SELECT result_json FROM assistant_operations WHERE operation_key='key-1'").fetchone()[0]
    # 即使主事件仍可读，生成其摘要的同一次感知判断可能还看过已撤权的其他来源。
    with sqlite3.connect(path) as c:
        frozen = json.dumps({"sources": {"s1": {"id": "s", "visible": True}, "s2": {"id": "other", "visible": True}}})
        c.execute("""INSERT INTO followup_checks(id,state,attempt,input_json,attempts_json,created_at,updated_at,
            strategy,trigger_kind,trigger_key,event_id) VALUES('prior','applied',1,?,'[]',?,?,
            'awareness','event','prior','event-id')""", (frozen, DUE.isoformat(), DUE.isoformat()))
        c.execute("INSERT INTO check_attentions VALUES('prior',?,1,2)", (f"task:{task}",))
    assert "面试通过" not in (await assistant.stop_followup(command, context)).model_dump_json()
    actors.clear()
    replay = await assistant.stop_followup(command, context)
    assert isinstance(replay.data, FollowupDetailData) and replay.data.detail.task.id == task
    assert replay.outcome == "succeeded" and replay.data.detail.recent_contacts == ()
    assert "面试通过" not in replay.model_dump_json()
    assert "面试通过" not in (await assistant.get_run_results("personal", "run-1")).model_dump_json()
    assert "面试通过" not in (await assistant.get_followup(query, context)).model_dump_json()
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT result_json FROM assistant_operations WHERE operation_key='key-1'").fetchone()[0] == raw
        assert c.execute("SELECT count(*) FROM task_progress").fetchone()[0] == 0
        assert c.execute("SELECT body FROM notifications WHERE id=?", (applied.notification_id,)).fetchone()[0] == output["message"]
    actors.add(ASSISTANT_AGENT_ID)
    assistant.bind_review_store(store, lambda c, actor, source: actor in actors and source in {"s", "other"})
    assert await assistant.stop_followup(command, context) == saved


async def test_retry_never_exposes_frozen_request_or_legacy_cached_payload(tmp_path):
    path = tmp_path / "assistant.sqlite3"
    store, followups, task, _, _ = await _seed(path, task=True)
    assert task is not None
    check = await followups.prepare_check(task, DUE)
    assert isinstance(check, FollowupCheck) and isinstance(check.input, FollowupCheckContextV3)
    assert check.run_id is not None and check.task_id == task
    await followups.fail_check(check.id, "runtime_error", "面试通过", DUE)
    actors = {ASSISTANT_AGENT_ID}
    assistant = _assistant(path, store, actors)
    payload: dict[str, JSONValue] = {
        "task_id": task, "expected_task_version": check.task_version, "expected_followup_version": check.followup_version,
    }
    first = await assistant.execute_web_followup(FollowupWebOperation.RETRY, "retry", payload)
    assert first.outcome == "succeeded" and isinstance(first.data, FollowupCheckData)
    receipt = first.data.check
    assert receipt.state == FollowupCheckState.PENDING and receipt.id != check.id
    assert receipt.input is receipt.request is receipt.decision is None
    assert "面试通过" not in first.model_dump_json()
    internal = await followups.load_check(receipt.id)
    assert isinstance(internal.input, FollowupCheckContextV3) and internal.run_id == receipt.run_id
    assert internal.input.schema_version == 3 and internal.input.external_facts[0].summary == "面试通过"
    await followups.bind_request(internal.id, internal.attempt, {"run_id": internal.run_id, "raw": "面试通过"}, DUE)
    # 模拟升级前的原始重试回执，原记录和运行恢复请求均应保留。
    with sqlite3.connect(path) as c:
        raw = json.loads(first.model_dump_json())
        raw["data"]["check"]["request"] = {"raw": "面试通过"}
        raw["data"]["check"]["error_message"] = "面试通过"
        original = json.dumps(raw)
        c.execute("UPDATE assistant_operations SET result_json=? WHERE operation_key='web-followup:retry'", (original,))
    actors.clear()
    assert await assistant.execute_web_followup(FollowupWebOperation.RETRY, "retry", payload) == first
    restored = await followups.load_check(receipt.id)
    assert restored.request is not None and restored.request["raw"] == "面试通过"
    error = (await SqliteFollowupRepository(path).get(task)).recent_error
    assert error is not None and error[1] != "面试通过"
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT result_json FROM assistant_operations WHERE operation_key='web-followup:retry'").fetchone()[0] == original
        assert c.execute("SELECT count(*) FROM followup_checks WHERE strategy='task'").fetchone()[0] == 2
