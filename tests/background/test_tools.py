from dotclaw.tools.background_tools import register_background_tools
from dotclaw.tools.registry import ToolRegistry


def test_both_tool_schemas_expose_schedule_and_business_fields():
    registry = ToolRegistry()
    names = register_background_tools(registry, object())
    definitions = {item.name: item for item in registry.get_definitions()}
    assert len(names) == 13
    assert {"builtin.background.work.control", "builtin.background.work.get"} <= set(names)
    create = definitions["builtin.background.jobs.create"].parameters
    assert {"schedule", "valid_until", "occurrence_ttl_seconds", "continuity", "notification_mode", "input_refs", "task_id"} <= set(create["properties"])
    assert {"attention_ids", "origin_check_id"} <= set(create["properties"])
    link = definitions["builtin.background.executions.link"]
    assert set(link.parameters["properties"]) == {"job_id", "execution_id", "attention_ids", "origin_check_id"}
    assert link.policy_profile == "assistant.write"
    update = definitions["builtin.background.jobs.update"].parameters
    assert {"job_id", "expected_version", "schedule", "valid_until", "occurrence_ttl_seconds", "continuity", "notification_mode"} <= set(update["properties"])
    assert "source" not in create["properties"]
    assert "operation_key" not in create["properties"]
