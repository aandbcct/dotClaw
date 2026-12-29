"""固定公开 HTTPS 来源的订阅和网页快照。"""

import asyncio
from contextlib import closing
import hashlib
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from ipaddress import ip_address, ip_network
import re
import socket
from urllib.parse import quote, urlsplit
import xml.etree.ElementTree as ET

from ..mcp.client import McpToolInfo
from .contracts import ConnectorError, Field, Spec

_URL = Field("url", "公开 HTTPS 地址", hint="仅 443 端口，填写最终地址，不支持重定向或带登录信息的地址。")
SPECS = (
    Spec("rss", "RSS / Atom", "资讯", "读取当前完整订阅文档，最多 500 条，限 UTF-8。",
         "native", fields=(_URL,), reads=("read_feed",), watch="read_feed"),
    Spec("webpage", "网页变化", "资讯", "监测静态网页标题和正文文字变化，不执行脚本。",
         "native", fields=(_URL,), reads=("read_page",), watch="read_page"),
)
_LIMIT = 1024 * 1024
_INVALID = "来源格式错误、内容不完整或超限"
_PUBLIC = "请使用公开 HTTPS 地址，不允许内网、重定向或登录信息"
_ATOM = "{http://www.w3.org/2005/Atom}"


class PageReadInterrupted(ConnectorError):
    """请求可能已发送，传输结果不明确。"""


def _spec(service: str) -> Spec:
    for spec in SPECS:
        if spec.id == service:
            return spec
    raise ConnectorError("未知订阅或网页服务")


def tools(service: str) -> list[McpToolInfo]:
    spec = _spec(service)
    return [McpToolInfo(spec.watch, spec.description,
                        {"type": "object", "properties": {}, "additionalProperties": False})]


def validate(service: str, values: dict[str, str]) -> None:
    _spec(service)
    url = values.get("url", "")
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or parts.port not in (443, None)
                or parts.username is not None or parts.fragment or "%" in parts.netloc
                or re.search(r"[\s\x00-\x1f\x7f\\]", url)):
            raise ConnectorError(_PUBLIC)
    except ValueError:
        raise ConnectorError(_PUBLIC) from None


def _connect(address, timeout, source_address):
    # 一次解析，逐个验证，直接连接已核验的地址。TLS 仍按原域名认证。
    answers = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
    if not answers:
        raise ConnectorError(_PUBLIC)
    for _, _, _, _, endpoint in answers:
        ip = ip_address(endpoint[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved
                or ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo
                                        or ip in ip_network("64:ff9b::/96"))):
            raise ConnectorError(_PUBLIC)
    family, kind, proto, _, endpoint = answers[0]
    sock = socket.socket(family, kind, proto)
    try:
        sock.settimeout(timeout)
        sock.connect(endpoint)
    except OSError:
        sock.close()
        raise
    return sock


def _download(url: str) -> tuple[bytes, str, str]:
    parts = urlsplit(url)
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        path += "?" + quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    with closing(HTTPSConnection(parts.hostname.encode("idna").decode(), 443, timeout=15)) as conn:
        conn._create_connection = _connect
        conn.request("GET", path, headers={"Accept-Encoding": "identity", "User-Agent": "dotClaw/1"})
        with conn.getresponse() as response:
            # 不跟随任何 Location，也不把部分响应、连接中断或分页当成完整数据。
            if 300 <= response.status < 400:
                raise ConnectorError(_PUBLIC)
            headers = response.headers
            lengths = headers.get_all("Content-Length", [])
            transfers = headers.get_all("Transfer-Encoding", [])
            if (response.status != 200 or "Content-Range" in headers
                    or headers.get("Content-Encoding", "identity").lower() != "identity"
                    or any(re.search(r"""\brel\s*=\s*["']?next\b""", link, re.I)
                           for link in headers.get_all("Link", []))):
                raise ConnectorError(_INVALID)
            if transfers:
                if lengths or len(transfers) != 1 or transfers[0].lower() != "chunked":
                    raise ConnectorError(_INVALID)
            elif len(lengths) != 1 or not lengths[0].isdigit() or int(lengths[0]) > _LIMIT:
                raise ConnectorError(_INVALID)
            data = response.read(_LIMIT + 1)
            if not data or len(data) > _LIMIT or lengths and len(data) != int(lengths[0]):
                raise ConnectorError(_INVALID)
            return data, headers.get_content_type(), headers.get_content_charset("utf-8")


