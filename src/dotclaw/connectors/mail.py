"""只读收件箱信头快照与独立授权的发信工具。"""

import asyncio
from email import policy
from email.errors import MessageError
from email.message import EmailMessage
from email.parser import BytesHeaderParser
import hashlib
import imaplib
import re
import smtplib
import ssl

from ..mcp.client import McpToolInfo
from .contracts import ConnectorError, Field, Spec

SPECS = (
    Spec("imap", "邮箱 IMAP / SMTP", "通信", "只读最近邮件的主题、发件人和日期。发信需另行授权并审批。", "native",
         fields=(
             Field("address", "邮箱地址"),
             Field("password", "客户端授权码或密码", secret=True),
             Field("limit", "收件箱最近封数（1–100）"),
             Field("imap_host", "IMAP 域名（TLS 993）", required=False,
                   hint="QQ、163、126、yeah.net 留空自动匹配。其他邮箱填写可信服务器域名。"),
             Field("smtp_host", "SMTP 域名（TLS 465）", required=False,
                   hint="自定义服务器发信时填写。仅填写可信域名，将使用同一授权码。"),
         ), reads=("read_inbox",), writes=("send_mail",), watch="read_inbox"),
)

_DOMAIN = r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}"
_ADDRESS = rf"[a-zA-Z0-9_+-]+(?:\.[a-zA-Z0-9_+-]+)*@{_DOMAIN}"
_PRESETS = {"qq.com", "163.com", "126.com", "yeah.net"}
_INCOMPLETE = "收件箱快照不完整或超限，请重试或缩小范围"


def _host(values: dict[str, str], protocol: str) -> str:
    domain = values["address"].split("@")[1].lower()
    if values.get("imap_host"):
        if not values.get(f"{protocol}_host"):
            raise ConnectorError("请先设置 SMTP 服务器域名")
        return values[f"{protocol}_host"]
    if domain not in _PRESETS or values.get("smtp_host"):
        raise ConnectorError("请设置 IMAP 服务器域名")
    return f"{protocol}.{domain}"


def validate(service: str, values: dict[str, str]) -> None:
    if (service != "imap" or not re.fullmatch(_ADDRESS, values.get("address", ""))
            or not re.fullmatch(r"[\x20-\x7e]+", values.get("password", ""))
            or not re.fullmatch(r"[1-9][0-9]?|100", values.get("limit", ""))):
        raise ConnectorError("请检查邮箱地址、授权码及收件箱封数")
    for key in ("imap_host", "smtp_host"):
        host = values.get(key)
        if host and (len(host) > 253 or not re.fullmatch(_DOMAIN, host)):
            raise ConnectorError("邮箱服务器只接受完整域名")
    _host(values, "imap")


def tools(service: str) -> list[McpToolInfo]:
    if service != "imap":
        raise ConnectorError("未知邮箱服务")
    return [
        McpToolInfo("read_inbox", "读取已设范围内的收件箱信头，不改变已读状态",
                    {"type": "object", "properties": {}, "additionalProperties": False}),
        McpToolInfo("send_mail", "向一个邮箱发送纯文本邮件，需写授权及审批", {
            "type": "object", "additionalProperties": False, "required": ["to", "subject", "body"],
            "properties": {
                "to": {"type": "string", "format": "email"},
                "subject": {"type": "string", "minLength": 1, "maxLength": 256},
                "body": {"type": "string", "minLength": 1, "maxLength": 100000},
            },
        }),
    ]


class _Inbox(imaplib.IMAP4_SSL):
    """在标准库按服务端声明长度分配信头前限制整批大小。"""

    remaining = 1024 * 1024

    def read(self, size):
        if size > 65536 or size > self.remaining:
            raise ConnectorError(_INCOMPLETE)
        self.remaining -= size
        return super().read(size)


