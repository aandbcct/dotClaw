"""家居单实体、网盘单目录和微信读书个人笔记。"""

import asyncio
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
import json
import re
from urllib.parse import urlencode, urlsplit

from ..mcp.client import McpToolInfo
from .contracts import ConnectorError, Field, Spec


SPECS = (
    Spec("home_assistant", "Home Assistant", "生活", "查看指定灯或开关的状态，开关操作须单独授权并审批。", "native",
         fields=(Field("instance", "可信 HTTPS 实例地址", hint="仅主机和端口，例如 https://ha.example.org:8123"),
                 Field("entity_id", "单个实体 ID", hint="例如 light.desk 或 switch.fan，请确认设备用途。"),
                 Field("access_token", "长期访问令牌", secret=True)),
         reads=("get_state",), writes=("set_power",),
         help_url="https://developers.home-assistant.io/docs/api/rest/"),
    Spec("baidu_pan", "百度网盘", "文件", "只列出设置目录的直接子项，不访问文件内容。", "native",
         fields=(Field("directory", "网盘目录", hint="例如 /工作资料，不含末尾斜杠。根目录填 /。"),
                 Field("access_token", "开放平台访问令牌", secret=True)),
         reads=("list_directory",), help_url="https://pan.baidu.com/union/doc/nksg0sat9"),
    Spec("weread", "微信读书", "阅读", "通过官方接口列出笔记本，检索单本书的个人划线和想法。", "native",
         fields=(Field("api_key", "微信读书 API Key", secret=True, hint="使用官方 wrk- 开头的密钥。"),),
         reads=("list_notebooks", "search_notes"), help_url="https://weread.qq.com/r/weread-skills"),
)
_BY_ID = {spec.id: spec for spec in SPECS}
_INVALID = "请检查连接设置或工具参数"
_BAD_DATA = "服务返回错误、数据不完整或超限"
_LIMIT = 2 * 1024 * 1024


def validate(service: str, values: dict[str, str]) -> None:
    spec = _BY_ID.get(service)
    if not spec or values.keys() != {field.key for field in spec.fields}:
        raise ConnectorError(_INVALID)
    if service == "weread":
        if not re.fullmatch(r"wrk-[a-zA-Z0-9._-]+", values["api_key"]):
            raise ConnectorError("请使用微信读书官方 API Key")
        return
    if not re.fullmatch(r"[\x21-\x7e]+", values["access_token"]):
        raise ConnectorError(_INVALID)
    if service == "home_assistant":
        instance = values["instance"]
        try:
            url = urlsplit(instance)
            if (not re.fullmatch(r"https://(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?/?", instance)
                    or not url.hostname or url.port == 0):
                raise ConnectorError(_INVALID)
        except ValueError:
            raise ConnectorError(_INVALID) from None
        if not re.fullmatch(r"(?:light|switch)\.(?!all$)[a-z0-9_]+", values["entity_id"]):
            raise ConnectorError("仅允许指定单个灯或开关实体")
    else:
        directory = values["directory"]
        if directory != "/" and (not directory.startswith("/") or re.search(r"[\\\x00-\x1f]", directory)
                                 or any(part in ("", ".", "..") for part in directory[1:].split("/"))):
            raise ConnectorError("请指定完整的网盘目录")


def tools(service: str) -> list[McpToolInfo]:
    if service not in _BY_ID:
        raise ConnectorError(_INVALID)
    definitions = {
        "get_state": ("查看已配置设备的当前状态", {}, []),
        "set_power": ("设置已配置设备的电源，true 开、false 关，须审批", {"on": {"type": "boolean"}}, ["on"]),
        "list_directory": ("列出指定网盘目录，每次最多 100 项，续查传 next_start",
                           {"start": {"type": "integer", "minimum": 0}}, []),
        "list_notebooks": ("列出微信读书个人笔记本，续查传 next_sort",
                           {"last_sort": {"type": "integer", "minimum": 0}}, []),
        "search_notes": ("根据笔记本返回的 book_id 检索个人划线、想法和点评，最多返回 30 条",
                         {"book_id": {"type": "string", "minLength": 1, "maxLength": 128},
                          "keyword": {"type": "string", "minLength": 1, "maxLength": 100}}, ["book_id", "keyword"]),
    }
    spec = _BY_ID[service]
    result = []
    for name in (*spec.reads, *spec.writes):
        description, properties, required = definitions[name]
        result.append(McpToolInfo(name, description, {
            "type": "object", "properties": properties, "required": required, "additionalProperties": False,
        }))
    return result


