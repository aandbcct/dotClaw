"""使用企业自建应用，只读取设置中绑定的单个会议、待办或日程。"""

import asyncio
from base64 import b64encode
from datetime import datetime, timezone
from hashlib import sha256
import hmac
from http.client import HTTPException, HTTPSConnection
import json
import re
import secrets
import time
from urllib.parse import urlencode

from ..mcp.client import McpToolInfo
from .contracts import ConnectorError, Field, Spec


SPECS: tuple[Spec, ...] = (
    Spec(
        "tencent_meeting", "腾讯会议", "办公", "只读指定会议的主题、时间和状态。需企业自建应用及查询会议权限。",
        "native", fields=(
            Field("app_id", "企业 AppId"), Field("sdk_id", "应用 SdkId", hint="仅支持已分配 SdkId 的应用。"),
            Field("secret_id", "SecretId", secret=True), Field("secret_key", "SecretKey", secret=True),
            Field("user_id", "会议创建者的企业 userid"), Field("meeting_id", "会议 ID", hint="填写接口返回的 meeting_id，非入会号。"),
        ), reads=("read_meeting",), watch="read_meeting",
        help_url="https://meeting.tencent.com/support/topic/875/index.html",
    ),
    Spec(
        "dingtalk_todo", "钉钉待办", "办公", "只读指定待办的标题、完成状态和截止时间。需企业内部应用的待办读取权限。",
        "native", fields=(
            Field("app_key", "应用 AppKey"), Field("app_secret", "应用 AppSecret", secret=True),
            Field("union_id", "操作用户 unionId"), Field("task_id", "待办 taskId"),
        ), reads=("read_todo",), watch="read_todo", help_url="https://open.dingtalk.com/",
    ),
    Spec(
        "wecom_schedule", "企业微信日程", "办公", "只读自建应用有权访问的指定日程主题、起止时间和状态。需配置企业可信 IP。",
        "native", fields=(
            Field("corp_id", "企业 CorpID"), Field("corp_secret", "应用 Secret", secret=True),
            Field("schedule_id", "日程 schedule_id"),
        ), reads=("read_schedule",), watch="read_schedule",
        help_url="https://open.work.weixin.qq.com/api/doc/90001/90143/93703",
    ),
)
_BY_ID = {spec.id: spec for spec in SPECS}
_INVALID = "只允许读取设置中指定的办公事项，请核对应用配置和事项编号"
_FAILED = "办公事项读取失败，请检查网络、应用权限、可信 IP 和事项编号"
_WECHAT = "qyapi.weixin.qq.com"
_DING = "api.dingtalk.com"


def _spec(service: str) -> Spec:
    if service not in _BY_ID:
        raise ConnectorError(_INVALID)
    return _BY_ID[service]


def tools(service: str) -> list[McpToolInfo]:
    spec = _spec(service)
    return [McpToolInfo(spec.watch, spec.description, {
        "type": "object", "properties": {}, "additionalProperties": False,
    })]


def validate(service: str, values: dict[str, str]) -> None:
    fields = _spec(service).fields
    if set(values) != {field.key for field in fields}:
        raise ConnectorError(_INVALID)
    for field in fields:
        value = values[field.key]
        # 路径段和请求头只接受标识符。应用密钥只参与签名或经编码后送给固定的令牌端点。
        pattern = (r"[!-~]{1,512}" if field.key in {"secret_key", "app_secret", "corp_secret"}
                   else r"[A-Za-z0-9_@+-][A-Za-z0-9_.@+-]{0,255}")
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ConnectorError(_INVALID)


def _request(host: str, path: str, *, body: dict | None = None, headers: dict | None = None) -> dict:
    # 企业微信规定在查询串传递应用密钥或令牌。直接使用 HTTPS，避免请求日志和自动重定向。
    connection = HTTPSConnection(host, timeout=12)
    try:
        connection.request("GET" if body is None else "POST", path,
                           body=None if body is None else json.dumps(body).encode(),
                           headers={"Content-Type": "application/json", **(headers or {})})
        response = connection.getresponse()
        if response.status != 200:
            raise ConnectorError(_FAILED)
        size = response.length
        raw = response.read(1_048_577)
        if len(raw) > 1_048_576 or (size is not None and len(raw) != size):
            raise ConnectorError(_FAILED)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ConnectorError(_FAILED)
        return data
    finally:
        connection.close()


