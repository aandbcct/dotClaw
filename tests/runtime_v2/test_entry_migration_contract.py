"""Phase 4 普通入口迁移契约测试。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

from dotclaw.agent.identity import AgentIdentity
from dotclaw.bootstrap.runtime_factory import build_runtime_services
from dotclaw.bootstrap.session_interaction import SessionInteractionService
from dotclaw.channel.base import Channel
from dotclaw.channel.runtime_llm_output import ChannelLLMOutputAdapter
from dotclaw.config.settings import Config
from dotclaw.llm.base import ChatChunk, ChatTextDelta, Message, TextDeltaKind, TokenUsage
from dotclaw.orchestration.registry import AgentRegistry
from dotclaw.session.session import SessionManager
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.registry import ToolRegistry


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class FinalProxy:
    """供组合根测试使用的最小旧 LLMProxy 替身。"""

    def __init__(self) -> None:
        """记录每次模型调用收到的完整消息，验证连续对话上下文。"""
        self.calls: list[tuple[Message, ...]] = []

    async def chat(self, messages, tools, model, stream) -> AsyncIterator[ChatChunk]:
        """返回一个普通完成回复。"""
        self.calls.append(tuple(messages))
        yield ChatChunk(text_deltas=(ChatTextDelta(TextDeltaKind.RESPONSE, "已通过新版入口"),), finish_reason="stop", usage=TokenUsage(2, 2))


class ChannelCollector(Channel):
    """验证 Runtime 到 Channel 的文本流转发，不依赖真实终端。"""

    def __init__(self) -> None:
        """初始化收集到的文本块。"""
        self.chunks: list[str] = []

    async def receive(self) -> str:
        """本测试不读取用户输入。"""
        return ""

    async def send(self, message: str) -> None:
        """本测试不使用非流式发送。"""
        pass

    async def stream(self, chunk: str) -> None:
        """记录 Runtime 转发的文本块。"""
        self.chunks.append(chunk)

    async def ask_user(self, prompt: str) -> str:
        """本测试不触发交互式审批。"""
        return ""

    async def select_model(
        self,
        current_model: str,
        available_models: tuple[str, ...],
    ) -> str | None:
        """本测试不触发模型选择。"""
        return None


async def test_submit_writes_conversation_through_coordinator_and_projector(tmp_path: Path) -> None:
    """连续提交会重新加载最新 Session，并通过 Coordinator/Engine 投影历史。"""
    config = Config()
    config.session.directory = str(tmp_path)
    identity = AgentIdentity(agent_id="agent-1", agent_name="测试 Agent")
    session_manager = SessionManager(tmp_path)
    channel: ChannelCollector = ChannelCollector()
    proxy = FinalProxy()
    (tmp_path / "model_router_config.yaml").write_text(
        "models:\n  qwen3.7-max: {model_id: fixture, tokenizer_encoding: cl100k_base}\n", encoding="utf-8",
    )
    services = build_runtime_services(
        config=config,
        project_root=tmp_path,
        identity=identity,
        llm_proxy=proxy,
        tool_executor=ToolExecutor(ToolRegistry()),
        session_manager=session_manager,
        skill_registry=None,
        agent_registry=AgentRegistry(),
        preferred_model="qwen3.7-max",
    )
    registry = AgentRegistry()
    registry.register(identity)
    service = SessionInteractionService(
        session_manager=session_manager,
        agent_registry=registry,
        coordinator=services.coordinator,
    )
    session = await session_manager.create(agent_id=identity.agent_id, model="qwen3.7-max")

    result = await service.submit(session, "你好", output_port=ChannelLLMOutputAdapter(channel))
    second_result = await service.submit(session, "继续", output_port=ChannelLLMOutputAdapter(channel))
    projected = await session_manager.load(session.id)

    assert result.final_message is not None
    assert result.final_message.content == "已通过新版入口"
    assert result.has_streamed_response is True
    assert second_result.final_message is not None
    # 适配器按语义分区：response 首次出现打印一次「回答：」标题，再拼接正文。
    assert channel.chunks == [
        "\n回答：\n", "已通过新版入口",
        "\n回答：\n", "已通过新版入口",
    ]
    assert projected is not None
    assert [(item.user_query, item.final_answer) for item in projected.conversations] == [
        ("你好", "已通过新版入口"),
        ("继续", "已通过新版入口"),
    ]
    second_call_contents: list[str] = [message.content for message in proxy.calls[1]]
    assert "你好" in second_call_contents
    assert "已通过新版入口" in second_call_contents


def test_normal_entry_files_have_no_legacy_runtime_or_direct_session_write() -> None:
    """普通入口不得重新引入旧 Runtime、审批管理器或 Session 直接写入。"""
    main_source = (PROJECT_ROOT / "src/dotclaw/main.py").read_text(encoding="utf-8")

    assert "Runtime.run" not in main_source
    assert "ApprovalManager" not in main_source
    assert "StateStore" not in main_source
    assert "journal." not in main_source
    # 入口仅经 SessionInteractionService 提交，不持有运行时 Agent 门面。
    assert "from dotclaw.agent import Agent" not in main_source
    assert "agent.process(" not in main_source
