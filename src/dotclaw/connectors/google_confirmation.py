"""Google Workspace 上游表单确认。请求状态只在原调用栈内保留。"""

import asyncio
from copy import deepcopy
from uuid import uuid4

from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from httpx import HTTPError
from mcp.client._input_required import InputRequiredRoundsExceededError, run_input_required_driver
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_REQUEST, CallToolResult, ElicitRequest, ElicitRequestFormParams, ElicitResult,
    ErrorData, InputRequiredResult,
)
from pydantic import ValidationError

from .catalog import SPECS
from .contracts import ConnectorError


_GOOGLE = {spec.id for spec in SPECS if spec.id.startswith("google_")}
_FIELD = "approval_choice"
_CHOICES = {"ALLOW_ONCE", "DENY_ONCE", "ALLOW_TOOL_ALWAYS", "ALLOW_AUDIENCE_ALWAYS",
            "ALLOW_RESOURCE_ALWAYS", "ALLOW_OWNER_ALWAYS"}
_TIMEOUT = 120
_INVALID = "Google 确认请求无效或已失效"
_FAILED = "Google 调用未确认完成，请先核对服务端状态"


def _form(result: InputRequiredResult, service: str, tool: str) -> dict:
    requests = result.input_requests
    if not requests or set(requests) != {_FIELD}:
        raise ConnectorError(_INVALID)
    request = requests[_FIELD]
    if not isinstance(request, ElicitRequest) or not isinstance(request.params, ElicitRequestFormParams):
        raise ConnectorError(_INVALID)
    params = request.params
    schema = params.requested_schema
    props = schema.get("properties")
    if (schema.get("type") != "object" or schema.get("required") != [_FIELD]
            or not isinstance(props, dict) or set(props) != {_FIELD}):
        raise ConnectorError(_INVALID)
    field = props[_FIELD]
    if not isinstance(field, dict) or field.get("type") != "string":
        raise ConnectorError(_INVALID)
    title, values, labels = field.get("title"), field.get("enum"), field.get("enumNames")
    if (not isinstance(title, str) or not title.strip() or not params.message.strip()
            or not isinstance(values, list) or not isinstance(labels, list)
            or not 2 <= len(values) == len(labels) <= len(_CHOICES)
            or not all(isinstance(v, str) and v in _CHOICES for v in values)
            or len(set(values)) != len(values) or not {"ALLOW_ONCE", "DENY_ONCE"}.issubset(values)
            or not all(isinstance(label, str) and label.strip() for label in labels)):
        raise ConnectorError(_INVALID)
    return {
        "id": uuid4().hex, "service": service, "tool": tool, "message": params.message, "title": title,
        "choices": [{"value": value, "label": label} for value, label in zip(values, labels, strict=True)],
    }


class GoogleConfirmations:
    """同一宿主只展示一个待确认表单，每次选择只唤醒该表单的原始调用。"""

    def __init__(self) -> None:
        self._pending: tuple[dict, asyncio.Future[str], float] | None = None
        self._generation: dict[str, int] = {}

    @staticmethod
    async def elicitation_callback(context, params) -> ElicitResult:
        # SDK 仅在注册回调时声明表单能力。脱离原工具请求的独立回调一律拒绝。
        return ElicitResult(action="decline")

    def current(self) -> dict | None:
        if self._pending is None:
            return None
        form, waiter, deadline = self._pending
        if waiter.done() or waiter.get_loop().time() >= deadline:
            return None
        return deepcopy(form)

    def decide(self, id: str, choice: str) -> None:
        if self._pending is None:
            raise ConnectorError(_INVALID)
        form, waiter, deadline = self._pending
        if (form["id"] != id or waiter.done() or waiter.get_loop().time() >= deadline
                or (choice != "cancel" and not any(c["value"] == choice for c in form["choices"]))):
            raise ConnectorError(_INVALID)
        self._pending = None
        waiter.set_result(choice)

    def cancel(self, service: str) -> None:
        # 也撤销等待网络响应或刚收到选择但尚未发起下一轮的旧绑定。
        self._generation[service] = self._generation.get(service, 0) + 1
        if self._pending and self._pending[0]["service"] == service:
            _, waiter, _ = self._pending
            self._pending = None
            if not waiter.done():
                waiter.set_result("cancel")

    async def call(self, session, service: str, tool: str, arguments: dict) -> CallToolResult:
        if service not in _GOOGLE:
            raise ConnectorError(_INVALID)
        generation = self._generation.get(service, 0)
        original = deepcopy(arguments)
        states: set[str] = set()
        deadline = asyncio.get_running_loop().time() + _TIMEOUT
        denied = False
        form: dict

        async def retry(responses, state):
            nonlocal form
            if self._generation.get(service, 0) != generation or asyncio.get_running_loop().time() >= deadline:
                raise ConnectorError(_INVALID)
            try:
                result = await session.call_tool(tool, deepcopy(original), allow_input_required=True,
                                                 input_responses=responses, request_state=state)
            except (MCPError, ValidationError, RuntimeError, OSError, HTTPError,
                    BrokenResourceError, ClosedResourceError, EndOfStream):
                # SDK 的结构校验错误可能含上游原文，不能交给模型或设置页。
                raise ConnectorError(_FAILED) from None
            if self._generation.get(service, 0) != generation:
                raise ConnectorError(_INVALID)
            if isinstance(result, InputRequiredResult):
                # 在 SDK 并发派发前核对整轮，禁止空轮询、多输入、重复状态和拒绝后再次询问。
                if denied or not result.request_state or result.request_state in states:
                    raise ConnectorError(_INVALID)
                form = _form(result, service, tool)
                states.add(result.request_state)
            elif not isinstance(result, CallToolResult) or (denied and not result.is_error):
                raise ConnectorError(_FAILED)
            return result

        async def dispatch(key, request):
            nonlocal denied
            if self._pending is not None or self._generation.get(service, 0) != generation:
                return ErrorData(code=INVALID_REQUEST, message=_INVALID)
            waiter = asyncio.get_running_loop().create_future()
            self._pending = (form, waiter, deadline)
            try:
                choice = await waiter
            finally:
                if self._pending and self._pending[1] is waiter:
                    self._pending = None
            denied = choice in ("DENY_ONCE", "cancel")
            if choice == "cancel":
                return ElicitResult(action="cancel")
            # Google 将明确拒绝定义为提交 DENY_ONCE，关闭弹窗才是 cancel。
            return ElicitResult(action="accept", content={_FIELD: choice})

        try:
            async with asyncio.timeout_at(deadline):
                first = await retry(None, None)
                if isinstance(first, CallToolResult):
                    return first
                return await run_input_required_driver(first, dispatch=dispatch, retry=retry, max_rounds=3)
        except (TimeoutError, MCPError, InputRequiredRoundsExceededError):
            raise ConnectorError(_FAILED) from None
