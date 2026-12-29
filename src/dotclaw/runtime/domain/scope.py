"""运行归属与受信执行策略的领域值对象。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Mapping


class WorkFrozen(ValueError):
    """持久的工作归属或代次已不允许启动新操作。"""


class RunScopeKind(StrEnum):
    """运行所属的业务范围类别。"""

    SESSION = "session"
    ASSISTANT = "assistant"
    BACKGROUND = "background"


@dataclass(frozen=True)
class RunScope:
    """唯一确定运行归属、互斥范围和上下文所有者的三元组。"""

    kind: RunScopeKind
    owner_id: str
    context_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, RunScopeKind):
            raise ValueError("scope.kind 必须是 RunScopeKind")
        if not isinstance(self.owner_id, str) or not self.owner_id or not isinstance(self.context_id, str) or not self.context_id:
            raise ValueError("scope.owner_id 和 context_id 必须非空")

    @property
    def key(self) -> str:
        """返回三元组字段明确、无拼接碰撞的规范 JSON 键。"""
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True)

    def to_dict(self) -> dict[str, str]:
        """序列化归属值。"""
        return {"kind": self.kind.value, "owner_id": self.owner_id, "context_id": self.context_id}

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> RunScope:
        """严格读取归属值，拒绝未知或缺失字段。"""
        if set(value) != {"kind", "owner_id", "context_id"}:
            raise ValueError("RunScope 字段不匹配")
        kind, owner_id, context_id = value["kind"], value["owner_id"], value["context_id"]
        if not all(isinstance(item, str) for item in (kind, owner_id, context_id)):
            raise ValueError("RunScope 字段必须为字符串")
        return cls(RunScopeKind(kind), owner_id, context_id)


@dataclass(frozen=True)
class RunProfile:
    """由可信适配器冻结的上下文范围、系统说明和执行上限。"""

    context_slots: tuple[str, ...]
    system_instructions: str
    max_iterations: int
    allow_model_fallback: bool

    def __post_init__(self) -> None:
        if not isinstance(self.context_slots, tuple) or any(not isinstance(item, str) or not item for item in self.context_slots) or len(set(self.context_slots)) != len(self.context_slots):
            raise ValueError("profile.context_slots 必须为非空且无重复标识")
        if not isinstance(self.system_instructions, str):
            raise ValueError("profile.system_instructions 必须为字符串")
        if not isinstance(self.max_iterations, int) or isinstance(self.max_iterations, bool) or self.max_iterations <= 0:
            raise ValueError("profile.max_iterations 必须为正整数")
        if not isinstance(self.allow_model_fallback, bool):
            raise ValueError("profile.allow_model_fallback 必须为布尔值")

    def to_dict(self) -> dict[str, object]:
        return {"context_slots": list(self.context_slots), "system_instructions": self.system_instructions,
                "max_iterations": self.max_iterations, "allow_model_fallback": self.allow_model_fallback}

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> RunProfile:
        if set(value) != {"context_slots", "system_instructions", "max_iterations", "allow_model_fallback"}:
            raise ValueError("RunProfile 字段不匹配")
        slots, instructions, iterations, fallback = (value["context_slots"], value["system_instructions"],
                                                       value["max_iterations"], value["allow_model_fallback"])
        if not isinstance(slots, list) or not all(isinstance(item, str) for item in slots):
            raise ValueError("profile.context_slots 必须是字符串数组")
        if not isinstance(instructions, str) or not isinstance(iterations, int) or isinstance(iterations, bool) or not isinstance(fallback, bool):
            raise ValueError("RunProfile 字段类型无效")
        return cls(tuple(slots), instructions, iterations, fallback)


@dataclass(frozen=True)
class ExecutionBinding:
    """由受信适配器冻结的工具及文件执行范围。"""

    workspace_root: str | None
    artifact_root: str | None
    allowed_tool_names: tuple[str, ...]
    credential_refs: tuple[str, ...]
    file_guard_required: bool
    policy_ceiling: tuple[tuple[str, str], ...] = ()
    sandbox_id: str | None = None

    def __post_init__(self) -> None:
        if self.sandbox_id is not None and (
            not isinstance(self.sandbox_id, str) or not re.fullmatch("[0-9a-f]{32}", self.sandbox_id)
        ):
            raise ValueError("沙箱任务标识必须是 32 位十六进制字符串")
        if ((self.workspace_root is not None and not isinstance(self.workspace_root, str))
                or (self.artifact_root is not None and not isinstance(self.artifact_root, str))):
            raise ValueError("执行绑定根目录必须是字符串或 null")
        if not isinstance(self.allowed_tool_names, tuple) or not isinstance(self.credential_refs, tuple):
            raise ValueError("执行绑定名单必须是不可变元组")
        if any(not isinstance(item, str) or not item for item in self.allowed_tool_names + self.credential_refs):
            raise ValueError("执行绑定标识不能为空")
        if len(set(self.allowed_tool_names)) != len(self.allowed_tool_names) or len(set(self.credential_refs)) != len(self.credential_refs):
            raise ValueError("执行绑定列表不能重复")
        if not isinstance(self.file_guard_required, bool):
            raise ValueError("file_guard_required 必须为布尔值")
        if (not isinstance(self.policy_ceiling, tuple)
                or any(not isinstance(item, tuple) or len(item) != 2
                       or not all(isinstance(value, str) and value for value in item)
                       for item in self.policy_ceiling)
                or len({item[0] for item in self.policy_ceiling}) != len(self.policy_ceiling)):
            raise ValueError("policy_ceiling 必须是按档案唯一的字符串对元组")
        if any(decision not in {"allow", "ask", "deny"} for _, decision in self.policy_ceiling):
            raise ValueError("policy_ceiling 决策无效")

    def to_dict(self) -> dict[str, object]:
        return {"workspace_root": self.workspace_root, "artifact_root": self.artifact_root,
                "allowed_tool_names": list(self.allowed_tool_names), "credential_refs": list(self.credential_refs),
                "file_guard_required": self.file_guard_required,
                "policy_ceiling": [list(item) for item in self.policy_ceiling],
                **({"sandbox_id": self.sandbox_id} if self.sandbox_id is not None else {})}

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> ExecutionBinding:
        if set(value) - {"sandbox_id"} not in ({"workspace_root", "artifact_root", "allowed_tool_names", "credential_refs", "file_guard_required"},
                              {"workspace_root", "artifact_root", "allowed_tool_names", "credential_refs", "file_guard_required", "policy_ceiling"}):
            raise ValueError("ExecutionBinding 字段不匹配")
        workspace, artifacts = value["workspace_root"], value["artifact_root"]
        tools, credentials, guard = value["allowed_tool_names"], value["credential_refs"], value["file_guard_required"]
        ceiling = value.get("policy_ceiling", [])
        if (workspace is not None and not isinstance(workspace, str)) or (artifacts is not None and not isinstance(artifacts, str)):
            raise ValueError("执行绑定根目录必须为字符串或 null")
        if not isinstance(tools, list) or not all(isinstance(item, str) for item in tools):
            raise ValueError("allowed_tool_names 必须为字符串数组")
        if (not isinstance(credentials, list) or not all(isinstance(item, str) for item in credentials)
                or not isinstance(guard, bool) or not isinstance(ceiling, list)
                or any(not isinstance(item, list) or len(item) != 2
                       or not all(isinstance(part, str) for part in item) for item in ceiling)):
            raise ValueError("ExecutionBinding 字段类型无效")
        sandbox_id = value.get("sandbox_id")
        if "sandbox_id" in value and not isinstance(sandbox_id, str):
            raise ValueError("沙箱任务标识类型无效")
        return cls(workspace, artifacts, tuple(tools), tuple(credentials), guard, tuple(tuple(item) for item in ceiling),
                   sandbox_id)
