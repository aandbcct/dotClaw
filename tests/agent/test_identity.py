"""测试 AgentIdentity —— 纯 dataclass 声明式约束。"""

import pytest

from dotclaw.agent.identity import AgentIdentity, load_agent_config


class TestAgentIdentity:
    """AgentIdentity 字段和解析方法。"""

    def test_basic_fields(self) -> None:
        """基本字段正确赋值。"""
        identity = AgentIdentity(
            agent_id="test-agent",
            agent_name="测试Agent",
            max_loop_steps=20,
        )
        assert identity.agent_id == "test-agent"
        assert identity.agent_name == "测试Agent"
        assert identity.max_loop_steps == 20
        assert identity.default_tools == []

    def test_frozen(self) -> None:
        """frozen=True 不能修改字段。"""
        identity = AgentIdentity(agent_id="test")
        with pytest.raises(Exception):
            identity.agent_id = "other"  # type: ignore[misc]

    def test_resolve_system_prompt_with_template(self) -> None:
        """模板有值时用 identity 字段替换占位符。"""
        identity = AgentIdentity(
            agent_id="test",
            agent_name="Bob",
            agent_prompt="你是{agent_name}，工作目录{workspace}",
            workspace="/home/user",
        )
        result = identity.resolve_system_prompt()
        assert result == "你是Bob，工作目录/home/user"

    def test_resolve_system_prompt_empty_template(self) -> None:
        """模板为空时返回空字符串（由调用方回退到 config）。"""
        identity = AgentIdentity(agent_id="test")
        result = identity.resolve_system_prompt()
        assert result == ""

    def test_missing_card_falls_back_but_existing_card_expands_identity(self, tmp_path, monkeypatch):
        path = tmp_path / "worker.yaml"
        assert load_agent_config("worker", path) == AgentIdentity(agent_id="worker")
        monkeypatch.setenv("DOTCLAW_TEST_WORKER_ID", "expanded-worker")
        path.write_text("agent_id: ${DOTCLAW_TEST_WORKER_ID}", encoding="utf-8")
        assert load_agent_config("worker", path).agent_id == "expanded-worker"

    def test_personal_assistant_prompt_resolves_json_literals(self) -> None:
        identity = load_agent_config("personal-assistant")

        prompt = identity.resolve_system_prompt()

        assert "你是 个人助理" in prompt
        assert 'event_time={"kind":"date","value":"YYYY-MM-DD"}' in prompt
        assert "assistant_context.time.date_weekday_reference" in prompt
        assert "即使 pending_contacts 还有其他候选、用户没重复标题，也不得追问对象" in prompt
        assert "不确定判断不能推成事务已完成" in prompt
        assert "不得重叠" in prompt
        assert "列出实际任务及其日期/时段" in prompt
        assert "event_time={{" not in prompt

class TestAgentIdentityCard:
    """对标 A2A AgentCard 的新字段：capabilities / input_modes / output_modes。"""

    def test_capabilities_default_empty(self) -> None:
        """capabilities 默认空列表。"""
        identity = AgentIdentity(agent_id="test")
        assert identity.capabilities == []

    def test_capabilities_explicit(self) -> None:
        """capabilities 显式赋值。"""
        identity = AgentIdentity(
            agent_id="test",
            capabilities=["web_search", "code_generation"],
        )
        assert identity.capabilities == ["web_search", "code_generation"]

    def test_input_modes_default_text(self) -> None:
        """input_modes 默认 ["text"]。"""
        identity = AgentIdentity(agent_id="test")
        assert identity.input_modes == ["text"]

    def test_input_modes_explicit(self) -> None:
        """input_modes 显式赋值。"""
        identity = AgentIdentity(
            agent_id="test",
            input_modes=["text", "file"],
        )
        assert identity.input_modes == ["text", "file"]

    def test_output_modes_default_text(self) -> None:
        """output_modes 默认 ["text"]。"""
        identity = AgentIdentity(agent_id="test")
        assert identity.output_modes == ["text"]

    def test_output_modes_explicit(self) -> None:
        """output_modes 显式赋值。"""
        identity = AgentIdentity(
            agent_id="test",
            output_modes=["text", "json", "file"],
        )
        assert identity.output_modes == ["text", "json", "file"]

    def test_new_fields_are_frozen(self) -> None:
        """新字段也受 frozen=True 约束。"""
        identity = AgentIdentity(agent_id="test")
        with pytest.raises(Exception):
            identity.capabilities = ["other"]  # type: ignore[misc]
