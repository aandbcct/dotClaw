"""本地只读检索、账单汇总和中国节假日。"""

import asyncio
import csv
from datetime import date
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

from ..mcp.client import McpToolInfo
from .contracts import ConnectorError, Field, Spec

_NOTICE = "https://www.beijing.gov.cn/cs/gncs/zcwj/202603/t20260327_4568275.html"
_BROWSERS = {"edge": "Microsoft/Edge", "chrome": "Google/Chrome"}
SPECS = (
    Spec("everything", "Everything", "本机", "仅在授权目录内按文件名关键词检索，最多 30 项。",
         "native", fields=(Field("root", "本机目录绝对路径",
                                 hint=r"请先启动 Everything，将官方 es.exe 放在 %ProgramFiles%\Everything 下。"),),
         reads=("search_files",), help_url="https://www.voidtools.com/support/everything/command_line_interface/"),
    *(Spec(browser + "_bookmarks", browser.title() + " 书签", "本机",
           "只读指定配置的 Bookmarks 文件，最多 30 条网页书签，不读取历史记录。",
           "native", fields=(Field("profile", "浏览器配置目录名", hint="例如 Default 或 Profile 1"),),
           reads=("search_bookmarks",)) for browser in _BROWSERS),
    *(Spec(service, label + "账单", "生活", "仅汇总导出文件中标记为收入、支出的金额，按原列统计，不抵扣退款。",
           "native", fields=(Field("file", "本机 CSV 绝对路径",
                                   hint="限 16 MiB，UTF-8 或 GB18030。XLSX 请先另存为 CSV。"),),
           reads=("bill_summary",)) for service, label in (("alipay_bill", "支付宝"), ("wechat_bill", "微信"))),
    Spec("cn_holidays", "中国节假日", "生活", "按国务院办公厅通知查询 2026 年放假、补班和一般工作日。",
         "native", reads=("check_date",), help_url=_NOTICE),
)
_BY_ID = {spec.id: spec for spec in SPECS}
_INVALID = "本机连接器参数无效"
_FILE_ERROR = "请检查授权路径、文件格式和大小"
_LIMIT = 16 * 1024 * 1024


def _spec(service: str) -> Spec:
    if service not in _BY_ID:
        raise ConnectorError(_INVALID)
    return _BY_ID[service]


def tools(service: str) -> list[McpToolInfo]:
    spec = _spec(service)
    name = spec.reads[0]
    properties = {}
    if name == "check_date":
        properties["date"] = {"type": "string", "format": "date", "description": "2026-MM-DD"}
    elif name.startswith("search_"):
        properties["query"] = {"type": "string", "minLength": 1, "maxLength": 100,
                               "description": "关键词，Everything 仅支持文字、数字、空格、点、下划线和内部连字符"}
    return [McpToolInfo(name, spec.description, {"type": "object", "properties": properties,
                                                "required": list(properties), "additionalProperties": False})]


def _local(path: Path) -> Path:
    # 拒绝网络路径、设备名、备用数据流及中途重定向到其他位置的链接。
    if (not path.is_absolute() or path.drive.startswith("\\") or ".." in path.parts
            or any(":" in part or (os.name == "nt" and os.path.isreserved(part)) for part in path.parts[1:])
            or path.resolve(strict=True) != path):
        raise ConnectorError(_FILE_ERROR)
    return path


def _es() -> Path:
    if os.name != "nt" or not os.environ.get("ProgramFiles"):
        raise ConnectorError("Everything 需要 Windows 和官方 es.exe")
    return _local(Path(os.environ["ProgramFiles"]) / "Everything" / "es.exe")


def _scope(service: str, values: dict[str, str]) -> Path | None:
    spec = _spec(service)
    if set(values) != {field.key for field in spec.fields}:
        raise ConnectorError(_INVALID)
    if service == "cn_holidays":
        return None
    if service == "everything":
        root = _local(Path(values["root"]))
        if not root.is_dir() or not _es().is_file():
            raise ConnectorError("请检查授权目录和 Everything 命令行程序")
        return root
    if service.endswith("_bookmarks"):
        profile = values["profile"]
        if not re.fullmatch(r"Default|Profile [1-9][0-9]*", profile) or not os.environ.get("LOCALAPPDATA"):
            raise ConnectorError("请使用本机浏览器配置名 Default 或 Profile 数字")
        browser = _BROWSERS[service.removesuffix("_bookmarks")]
        path = Path(os.environ["LOCALAPPDATA"]) / browser / "User Data" / profile / "Bookmarks"
    else:
        path = Path(values["file"])
        if path.suffix.lower() != ".csv":
            raise ConnectorError(_FILE_ERROR)
    if not _local(path).is_file() or path.stat().st_size > _LIMIT:
        raise ConnectorError(_FILE_ERROR)
    return path


def validate(service: str, values: dict[str, str]) -> None:
    try:
        _scope(service, values)
    except (OSError, ValueError):
        raise ConnectorError(_FILE_ERROR) from None


