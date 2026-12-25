"""共享记忆的模型工具。授权和原话均来自真实运行。"""

import json
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..common.tool_replay import ToolExecutionEvidence, ToolReplayPolicy, ToolSideEffect
from ..shared_memory.port import HubError
from ..shared_memory.use import MemoryUse, MemoryInputError
from .base import ToolDefinition, ToolErrorCode, ToolExecutionContext, ToolResult
from .handler import ToolHandler
from .registry import ToolRegistry
from .schema import ToolValidationError, to_json_schema, validate_args


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


type Text = Annotated[str, Field(min_length=1)]


class Location(_Arguments):
    text: Text
    before: str = ""
    after: str = ""


type Quote = Text | Location


class Lookup(_Arguments):
    query: Text | None = None
    ref: Text | None = None
    view: Literal["current", "exact", "history", "source", "file", "receipt"] = "current"
    named: Quote | None = None
    history_quote: Quote | None = None
    raw: bool = False
    objects: list[Text] | None = None
    cursor: Text | None = None
    evidence: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def check_query(self) -> Self:
        if bool(self.ref) == bool(self.query):
            raise ValueError("query 和 ref 二选一")
        if self.query and self.view != "current":
            raise ValueError("仅已见 ref 可查其他视图")
        if self.named and self.history_quote:
            raise ValueError("点名和查历史分别定位")
        if self.cursor and self.view != "history":
            raise ValueError("仅历史可翻页")
        if self.ref and (self.raw or self.objects is not None):
            raise ValueError("raw 和 objects 仅用于 query")
        return self


class Change(_Arguments):
    mode: Literal["remember", "correct", "quiet", "resume", "outdated", "archive"]
    instruction: Quote
    statement: Quote | None = None
    ref: Text | None = None
    replacement: Text | None = Field(
        default=None,
        description="仅 correct 填写更正后的完整事实。只保留有依据且仍适用的信息。前一次的原因和条件不能默认沿用。",
    )

    @model_validator(mode="after")
    def check_change(self) -> Self:
        if self.mode == "remember":
            if not self.statement or self.ref:
                raise ValueError("记住须定位原句，不指定旧版")
        elif not self.ref or self.statement:
            raise ValueError("维护须指明所见短引用")
        if bool(self.replacement) != (self.mode == "correct"):
            raise ValueError("仅更正须提供完整新说法")
        return self


class _MemoryTool(ToolHandler):
    def __init__(self, use: MemoryUse, model: type[BaseModel], description: str):
        self.use = use
        self.model = model
        self.description = description

    @property
    def args_model(self):
        return self.model

    def definition(self) -> ToolDefinition:
        write = self.model is Change
        return ToolDefinition(
            name="builtin.memory.change" if write else "builtin.memory.lookup",
            description=self.description, parameters=to_json_schema(self.model),
            replay_policy=ToolReplayPolicy.KEYED_IDEMPOTENT if write else ToolReplayPolicy.SAFE_RETRY,
            side_effect=ToolSideEffect.PRESENT if write else ToolSideEffect.NONE,
            replay_contract_version="shared-memory-v1", recovery_max_retries=1,
        )

    async def execute(self, arguments, context: ToolExecutionContext | None = None) -> ToolResult:
        try:
            if context is None or not context.scope:
                raise MemoryInputError("缺少可信运行上下文")
            args = arguments if isinstance(arguments, self.model) else validate_args(self.model, arguments)
            if self.model is Change:
                result = await self.use.change(args, context)
            else:
                result = await self.use.lookup(args, context)
        except (ToolValidationError, MemoryInputError) as exc:
            return ToolResult.from_error(
                code=ToolErrorCode.INVALID_ARGUMENTS, message=str(exc),
                execution_evidence=ToolExecutionEvidence.NOT_STARTED,
            )
        except HubError as exc:
            return ToolResult.from_error(
                code=ToolErrorCode.EXECUTION_ERROR,
                message=f"{self.name} 无法核实（{exc.code}），请说明限制，勿推断内容或重复写入",
                execution_evidence=ToolExecutionEvidence.UNKNOWN,
            )
        return ToolResult(
            output=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
            execution_evidence=ToolExecutionEvidence.RETURNED,
        )


def register_shared_memory_tools(registry: ToolRegistry, use: MemoryUse, disabled: set[str]) -> None:
    for model, description in (
        (Lookup, "查跨会话共享档案。query 保留原问，可补足指代。raw 取原话，retired_claims 只作历史依据，objects 可省，辨认对象传 [] 或已知对象 ID。"
         "按已见 ref 取详情时不填 query。历史翻页用 next_cursor，来源和文件的 evidence 从零计。"
         "本人本轮明确点名或查历史才分别填 named 或 history_quote 原话。核对对象和依据，区分发言者与描述主体。"),
        (Change, "按本人明确指令记住、更正、归档或调整共享记忆用途。instruction 取本轮原句。"
         "remember 另给原文 statement，其他操作给本轮查到或上轮展示的唯一 ref。"
         "只有 saved 表示已保存。"),
    ):
        tool = _MemoryTool(use, model, description)
        if tool.name not in disabled:
            registry.register(tool)
