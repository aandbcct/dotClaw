"""AgentPolicyResolver 压缩模型/Tokensizer 确定性解析的缺省行为测试（阶段4 修改项5）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from dotclaw.agent.identity import AgentIdentity
from dotclaw.config.settings import Config, ModelConfig, RouterConfig
from dotclaw.runtime.adapters.agent_policy_resolver import AgentPolicyResolver, resolve_compaction_settings
from dotclaw.runtime.domain.scope import ExecutionBinding
from dotclaw.tools.base import ToolDefinition as LegacyToolDefinition


def test_compaction_uses_router_config_model_when_present() -> None:
    """RouterConfig 含该模型项时，压缩模型与 Tokenizer 取自配置。"""
    router = RouterConfig(models={"qwen-plus": ModelConfig(model_id="qwen-plus", tokenizer_encoding="cl100k_base")})
    model, tokenizer = resolve_compaction_settings("qwen-plus", router)
    assert model == "qwen-plus"
    assert tokenizer == "cl100k_base"


def test_compaction_falls_back_to_requested_model_when_absent() -> None:
    """RouterConfig 缺该模型项时，压缩模型回退到请求模型名、Tokenizer 回退空串。"""
    router = RouterConfig(models={})
    model, tokenizer = resolve_compaction_settings("qwen-plus", router)
    assert model == "qwen-plus"
    assert tokenizer == ""


def test_compaction_falls_back_to_requested_model_when_no_router() -> None:
    """无 RouterConfig 时，压缩模型仍使用 Session 冻结模型。"""
    model, tokenizer = resolve_compaction_settings("qwen-plus", None)
    assert model == "qwen-plus"
    assert tokenizer == ""


@pytest.mark.asyncio
async def test_background_artifact_tool_is_visible_only_with_frozen_artifact_root(tmp_path: Path) -> None:
    artifact_name = "builtin.background.save_artifact"
    definitions = (
        LegacyToolDefinition(artifact_name, "保存产物"),
        LegacyToolDefinition("reader", "读取文件"),
    )
    resolver = AgentPolicyResolver(
        AgentIdentity("background-default", default_tools=[artifact_name, "reader"]),
        Config(),
        SimpleNamespace(snapshot_definitions=lambda: definitions,
                        granted_tool_names=lambda _: (artifact_name, "reader"), policy_snapshot=lambda _: {}),
        tmp_path,
    )
    base_request = SimpleNamespace(
        agent_id="background-default",
        model_id="test-model",
        profile=SimpleNamespace(system_instructions="", max_iterations=8, allow_model_fallback=True, context_slots=("tools",)),
        parent_run_id=None,
        memory_input=None,
        execution_binding=None,
    )
    ordinary_snapshot = await resolver.resolve(base_request)
    assert [tool["name"] for tool in ordinary_snapshot.policy_data["tools"]] == ["reader"]

    background_request = SimpleNamespace(
        **{
            **vars(base_request),
            "execution_binding": ExecutionBinding("workspace", "artifacts", (artifact_name, "reader"), (), True),
        }
    )
    background_snapshot = await resolver.resolve(background_request)
    assert [tool["name"] for tool in background_snapshot.policy_data["tools"]] == [artifact_name, "reader"]
