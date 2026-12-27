import json
import sqlite3
from datetime import date, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from dotclaw.tools.assistant_tools import register_assistant_tools
from dotclaw.tools.awareness_tools import register_awareness_tools
from dotclaw.tools.discovery import register_discovery_tools
from dotclaw.tools.registry import ToolRegistry
from dotclaw.assistant.schemas import FollowupSetToolInput, TaskCreateInput
from dotclaw.tools.schema import to_json_schema
from dotclaw.assistant.service import ASSISTANT_TOOL_OPERATIONS
from dotclaw.personal_tasks.followup_models import FollowupCheckpointInput
from dotclaw.personal_tasks.followup_repository import SqliteFollowupRepository
from dotclaw.personal_tasks.followup_service import FollowupService
from dotclaw.personal_tasks.models import TaskDeadline, TaskPlanning
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.tools.executor import ToolExecutor

from .calendar_support import chat
from .test_service import NOW, add_user_run, make_context, make_service


@pytest.mark.asyncio
async def test_registered_tool_executes_for_bound_agent_without_fixed_session(tmp_path):
    service, task_repository, _ = await make_service(tmp_path / "assistant.sqlite3")
    registry = ToolRegistry()
    register_assistant_tools(registry, service)
    assert set(registry.all_names()) == set(ASSISTANT_TOOL_OPERATIONS)
    contract = ToolExecutor(registry).describe_recovery("builtin.assistant.tasks.create", make_context())
    recovery_scope = json.loads(contract.execution_scope)
    assert recovery_scope["assistant_id"] == "personal"
    assert "assistant_session_id" not in recovery_scope


    handler = registry.get("builtin.assistant.tasks.create")
    result = await handler.execute({"title": "通过注册工具创建"}, make_context())
    assert not result.is_error
    assert json.loads(result.output)["task_refs"][0]["title"] == "通过注册工具创建"
    assert len(await task_repository.list(None)) == 1
    ordinary_context = make_context(session_id="ordinary-session", call_id="ordinary", key="ordinary-key")
    ordinary_context.agent_id = "another-bound-agent"
    accepted = await handler.execute({"title": "普通工作台创建"}, ordinary_context)
    assert not accepted.is_error
    no_session = await handler.execute({"title": "无会话创建"}, make_context(call_id="no-session", key="no-session"))
    assert not no_session.is_error
    assert len(await task_repository.list(None)) == 3
    rejected = await handler.execute({"title": "无运行来源"})
    assert rejected.is_error
    assert json.loads(rejected.output)["error"]["code"] == "configuration_error"



@pytest.mark.asyncio
async def test_business_tools_discoverable_by_user_vocabulary(tmp_path):
    service, _, _ = await make_service(tmp_path / "assistant.sqlite3")
    registry = ToolRegistry()
    register_assistant_tools(registry, service)
    register_awareness_tools(registry, SimpleNamespace(db_path=tmp_path / "assistant.sqlite3"), set())
    register_discovery_tools(registry)
    ctx = make_context()
    ctx.default_tool_names = ("builtin.assistant.tasks.query",)
    ctx.granted_tool_descriptions = {d.name: d.description for d in registry.get_definitions()}
    ctx.granted_tool_parameters = {d.name: d.parameters for d in registry.get_definitions()}
    discover = registry.get("builtin.tools.discover")
    for query, target in (
        ("待办", "assistant.tasks.create"),
        ("空闲", "assistant.calendar.freebusy"),
        ("日程", "assistant.calendar.query"),
        ("修改提醒", "assistant.reminders.update"),
        ("跟进", "assistant.followups.feedback"),
        ("计划", "assistant.plans.save"),
        ("批量", "assistant.batch.prepare"),
        ("持续读取", "awareness.sources.list"),
        ("主动汇报", "awareness.reports.search"),
    ):
        result = await discover.execute({"query": query}, ctx)
        assert not result.is_error
        names = {item["name"] for item in json.loads(result.output)["tools"]}
        assert f"builtin.{target}" in names
        assert not names.intersection(ctx.default_tool_names)
    result = await discover.execute({"query": "帮我查看任务详情和全部提醒"}, ctx)
    assert json.loads(result.output)["tools"][0]["name"] == "builtin.assistant.tasks.get"
    assert "列表不含提醒" in registry.get("builtin.assistant.tasks.query").definition().description
    feedback = registry.get("builtin.assistant.followups.feedback").definition()
    assert {"source_quote", "report", "expected_task_version", "expected_followup_version", "update_fields"} <= set(
        feedback.parameters["required"]
    )


