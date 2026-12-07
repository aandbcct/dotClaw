import pytest

from dotclaw.config.settings import _raw_to_config


def test_background_configuration_defaults_and_explicit_values():
    assert _raw_to_config({}).background == _raw_to_config({
        "background": {
            "enabled": True,
            "model_id": "",
            "max_concurrent": 2,
            "max_run_seconds": 1800,
            "workspace_root": "./data/background-workspace",
        }
    }).background
    configured = _raw_to_config({
        "background": {
            "enabled": False,
            "model_id": "chat-model",
            "max_concurrent": 3,
            "max_run_seconds": 900,
            "workspace_root": "./isolated-background",
        }
    }).background
    assert (configured.enabled, configured.model_id, configured.max_concurrent, configured.max_run_seconds) == (False, "chat-model", 3, 900)


@pytest.mark.parametrize("field,value", [
    ("enabled", "false"),
    ("max_concurrent", True),
    ("max_run_seconds", 0),
    ("workspace_root", ""),
])
def test_background_configuration_rejects_invalid_values(field, value):
    with pytest.raises(ValueError):
        _raw_to_config({"background": {field: value}})