class _FeedTree(ET.TreeBuilder):
    """限制 XML 嵌套与节点数，避免小文件展开成过大的树。"""

    depth = 0
    count = 0
    expanded = 0

    def start(self, tag, attrs):
        self.depth += 1
        self.count += 1
        self.expanded += len(tag) + sum(map(len, attrs))
        if self.depth > 48 or self.count > 20000 or self.expanded > _LIMIT:
            raise ConnectorError(_INVALID)
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def _feed(data: bytes) -> dict:
    xml = data.decode("utf-8-sig")
    if "\x00" in xml or "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise ConnectorError(_INVALID)
    root = ET.fromstring(xml, parser=ET.XMLParser(target=_FeedTree()))
    if root.tag == "rss" and len(root.findall("channel")) == 1:
        channel = root.find("channel")
        prefix, entry = "", "item"
    elif root.tag == _ATOM + "feed":
        channel = root
        prefix, entry = _ATOM, _ATOM + "entry"
    else:
        raise ConnectorError(_INVALID)
    nodes = channel.findall(entry)
    if (len(nodes) > 500 or len(nodes) != sum(1 for e in root.iter() if e.tag.rsplit("}", 1)[-1] in ("item", "entry"))
            or not nodes and not (channel.findtext(prefix + "title") or "").strip()
            or any(e.get("rel", "").lower() == "next" for e in channel if e.tag in ("link", _ATOM + "link"))):
        raise ConnectorError(_INVALID)
    items = []
    seen = set()
    for node in nodes:
        key = (node.findtext(prefix + "id") if prefix else node.findtext("guid") or node.findtext("link"))
        key = (key or "").strip()
        title = (node.findtext(prefix + "title") or "").strip()
        content = node.find(prefix + "content" if prefix else "{http://purl.org/rss/1.0/modules/content/}encoded")
        if content is None:
            content = node.find(prefix + "summary" if prefix else "description")
        text = "".join(content.itertext()).strip() if content is not None else ""
        if not key or key in seen or not (title or text):
            raise ConnectorError(_INVALID)
        seen.add(key)
        node.tail = None
        items.append({"id": key, "revision": hashlib.sha256(ET.tostring(node, encoding="utf-8")).hexdigest(),
                      "title": title, "text": text})
    return {"items": items}


class _Page(HTMLParser):
    """仅提取静态文本，不访问页面中的链接或嵌入资源。"""

    def __init__(self):
        super().__init__()
        self.title = []
        self.body = []
        self.in_title = False
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template", "noscript"):
            self.hidden.append(tag)
        elif tag == "title":
            self.in_title = True

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()
        elif tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if not self.hidden:
            (self.title if self.in_title else self.body).append(data)


def _read(service: str, url: str) -> dict:
    data, mime, charset = _download(url)
    if service == "rss":
        return _feed(data)
    if mime not in ("text/html", "application/xhtml+xml", "text/plain"):
        raise ConnectorError(_INVALID)
    if charset.lower() not in {"utf-8", "utf8", "ascii", "us-ascii", "gbk", "gb2312", "gb18030",
                               "big5", "iso-8859-1", "windows-1252"}:
        raise ConnectorError(_INVALID)
    text = data.decode(charset)
    title = ""
    if mime != "text/plain":
        page = _Page()
        page.feed(text)
        page.close()
        if page.hidden or page.in_title:
            raise ConnectorError(_INVALID)
        title = " ".join(" ".join(page.title).split())
        text = " ".join(" ".join(page.body).split())
    if not text.strip():
        raise ConnectorError(_INVALID)
    return {"items": [{"id": hashlib.sha256(url.encode()).hexdigest(),
                       "revision": hashlib.sha256((title + "\0" + text).encode()).hexdigest(),
                       "title": title, "text": text}]}


async def call(service: str, values: dict[str, str], name: str, arguments: dict) -> dict:
    if name != _spec(service).watch or arguments != {}:
        raise ConnectorError("只能读取设置中指定的来源")
    validate(service, values)
    try:
        return await asyncio.to_thread(_read, service, values["url"])
    except (TimeoutError, ConnectionError, HTTPException) as error:
        raise PageReadInterrupted("来源传输中断，结果未知") from error
    except (OSError, ValueError, LookupError, ET.ParseError, AssertionError):
        raise ConnectorError("来源读取失败，请检查网络、地址和内容格式") from None