@pytest.mark.asyncio
async def test_batch_tool_contract_applies_without_runtime_approval(tmp_path):
    """批量提案的版本校验不依赖运行时审批。"""
    service, task_repository, run_repository = await make_service(tmp_path / "assistant.sqlite3")
    first = await service.create_task(TaskCreateInput(title="待批一"), make_context(call_id="create-1", key="create-1"))
    second = await service.create_task(TaskCreateInput(title="待批二"), make_context(call_id="create-2", key="create-2"))
    first_task = first.task_refs[0]
    second_task = second.task_refs[0]
    add_user_run(run_repository, run_id="batch-run", message_id="batch-message")
    registry = ToolRegistry()
    register_assistant_tools(registry, service)
    prepare_handler = registry.get("builtin.assistant.batch.prepare")
    apply_handler = registry.get("builtin.assistant.batch.apply")
    prepare_definition = prepare_handler.definition()
    apply_definition = apply_handler.definition()

    assert not prepare_definition.needs_approval
    assert not apply_definition.needs_approval
    assert {"request_id", "expected_version", "proposal_hash"} <= set(apply_definition.parameters["required"])

    prepared = await prepare_handler.execute(
        {
            "summary": "更新两项",
            "items": [
                {"action": "update", "task_id": first_task.id, "expected_version": first_task.version,
                 "patch": {"title": "已批一"}},
                {"action": "update", "task_id": second_task.id, "expected_version": second_task.version,
                 "patch": {"title": "已批二"}},
            ],
        },
        make_context(run_id="batch-run", call_id="prepare", key="prepare", message_id="batch-message"),
    )
    assert not prepared.is_error
    prepared_request = json.loads(prepared.output)["data"]["request"]
    assert prepared_request["status"] == "awaiting_confirmation"

    apply_result = await apply_handler.execute(
        {
            "request_id": prepared_request["id"],
            "expected_version": prepared_request["version"],
            "proposal_hash": prepared_request["proposal_hash"],
        },
        make_context(run_id="batch-run", call_id="apply", key="apply", message_id="batch-message"),
    )

    assert not apply_result.is_error
    assert (await task_repository.get_detail(first_task.id))[0].title == "已批一"
    assert (await task_repository.get_detail(second_task.id))[0].title == "已批二"


@pytest.mark.asyncio
async def test_requests_save_validates_payload_and_saves_unresolved_reminder(tmp_path):
    service, task_repository, _ = await make_service(tmp_path / "assistant.sqlite3")
    registry = ToolRegistry()
    register_assistant_tools(registry, service)
    handler = registry.get("builtin.assistant.requests.save")

    payload = {
        "intent_args": {"action": "reminder", "task_id": None, "reminder_id": None, "rule": None},
        "missing_fields": ["提醒时间"],
        "candidate_task_ids": [],
        "selected_task_ids": [],
        "temporal_values": [],
        "last_error": None,
    }
    missing_values = await handler.execute(
        {
            "kind": "reminder",
            "summary": "为【B5验收】提交报名材料设置提醒，待确认提醒时间",
            "payload": {key: value for key, value in payload.items() if key != "temporal_values"},
            "source_refs": [],
        },
        make_context(call_id="missing-temporal-values", key="missing-temporal-values"),
    )
    assert missing_values.is_error
    missing_error = json.loads(missing_values.output)["error"]
    assert missing_error["code"] == "invalid_arguments"
    assert "payload.temporal_values" in missing_error["message"]

    extra_top_level_value = await handler.execute(
        {
            "kind": "reminder",
            "summary": "为【B5验收】提交报名材料设置提醒，待确认提醒时间",
            "payload": payload,
            "source_refs": [],
            "temporal_values": [],
        },
        make_context(call_id="extra-top-level-temporal-values", key="extra-top-level-temporal-values"),
    )
    assert extra_top_level_value.is_error
    assert json.loads(extra_top_level_value.output)["error"]["code"] == "invalid_arguments"

    saved = await handler.execute(
        {
            "kind": "reminder",
            "summary": "为【B5验收】提交报名材料设置提醒，待确认提醒时间",
            "payload": payload,
            "source_refs": [],
        },
        make_context(call_id="save-unresolved-reminder", key="save-unresolved-reminder"),
    )
    assert not saved.is_error
    request = json.loads(saved.output)["data"]["request"]
    assert request["status"] == "awaiting_input"
    assert request["payload"]["missing_fields"] == ["提醒时间"]
    assert request["payload"]["temporal_values"] == []
    assert len(request["source_refs"]) == 1
    assert not await task_repository.list(None)


