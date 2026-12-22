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


def test_personal_identity_prompt_renders_with_migrated_default_tools():
    path = Path(__file__).resolve().parents[2] / ".dotclaw" / "agentConfig" / "personal-assistant.yaml"
    identity = load_agent_config("personal-assistant", path=path)
    prompt = identity.resolve_system_prompt()
    assert identity.agent_name in prompt and "{agent_name}" not in prompt
    discovery = {"builtin.tools.discover", "builtin.tools.load"}
    shared = {"builtin.memory.lookup", "builtin.memory.change"}
    assert set(identity.default_tools) == discovery | shared | {
        "builtin.assistant.history_search", "builtin.assistant.history_read", "builtin.assistant.tasks.query",
        "builtin.background.jobs.create", "builtin.background.executions.get",
    }
    assert all(name in prompt for name in discovery | shared)
    worker = load_agent_config("background-default", path=path.with_name("background-default.yaml"))
    assert set(worker.default_tools) == discovery | {
        "builtin.memory.lookup", "builtin.files.read_text", "builtin.background.save_artifact",
    }
    assert "先检查本轮工具定义，已提供的工具直接调用" in prompt
    assert "若已提供 builtin.background.jobs.create，直接用它创建任务" in prompt
    assert "builtin.tools.discover 只查已授权的非常驻工具，结果为空不代表本轮没有提供该工具" in prompt
    assert "不要在同一条模型响应中加载并调用新工具" in prompt
    assert "收到 loaded 或 already_loaded 回执后，直接调用当前已提供定义的工具继续任务" in prompt
    assert "不等待用户再发消息，不用最终答复代替调用" in prompt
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
