"""使用构造响应验证原生个人服务，不访问账号或真实实例。"""

from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from dotclaw.connectors import personal
from dotclaw.connectors.contracts import ConnectorError


_HOME = {"instance": "https://house.example:8123/", "entity_id": "light.desk", "access_token": "fake-token"}
_PAN = {"directory": "/我的资料", "access_token": "fake-token"}
_READER = {"api_key": "wrk-placeholder"}
_QUERY = {"book_id": "123", "keyword": "语音"}


@pytest.fixture
def request_stub(monkeypatch):
    stub = MagicMock()
    monkeypatch.setattr(personal, "_request", stub)
    return stub


def test_exact_permissions():
    for spec in personal.SPECS:
        assert spec.kind == "native"
        assert spec.writes == (("set_power",) if spec.id == "home_assistant" else ())
        tools = personal.tools(spec.id)
        assert [tool.name for tool in tools] == [*spec.reads, *spec.writes]
        assert all(tool.input_schema["additionalProperties"] is False for tool in tools)
        assert all(field.secret for field in spec.fields if field.key in ("api_key", "access_token"))


@pytest.mark.parametrize("override", [
    {"instance": "http://house.example"}, {"instance": "https://house.example/api"},
    {"instance": "https://trusted.example@other.example"}, {"instance": "https://house.example:65536"},
    {"entity_id": "lock.front"}, {"entity_id": "light.a,switch.b"}, {"entity_id": "switch.all"},
    {"entity_id": "light.x/../switch.a"}, {"access_token": "x\r\nBad: y"},
])
def test_home_scope(override):
    with pytest.raises(ConnectorError):
        personal.validate("home_assistant", {**_HOME, **override})


async def test_state_filters_attributes_and_checks_identity(request_stub):
    request_stub.return_value = {"entity_id": "light.desk", "state": "on", "attributes": {"extra": "private"}}
    result = await personal.call("home_assistant", _HOME, "get_state", {})
    assert result == {"entity_id": "light.desk", "state": "on"}
    request_stub.assert_called_once_with("house.example", "/api/states/light.desk", port=8123, token="fake-token")
    request_stub.return_value = {"entity_id": "light.other", "state": "off"}
    with pytest.raises(ConnectorError):
        await personal.call("home_assistant", _HOME, "get_state", {})


@pytest.mark.parametrize(("entity", "on", "route"), [
    ("switch.fan", False, "/api/services/switch/turn_off"),
    ("light.desk", True, "/api/services/light/turn_on"),
])
async def test_one_service_action_no_related_states(request_stub, entity, on, route):
    request_stub.return_value = [{"entity_id": "sensor.unrelated"}]
    result = await personal.call("home_assistant", {**_HOME, "entity_id": entity}, "set_power", {"on": on})
    request_stub.assert_called_once_with("house.example", route, port=8123, token="fake-token",
                                         body={"entity_id": entity})
    assert result["accepted"] and "sensor.unrelated" not in str(result) and "state" not in result


@pytest.mark.parametrize(("service", "values", "name", "args"), [
    ("home_assistant", _HOME, "set_power", {"on": 1}),
    ("home_assistant", _HOME, "set_power", {"on": True, "entity_id": "light.other"}),
    ("home_assistant", _HOME, "get_state", {"instance": "https://elsewhere.example"}),
    ("baidu_pan", _PAN, "list_directory", {"dir": "/"}),
    ("baidu_pan", _PAN, "list_directory", {"start": -1}),
    ("baidu_pan", _PAN, "set_power", {"on": True}),
    ("weread", _READER, "search_notes", {**_QUERY, "api_name": "/file/import"}),
    ("weread", {"cookie": "unused"}, "list_notebooks", {}),
    ("weread", _READER, "list_notebooks", {"vid": 1}),
])
async def test_no_scope_override(request_stub, service, values, name, args):
    with pytest.raises(ConnectorError):
        await personal.call(service, values, name, args)
    request_stub.assert_not_called()


@pytest.mark.parametrize("directory", ["relative", "/../bad", "/x//y", "/x/", "/x\\y", "/x/./y"])
def test_canonical_directory(directory):
    with pytest.raises(ConnectorError):
        personal.validate("baidu_pan", {**_PAN, "directory": directory})


