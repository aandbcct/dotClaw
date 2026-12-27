"""将旧 LLMProxy 适配为 Runtime v4 的 LLMPort。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from ...common.logging_setup import bind_log_context
from ...common.resource_errors import ResourceCleanupError

from ...llm.base import ChatChunk, EmptyModelResponseError
from ...llm.base import TextDeltaKind
from ...llm.base import Message as LegacyMessage
from ...llm.base import ToolCall as LegacyToolCall
from ...llm.base import ToolDefinition as LegacyToolDefinition
from ...llm.proxy import LLMProxy
from ...operations.usage_context import UsageScope, current_usage
from ..application.dto import ContextBundle, LLMOutputEvent, LLMOutputKind
from ..application.ports import InvalidLLMResponseError, LLMPort, LLMOutputPort, LLMUnavailableError
from dotclaw.runtime.application.execution import RunExecutionView
from ..domain.facts import MessageRole, RunMessage, RunMessageKind, ToolCall


class LLMProxyAdapter(LLMPort):
    """聚合旧流式响应并转换为 Runtime v4 完整 RunMessage 的适配器。"""

    def __init__(self, proxy: LLMProxy) -> None:
        """绑定既有 LLM 代理；输出端口改为每次 complete 的运行级参数。"""
        self._proxy: LLMProxy = proxy

    async def complete(
        self,
        context: ContextBundle,
        execution: RunExecutionView,
        output_port: LLMOutputPort | None = None,
        timeout_seconds: float | None = None,
        retry_count: int | None = None,
    ) -> RunMessage:
        """调用旧代理并聚合文本、工具调用与 token 统计；按语义顺序发射增量事件。

        顺序映射每个 ``ChatTextDelta``：reasoning 仅 emit 不聚合，response 既 emit
        又聚合进最终消息；工具、finish、usage 保持既有 Runtime 语义。
        """
        messages: list[LegacyMessage] = [
            LegacyMessage(
                role=message.role.value,
                content=message.content,
                name=message.name,
                tool_call_id=message.tool_call_id,
                tool_calls=[LegacyToolCall(call.call_id, call.name, json.dumps(call.arguments, ensure_ascii=False)) for call in message.tool_calls] or None,
            )
            for message in context.messages
        ]
        tools: list[LegacyToolDefinition] = [
            LegacyToolDefinition(tool.name, tool.description, tool.parameters)
            for tool in context.tools
        ]
        content_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        input_tokens: int | None = None
        output_tokens: int | None = None
        has_streamed_response: bool = False
        proxy_options: dict[str, float | int] = {}
        if timeout_seconds is not None:
            proxy_options["timeout_seconds"] = timeout_seconds
        if retry_count is not None:
            proxy_options["retry_count"] = retry_count
        if execution.policy.policy_data.get("allow_model_fallback") is False:
            proxy_options["allow_fallback"] = False
        response: AsyncIterator[ChatChunk] = self._proxy.chat(
            messages=messages,
            tools=tools or None,
            model=execution.policy.model_id or None,
            stream=True,
            **proxy_options,
        )
        usage = UsageScope.from_run(execution)
        log_context = bind_log_context(execution.projection_session_id, execution.run_id)
        log_context.__enter__()
        usage_token = current_usage.set(usage)
        try:
            async for chunk in response:
                for delta in chunk.text_deltas:
                    if delta.kind is TextDeltaKind.REASONING:
                        # 思考过程只发射、不进入最终消息/Conversation/Context。
                        if output_port is not None:
                            await output_port.emit(
                                LLMOutputEvent(
                                    scope=execution.scope,
                                    run_id=execution.run_id,
                                    kind=LLMOutputKind.REASONING_DELTA,
                                    content=delta.content,
                                )
                            )
                    else:
                        # response 既发射又聚合，并标记已向入口输出过回复。
                        if output_port is not None:
                            await output_port.emit(
                                LLMOutputEvent(
                                    scope=execution.scope,
                                    run_id=execution.run_id,
                                    kind=LLMOutputKind.RESPONSE_DELTA,
                                    content=delta.content,
                                )
                            )
                            has_streamed_response = True
                        content_parts.append(delta.content)
                if chunk.tool_calls:
                    tool_calls.extend(_tool_call_from_legacy(tc) for tc in chunk.tool_calls)
                if chunk.usage is not None:
                    input_tokens = chunk.usage.input_tokens
                    output_tokens = chunk.usage.output_tokens
        except asyncio.CancelledError:
            # 保留取消语义给 Runtime；Proxy/客户端 finally 会关闭对应 HTTP 流。
            raise
        except ResourceCleanupError:
            raise
        except EmptyModelResponseError as error:
            raise InvalidLLMResponseError(str(error)) from error
        except Exception as error:
            raise LLMUnavailableError("业务模型服务不可用") from error
        finally:
            try:
                close = getattr(response, "aclose", None)
                if close is not None:
                    try:
                        await close()
                    except ResourceCleanupError:
                        raise
                    except Exception as error:
                        raise ResourceCleanupError("llm_stream", "llm_proxy_close_failed", "模型请求生成器关闭失败") from error
            finally:
                current_usage.reset(usage_token)
                log_context.__exit__(None, None, None)
        return RunMessage(
            message_id=f"llm-{execution.run_id}",
            sequence=0,
            kind=RunMessageKind.LLM_RESPONSE,
            role=MessageRole.ASSISTANT,
            content="".join(content_parts),
            tool_calls=tuple(tool_calls),
            metadata={
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "has_streamed_response": has_streamed_response,
            },
        )



def _tool_call_from_legacy(call: LegacyToolCall) -> ToolCall:
    """解析旧工具调用 JSON 参数，非法 JSON 映射为空对象。"""
    try:
        parsed = json.loads(call.arguments)
    except (TypeError, json.JSONDecodeError):
        parsed = {}
    arguments = parsed if isinstance(parsed, dict) else {}
    return ToolCall(call.id, call.name, arguments)
