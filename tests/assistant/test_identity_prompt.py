"""真实前台身份配置的渲染与工具常驻契约。"""

from pathlib import Path
from types import SimpleNamespace

from dotclaw.agent.identity import load_agent_config
from dotclaw.assistant.service import ASSISTANT_TOOL_OPERATIONS
from dotclaw.config.settings import load_config
from dotclaw.tools.assistant_history_tools import ASSISTANT_HISTORY_TOOL_NAMES
from dotclaw.tools.awareness_tools import register_awareness_tools
from dotclaw.tools.background_tools import register_background_tools
from dotclaw.tools.registry import ToolRegistry


def test_assistant_and_background_resident_tools_and_permissions():
    path = Path(__file__).resolve().parents[2] / ".dotclaw" / "agentConfig" / "personal-assistant.yaml"
    identity = load_agent_config("personal-assistant", path=path)
    discovery = {"builtin.tools.discover", "builtin.tools.load"}
    shared = {"builtin.memory.lookup", "builtin.memory.change"}
    assert set(identity.default_tools) == discovery | shared | {
        "builtin.assistant.history_search", "builtin.assistant.history_read", "builtin.assistant.tasks.query",
        "builtin.background.jobs.create", "builtin.background.executions.get",
    }
    worker = load_agent_config("background-default", path=path.with_name("background-default.yaml"))
    assert set(worker.default_tools) == discovery | {
        "builtin.memory.lookup", "builtin.files.read_text", "builtin.background.save_artifact",
    }
    assert worker.context_slot_ids == ("identity", "tools")
    root = Path(__file__).resolve().parents[2]
    registry = ToolRegistry()
    register_awareness_tools(registry, SimpleNamespace(db_path=root / "test.sqlite3"), set())
    awareness = {definition.name for definition in registry.get_definitions()}
    for config_path in (root / "config.example.yaml", root / "docker/config.example.yaml"):
        roles = load_config(config_path).rbac
        assert set(roles.role_for("personal-assistant").tools) == (
            set(ASSISTANT_TOOL_OPERATIONS) | ASSISTANT_HISTORY_TOOL_NAMES | awareness
            | set(register_background_tools(ToolRegistry(), None)) | {"builtin.web.search"} | discovery | shared
        )
        assert set(roles.role_for("background-default").tools) == discovery | {
            "builtin.files.read_text", "builtin.files.write_text", "builtin.files.list_directory",
            "builtin.background.save_artifact", "builtin.web.search", "delegate", "builtin.memory.lookup",
        }
    assert identity.context_slot_ids == ("identity", "tools")
