"""旧运行文件与冻结请求的唯一迁移编解码边界。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..application.dto import RunRequest, run_request_from_dict
from ..domain.facts import JSONMap, JSONValue, require_json_map
from ..domain.facts import RunOrigin, RunOriginKind, get_integer
from ..domain.scope import ExecutionBinding, RunProfile, RunScope, RunScopeKind


@dataclass(frozen=True)
class LegacyBinding:
    """迁移清单给单个旧 Run 提供的显式归属映射。"""

    session_id: str
    scope: RunScope
    projection_session_id: str | None
    profile: RunProfile | None
    execution_binding: ExecutionBinding | None
    profile_source: str | None

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> LegacyBinding:
        expected = {"schema_version", "session_id", "scope", "projection_session_id", "profile", "execution_binding", "profile_source"}
        if set(data) != expected or data.get("schema_version") != 1:
            raise ValueError("legacy_binding.json 结构不匹配")
        session_id = data["session_id"]
        projection_session_id = data["projection_session_id"]
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("legacy_binding.session_id 必须非空")
        if projection_session_id is not None and (not isinstance(projection_session_id, str) or not projection_session_id):
            raise ValueError("legacy_binding.projection_session_id 必须非空或 null")
        raw_profile = data.get("profile")
        profile = None if raw_profile is None else RunProfile.from_dict(require_json_map(raw_profile))
        raw_binding = data.get("execution_binding")
        execution_binding = None if raw_binding is None else ExecutionBinding.from_dict(require_json_map(raw_binding))
        profile_source = data.get("profile_source")
        if ((profile_source is not None and (not isinstance(profile_source, str) or profile_source not in {"run_policy", "configured_legacy_plan"}))
                or (profile is None) != (profile_source is None)):
            raise ValueError("legacy_binding profile/source 不一致")
        return cls(session_id, RunScope.from_dict(require_json_map(data.get("scope"))), projection_session_id,
                   profile, execution_binding, profile_source)

    def to_dict(self) -> JSONMap:
        return {"schema_version": 1, "session_id": self.session_id, "scope": self.scope.to_dict(),
                "projection_session_id": self.projection_session_id,
                "profile": None if self.profile is None else self.profile.to_dict(),
                "execution_binding": None if self.execution_binding is None else self.execution_binding.to_dict(),
                "profile_source": self.profile_source}


def decode_legacy_run(data: JSONMap, binding: LegacyBinding) -> JSONMap:
    """按相邻映射恢复 v4 运行摘要，不改动其余历史事实。"""
    if data.get("version", 4) != 4 or data.get("session_id") != binding.session_id:
        raise ValueError("旧 run.json 与 legacy_binding 不匹配")
    mapped: JSONMap = dict(data)
    mapped.pop("session_id")
    mapped.setdefault("origin", {"kind": "user", "reference_id": None})
    mapped["version"] = 5
    mapped["scope"] = binding.scope.to_dict()
    mapped["projection_session_id"] = binding.projection_session_id
    mapped["profile"] = None if binding.profile is None else binding.profile.to_dict()
    mapped["execution_binding"] = None if binding.execution_binding is None else binding.execution_binding.to_dict()
    raw_intent = mapped.get("success_commit_intent")
    if raw_intent is not None:
        intent = require_json_map(raw_intent)
        if intent.get("session_id") != binding.session_id:
            raise ValueError("旧成功提交意图与 legacy_binding 不匹配")
        intent.pop("session_id")
        intent["projection_session_id"] = binding.projection_session_id
    return mapped


def decode_legacy_success_commit(data: JSONMap, binding: LegacyBinding) -> JSONMap:
    """在内存中将旧成功意图映射为新控制载荷，源文件保持原字节。"""
    expected = {"version", "run", "completed_event", "success_intent"}
    if set(data) != expected or data.get("version") != 4:
        raise ValueError("旧成功提交意图字段不匹配")
    intent = require_json_map(data["success_intent"])
    if intent.get("session_id") != binding.session_id:
        raise ValueError("旧成功提交意图与 legacy_binding 不匹配")
    mapped_intent = dict(intent)
    mapped_intent.pop("session_id")
    mapped_intent["projection_session_id"] = binding.projection_session_id
    return {"storage_version": 5, "run": decode_legacy_run(require_json_map(data["run"]), binding),
            "completed_event": decode_legacy_event(require_json_map(data["completed_event"]), binding),
            "success_intent": mapped_intent}


def decode_legacy_cancellation(data: JSONMap, binding: LegacyBinding) -> JSONMap:
    """在内存中映射旧取消账本和意图；不改动旧文件。"""
    mapped = dict(data)
    if "request" in mapped:
        record = dict(mapped)
        request = require_json_map(record["request"])
        if request.get("session_id") is not None and request.get("session_id") != binding.session_id:
            raise ValueError("旧取消请求与 legacy_binding 不匹配")
        mapped_request = dict(request)
        mapped_request.pop("session_id", None)
        mapped_request["scope"] = binding.scope.to_dict()
        record["request"] = mapped_request
        record["storage_version"] = 5
        return record
    if set(mapped) != {"version", "request_id", "run", "events", "approval_ids", "settled_record"}:
        raise ValueError("旧取消提交意图字段不匹配")
    mapped["storage_version"] = 5
    mapped["run"] = decode_legacy_run(require_json_map(mapped["run"]), binding)
    raw_events = mapped["events"]
    if not isinstance(raw_events, list):
        raise ValueError("旧取消提交 events 必须是数组")
    mapped["events"] = [decode_legacy_event(require_json_map(event), binding) for event in raw_events]
    settled = decode_legacy_cancellation(require_json_map(mapped["settled_record"]), binding)
    settled.pop("storage_version", None)
    mapped["settled_record"] = settled
    return mapped


def decode_legacy_checkpoint(data: JSONMap, binding: LegacyBinding) -> JSONMap:
    """映射旧检查点及其冻结请求，来源画像只能取自显式绑定。"""
    if data.get("version", 4) != 4 or data.get("session_id") != binding.session_id:
        raise ValueError("旧 checkpoint.json 与 legacy_binding 不匹配")
    mapped = dict(data)
    mapped.pop("session_id")
    mapped["scope"] = binding.scope.to_dict()
    mapped["version"] = 5
    mapped["profile"] = None if binding.profile is None else binding.profile.to_dict()
    mapped["execution_binding"] = None if binding.execution_binding is None else binding.execution_binding.to_dict()
    pending = require_json_map(mapped.get("pending"))
    prepared = pending.get("prepared_request")
    if prepared is not None:
        if binding.profile is None:
            raise ValueError("旧准备检查点缺少迁移画像")
        request = decode_legacy_run_request(require_json_map(prepared), binding, binding.profile, binding.execution_binding)
        pending["prepared_request"] = {"storage_version": 5, **request.to_dict()}
    return mapped


def decode_legacy_tool_ledger(data: JSONMap, binding: LegacyBinding) -> JSONMap:
    """映射旧工具账本的 typed projection 内容，保留独立 schema_version。"""
    if data.get("session_id") != binding.session_id:
        raise ValueError("旧工具账本与 legacy_binding 不匹配")
    mapped = dict(data)
    mapped.pop("session_id")
    mapped["scope"] = binding.scope.to_dict()
    pending_value = mapped.get("pending_projection")
    if pending_value is not None:
        pending = require_json_map(pending_value)
        for key in ("run", "base_run"):
            if pending.get(key) is not None:
                pending[key] = decode_legacy_run(require_json_map(pending[key]), binding)
        for key in ("checkpoint", "base_checkpoint"):
            if pending.get(key) is not None:
                pending[key] = decode_legacy_checkpoint(require_json_map(pending[key]), binding)
        if pending.get("approval") is not None:
            approval = require_json_map(pending["approval"])
            if approval.get("session_id") != binding.session_id:
                raise ValueError("旧工具审批与 legacy_binding 不匹配")
            normalized_approval = dict(approval)
            normalized_approval.pop("session_id")
            normalized_approval["scope"] = binding.scope.to_dict()
            pending["approval"] = normalized_approval
        raw_events = pending.get("events")
        if raw_events is not None:
            if not isinstance(raw_events, list):
                raise ValueError("旧工具投影事件必须是数组")
            pending["events"] = [decode_legacy_event(require_json_map(event), binding) for event in raw_events]
    return mapped


def decode_legacy_event(data: JSONMap, binding: LegacyBinding) -> JSONMap:
    """在内存中映射归属，并保留旧事件可省略字段的读取语义。"""
    if "scope" in data or "storage_version" in data:
        raise ValueError("旧运行事件意外包含新格式字段")
    mapped = dict(data)
    mapped.setdefault("message_ids", [])
    mapped.setdefault("summary", "")
    mapped.setdefault("data", {})
    mapped["scope"] = binding.scope.to_dict()
    mapped["storage_version"] = 5
    return mapped


def decode_legacy_approval(data: JSONMap, binding: LegacyBinding) -> JSONMap:
    """按关联运行的迁移绑定映射审批，拒绝从 session 名称猜测归属。"""
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or session_id != binding.session_id or data.get("run_id") is None:
        raise ValueError("旧审批与关联运行的 legacy_binding 不匹配")
    mapped = dict(data)
    mapped.pop("session_id")
    mapped["scope"] = binding.scope.to_dict()
    mapped["storage_version"] = 5
    return mapped


def decode_legacy_run_request(
    data: JSONMap,
    binding: LegacyBinding,
    profile: RunProfile,
    execution_binding: ExecutionBinding | None,
) -> RunRequest:
    """按迁移清单恢复旧冻结请求，不从旧 session_id 推断运行归属。"""
    expected = {"session_id", "lease_id", "agent_id", "user_message", "conversation", "parent_run_id", "root_run_id",
                "run_id", "model_id", "delegation_task_id", "origin"}
    if set(data) not in (expected - {"origin"}, expected):
        raise ValueError("旧冻结请求字段不匹配")
    conversation = require_json_map(data.get("conversation"))
    if set(conversation) != {"session_id", "messages", "version", "compressed_history"}:
        raise ValueError("旧冻结会话字段不匹配")
    if data.get("session_id") != binding.session_id or conversation.get("session_id") != binding.session_id:
        raise ValueError("旧冻结请求 session_id 与 legacy_binding 不一致")
    raw_origin: JSONValue | None = data.get("origin")
    origin = {"kind": "user", "reference_id": None} if raw_origin is None else raw_origin
    if not isinstance(origin, dict):
        raise ValueError("旧冻结请求 origin 必须是对象")
    parsed_origin = RunOrigin.from_value(origin)
    if parsed_origin.kind is RunOriginKind.ASSISTANT_FOLLOWUP:
        if (binding.scope.kind is not RunScopeKind.ASSISTANT or binding.scope.owner_id != "personal"
                or binding.scope.context_id != f"followup:{parsed_origin.reference_id}"
                or binding.projection_session_id is not None):
            raise ValueError("跟进冻结请求与显式归属映射不一致")
    new_conversation = {key: value for key, value in conversation.items() if key != "session_id"}
    mapped: JSONMap = {
        "scope": binding.scope.to_dict(),
        "lease_id": data["lease_id"],
        "agent_id": data["agent_id"],
        "user_message": data["user_message"],
        "input_snapshot": new_conversation,
        "profile": profile.to_dict(),
        "projection_session_id": binding.projection_session_id,
        "execution_binding": None if execution_binding is None else execution_binding.to_dict(),
        "parent_run_id": data.get("parent_run_id"),
        "root_run_id": data.get("root_run_id"),
        "run_id": data["run_id"],
        "model_id": data["model_id"],
        "delegation_task_id": data.get("delegation_task_id"),
        "origin": origin,
    }
    return run_request_from_dict(mapped)