def _search(root: Path, query: str) -> dict:
    # 独立参数传递，禁止 ES 开关、搜索函数、通配符及逻辑运算符。
    if not re.fullmatch(r"[\w.][\w.-]*(?: +[\w.][\w.-]*)*", query):
        raise ConnectorError(_INVALID)
    command = [str(_es()), "-n", "30", "-timeout", "3000", "-full-path",
               "-path", str(root), "-search", query]
    try:
        output = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=8, check=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        lines = output.stdout.decode("utf-8-sig").splitlines()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise ConnectorError("Everything 检索失败，请检查本机服务和命令行程序") from None
    items = []
    for line in lines[:30]:
        path = Path(line)
        # 先检查词法范围，避免对越界结果做文件系统访问。
        if path != root and path.is_relative_to(root) and ".." not in path.parts:
            if _local(path).is_relative_to(root):
                items.append(str(path.relative_to(root)))
    return {"items": items}


def _bookmarks(data: bytes, query: str) -> dict:
    roots = json.loads(data.decode("utf-8-sig"))["roots"]
    if not isinstance(roots, dict):
        raise ConnectorError(_FILE_ERROR)
    pending = list(roots.values())
    items = []
    while pending and len(items) < 30:
        node = pending.pop()
        if node["type"] == "folder":
            pending.extend(node["children"])
        elif node["type"] == "url":
            title, url = node["name"], node["url"]
            if not isinstance(title, str) or not isinstance(url, str):
                raise ConnectorError(_FILE_ERROR)
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
                continue
            link = parts._replace(query="", fragment="").geturl()
            if query.casefold() in (title + " " + link).casefold():
                items.append({"title": title, "url": link})
    return {"items": items}


def _summary(service: str, data: bytes) -> dict:
    try:
        content = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = data.decode("gb18030")
    rows = csv.reader(io.StringIO(content, newline=""), strict=True)
    status = "交易状态" if service == "alipay_bill" else "当前状态"
    for row in rows:
        header = [cell.strip().replace("（", "(").replace("）", ")") for cell in row]
        if {"交易时间", "收/支", "金额(元)", status}.issubset(header):
            direction, amount = header.index("收/支"), header.index("金额(元)")
            break
    else:
        raise ConnectorError(_FILE_ERROR)
    totals = {"收入": Decimal(0), "支出": Decimal(0)}
    counted = excluded = 0
    for row in rows:
        if not any(cell.strip() for cell in row):
            continue
        kind = row[direction].strip()
        if kind in ("不计收支", "不计入收支", "其他", "/"):
            excluded += 1
            continue
        value = row[amount].strip().removeprefix("¥").removeprefix("￥").strip()
        if kind not in totals or not re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,2})?", value):
            raise ConnectorError(_FILE_ERROR)
        totals[kind] += Decimal(value)
        counted += 1
    return {"income_yuan": format(totals["收入"], ".2f"), "expense_yuan": format(totals["支出"], ".2f"),
            "counted": counted, "excluded": excluded}


def _calendar(value: str) -> dict:
    # 国办发明电〔2025〕7号，日期按月日编码。
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise ConnectorError(_INVALID) from None
    if day.year != 2026 or day.isoformat() != value:
        raise ConnectorError("仅支持 2026 年，日期格式为 YYYY-MM-DD")
    number = day.month * 100 + day.day
    status = "周末" if day.weekday() >= 5 else "工作日"
    if number in (104, 214, 228, 509, 920, 1010):
        status = "补班"
    for start, end, name in ((101, 103, "元旦"), (215, 223, "春节"), (404, 406, "清明节"),
                             (501, 505, "劳动节"), (619, 621, "端午节"), (925, 927, "中秋节"),
                             (1001, 1007, "国庆节")):
        if start <= number <= end:
            status = name + "放假"
    return {"date": value, "status": status, "workday": status in ("工作日", "补班"), "source": _NOTICE}


def _read(service: str, values: dict[str, str], name: str, arguments: dict) -> dict:
    try:
        path = _scope(service, values)
        if name == "check_date":
            return _calendar(arguments["date"])
        if name == "search_files":
            return _search(path, arguments["query"].strip())
        with path.open("rb") as stream:
            data = stream.read(_LIMIT + 1)
        if len(data) > _LIMIT:
            raise ConnectorError(_FILE_ERROR)
        if name == "search_bookmarks":
            return _bookmarks(data, arguments["query"].strip())
        return _summary(service, data)
    except (OSError, ValueError, csv.Error, IndexError, KeyError, TypeError, RecursionError):
        raise ConnectorError(_FILE_ERROR) from None


async def call(service: str, values: dict[str, str], name: str, arguments: dict) -> dict:
    tool = tools(service)[0]
    if (name != tool.name or not isinstance(arguments, dict) or set(arguments) != set(tool.input_schema["required"])
            or any(not isinstance(v, str) or not v.strip() or len(v) > 100 for v in arguments.values())):
        raise ConnectorError(_INVALID)
    return await asyncio.to_thread(_read, service, values, name, arguments)