@pytest.mark.asyncio
async def test_task_create_request_reference_requires_version_before_side_effects(chat):
    """缺关联版本时不创建事务；配对版本后创建提醒并解析请求。"""
    service, task_repository = chat.service, chat.tasks
    registry = ToolRegistry()
    register_assistant_tools(registry, service)
    save_handler = registry.get("builtin.assistant.requests.save")
    get_handler = registry.get("builtin.assistant.requests.get")
    create_handler = registry.get("builtin.assistant.tasks.create")

    draft = await save_handler.execute(
        {
            "kind": "create_task",
            "summary": "创建带提醒的事务",
            "payload": {
                "intent_args": {
                    "action": "create_task",
                    "title": None,
                    "description": None,
                    "deadline": None,
                    "reminders": [],
                },
                "missing_fields": ["事务标题"],
                "candidate_task_ids": [],
                "selected_task_ids": [],
                "temporal_values": [],
                "last_error": None,
            },
            "source_refs": [],
        },
        make_context(call_id="save-create-draft", key="save-create-draft"),
    )
    assert not draft.is_error
    request = json.loads(draft.output)["data"]["request"]

    missing_version = await create_handler.execute(
        {"title": "确定后的事务", "request_id": request["id"]},
        make_context(call_id="create-without-version", key="create-without-version"),
    )
    assert missing_version.is_error
    error = json.loads(missing_version.output)["error"]
    assert error["code"] == "invalid_arguments"
    assert "request_id" in error["message"]
    assert "expected_request_version" in error["message"]
    assert "data.request.version" in error["message"]
    assert request["id"] not in error["message"]
    assert not await task_repository.list(None)
    still_waiting = await get_handler.execute(
        {"id": request["id"]}, make_context(call_id="check-draft", key="check-draft")
    )
    assert json.loads(still_waiting.output)["data"]["request"]["status"] == "awaiting_input"

    created = await create_handler.execute(
        {
            "title": "确定后的事务",
            "request_id": request["id"],
            "expected_request_version": request["version"],
            "source_quote": chat.turn("记下确定后的事务，4月10日9点提醒"),
            "reminders": [{"kind": "at", "at": "2032-04-10T09:00:00+00:00"}],
        },
        chat.context,
    )
    assert not created.is_error
    operation = json.loads(created.output)
    assert operation["request_id"] == request["id"]
    assert len(operation["task_refs"]) == 1
    assert len(operation["reminder_refs"]) == 1
    resolved = await get_handler.execute(
        {"id": request["id"]}, make_context(call_id="check-resolved", key="check-resolved")
    )
    assert json.loads(resolved.output)["data"]["request"]["status"] == "resolved"
    assert len(await task_repository.list(None)) == 1