def _meeting(values: dict[str, str]) -> dict:
    query = urlencode({"userid": values["user_id"], "instanceid": 1})
    path = f"/v1/meetings/{values['meeting_id']}?{query}"
    signed = {"X-TC-Key": values["secret_id"], "X-TC-Nonce": str(secrets.randbelow(2**31 - 1) + 1),
              "X-TC-Timestamp": str(int(time.time()))}
    # 腾讯会议按字段名升序签名，GET 的空请求体保留最后一个换行。
    header = "&".join(f"{key}={value}" for key, value in signed.items())
    message = f"GET\n{header}\n{path}\n".encode()
    digest = hmac.new(values["secret_key"].encode(), message, sha256).hexdigest()
    return _request("api.meeting.qq.com", path, headers={
        **signed, "AppId": values["app_id"], "SdkId": values["sdk_id"], "X-TC-Registered": "1",
        "X-TC-Signature": b64encode(digest.encode()).decode(),
    })


def _timestamp(value: int | str) -> str:
    if type(value) not in (int, str) or not re.fullmatch(r"[0-9]{1,12}", str(value)):
        raise ConnectorError(_FAILED)
    return datetime.fromtimestamp(int(value), timezone.utc).isoformat()


def _read(service: str, values: dict[str, str]) -> dict:
    if service == "dingtalk_todo":
        token = _request(_DING, "/v1.0/oauth2/accessToken", body={
            "appKey": values["app_key"], "appSecret": values["app_secret"],
        })["accessToken"]
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise ConnectorError(_FAILED)
        target = values["task_id"]
        task = _request(_DING, f"/v1.0/todo/users/{values['union_id']}/tasks/{target}",
                        headers={"x-acs-dingtalk-access-token": token})
        if task["id"] != target or type(task["done"]) is not bool:
            raise ConnectorError(_FAILED)
        title = task["subject"]
        text = "已完成" if task["done"] else "未完成"
        due = task.get("dueTime")
        if due is not None:
            if type(due) is not int:
                raise ConnectorError(_FAILED)
            if due > 0:
                text += "，截止 " + _timestamp(due // 1000)
    else:
        meeting = service == "tencent_meeting"
        key = "meeting_id" if meeting else "schedule_id"
        target = values[key]
        if meeting:
            data = _meeting(values)
            if type(data["meeting_number"]) is not int or data["meeting_number"] != 1:
                raise ConnectorError(_FAILED)
            rows = data["meeting_info_list"]
        else:
            query = urlencode({"corpid": values["corp_id"], "corpsecret": values["corp_secret"]})
            auth = _request(_WECHAT, "/cgi-bin/gettoken?" + query)
            token = auth["access_token"]
            if auth["errcode"] != 0 or not isinstance(token, str) or not token:
                raise ConnectorError(_FAILED)
            data = _request(_WECHAT, "/cgi-bin/oa/schedule/get?" + urlencode({"access_token": token}),
                            body={"schedule_id_list": [target]})
            if data["errcode"] != 0:
                raise ConnectorError(_FAILED)
            rows = data["schedule_list"]
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise ConnectorError(_FAILED)
        row = rows[0]
        status = row["status"]
        if row[key] != target or (meeting and (not isinstance(status, str) or not status)):
            raise ConnectorError(_FAILED)
        if not meeting and type(status) is not int:
            raise ConnectorError(_FAILED)
        title = row["subject" if meeting else "summary"]
        text = f"{_timestamp(row['start_time'])} 至 {_timestamp(row['end_time'])}，状态 {status}"
    if not isinstance(title, str) or not title.strip():
        raise ConnectorError(_FAILED)
    revision = sha256((title + "\0" + text).encode()).hexdigest()
    return {"items": [{"id": target, "revision": revision, "title": title, "text": text}]}


async def call(service: str, values: dict[str, str], name: str, arguments: dict) -> dict:
    if name != _spec(service).watch or arguments != {}:
        raise ConnectorError(_INVALID)
    validate(service, values)
    try:
        return await asyncio.to_thread(_read, service, values)
    except (OSError, HTTPException, ValueError, OverflowError, KeyError, RecursionError):
        raise ConnectorError(_FAILED) from None
