import pytest
from pydantic import ValidationError

from dotclaw.background.schemas import CreateJobInput, ScheduleInput, UpdateJobInput
from dotclaw.tools.background_tools import UpdateJobArgs


def test_schedule_is_a_closed_union():
    assert ScheduleInput.model_validate({"kind": "immediate"}).model_dump(exclude_none=True) == {"kind": "immediate"}
    with pytest.raises(ValidationError):
        ScheduleInput.model_validate({"kind": "immediate", "at": None})
    with pytest.raises(ValidationError):
        ScheduleInput.model_validate({"kind": "at", "at": "2030-01-01T10:00:00Z", "timezone": "UTC"})


def test_job_text_limits_and_patch_null_semantics():
    with pytest.raises(ValidationError):
        CreateJobInput.model_validate({"title": "", "objective": "x", "instructions": "x", "schedule": {"kind": "immediate"}})
    with pytest.raises(ValidationError):
        UpdateJobInput.model_validate({"title": None})
    assert UpdateJobInput.model_validate({"task_id": None}).task_id is None
    with pytest.raises(ValidationError):
        UpdateJobInput.model_validate({})


def test_tool_schema_exposes_schedule_patch_and_version_constraints():
    create_schema = CreateJobInput.model_json_schema()
    schedule_schema = create_schema["$defs"]["ScheduleInput"]
    assert any(
        rule.get("if", {}).get("properties", {}).get("kind", {}).get("const") == "weekly"
        and rule.get("then", {}).get("required") == ["weekdays"]
        for rule in schedule_schema["allOf"]
    )
    assert "硬截止" in create_schema["properties"]["valid_until"]["description"]
    patch_schema = UpdateJobInput.model_json_schema()
    assert len(patch_schema["anyOf"]) == len(UpdateJobInput.model_fields)
    args_schema = UpdateJobArgs.model_json_schema()
    assert args_schema["properties"]["job_id"]["minLength"] == 1
    assert args_schema["properties"]["expected_version"]["minimum"] == 1
