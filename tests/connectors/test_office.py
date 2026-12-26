"""只使用离线响应，验证固定范围、签名、完整快照和错误脱敏。"""

from base64 import b64encode
import hmac
from unittest.mock import MagicMock, call

import pytest

from dotclaw.connectors import office
from dotclaw.connectors.contracts import ConnectorError


_MEETING = {"app_id": "demo", "sdk_id": "sdk", "secret_id": "key", "secret_key": "dummy",
            "user_id": "user@example.org", "meeting_id": "1234567890123456789"}
_TODO = {"app_key": "app", "app_secret": "dummy", "union_id": "user", "task_id": "task"}
_SCHEDULE = {"corp_id": "corp", "corp_secret": "dummy+test", "schedule_id": "schedule"}
_TIMES = {"start_time": 1735689600, "end_time": 1735693200}


@pytest.mark.parametrize("spec", office.SPECS)
async def test_fixed_read_only_tool(monkeypatch, spec):
    request = MagicMock()
    monkeypatch.setattr(office, "_request", request)
    tool, = office.tools(spec.id)
    assert spec.reads == (tool.name,) == (spec.watch,) and not spec.writes
    assert not tool.input_schema["properties"] and not tool.input_schema["additionalProperties"]
    values = {field.key: "example" for field in spec.fields}
    for name, args in [(tool.name, {"id": "other"}), (tool.name, {"url": "https://example.org"}), ("write", {})]:
        with pytest.raises(ConnectorError):
            await office.call(spec.id, values, name, args)
    with pytest.raises(ConnectorError):
        await office.call(spec.id, {**values, spec.fields[-1].key: "../other"}, tool.name, {})
    request.assert_not_called()


async def test_meeting_signature_and_result_filter(monkeypatch):
    row = {"meeting_id": _MEETING["meeting_id"], "subject": "周会", "status": "MEETING_STATE_INIT",
           "start_time": "1735689600", "end_time": "1735693200", "password": "excluded"}
    request = MagicMock(return_value={"meeting_number": 1, "meeting_info_list": [row]})
    monkeypatch.setattr(office, "_request", request)
    monkeypatch.setattr(office.secrets, "randbelow", lambda upper: 41)
    monkeypatch.setattr(office.time, "time", lambda: 1735689000)
    result = await office.call("tencent_meeting", _MEETING, "read_meeting", {})
    path = "/v1/meetings/1234567890123456789?userid=user%40example.org&instanceid=1"
    raw = f"GET\nX-TC-Key=key&X-TC-Nonce=42&X-TC-Timestamp=1735689000\n{path}\n"
    signature = b64encode(hmac.digest(b"dummy", raw.encode(), "sha256").hex().encode()).decode()
    assert request.call_args.args == ("api.meeting.qq.com", path)
    assert request.call_args.kwargs["headers"]["X-TC-Signature"] == signature
    item, = result["items"]
    assert item["title"] == "周会" and "2025-01-01T00:00:00+00:00" in item["text"]
    assert "excluded" not in str(result) and "dummy" not in str(result)


async def test_todo_revision_tracks_completion(monkeypatch):
    task = {"id": "task", "subject": "提交材料", "done": False, "dueTime": 1735689600000}
    token = {"accessToken": "temporary"}
    request = MagicMock(side_effect=[token, task, token, dict(task, done=True)])
    monkeypatch.setattr(office, "_request", request)
    first = await office.call("dingtalk_todo", _TODO, "read_todo", {})
    second = await office.call("dingtalk_todo", _TODO, "read_todo", {})
    before, = first["items"]
    after, = second["items"]
    assert before["revision"] != after["revision"] and before["id"] == after["id"] == "task"
    assert "已完成" in after["text"] and "2025-01-01" in after["text"]
    assert request.call_args_list[:2] == [
        call("api.dingtalk.com", "/v1.0/oauth2/accessToken", body={"appKey": "app", "appSecret": "dummy"}),
        call("api.dingtalk.com", "/v1.0/todo/users/user/tasks/task", headers={"x-acs-dingtalk-access-token": "temporary"}),
    ]


async def test_schedule_scope_and_projection(monkeypatch):
    row = {**_TIMES, "schedule_id": "schedule", "summary": "讨论", "status": 1, "attendees": ["excluded"]}
    request = MagicMock(side_effect=[{"errcode": 0, "access_token": "tmp+1"}, {"errcode": 0, "schedule_list": [row]}])
    monkeypatch.setattr(office, "_request", request)
    result = await office.call("wecom_schedule", _SCHEDULE, "read_schedule", {})
    assert request.call_args_list == [
        call("qyapi.weixin.qq.com", "/cgi-bin/gettoken?corpid=corp&corpsecret=dummy%2Btest"),
        call("qyapi.weixin.qq.com", "/cgi-bin/oa/schedule/get?access_token=tmp%2B1",
             body={"schedule_id_list": ["schedule"]}),
    ]
    assert result["items"][0]["title"] == "讨论"
    assert "excluded" not in str(result) and "tmp" not in str(result)


@pytest.mark.parametrize("response", [
    {"errcode": 40014, "errmsg": "excluded"},
    {"errcode": 0, "schedule_list": []},
    {"errcode": 0, "schedule_list": [{}, {}]},
    {"errcode": 0, "schedule_list": [{"schedule_id": "other", "summary": "excluded", "status": 1, **_TIMES}]},
    {"errcode": 0, "schedule_list": [{"schedule_id": "schedule", "summary": "excluded", "status": 1}]},
    OSError("excluded"),
])
async def test_failed_or_incomplete_schedule_never_becomes_baseline(monkeypatch, response):
    request = MagicMock(side_effect=[{"errcode": 0, "access_token": "temporary"}, response])
    monkeypatch.setattr(office, "_request", request)
    with pytest.raises(ConnectorError) as error:
        await office.call("wecom_schedule", _SCHEDULE, "read_schedule", {})
    assert str(error.value) == office._FAILED


@pytest.mark.parametrize(("status", "length"), [(302, 2), (200, 12)])
def test_no_redirect_or_short_read(monkeypatch, status, length):
    connection = MagicMock()
    response = connection.getresponse.return_value
    response.status, response.length = status, length
    response.read.return_value = b"{}"
    factory = MagicMock(return_value=connection)
    monkeypatch.setattr(office, "HTTPSConnection", factory)
    with pytest.raises(ConnectorError):
        office._request("qyapi.weixin.qq.com", "/cgi-bin/gettoken?corpid=test")
    factory.assert_called_once()
    connection.request.assert_called_once()
    connection.close.assert_called_once()