def _snapshot(values: dict[str, str]) -> dict:
    with _Inbox(_host(values, "imap"), 993, ssl_context=ssl.create_default_context(), timeout=15) as client:
        client.login(values["address"], values["password"])
        if "ID" in client.capabilities:
            client.xatom("ID", '("name" "dotClaw")')
        status, counts = client.select("INBOX", readonly=True)
        _, epochs = client.response("UIDVALIDITY")
        if (status != "OK" or len(counts) != 1 or not (counts[0] or b"").isdigit()
                or len(epochs) != 1 or not re.fullmatch(rb"[1-9]\d{0,9}", epochs[0] or b"")):
            raise ConnectorError(_INCOMPLETE)
        count = int(counts[0])
        first = max(1, count - int(values["limit"]) + 1)
        if not count:
            return {"items": []}
        # 固定 EXAMINE 时刻的序号区间，拒绝并发删除造成的序号漂移。
        status, rows = client.fetch(f"{first}:{count}", "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
        if (status != "OK" or len(rows) != 2 * (count - first + 1)
                or client.response("EXPUNGE")[1] != [None]):
            raise ConnectorError(_INCOMPLETE)
        items = {}
        seen = set()
        for record, tail in zip(rows[::2], rows[1::2]):
            if not isinstance(record, tuple) or not isinstance(tail, bytes):
                raise ConnectorError(_INCOMPLETE)
            meta, raw = record
            seq = re.match(rb"^(\d+) \(", meta)
            size = re.search(rb"\{(\d+)\}$", meta)
            uids = re.findall(rb"\bUID ([1-9]\d{0,9})\b", meta + b" " + tail, re.I)
            if (not seq or not size or int(size[1]) != len(raw) or not tail.endswith(b")")
                    or b"BODY[HEADER.FIELDS " not in meta.upper() or len(uids) != 1 or uids[0] in seen
                    or not raw.endswith(b"\r\n\r\n")):
                raise ConnectorError(_INCOMPLETE)
            seen.add(uids[0])
            headers = BytesHeaderParser(policy=policy.default).parsebytes(raw)
            if headers.defects or not any(headers.get(k) for k in ("Subject", "From", "Date")):
                raise ConnectorError(_INCOMPLETE)
            items[int(seq[1])] = {
                "id": f"{epochs[0].decode()}:{uids[0].decode()}",
                "revision": hashlib.sha256(raw).hexdigest(),
                "title": str(headers.get("Subject") or "（无主题）"),
                "text": f"{headers.get('From', '')}\n{headers.get('Date', '')}".strip(),
            }
        if items.keys() != set(range(first, count + 1)):
            raise ConnectorError(_INCOMPLETE)
        return {"items": [items[i] for i in range(count, first - 1, -1)]}


def _send(values: dict[str, str], args: dict) -> dict:
    if (args.keys() != {"to", "subject", "body"}
            or not all(isinstance(v, str) and v.strip() for v in args.values())
            or not re.fullmatch(_ADDRESS, args["to"])
            or not re.fullmatch(r"[^\r\n\x00]{1,256}", args["subject"]) or len(args["body"]) > 100000):
        raise ConnectorError("请检查单个收件地址、主题和正文")
    message = EmailMessage()
    message["From"] = values["address"]
    message["To"] = args["to"]
    message["Subject"] = args["subject"]
    message.set_content(args["body"])
    with smtplib.SMTP_SSL(_host(values, "smtp"), 465, context=ssl.create_default_context(), timeout=15) as smtp:
        smtp.login(values["address"], values["password"])
        if smtp.send_message(message):
            raise ConnectorError("收件地址被拒绝")
    return {"sent": True}


async def call(service: str, values: dict[str, str], name: str, arguments: dict) -> dict:
    validate(service, values)
    try:
        if name == "read_inbox" and arguments == {}:
            return await asyncio.to_thread(_snapshot, values)
        if name == "send_mail" and isinstance(arguments, dict):
            return await asyncio.to_thread(_send, values, arguments)
        raise ConnectorError("未知邮箱操作或参数")
    except (OSError, imaplib.IMAP4.error, MessageError, ValueError, LookupError, EOFError):
        if name == "send_mail":
            raise ConnectorError("发信未确认，请核对后再决定是否重发") from None
        raise ConnectorError("收件箱读取失败，请检查服务、授权和邮件格式") from None