@pytest.mark.asyncio
async def test_feedback_update_mask_ignores_provider_nulls_and_applies_explicit_clear(tmp_path):
    """真实工具执行按 update_fields 修改可选事实，屏蔽未列出的 provider null。"""
    from dotclaw.personal_tasks.followup_models import FollowupNodeKind

    service, task_repository, run_repository = await make_service(tmp_path / "feedback-mask.sqlite3")
    created = await service.create_task(
        TaskCreateInput(title="验收事项", deadline=date(2032, 4, 10)),
        make_context(call_id="create-mask", key="create-mask"),
    )
    task_id = created.task_refs[0].id
    tasks = PersonalTaskService(task_repository, timezone=ZoneInfo("UTC"), clock=lambda: NOW)
    task = await task_repository.get(task_id)
    scheduled = TaskDeadline("datetime", NOW + timedelta(days=1))
    task = await tasks.update(
        task_id,
        title=task.title,
        description=task.description,
        deadline=TaskDeadline("date", date(2032, 4, 10)),
        expected_version=task.version,
        planning=TaskPlanning(scheduled_time=scheduled),
    )
    registry = ToolRegistry()
    register_assistant_tools(registry, service)
    executor = ToolExecutor(registry)

    add_user_run(run_repository, run_id="set-mask", message_id="input-set")
    set_result = await executor.execute_approved(
        "builtin.assistant.followups.set",
        {
            "task_id": task_id,
            "expected_task_version": task.task.version,
            "expected_followup_version": None,
            "agreement": "完成后确认",
            "source_quote": "请记录一个事项",
            "update_fields": ["first_checkpoint", "min_contact_interval_minutes"],
            "first_checkpoint": {
                "kind": "user_time",
                "at": (NOW + timedelta(days=5)).isoformat(),
                "purpose": "用户原先约定的联系",
                "explicit_time": True,
            },
            "min_contact_interval_minutes": 60,
        },
        make_context(run_id="set-mask", call_id="set-mask", key="set-mask", message_id="input-set"),
    )
    assert not set_result.is_error, set_result.output
    followups = FollowupService(
        SqliteFollowupRepository(service._db_path), timezone=ZoneInfo("UTC"), clock=lambda: NOW
    )
    detail = await followups.get(task_id)
    original_deadline = detail.task.deadline
    original_scheduled = detail.task.scheduled_time
    original_checkpoints = detail.arrangement.checkpoints
    original_user_time = next(node for node in original_checkpoints if node.kind is FollowupNodeKind.USER_TIME)

    add_user_run(run_repository, run_id="feedback-next-contact", message_id="input-next-contact")
    next_contact_input = {
        "task_id": task_id,
        "expected_task_version": detail.task.version,
        "expected_followup_version": detail.arrangement.version,
        "report": "updated",
        "source_quote": "请记录一个事项",
        "update_fields": ["next_contact", "blocker", "contact_after"],
        "next_contact": {
            "at": (NOW + timedelta(days=3)).isoformat(),
            "purpose": "询问材料准备情况",
        },
        "contact_after": (NOW + timedelta(days=2)).isoformat(),
        "blocker": "等待证明材料",
        "summary": None,
        "deadline": None,
        "scheduled_time": None,
    }
    next_contact_context = make_context(
        run_id="feedback-next-contact", call_id="feedback-next-contact",
        key="feedback-next-contact", message_id="input-next-contact",
    )
    feedback = await executor.execute_approved(
        "builtin.assistant.followups.feedback",
        next_contact_input,
        next_contact_context,
    )
    assert not feedback.is_error, feedback.output
    feedback_receipt = json.loads(feedback.output)
    assert feedback_receipt["outcome"] == "succeeded"
    assert any(
        node["purpose"] == "询问材料准备情况"
        for node in feedback_receipt["data"]["detail"]["arrangement"]["checkpoints"]
    )
    after_feedback = await followups.get(task_id)
    contact_node = next(node for node in after_feedback.arrangement.checkpoints if node.basis_ref.startswith(f"next-contact:{task_id}:"))
    assert contact_node.at == NOW + timedelta(days=3)
    assert contact_node.purpose == "询问材料准备情况"
    assert any(node.id == original_user_time.id for node in after_feedback.arrangement.checkpoints)
    assert after_feedback.task.deadline == original_deadline
    assert after_feedback.task.scheduled_time == original_scheduled
    assert after_feedback.progress.blocker == "等待证明材料"

    first_sequence = after_feedback.progress.sequence
    replay = await executor.execute_approved(
        "builtin.assistant.followups.feedback", next_contact_input, next_contact_context
    )
    assert not replay.is_error and replay.output == feedback.output
    with sqlite3.connect(service._db_path) as connection:
        assert connection.execute(
            "SELECT a.input_message_id,o.operation_key FROM attention_inputs a "
            "JOIN assistant_operations o ON o.operation_key=a.operation_key "
            "WHERE a.attention_id=? ORDER BY a.input_message_id", (f"task:{task_id}",),
        ).fetchall() == [("input-next-contact", "feedback-next-contact"), ("input-set", "set-mask")]
    after_replay = await followups.get(task_id)
    assert after_replay.progress.sequence == first_sequence
    assert len([node for node in after_replay.arrangement.checkpoints if node.basis_ref.startswith(f"next-contact:{task_id}:")]) == 1

    add_user_run(run_repository, run_id="feedback-mask-omitted", message_id="input-feedback-omitted")
    omitted_mask = await executor.execute_approved(
        "builtin.assistant.followups.feedback",
        {
            "task_id": task_id,
            "expected_task_version": after_replay.task.version,
            "expected_followup_version": after_replay.arrangement.version,
            "report": "updated",
            "source_quote": "请记录一个事项",
            "update_fields": [],
            "next_contact": None,
            "blocker": None,
            "summary": None,
            "deadline": None,
            "scheduled_time": None,
            "contact_after": None,
        },
        make_context(
            run_id="feedback-mask-omitted", call_id="feedback-mask-omitted",
            key="feedback-mask-omitted", message_id="input-feedback-omitted",
        ),
    )
    assert not omitted_mask.is_error, omitted_mask.output
    after_omitted = await followups.get(task_id)
    retained_contact = next(node for node in after_omitted.arrangement.checkpoints if node.id == contact_node.id)
    assert retained_contact.at == contact_node.at and retained_contact.purpose == contact_node.purpose
    assert after_omitted.progress.blocker == "等待证明材料"
    assert after_omitted.task.deadline == original_deadline
    assert after_omitted.task.scheduled_time == original_scheduled

    add_user_run(run_repository, run_id="feedback-clear", message_id="input-clear")
    cleared = await executor.execute_approved(
        "builtin.assistant.followups.feedback",
        {
            "task_id": task_id,
            "expected_task_version": after_omitted.task.version,
            "expected_followup_version": after_omitted.arrangement.version,
            "report": "updated",
            "source_quote": "请记录一个事项",
            "update_fields": ["deadline", "next_contact"],
            "deadline": None,
            "next_contact": None,
            "summary": None,
            "scheduled_time": None,
            "blocker": None,
            "contact_after": None,
        },
        make_context(run_id="feedback-clear", call_id="feedback-clear", key="feedback-clear", message_id="input-clear"),
    )
    assert not cleared.is_error, cleared.output
    cleared_receipt = json.loads(cleared.output)
    assert not any(
        node["id"] == contact_node.id
        for node in cleared_receipt["data"]["detail"]["arrangement"]["checkpoints"]
    )
    final = await followups.get(task_id)
    assert final.task.deadline is None
    assert final.task.scheduled_time == original_scheduled
    assert final.progress.blocker == "等待证明材料"
    assert not any(node.id == contact_node.id for node in final.arrangement.checkpoints)
    assert any(node.id == original_user_time.id for node in final.arrangement.checkpoints)
    assert final.arrangement.contact_after == NOW + timedelta(days=2)


