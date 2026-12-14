"""真实前台身份配置的渲染与工具常驻契约。"""

from pathlib import Path

from dotclaw.agent.identity import load_agent_config
from dotclaw.assistant.service import ASSISTANT_TOOL_OPERATIONS
from dotclaw.config.settings import load_config
from dotclaw.tools.assistant_history_tools import ASSISTANT_HISTORY_TOOL_NAMES
from dotclaw.tools.background_tools import register_background_tools
from dotclaw.tools.registry import ToolRegistry


def test_personal_identity_prompt_renders_with_migrated_default_tools():
    path = Path(__file__).resolve().parents[2] / ".dotclaw" / "agentConfig" / "personal-assistant.yaml"
    identity = load_agent_config("personal-assistant", path=path)
    prompt = identity.resolve_system_prompt()
    assert identity.agent_name in prompt and "{agent_name}" not in prompt
    discovery = {"builtin.tools.discover", "builtin.tools.load"}
    assert set(identity.default_tools) == discovery | {
        "builtin.assistant.history_search", "builtin.assistant.history_read", "builtin.assistant.tasks.query",
        "builtin.background.jobs.create", "builtin.background.executions.get",
    }
    assert all(name in prompt for name in discovery)
    root = Path(__file__).resolve().parents[2]
    for config_path in (root / "config.example.yaml", root / "docker/config.example.yaml"):
        roles = load_config(config_path).rbac
        assert set(roles.role_for("personal-assistant").tools) == (
            set(ASSISTANT_TOOL_OPERATIONS) | ASSISTANT_HISTORY_TOOL_NAMES
            | set(register_background_tools(ToolRegistry(), None)) | {"builtin.web.search"} | discovery
        )
        assert set(roles.role_for("background-default").tools) == discovery | {
            "builtin.files.read_text", "builtin.files.write_text", "builtin.files.list_directory",
            "builtin.background.save_artifact", "builtin.web.search", "delegate",
        }
    assert identity.context_slot_ids == ("identity", "tools")
