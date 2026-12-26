"""真实 SDK 模型与多轮驱动，工具调用由离线替身提供。"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp_types import CallToolResult, ElicitRequest, ElicitRequestFormParams, ElicitRequestURLParams, InputRequiredResult

from dotclaw.connectors import google_confirmation as google
from dotclaw.connectors.contracts import ConnectorError


_SERVICE = "google_gmail"
_TOOL = "send_message"
_STATE = '  {"opaque":"binding"}  '


def _challenge(state=_STATE):
    params = ElicitRequestFormParams(
        message="确认发送给收件人",
        requested_schema={
            "type": "object", "required": ["approval_choice"],
            "properties": {"approval_choice": {
                "type": "string", "title": "是否发送？",
                "enum": ["ALLOW_ONCE", "ALLOW_AUDIENCE_ALWAYS", "DENY_ONCE"],
                "enumNames": ["允许一次", "始终允许这些收件人", "拒绝"],
            }},
        },
    )
    return InputRequiredResult(input_requests={"approval_choice": ElicitRequest(params=params)}, request_state=state)


async def _pending(confirmations):
    async with asyncio.timeout(1):
        while (pending := confirmations.current()) is None:
            await asyncio.sleep(0)
        return pending


async def test_terminal_result_and_unsolicited_callback():
    confirmations = google.GoogleConfirmations()
    session = AsyncMock()
    result = CallToolResult(content=[])
    session.call_tool.return_value = result
    assert await confirmations.call(session, _SERVICE, _TOOL, {}) is result
    assert confirmations.current() is None
    assert (await confirmations.elicitation_callback(None, None)).action == "decline"
    with pytest.raises(ConnectorError):
        await confirmations.call(session, "notion", _TOOL, {})
    session.call_tool.assert_awaited_once()


@pytest.mark.parametrize("choice", ["ALLOW_ONCE", "ALLOW_AUDIENCE_ALWAYS", "DENY_ONCE", "cancel"])
async def test_form_bound_to_exact_call_and_single_use(choice):
    confirmations = google.GoogleConfirmations()
    session = AsyncMock()
    result = CallToolResult(content=[], is_error=choice in ("DENY_ONCE", "cancel"))
    session.call_tool.side_effect = [_challenge(), result]
    args = {"recipients": ["original"], "body": "private"}
    task = asyncio.create_task(confirmations.call(session, _SERVICE, _TOOL, args))
    form = await _pending(confirmations)
    assert form == {
        "id": form["id"], "service": _SERVICE, "tool": _TOOL, "message": "确认发送给收件人",
        "title": "是否发送？", "choices": [
            {"value": "ALLOW_ONCE", "label": "允许一次"},
            {"value": "ALLOW_AUDIENCE_ALWAYS", "label": "始终允许这些收件人"},
            {"value": "DENY_ONCE", "label": "拒绝"},
        ],
    }
    args["recipients"].append("different")
    form["choices"][0]["value"] = "forged"
    with pytest.raises(ConnectorError):
        confirmations.decide(form["id"], "forged")
    with pytest.raises(ConnectorError):
        confirmations.decide("stale", choice)
    confirmations.decide(form["id"], choice)
    assert confirmations.current() is None
    with pytest.raises(ConnectorError):
        confirmations.decide(form["id"], choice)
    assert await task is result
    first, retry = session.call_tool.await_args_list
    assert first.args == retry.args == (_TOOL, {"recipients": ["original"], "body": "private"})
    assert first.kwargs["allow_input_required"] and first.kwargs["input_responses"] is None
    assert retry.kwargs["request_state"] == _STATE
    response = retry.kwargs["input_responses"]["approval_choice"]
    if choice == "cancel":
        assert response.action == "cancel" and response.content is None
    else:
        assert response.action == "accept" and response.content == {"approval_choice": choice}


@pytest.mark.parametrize("after_decision", [False, True])
async def test_disconnect_before_retry_and_busy_form(after_decision):
    confirmations = google.GoogleConfirmations()
    session = AsyncMock()
    session.call_tool.return_value = _challenge()
    task = asyncio.create_task(confirmations.call(session, _SERVICE, _TOOL, {}))
    form = await _pending(confirmations)
    other = AsyncMock()
    other.call_tool.return_value = _challenge("other")
    with pytest.raises(ConnectorError):
        await confirmations.call(other, "google_docs", "update_doc", {})
    confirmations.cancel("google_docs")
    assert confirmations.current() == form
    if after_decision:
        confirmations.decide(form["id"], "ALLOW_ONCE")
    confirmations.cancel(_SERVICE)
    assert confirmations.current() is None
    with pytest.raises(ConnectorError):
        await task
    session.call_tool.assert_awaited_once()
    with pytest.raises(ConnectorError):
        confirmations.decide(form["id"], "ALLOW_ONCE")


async def test_cancelled_caller_drops_form():
    confirmations = google.GoogleConfirmations()
    session = AsyncMock()
    session.call_tool.return_value = _challenge()
    task = asyncio.create_task(confirmations.call(session, _SERVICE, _TOOL, {}))
    await _pending(confirmations)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert confirmations.current() is None
    session.call_tool.assert_awaited_once()


async def test_timeout_never_approves(monkeypatch):
    monkeypatch.setattr(google, "_TIMEOUT", 0.05)
    confirmations = google.GoogleConfirmations()
    session = AsyncMock()
    session.call_tool.return_value = _challenge()
    with pytest.raises(ConnectorError):
        await confirmations.call(session, _SERVICE, _TOOL, {})
    assert confirmations.current() is None
    session.call_tool.assert_awaited_once()


@pytest.mark.parametrize("problem", ["state", "poll", "multiple", "url", "labels", "extra", "unknown"])
async def test_reject_unrecognized_inputs_without_retry(problem):
    challenge = _challenge(None if problem == "state" else _STATE)
    request = challenge.input_requests["approval_choice"]
    props = request.params.requested_schema["properties"]
    if problem == "poll":
        challenge.input_requests.clear()
    elif problem == "multiple":
        challenge.input_requests["extra"] = request
    elif problem == "url":
        challenge.input_requests["approval_choice"] = ElicitRequest(
            params=ElicitRequestURLParams(message="外部授权", url="https://example.org/"),
        )
    elif problem == "labels":
        props["approval_choice"]["enumNames"].pop()
    elif problem == "extra":
        props["credential"] = {"type": "string"}
    elif problem == "unknown":
        props["approval_choice"]["enum"][1] = "UNKNOWN"
    session = AsyncMock()
    session.call_tool.return_value = challenge
    confirmations = google.GoogleConfirmations()
    with pytest.raises(ConnectorError):
        await confirmations.call(session, _SERVICE, _TOOL, {})
    assert confirmations.current() is None
    session.call_tool.assert_awaited_once()


@pytest.mark.parametrize("states", [["a", "a"], ["a", "b", "c", "d"]])
async def test_repeated_state_or_excess_rounds_stop(states):
    confirmations = google.GoogleConfirmations()
    session = AsyncMock()
    session.call_tool.side_effect = [_challenge(state) for state in states]
    task = asyncio.create_task(confirmations.call(session, _SERVICE, _TOOL, {}))
    ids = set()
    for _ in states[:-1]:
        form = await _pending(confirmations)
        assert form["id"] not in ids
        ids.add(form["id"])
        confirmations.decide(form["id"], "ALLOW_ONCE")
    with pytest.raises(ConnectorError):
        await task
    assert confirmations.current() is None
    assert session.call_tool.await_count == len(states)


async def test_sdk_error_is_redacted():
    session = AsyncMock()
    session.call_tool.side_effect = RuntimeError("private")
    with pytest.raises(ConnectorError) as err:
        await google.GoogleConfirmations().call(session, _SERVICE, _TOOL, {})
    assert "private" not in str(err.value)


@pytest.mark.parametrize("next_result", [_challenge("new-state"), CallToolResult(content=[])])
async def test_denial_never_reopens_or_returns_success(next_result):
    confirmations = google.GoogleConfirmations()
    session = AsyncMock()
    session.call_tool.side_effect = [_challenge(), next_result]
    task = asyncio.create_task(confirmations.call(session, _SERVICE, _TOOL, {}))
    form = await _pending(confirmations)
    confirmations.decide(form["id"], "DENY_ONCE")
    with pytest.raises(ConnectorError):
        await task
    assert session.call_tool.await_count == 2 and confirmations.current() is None


async def test_late_challenge_after_disconnect():
    confirmations = google.GoogleConfirmations()
    session = AsyncMock()

    async def late(*args, **kwargs):
        confirmations.cancel(_SERVICE)
        return _challenge()

    session.call_tool.side_effect = late
    with pytest.raises(ConnectorError):
        await confirmations.call(session, _SERVICE, _TOOL, {})
    assert confirmations.current() is None
    session.call_tool.assert_awaited_once()