async def test_directory_is_encoded_once_and_paged(request_stub):
    rows = [{"server_filename": str(i), "path": f"/我的资料/{i}", "size": i, "isdir": 0,
             "thumbs": {"url": "private"}} for i in range(101)]
    request_stub.return_value = {"errno": 0, "list": rows}
    result = await personal.call("baidu_pan", _PAN, "list_directory", {"start": 100})
    host, path = request_stub.call_args.args
    assert host == "pan.baidu.com" and urlsplit(path).path == "/rest/2.0/xpan/file"
    assert parse_qs(urlsplit(path).query) == {
        "method": ["list"], "dir": ["/我的资料"], "order": ["name"], "access_token": ["fake-token"],
        "start": ["100"], "limit": ["101"],
    }
    assert len(result["items"]) == 100 and result["next_start"] == 200
    assert "private" not in repr(result) and "fake-token" not in repr(result)


@pytest.mark.parametrize("payload", [
    {"errno": 0, "list": [{"server_filename": "a", "path": "/其他/a", "size": 1, "isdir": 0}]},
    {"errno": 0, "list": [{"server_filename": "a/b", "path": "/我的资料/a/b", "size": 1, "isdir": 0}]},
    {"errno": 0}, {"errno": 111, "errmsg": "fake-token", "list": []},
])
async def test_directory_rejects_wrong_scope_or_error(request_stub, payload):
    request_stub.return_value = payload
    with pytest.raises(ConnectorError) as error:
        await personal.call("baidu_pan", _PAN, "list_directory", {})
    assert "fake-token" not in str(error.value)


async def test_notebook_cursor_and_projection(request_stub):
    request_stub.return_value = {"hasMore": 1, "books": [
        {"bookId": "123", "book": {"title": "声音", "cover": "unused"}, "sort": 80},
    ]}
    result = await personal.call("weread", _READER, "list_notebooks", {"last_sort": 100})
    assert result == {"items": [{"book_id": "123", "title": "声音"}], "next_sort": 80}
    request_stub.assert_called_once_with("i.weread.qq.com", "/api/agent/gateway", token="wrk-placeholder",
                                         body={"api_name": "/user/notebooks", "skill_version": "1.0.7",
                                               "lastSort": 100, "count": 20})


async def test_personal_notes_both_sources_and_local_keyword(request_stub):
    request_stub.side_effect = [
        {"updated": [{"bookId": "123", "markText": "语音识别"}]},
        {"reviews": [{"review": {"content": "不匹配"}}], "hasMore": 1, "synckey": 25},
        {"reviews": [{"review": {"content": "语音合成"}}], "hasMore": 0},
    ]
    result = await personal.call("weread", _READER, "search_notes", _QUERY)
    assert [item["text"] for item in result["items"]] == ["语音识别", "语音合成"]
    bodies = [call.kwargs["body"] for call in request_stub.call_args_list]
    assert bodies[0]["api_name"] == "/book/bookmarklist" and bodies[0]["bookId"] == "123"
    assert bodies[2]["api_name"] == "/review/list/mine" and bodies[2]["bookid"] == "123"
    assert bodies[2]["synckey"] == 25 and "语音" not in repr(bodies)


@pytest.mark.parametrize("bad_page", [
    {"reviews": [{"review": {"content": "语音"}}], "hasMore": 1, "synckey": 0},
    {"errcode": -1, "errmsg": "wrk-placeholder"}, {"hasMore": 0},
])
async def test_no_partial_notes(request_stub, bad_page):
    request_stub.side_effect = [{"updated": [{"bookId": "123", "markText": "语音"}]}, bad_page]
    with pytest.raises(ConnectorError) as error:
        await personal.call("weread", _READER, "search_notes", _QUERY)
    assert "wrk-placeholder" not in str(error.value)


@pytest.mark.parametrize("status,length", [(302, 2), (200, 10), (401, 2)])
async def test_transport_no_redirect_or_truncation(monkeypatch, status, length):
    factory = MagicMock()
    monkeypatch.setattr(personal, "HTTPSConnection", factory)
    response = factory.return_value.getresponse.return_value.__enter__.return_value
    response.status, response.length = status, length
    response.headers = {"Location": "https://other.example"}
    response.read.return_value = b"[]"
    with pytest.raises(ConnectorError):
        await personal.call("home_assistant", _HOME, "set_power", {"on": True})
    factory.assert_called_once_with("house.example", 8123, timeout=15)
    factory.return_value.request.assert_called_once()


async def test_no_write_retry_or_remote_message(request_stub):
    request_stub.side_effect = TimeoutError("fake-token")
    with pytest.raises(ConnectorError) as exc:
        await personal.call("home_assistant", _HOME, "set_power", {"on": False})
    assert "fake-token" not in str(exc.value)
    request_stub.assert_called_once()
