"""工具投影和历史回查共用的敏感字段过滤。"""

import json
import re
from typing import cast
from urllib.parse import urlsplit

from dotclaw.runtime.domain.facts import JSONMap, JSONValue
from dotclaw.trace.redaction import CREDENTIAL_PATTERNS, REDACTED_MARKER, SENSITIVE_FIELD_NAMES

_PRIVATE = SENSITIVE_FIELD_NAMES | {
    "access_token", "refresh_token", "apikey", "client_secret", "private_key",
    "temporary_material", "temporary_materials",
}
BROWSER_APPROVALS = {"builtin.browser.authorize", "builtin.browser.confirm"}
FULL_ARGUMENT_APPROVALS = BROWSER_APPROVALS | {
    "builtin.process.execute", "builtin.files.write_text", "builtin.files.edit",
    "builtin.sandbox.import", "builtin.sandbox.execute", "builtin.sandbox.export",
}
_ASSIGNMENT = re.compile(
    r"""(?i)(?<![\w])(?:""" + "|".join(sorted(_PRIVATE)) +
    r""")["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,，;；。}]+)"""
)


def clean_tool_value(value: JSONValue) -> JSONValue:
    if isinstance(value, dict):
        return {
            key: REDACTED_MARKER if key.lower().replace("-", "_") in _PRIVATE else clean_tool_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [clean_tool_value(item) for item in value]
    if isinstance(value, str):
        for pattern in CREDENTIAL_PATTERNS:
            value = pattern.sub(REDACTED_MARKER, value)
        return _ASSIGNMENT.sub(REDACTED_MARKER, value)
    return value


def preview_url(url: str, *, explain_query: bool = True) -> str:
    """展示时隐藏查询值和片段，原始地址仍用于请求和审批绑定。"""
    try:
        parsed = urlsplit(url)
    except ValueError:
        # 失败调用的展示副本也可能带有无法解析的地址。
        return "无效网址"
    if parsed.username is not None:
        return "含凭据的网址已隐藏"
    target = clean_tool_value(parsed._replace(query="", fragment="").geturl())
    return f"{target}（含查询参数，值已隐藏）" if explain_query and parsed.query else str(target)


def display_tool_arguments(name: str, arguments: JSONMap) -> JSONMap:
    """仅生成工作台和命令行的展示副本，保留账本和模型调用参数。"""
    url = arguments.get("url")
    if name in ("builtin.web.read", "builtin.web.download") and isinstance(url, str):
        arguments = {**arguments, "url": preview_url(url, explain_query=False)}
    if name == "builtin.tools.authorize" and not arguments:
        # 明确标出只读列举，区别于整份调用参数缺失。
        return {"template": None}
    cleaned = cast(JSONMap, clean_tool_value(arguments))
    if name in FULL_ARGUMENT_APPROVALS and cleaned != arguments:
        # 不能用已被脱敏替换的操作详情批准原调用。
        return {}
    return cleaned


def clean_tool_output(content: str) -> tuple[str, JSONValue]:
    if content.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(content)
        except (ValueError, RecursionError):
            # 工具也可返回以括号开头的普通文本。
            pass
        else:
            cleaned = clean_tool_value(value)
            return (content if cleaned == value else json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))), cleaned
    text = cast(str, clean_tool_value(content))
    return text, text
