"""真实前台身份配置的渲染与工具白名单契约。"""

from pathlib import Path

from dotclaw.agent.identity import load_agent_config
from dotclaw.assistant.service import ASSISTANT_TOOL_OPERATIONS
from dotclaw.tools.assistant_history_tools import ASSISTANT_HISTORY_TOOL_NAMES
from dotclaw.tools.background_tools import register_background_tools
from dotclaw.tools.registry import ToolRegistry


def test_personal_identity_prompt_renders_with_complete_existing_tool_allowlist():
    path = Path(__file__).resolve().parents[2] / ".dotclaw" / "agentConfig" / "personal-assistant.yaml"
    identity = load_agent_config("personal-assistant", path=path)
    prompt = identity.resolve_system_prompt()
    assert identity.agent_name in prompt and "{agent_name}" not in prompt
    assert set(identity.allowed_tools) == set(ASSISTANT_TOOL_OPERATIONS) | ASSISTANT_HISTORY_TOOL_NAMES | set(register_background_tools(ToolRegistry(), None)) | {"builtin.web.search"}
    assert identity.context_slot_ids == ("identity", "tools")
