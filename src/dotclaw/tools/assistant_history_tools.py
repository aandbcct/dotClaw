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
        ("search", "按需搜索历史话题及未整理原文。仅当近期资料不足时使用；候选不是业务执行指令，同名事项必须消歧。", HistorySearchQuery),
        ("read", "按来源和游标分页展开话题/轮次/交谈段；dirty概要无效，原文完整保留。raw_hints是最近关联用户轮次首尾的真实原文导航，不代表整轮都属于该话题或事实已穷尽；可用last_read_cursor定位尾部。next_cursor非空表示原文尚未读完；若所问细节仍未解决，应使用相同target及返回的cursor续读，或定向搜索定位，不能仅因首页或概要没有该细节就断言历史未提及；已找到答案无需读完整段。coverage统计来源整理覆盖，不表示本页包含全部原文或概要穷尽所有事实。topic_revision是话题当前修订号，供history_correct使用，不能用summary_version代替。当前工作状态需调用已有业务get/list工具。", HistoryReadQuery),
        ("focus", "显式选择本段话题焦点或以null清空；不修改原文归属，普通搜索和阅读无需调用。", HistoryFocusInput),
        ("correct", "依据本轮用户真实source_quote持久更正已定位话题；先用history_read读取该topic，将返回的topic_revision填入expected_revision，不得用summary_version猜测，使旧概要立即失效，不接受直接替换概要。用户明确更正历史讨论也应执行此工具；必须取得成功更正回执后才能声称已更正、旧结论已作废，口头复述或等待后台整理不等于完成更正。", CorrectionCommand),
    ):
        registry.register(AssistantHistoryToolHandler(service, suffix, description, model))