def test_first_checkpoint_schema_matches_followup_service():
    from pydantic import ValidationError

    fields = FollowupCheckpointInput.model_json_schema()["properties"]
    assert fields["kind"]["enum"] == ["progress", "user_time"]
    assert "user_time" in fields["explicit_time"]["description"]
    checkpoint = {"at": "2030-01-02T12:00:00Z", "purpose": "确认进度", "explicit_time": False}
    for kind in ("review", "user_time"):
        with pytest.raises(ValidationError):
            FollowupCheckpointInput.model_validate_json(json.dumps({**checkpoint, "kind": kind}))
    for kind, explicit in (("progress", False), ("progress", True), ("user_time", True)):
        value = FollowupCheckpointInput.model_validate_json(json.dumps({
            **checkpoint, "kind": kind, "explicit_time": explicit,
        }))
        assert value.kind.value == kind


def test_followup_tool_schemas_separate_contact_obligation_from_explicit_time():
    creating = to_json_schema(TaskCreateInput)["properties"]["followup"]["anyOf"][0]
    for schema in (creating, to_json_schema(FollowupSetToolInput)):
        fields = schema["properties"]["first_checkpoint"]["anyOf"][0]["properties"]
        assert fields["kind"]["enum"] == ["progress", "user_time"]
        assert "按条件" in fields["kind"]["description"] and "必须联系" in fields["kind"]["description"]
        timing = fields["explicit_time"]["description"]
        assert "progress" in timing and "true" in timing and "false" in timing
