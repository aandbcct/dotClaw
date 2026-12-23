"""四个历史工具独立注册，不进入事务/提醒的业务结果枚举。"""

from pathlib import Path
import json
import sqlite3

from pydantic import BaseModel

from ..assistant.history.models import CorrectionCommand, HistoryFocusInput, HistoryReadQuery, HistorySearchQuery
from ..assistant.history.repository import HistoryConflict, HistoryNotFound, HistoryValidationError
from ..assistant.history.service import AssistantHistoryService, HistoryBudgetTooSmall
from ..common.tool_replay import ToolExecutionEvidence, ToolReplayPolicy, ToolSideEffect
from ..personal_tasks.repository import PersonalTaskStorageError
from .base import ToolDefinition, ToolErrorCode, ToolErrorType, ToolExecutionContext, ToolResult, ToolSource
from .decorator import ToolPolicy
from .handler import ToolHandler
from .registry import ToolRegistry
from .schema import ToolValidationError, to_json_schema, validate_args


ASSISTANT_HISTORY_TOOL_NAMES = frozenset({
    "builtin.assistant.history_search", "builtin.assistant.history_read",
    "builtin.assistant.history_focus", "builtin.assistant.history_correct",
})


class AssistantHistoryToolHandler(ToolHandler):
    """将严格参数与历史专用恢复契约接入现有工具执行器。"""

    def __init__(self, service: AssistantHistoryService, suffix: str, description: str, args_model: type[BaseModel]) -> None:
        self._service = service
        self._suffix = suffix
        self._description = description
        self._args_model = args_model

    @property
    def args_model(self) -> type[BaseModel]:
        return self._args_model

    def definition(self) -> ToolDefinition:
        write = self._suffix in ("focus", "correct")
        return ToolDefinition(name=f"builtin.assistant.history_{self._suffix}", description=self._description,
            parameters=to_json_schema(self._args_model), source=ToolSource.BUILTIN,
            metadata={"assistant_database_path": str(Path(self._service.repository.db_path).resolve()), "assistant_id": self._service.assistant_id},
            policy_profile=(ToolPolicy.ASSISTANT_WRITE if write else ToolPolicy.ASSISTANT_READ).value,
            replay_policy=ToolReplayPolicy.KEYED_IDEMPOTENT if write else ToolReplayPolicy.SAFE_RETRY,
            replay_contract_version="assistant-history-v1", side_effect=ToolSideEffect.PRESENT if write else ToolSideEffect.NONE,
            recovery_max_retries=1)

    async def execute(self, arguments, context: ToolExecutionContext | None = None) -> ToolResult:
        if context is None:
            return ToolResult.from_error(code=ToolErrorCode.CONFIGURATION_ERROR, message="历史工具缺少可信运行上下文", execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        try:
            value = arguments if isinstance(arguments, self._args_model) else validate_args(self._args_model, arguments)
        except ToolValidationError as error:
            return ToolResult.from_error(code=ToolErrorCode.INVALID_ARGUMENTS, message=str(error), execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        try:
            if self._suffix == "search":
                result = (await self._service.search(value, context)).model_dump()
            elif self._suffix == "read":
                result = (await self._service.read(value, context)).model_dump()
            elif self._suffix == "focus":
                result = await self._service.focus(value, context)
            else:
                result = await self._service.correct(value, context)
        except (HistoryNotFound, HistoryConflict, HistoryValidationError, HistoryBudgetTooSmall) as error:
            code = "not_found" if isinstance(error, HistoryNotFound) else "conflict" if isinstance(error, HistoryConflict) else "budget_too_small" if isinstance(error, HistoryBudgetTooSmall) else "invalid_arguments"
            data = {"code": code, "message": str(error)}
            if isinstance(error, HistoryBudgetTooSmall):
                data["min_tokens"] = error.min_tokens
            return ToolResult(output=json.dumps(data, ensure_ascii=False), is_error=True, error_code=ToolErrorCode.INVALID_ARGUMENTS.value, error_type=ToolErrorType.VALIDATION.value, execution_evidence=ToolExecutionEvidence.NOT_STARTED)
        except (sqlite3.Error, PersonalTaskStorageError) as error:
            return ToolResult.from_error(code=ToolErrorCode.EXECUTION_ERROR, message=str(error), execution_evidence=ToolExecutionEvidence.UNKNOWN)
        failed = isinstance(result, dict) and result.get("receipt", {}).get("kind") == "error"
        return ToolResult(output=json.dumps(result, ensure_ascii=False, separators=(",", ":")), is_error=failed,
            error_code=ToolErrorCode.EXECUTION_ERROR.value if failed else None, error_type=ToolErrorType.EXECUTION.value if failed else None,
            execution_evidence=ToolExecutionEvidence.RETURNED)


def register_assistant_history_tools(registry: ToolRegistry, service: AssistantHistoryService) -> None:
    """读取安全重试；焦点/更正的副作用和回执由历史仓储原子保存。"""
    for suffix, description, model in (
        ("search", "仅搜索本地聊天话题和原文。主动汇报有独立记录，须另查汇报工具。", HistorySearchQuery),
        ("read", "分页展开本地话题、轮次或交谈段。dirty 概要不可用，raw_hints 仅供定位。细节不足时用原 target 和 next_cursor 续读，last_read_cursor 可定位尾页。", HistoryReadQuery),
        ("focus", "切换当前交谈焦点或用 null 清空，不改变原文归属。", HistoryFocusInput),
        ("correct", "更正本地讨论话题并使旧概要失效。source_quote 取本轮原话，expected_revision 用话题详情中的 topic_revision。", CorrectionCommand),
    ):
        registry.register(AssistantHistoryToolHandler(service, suffix, description, model))