def _request(host: str, path: str, *, port: int = 443, token: str = "", body: dict | None = None):
    # 直接连接且不跟随重定向，避免令牌经代理、跳转或请求日志泄露。
    headers = {"Accept": "application/json", "User-Agent": "dotClaw/1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    with closing(HTTPSConnection(host, port, timeout=15)) as conn:
        conn.request("GET" if body is None else "POST", path,
                     body=None if body is None else json.dumps(body).encode(), headers=headers)
        with conn.getresponse() as response:
            if response.status != 200 or "Content-Range" in response.headers:
                raise ConnectorError("服务请求未确认，请检查授权和服务状态")
            expected = response.length
            data = response.read(_LIMIT + 1)
            if len(data) > _LIMIT or expected is not None and len(data) != expected:
                raise ConnectorError(_BAD_DATA)
            return json.loads(data)


def _home(values: dict, name: str, args: dict) -> dict:
    instance = urlsplit(values["instance"])
    entity = values["entity_id"]
    options = {"port": instance.port or 443, "token": values["access_token"]}
    if name == "get_state" and not args:
        result = _request(instance.hostname, f"/api/states/{entity}", **options)
        if (not isinstance(result, dict) or result.get("entity_id") != entity
                or result.get("state") not in ("on", "off", "unknown", "unavailable")):
            raise ConnectorError(_BAD_DATA)
        return {"entity_id": entity, "state": result["state"]}
    if name != "set_power" or args.keys() != {"on"} or type(args["on"]) is not bool:
        raise ConnectorError(_INVALID)
    action = "turn_on" if args["on"] else "turn_off"
    domain = entity.split(".")[0]
    result = _request(instance.hostname, f"/api/services/{domain}/{action}", body={"entity_id": entity}, **options)
    # 服务调用可返回其他联动设备的变化。只确认请求，物理状态需另行查询。
    if not isinstance(result, list):
        raise ConnectorError(_BAD_DATA)
    return {"entity_id": entity, "requested": action, "accepted": True}


def _directory(values: dict, args: dict) -> dict:
    start = args.get("start", 0)
    if args.keys() - {"start"} or type(start) is not int or start < 0:
        raise ConnectorError(_INVALID)
    directory = values["directory"]
    query = urlencode({"method": "list", "access_token": values["access_token"], "dir": directory,
                       "order": "name", "start": start, "limit": 101})
    data = _request("pan.baidu.com", "/rest/2.0/xpan/file?" + query)
    if (not isinstance(data, dict) or data.get("errno") != 0 or not isinstance(data.get("list"), list)
            or len(data["list"]) > 101):
        raise ConnectorError(_BAD_DATA)
    items = []
    for row in data["list"]:
        filename = row.get("server_filename") if isinstance(row, dict) else None
        if (not isinstance(filename, str) or filename in ("", ".", "..") or re.search(r"[/\\\x00]", filename)
                or row.get("path") != directory.rstrip("/") + "/" + filename
                or row.get("isdir") not in (0, 1) or type(row.get("size")) is not int or row["size"] < 0):
            raise ConnectorError(_BAD_DATA)
        items.append({"name": filename, "directory": bool(row["isdir"]), "bytes": row["size"]})
    return {"items": items[:100], "next_start": start + 100 if len(items) > 100 else None}


def _gateway(key: str, api: str, **params) -> dict:
    data = _request("i.weread.qq.com", "/api/agent/gateway", token=key,
                    body={"api_name": api, "skill_version": "1.0.7", **params})
    if not isinstance(data, dict) or data.get("errcode", 0) != 0:
        raise ConnectorError(_BAD_DATA)
    return data


def _notebooks(key: str, args: dict) -> dict:
    cursor = args.get("last_sort", 0)
    if args.keys() - {"last_sort"} or type(cursor) is not int or cursor < 0:
        raise ConnectorError(_INVALID)
    page = _gateway(key, "/user/notebooks", count=20, **({"lastSort": cursor} if cursor else {}))
    books = page.get("books")
    if not isinstance(books, list) or page.get("hasMore") not in (0, 1):
        raise ConnectorError(_BAD_DATA)
    items = []
    for row in books:
        if (not isinstance(row, dict) or not isinstance(row.get("book"), dict)
                or not isinstance(row.get("bookId"), str) or not row["bookId"]
                or not isinstance(row["book"].get("title"), str)):
            raise ConnectorError(_BAD_DATA)
        items.append({"book_id": row["bookId"], "title": row["book"]["title"]})
    next_sort = None
    if page["hasMore"]:
        next_sort = books[-1].get("sort") if books else None
        if type(next_sort) is not int or next_sort <= 0 or next_sort == cursor:
            raise ConnectorError(_BAD_DATA)
    return {"items": items, "next_sort": next_sort}


def _notes(key: str, args: dict) -> dict:
    if (args.keys() != {"book_id", "keyword"} or not isinstance(args["book_id"], str)
            or not re.fullmatch(r"[\w.-]{1,128}", args["book_id"])
            or not isinstance(args["keyword"], str) or not args["keyword"].strip() or len(args["keyword"]) > 100):
        raise ConnectorError(_INVALID)
    book = args["book_id"]
    keyword = args["keyword"].strip().casefold()
    highlights = _gateway(key, "/book/bookmarklist", bookId=book).get("updated")
    if not isinstance(highlights, list):
        raise ConnectorError(_BAD_DATA)
    items = []
    for row in highlights:
        if not isinstance(row, dict) or row.get("bookId") != book or not isinstance(row.get("markText"), str):
            raise ConnectorError(_BAD_DATA)
        if keyword in row["markText"].casefold():
            items.append({"kind": "划线", "text": row["markText"]})
    # 两个接口的书籍参数大小写不同，个人想法使用独立游标。
    cursor = 0
    seen = {cursor}
    for _ in range(10):
        page = _gateway(key, "/review/list/mine", bookid=book, synckey=cursor, count=50)
        if not isinstance(page.get("reviews"), list) or page.get("hasMore") not in (0, 1):
            raise ConnectorError(_BAD_DATA)
        for row in page["reviews"]:
            review = row.get("review") if isinstance(row, dict) else None
            if not isinstance(review, dict) or not isinstance(review.get("content"), str):
                raise ConnectorError(_BAD_DATA)
            if keyword in review["content"].casefold():
                items.append({"kind": "想法或点评", "text": review["content"]})
        if not page["hasMore"]:
            return {"items": items[:30], "matches": len(items)}
        cursor = page.get("synckey")
        if not page["reviews"] or type(cursor) is not int or cursor in seen:
            raise ConnectorError(_BAD_DATA)
        seen.add(cursor)
    raise ConnectorError("该书个人想法超过十页，请改查其他笔记本")


async def call(service: str, values: dict[str, str], name: str, arguments: dict) -> dict:
    validate(service, values)
    if not isinstance(arguments, dict) or name not in (*_BY_ID[service].reads, *_BY_ID[service].writes):
        raise ConnectorError(_INVALID)
    try:
        if service == "home_assistant":
            return await asyncio.to_thread(_home, values, name, arguments)
        if service == "baidu_pan":
            return await asyncio.to_thread(_directory, values, arguments)
        read = _notebooks if name == "list_notebooks" else _notes
        return await asyncio.to_thread(read, values["api_key"], arguments)
    except (HTTPException, OSError, ValueError, RecursionError):
        raise ConnectorError("服务请求未确认，请检查网络、服务和授权") from None
