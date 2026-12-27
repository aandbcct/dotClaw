"""在运行文件边界按字段外置大工具正文，不改变领域对象。"""

from __future__ import annotations

import json
import re
from hashlib import sha256
from pathlib import Path

from ..domain.events import RunEventType
from ..domain.facts import JSONMap, JSONValue, RunErrorCode, RunMessageKind, require_json_map
from ._file_support import RunStorageFileName, write_text_atomic

_LIMIT = 16 * 1024
_REFS = "_tool_payloads_v1"
_TOOL_ERRORS = (RunErrorCode.TOOL_FAILURE, RunErrorCode.TOOL_OUTCOME_UNCERTAIN,
                RunErrorCode.TOOL_RECOVERY_RETRY_EXHAUSTED)
_Location = tuple[str | int, ...]


def _body_path(directory: Path, digest: str) -> Path:
    path = directory / "results" / digest
    if path.resolve() != path:
        raise ValueError("工具正文路径不能经链接重定向")
    return path


def _read_body(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise ValueError(f"工具正文不可用：{path.name}，{error}") from error
    if sha256(raw).hexdigest() != path.name:
        raise ValueError(f"工具正文摘要不匹配：{path.name}")
    return raw.decode("utf-8")


def encode_tool_payloads(path: Path, payload: JSONMap) -> JSONMap:
    """先原子保存正文，调用方再按既有协议提交包含引用的容器。"""
    refs: JSONMap = {}
    _transform(path, payload, refs, writing=True)
    if refs:
        payload[_REFS] = refs
    return payload


def restore_tool_payloads(path: Path, payload: JSONMap) -> None:
    """只信任容器顶层的字段索引，旧内联数据和参数内的同名键没有引用语义。"""
    if _REFS not in payload:
        return
    refs = require_json_map(payload.pop(_REFS))
    if not refs:
        raise ValueError("工具正文引用表为空")
    _transform(path, payload, refs, writing=False)
    if refs:
        raise ValueError("工具正文引用位置无效")


def _transform(path: Path, payload: JSONMap, refs: JSONMap, *, writing: bool) -> None:
    # 读写共用同一组允许的位置。参数和事件 data 由领域对象直接持有，必须复制后替换。
    bodies: dict[str, str] = {}

    def text(value: JSONValue, location: _Location) -> JSONValue:
        if writing:
            if not isinstance(value, str):
                return value
            raw = value.encode("utf-8")
            if len(raw) <= _LIMIT:
                return value
            digest = sha256(raw).hexdigest()
            if digest not in bodies:
                target = _body_path(path.parent, digest)
                if target.exists():
                    _read_body(target)
                else:
                    write_text_atomic(target, value)
                bodies[digest] = value
            refs[json.dumps(location)] = digest
            return None
        key = json.dumps(location)
        if key not in refs:
            return value
        digest = refs.pop(key)
        if value is not None or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("工具正文引用格式错误")
        if digest not in bodies:
            bodies[digest] = _read_body(_body_path(path.parent, digest))
        return bodies[digest]

    def arguments(value: JSONValue, location: _Location) -> JSONValue:
        if isinstance(value, dict):
            return {k: arguments(v, (*location, k)) for k, v in value.items()}
        if isinstance(value, list):
            return [arguments(v, (*location, i)) for i, v in enumerate(value)]
        return text(value, location)

    def calls(items: JSONValue, location: _Location) -> None:
        if isinstance(items, list):
            for i, item in enumerate(items):
                call = require_json_map(item)
                if "arguments" in call:
                    call["arguments"] = arguments(call["arguments"], (*location, i, "arguments"))

    def messages(container: JSONMap, location: _Location) -> None:
        items = container.get("messages")
        if isinstance(items, list):
            for i, item in enumerate(items):
                message = require_json_map(item)
                prefix = (*location, "messages", i)
                if message.get("kind") in (RunMessageKind.TOOL_RESULT, RunMessageKind.DELEGATION_RESULT):
                    message["content"] = text(message.get("content"), (*prefix, "content"))
                calls(message.get("tool_calls"), (*prefix, "tool_calls"))

    def event(item: JSONMap, location: _Location) -> None:
        data = item.get("data")
        if not isinstance(data, dict):
            return
        if item.get("event_type") == RunEventType.RUN_FAILED and data.get("error_code") in _TOOL_ERRORS:
            item["summary"] = text(item.get("summary"), (*location, "summary"))
            return
        if item.get("event_type") == RunEventType.TOOL_COMPLETED:
            field = "error_summary"
        elif item.get("event_type") == RunEventType.TOOL_RECOVERY_BLOCKED:
            field = "reason"
        else:
            return
        if field in data:
            item["data"] = {**data, field: text(data[field], (*location, "data", field))}

    def error(item: JSONValue, location: _Location) -> None:
        if isinstance(item, dict) and "message" in item:
            item["message"] = text(item["message"], (*location, "message"))

    def run_error(run: JSONValue, location: _Location) -> None:
        if isinstance(run, dict) and isinstance(detail := run.get("error"), dict) and detail.get("code") in _TOOL_ERRORS:
            error(detail, (*location, "error"))

    if path.name == RunStorageFileName.RUN:
        run_error(payload, ())
    elif path.name == RunStorageFileName.MESSAGES:
        messages(payload, ())
    elif path.name == RunStorageFileName.EVENTS:
        event(payload, ())
    elif path.name == RunStorageFileName.TOOL_CALLS:
        records = payload.get("calls")
        if isinstance(records, list):
            for i, item in enumerate(records):
                record = require_json_map(item)
                prefix = ("calls", i)
                call = require_json_map(record.get("call"))
                if "arguments" in call:
                    call["arguments"] = arguments(call["arguments"], (*prefix, "call", "arguments"))
                error(record.get("last_error"), (*prefix, "last_error"))
                if "uncertainty_reason" in record:
                    record["uncertainty_reason"] = text(record["uncertainty_reason"], (*prefix, "uncertainty_reason"))
                result = record.get("result")
                if isinstance(result, dict):
                    result["output"] = text(result.get("output"), (*prefix, "result", "output"))
                    error(result.get("error"), (*prefix, "result", "error"))
        pending = payload.get("pending_projection")
        if isinstance(pending, dict):
            for name in ("run", "base_run"):
                run_error(pending.get(name), ("pending_projection", name))
            messages(pending, ("pending_projection",))
            events = pending.get("events")
            if isinstance(events, list):
                for i, item in enumerate(events):
                    event(require_json_map(item), ("pending_projection", "events", i))
            for name in ("checkpoint", "base_checkpoint"):
                checkpoint = pending.get(name)
                if isinstance(checkpoint, dict) and isinstance(state := checkpoint.get("pending"), dict):
                    if isinstance(items := state.get("tool_calls"), list):
                        copied = [require_json_map(item).copy() for item in items]
                        checkpoint["pending"] = {**state, "tool_calls": copied}
                        calls(copied, ("pending_projection", name, "pending", "tool_calls"))
