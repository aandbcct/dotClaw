"""工具投影和历史回查共用的敏感字段过滤。"""

import json
import re
from typing import cast

from dotclaw.runtime.domain.facts import JSONValue
from dotclaw.trace.redaction import CREDENTIAL_PATTERNS, REDACTED_MARKER, SENSITIVE_FIELD_NAMES

_PRIVATE = SENSITIVE_FIELD_NAMES | {
    "access_token", "refresh_token", "apikey", "client_secret", "private_key",
    "temporary_material", "temporary_materials",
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
