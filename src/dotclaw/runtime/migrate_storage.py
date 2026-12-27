"""旧 Runtime 文件的离线扫描、备份与原字节迁移命令。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import uuid
from contextlib import ExitStack, closing
from pathlib import Path

import yaml

from ..config.settings import load_config
from ..agent.identity import load_agent_config
from ..orchestration.registry import AgentRegistry
from ..context.plan_resolver import build_context_plan_from_registry
from ..common.utils import validate_path_segment
from .adapters._file_support import load_json_map, migration_deletion, write_json_atomic
from .adapters.approval_repository import _approval_from_dict, check_approval_identity
from .adapters.legacy_codec import (LegacyBinding, decode_legacy_approval, decode_legacy_cancellation,
                                    decode_legacy_checkpoint, decode_legacy_event, decode_legacy_run,
                                    decode_legacy_run_request, decode_legacy_success_commit,
                                    decode_legacy_tool_ledger)
from .adapters.checkpoint_repository import _checkpoint_from_dict
from .adapters.run_repository import (_agent_run_from_dict, _cancellation_intent_from_dict,
                                      _cancellation_record_from_dict, _run_event_from_dict,
                                      _run_message_from_dict, _success_commit_intent_from_dict)
from .domain.context import context_version_from_dict
from .domain.facts import ApprovalStatus, JSONMap, get_integer, get_string, require_json_map
from .domain.scope import ExecutionBinding, RunProfile, RunScope, RunScopeKind
from .domain.context import ContextOwner
from .domain.tool_recovery import ToolCallLedger
from .domain.state import Ended
from .domain.cancellation import CancellationPhase


def _digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _backup_database(source: Path, destination: Path) -> None:
    """通过 SQLite backup API 复制一致的业务数据库快照。"""
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as source_connection:
        with sqlite3.connect(destination) as destination_connection:
            source_connection.backup(destination_connection)


def _inside(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _legacy_binding(session_id: str, run: JSONMap, run_dir: Path, project_root: Path,
                    *, published: bool = False) -> LegacyBinding:
    origin = run.get("origin", {"kind": "user", "reference_id": None})
    if not isinstance(origin, dict):
        raise ValueError(f"{run_dir}: origin 必须是对象")
    if origin.get("kind") == "assistant_followup":
        check_id = origin.get("reference_id")
        if not isinstance(check_id, str) or not check_id:
            raise ValueError(f"{run_dir}: 跟进运行缺少 check_id")
        scope = RunScope(RunScopeKind.ASSISTANT, "personal", f"followup:{check_id}")
        projection_session_id = None
        execution_binding = ExecutionBinding(None, None, (), (), False)
    elif session_id == "personal-assistant":
        scope = RunScope(RunScopeKind.ASSISTANT, "personal", f"chat:{session_id}")
        projection_session_id = session_id
        execution_binding = None
    else:
        scope = RunScope(RunScopeKind.SESSION, session_id, session_id)
        projection_session_id = session_id
        execution_binding = None

    checkpoint_path = run_dir / "checkpoint.json"
    has_commit_intent = any((run_dir / name).is_file() for name in ("success_commit.json", "cancel_commit.json"))
    needs_profile = not _is_ended(run) and not has_commit_intent
    if checkpoint_path.is_file():
        checkpoint = load_json_map(checkpoint_path)
        pending = checkpoint.get("pending")
        needs_profile = needs_profile or (isinstance(pending, dict) and "prepared_request" in pending)
    profile = None
    profile_source = None
    raw_policy = run.get("policy")
    if isinstance(raw_policy, dict):
        policy_data = raw_policy.get("policy_data")
        if isinstance(policy_data, dict) and isinstance(policy_data.get("system_prompt"), str) and policy_data["system_prompt"]:
            active_version = run.get("active_context_version")
            slots: tuple[str, ...]
            if active_version is None:
                slots = ()
                if needs_profile:
                    if published:
                        # 离线时使用迁移当时冻结的槽位，不能按现有角色卡重算或打开副本外的配置。
                        path = project_root / "runs" / run_dir.name / "legacy_binding.json"
                        saved = LegacyBinding.from_dict(load_json_map(path))
                        if saved.profile is None:
                            raise ValueError("旧运行缺少冻结的上下文槽位")
                        slots = saved.profile.context_slots
                    else:
                        slots = _configured_context_slots(run, project_root)
                    profile_source = "configured_legacy_plan"
            else:
                slots = ()
            messages_path = run_dir / "messages.json"
            if active_version is not None and messages_path.is_file():
                messages = load_json_map(messages_path)
                versions = messages.get("context_versions", [])
                if isinstance(versions, list):
                    version = next((item for item in versions if isinstance(item, dict) and item.get("version") == active_version), None)
                    if version is not None and isinstance(version.get("slots"), list):
                        slot_ids = []
                        for item in version["slots"]:
                            if not isinstance(item, dict) or not isinstance(item.get("slot_id"), str) or not item["slot_id"]:
                                raise ValueError(f"{run_dir}: 活动 ContextVersion slot 字段无效")
                            slot_ids.append(item["slot_id"])
                        slots = tuple(slot_ids)
                    else:
                        raise ValueError(f"{run_dir}: 活动 ContextVersion 不存在或 slots 损坏")
                else:
                    raise ValueError(f"{run_dir}: messages.json context_versions 格式无效")
            elif active_version is not None:
                raise ValueError(f"{run_dir}: 活动 ContextVersion 缺少 messages.json")
            if active_version is not None or needs_profile:
                max_iterations = raw_policy.get("max_iterations")
                if not isinstance(max_iterations, int) or isinstance(max_iterations, bool) or max_iterations <= 0:
                    raise ValueError(f"{run_dir}: 旧 policy 缺少有效 max_iterations")
                allow_fallback = policy_data.get("allow_model_fallback", True)
                if not isinstance(allow_fallback, bool):
                    raise ValueError(f"{run_dir}: 旧 policy allow_model_fallback 类型无效")
                profile = RunProfile(slots, policy_data["system_prompt"], max_iterations, allow_fallback)
                if active_version is not None:
                    profile_source = "run_policy"
    if needs_profile and profile is None:
        raise ValueError(f"{run_dir}: 需要恢复的运行缺少策略或可解析的 Context Plan")
    return LegacyBinding(session_id, scope, projection_session_id, profile, execution_binding, profile_source)


def _configured_context_slots(run: JSONMap, project_root: Path) -> tuple[str, ...]:
    """复用指定 Agent 的旧 Context Plan 配置，不加载任何 Slot 内容。"""
    agent_id = run.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id:
        raise ValueError("旧运行缺少 agent_id，无法解析 Context Plan")
    identity_path = project_root / ".dotclaw" / "agentConfig" / f"{agent_id}.yaml"
    if not identity_path.is_file():
        raise FileNotFoundError(f"缺少旧运行身份配置：{identity_path}")
    if not isinstance(yaml.safe_load(identity_path.read_text(encoding="utf-8")) or {}, dict):
        raise ValueError(f"旧运行身份配置必须是映射：{identity_path}")
    identity = load_agent_config(agent_id, identity_path)
    if identity.agent_id != agent_id:
        raise ValueError(f"身份配置 agent_id 与旧运行不一致：{identity_path}")
    registry = AgentRegistry()
    registry.register(identity)
    configuration = build_context_plan_from_registry(registry)
    owner_keys = ((ContextOwner.AGENT, agent_id), (ContextOwner.GLOBAL, "global"),
                  (ContextOwner.SCOPE, "legacy-session"), (ContextOwner.RUN, str(run.get("run_id", ""))))
    slot_ids: list[str] = []
    assistant_slots = {"identity", "tools", "conversation", "history_compressions", "run_messages", "assistant_context"}
    for owner, owner_key in owner_keys:
        for slot_id in configuration.enabled_slot_ids(owner, owner_key):
            if agent_id == "personal-assistant":
                if slot_id not in assistant_slots:
                    continue
            elif slot_id == "assistant_context":
                continue
            if slot_id not in slot_ids:
                slot_ids.append(slot_id)
    return tuple(slot_ids)


def _is_ended(run: JSONMap) -> bool:
    state = run.get("state")
    if not isinstance(state, dict):
        return False
    mode = state.get("mode")
    return isinstance(mode, dict) and mode.get("type") == "ended"


def _scan(session_root: Path, project_root: Path, *, published: bool = False,
          retired_approvals: frozenset[str] = frozenset()
          ) -> tuple[list[tuple[Path, str, JSONMap, LegacyBinding]], list[Path], list[Path]]:
    sessions: list[Path] = []
    runs: list[tuple[Path, str, JSONMap, LegacyBinding]] = []
    approvals: list[Path] = []
    run_ids: set[str] = set()
    for session_dir in sorted(path for path in session_root.iterdir() if path.is_dir()):
        if published and not (session_dir / "agent_runs").exists():
            continue
        session_path = session_dir / "session.json"
        if not session_path.is_file():
            if (session_dir / "agent_runs").exists():
                raise ValueError(f"旧运行目录缺少 session.json：{session_dir}")
            continue
        session = load_json_map(session_path)
        session_id = session.get("id")
        if not isinstance(session_id, str) or session_id != session_dir.name:
            raise ValueError(f"{session_path}: session id 与目录不一致")
        validate_path_segment(session_id, "session_id")
        sessions.append(session_dir)
        old_runs = session_dir / "agent_runs"
        if not old_runs.is_dir():
            continue
        for run_dir in sorted(path for path in old_runs.iterdir() if path.is_dir()):
            run_path = run_dir / "run.json"
            run = load_json_map(run_path)
            run_id = run.get("run_id")
            if not isinstance(run_id, str) or run_id != run_dir.name or run_id in run_ids:
                raise ValueError(f"{run_path}: run_id 缺失、不匹配或重复")
            validate_path_segment(run_id, "run_id")
            if run.get("session_id") != session_id or run.get("version") != 4:
                raise ValueError(f"{run_path}: 不是匹配的旧 v4 运行")
            run_ids.add(run_id)
            binding = _legacy_binding(session_id, run, run_dir, project_root, published=published)
            runs.append((run_dir, session_id, run, binding))
    known_run_ids = {str(run[2]["run_id"]) for run in runs}
    for _, _, run, _ in runs:
        parent_id = run.get("parent_run_id")
        if parent_id is not None and parent_id not in known_run_ids:
            raise ValueError(f"{run['run_id']}: parent_run_id 不存在")
    approval_root = session_root / "approvals"
    if approval_root.is_dir():
        approval_ids: set[str] = set()
        bindings_by_run = {str(run[2]["run_id"]): run[3] for run in runs}
        for approval_path in sorted(approval_root.glob("*.json")):
            if approval_path.stem in retired_approvals:
                continue
            approval = load_json_map(approval_path)
            approval_id = approval.get("approval_id")
            if not isinstance(approval_id, str) or approval_id != approval_path.stem or approval_id in approval_ids:
                raise ValueError(f"{approval_path}: approval_id 缺失、不匹配或重复")
            approval_run_id = approval.get("run_id")
            binding = bindings_by_run.get(approval_run_id) if isinstance(approval_run_id, str) else None
            if binding is None:
                raise ValueError(f"{approval_path}: 审批关联的运行不存在")
            record = _approval_from_dict(decode_legacy_approval(approval, binding))
            if binding is None or record.scope != binding.scope:
                raise ValueError(f"{approval_path}: 审批缺少一致的运行归属")
            approval_ids.add(approval_id)
            approvals.append(approval_path)
    return runs, sessions, approvals


def _validate_legacy_payloads(
    runs: list[tuple[Path, str, JSONMap, LegacyBinding]], approvals: list[Path],
) -> None:
    """只在内存中完整解析旧运行载荷；check 与 apply 共用此校验。"""
    bindings = {str(run[2]["run_id"]): run[3] for run in runs}
    for run_dir, _, raw_run, binding in runs:
        _agent_run_from_dict(decode_legacy_run(raw_run, binding))
        checkpoint_path = run_dir / "checkpoint.json"
        if checkpoint_path.is_file():
            _checkpoint_from_dict(decode_legacy_checkpoint(load_json_map(checkpoint_path), binding))
        messages_path = run_dir / "messages.json"
        if messages_path.is_file():
            messages = load_json_map(messages_path)
            if (set(messages) != {"version", "run_id", "context_versions", "messages"}
                    or messages.get("version") != 4 or messages.get("run_id") != raw_run["run_id"]):
                raise ValueError(f"{messages_path}: 旧 messages.json 版本或运行标识不匹配")
            if not isinstance(messages["messages"], list) or not isinstance(messages["context_versions"], list):
                raise ValueError(f"{messages_path}: messages/context_versions 必须是数组")
            for item in messages["messages"]:
                _run_message_from_dict(require_json_map(item))
            for item in messages["context_versions"]:
                context_version_from_dict(require_json_map(item))
        events_path = run_dir / "events.jsonl"
        if events_path.is_file():
            for line in events_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    event = _run_event_from_dict(decode_legacy_event(require_json_map(json.loads(line)), binding))
                    if (event.run_id, event.scope) != (raw_run["run_id"], binding.scope):
                        raise ValueError(f"{events_path}: 事件归属不匹配")
        ledger_path = run_dir / "tool_calls.json"
        if ledger_path.is_file():
            ToolCallLedger.from_dict(decode_legacy_tool_ledger(load_json_map(ledger_path), binding))
        cancellation_path = run_dir / "cancellation.json"
        if cancellation_path.is_file():
            cancellation_record = decode_legacy_cancellation(load_json_map(cancellation_path), binding)
            cancellation_record.pop("storage_version")
            _cancellation_record_from_dict(cancellation_record)
        cancel_commit_path = run_dir / "cancel_commit.json"
        if cancel_commit_path.is_file():
            _cancellation_intent_from_dict(decode_legacy_cancellation(load_json_map(cancel_commit_path), binding))
        success_commit_path = run_dir / "success_commit.json"
        if success_commit_path.is_file():
            _success_commit_intent_from_dict(decode_legacy_success_commit(load_json_map(success_commit_path), binding))
    for approval_path in approvals:
        approval = load_json_map(approval_path)
        run_id = approval.get("run_id")
        if not isinstance(run_id, str) or run_id not in bindings:
            raise ValueError(f"{approval_path}: 审批关联运行不存在")
        _approval_from_dict(decode_legacy_approval(approval, bindings[run_id]))


def _verify_followup_bindings(database: Path, runs: list[tuple[Path, str, JSONMap, LegacyBinding]]) -> None:
    """用检查记录的当前请求或历史尝试身份核验已创建的跟进运行。"""
    followups = [item for item in runs if item[2].get("origin", {}).get("kind") == "assistant_followup"]
    if not followups:
        return
    if not database.is_file():
        raise FileNotFoundError("存在跟进运行但业务 SQLite 文件缺失")
    from ..operations.integrity import readonly_db, snapshot_db
    from ..operations.inventory import group, trusted_path

    # WAL 库仅指定只读仍可能在原位置创建共享内存。核对主文件和日志，只在私有副本打开 SQLite。
    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        paths = group(database)
        before = {p: _digest(p) for p in paths if trusted_path(p).is_file()}
        snapshot = Path(temp) / "business"
        snapshot_db(database, snapshot)
        if before != {p: _digest(p) for p in paths if trusted_path(p).is_file()}:
            raise ValueError("跟进检查期间业务数据库已变化，请停写后重新核对")
        connection = stack.enter_context(closing(readonly_db(snapshot)))
        for run_dir, _, run, binding in followups:
            check_id = run["origin"].get("reference_id")
            row = connection.execute(
                "SELECT id, run_id, request_json, attempts_json, attempt FROM followup_checks WHERE id = ?",
                (check_id,),
            ).fetchone()
            if row is None:
                if not _is_ended(run):
                    raise ValueError(f"{run_dir}: 未决跟进运行缺少可核验的 followup_checks")
                continue
            if row[0] != check_id or not isinstance(row[3], str):
                raise ValueError(f"{run_dir}: followup_checks 记录损坏")
            attempts = json.loads(row[3])
            if not isinstance(attempts, list):
                raise ValueError(f"{run_dir}: followup_checks.attempts_json 必须是数组")
            attempt = next((item for item in attempts if isinstance(item, dict) and item.get("run_id") == run["run_id"]), None)
            if attempt is None:
                raise ValueError(f"{run_dir}: 旧运行不属于该检查记录的当前或历史尝试")
            if row[1] == run["run_id"]:
                if attempt.get("attempt") != row[4]:
                    raise ValueError(f"{run_dir}: 当前尝试序号与检查记录不一致")
                if not isinstance(row[2], str) or binding.profile is None:
                    raise ValueError(f"{run_dir}: 当前跟进冻结请求缺少可解码内容或画像")
                request_payload = json.loads(row[2])
                if not isinstance(request_payload, dict):
                    raise ValueError(f"{run_dir}: 当前跟进冻结请求必须是对象")
                request = decode_legacy_run_request(request_payload, binding, binding.profile, binding.execution_binding)
                if request.run_id != run["run_id"] or request.origin.reference_id != check_id or not request.lease_id:
                    raise ValueError(f"{run_dir}: 当前请求的 run_id、check_id 或 lease_id 不一致")


def migrate(config_path: str, apply: bool) -> JSONMap:
    config_file = Path(config_path).resolve()
    if not config_file.is_file():
        raise FileNotFoundError(f"配置文件不存在：{config_file}")
    project_root = config_file.parent
    config = load_config(config_file)
    session_root = Path(config.session.directory)
    runtime_root = Path(config.runtime.directory)
    database = Path(config.personal_tasks.database_path)
    session_root = session_root if session_root.is_absolute() else project_root / session_root
    runtime_root = runtime_root if runtime_root.is_absolute() else project_root / runtime_root
    database = database if database.is_absolute() else project_root / database
    session_root, runtime_root, database = session_root.resolve(), runtime_root.resolve(), database.resolve()
    if not apply:
        return _migrate_resolved(project_root, session_root, runtime_root, database, False)
    from ..bootstrap.storage_lock import acquire_storage
    from ..operations.inventory import Installation, checked_database, require_idle
    from ..operations.restore import verify_publication

    install = Installation.from_config(config, project_root, config_file)
    with acquire_storage(checked_database(database)) as owner:
        require_idle(database)
        install.claim_resources(owner)
        verify_publication(install, owner, consume=True)
        return _migrate_resolved(project_root, session_root, runtime_root, database, True)


def _legacy_hashes(runs: list[tuple[Path, str, JSONMap, LegacyBinding]],
                   approval_files: list[Path]) -> tuple[dict, dict]:
    run_hashes = {run[2]["run_id"]: {p.name: _digest(p) for p in sorted(run[0].iterdir()) if p.is_file()} for run in runs}
    approval_hashes = {path.stem: _digest(path) for path in approval_files}
    return run_hashes, approval_hashes


def _verify_published(runtime_root: Path, runs: list[tuple[Path, str, JSONMap, LegacyBinding]],
                      approval_files: list[Path], approval_hashes: dict) -> None:
    """重复迁移和离线校验共用发布规则。终态收尾可清理，仍需的归属和载荷不得丢失。"""
    from .adapters.checkpoint_repository import CheckpointRepositoryAdapter
    from .adapters.run_repository import RunRepositoryAdapter
    published_runs = RunRepositoryAdapter(runtime_root)
    published_checkpoints = CheckpointRepositoryAdapter(runtime_root)
    bindings_by_run = {str(item[2]["run_id"]): item[3] for item in runs}
    for run_dir, _, raw_run, binding in runs:
        target = runtime_root / "runs" / str(raw_run["run_id"])
        if not target.is_dir() or LegacyBinding.from_dict(load_json_map(target / "legacy_binding.json")) != binding:
            raise ValueError(f"已发布运行缺失或归属清单不一致：{raw_run['run_id']}")
        missing_files: list[str] = []
        for file_path in run_dir.iterdir():
            if not file_path.is_file():
                continue
            published_file = target / file_path.name
            if not published_file.is_file():
                missing_files.append(file_path.name)
                continue
            if _digest(published_file) != _digest(file_path):
                payload = load_json_map(published_file) if published_file.suffix == ".json" else None
                if file_path.name in {"run.json", "messages.json", "checkpoint.json"}:
                    if payload is None or payload.get("version") != 5:
                        raise ValueError(f"已发布文件既非原始字节也非 v5 容器：{published_file}")
                elif file_path.name in {"cancellation.json", "cancel_commit.json", "success_commit.json"}:
                    if payload is None or payload.get("storage_version") != 5:
                        raise ValueError(f"已发布控制文件既非原始字节也非 v5 载荷：{published_file}")
                elif file_path.name == "tool_calls.json":
                    if payload is None or "scope" not in payload:
                        raise ValueError(f"已发布工具账本既非原始字节也非新归属载荷：{published_file}")
                elif file_path.name == "events.jsonl":
                    old_bytes = file_path.read_bytes()
                    published_bytes = published_file.read_bytes()
                    suffix = published_bytes[len(old_bytes):] if published_bytes.startswith(old_bytes) else b""
                    if (not published_bytes.startswith(old_bytes)
                            or any(require_json_map(json.loads(line))["storage_version"] != 5
                                   for line in suffix.decode("utf-8").splitlines() if line.strip())):
                        raise ValueError(f"已发布事件既非原始字节也非 v5 载荷：{published_file}")
                else:
                    raise ValueError(f"未识别运行文件被修改：{published_file}")
        run_value = published_runs._load_run_sync(binding.scope, str(raw_run["run_id"]))
        if run_value is None:
            raise ValueError(f"已发布运行无法解码：{raw_run['run_id']}")
        terminal = isinstance(run_value.state.mode, Ended)
        cleanable = {"checkpoint.json", "success_commit.json", "cancel_commit.json"}
        if any(name not in cleanable or not terminal for name in missing_files):
            raise ValueError(f"已发布运行存在不允许清理的缺失文件：{raw_run['run_id']} {missing_files}")
        if missing_files and run_value.success_commit_intent is not None:
            raise ValueError(f"已发布运行仍引用未决成功提交：{raw_run['run_id']}")
        published_runs._load_messages_sync(binding.scope, run_value.run_id)
        published_runs._load_events_sync(binding.scope, run_value.run_id)
        published_runs._load_context_versions_sync(binding.scope, run_value.run_id)
        published_runs._load_tool_ledger_sync(binding.scope, run_value.run_id)
        cancellation_record = published_runs._load_cancellation_sync(binding.scope, run_value.run_id)
        if ("cancel_commit.json" in missing_files and cancellation_record is not None
                and cancellation_record.phase is not CancellationPhase.SETTLED):
            raise ValueError(f"已发布运行仍有未完成的取消收尾：{run_value.run_id}")
        published_runs._load_cancellation_intent_sync(binding.scope, run_value.run_id)
        published_runs._load_success_commit_intent_sync(binding.scope, run_value.run_id)
        published_checkpoints._load_sync(binding.scope, run_value.run_id)
    for approval_path in approval_files:
        target_approval = runtime_root / "approvals" / approval_path.name
        if not target_approval.is_file():
            raise ValueError(f"已发布审批缺失：{target_approval}")
        approval_payload = load_json_map(target_approval)
        if (_digest(target_approval) != approval_hashes[approval_path.stem]
                and approval_payload.get("storage_version") != 5):
            raise ValueError(f"已发布审批既非原始字节也非 v5 载荷：{target_approval}")
        # 消费审批可以升级载荷和状态，审批归属不能迁到同一会话的另一运行。
        original = load_json_map(approval_path)
        binding = bindings_by_run[get_string(original, "run_id")]
        previous = _approval_from_dict(original, binding)
        record = _approval_from_dict(approval_payload, binding)
        check_approval_identity(previous, record)
        if ((previous.decision is not None and previous.decision != record.decision)
                or (previous.status != ApprovalStatus.PENDING and previous.status != record.status)):
            raise ValueError(f"已发布审批不能丢弃或改写原决议：{target_approval}")


def _remaining_migration(session_root: Path, runtime_root: Path, manifest: JSONMap) -> tuple[JSONMap, frozenset[str]]:
    """原迁移清单只读。缺少删除凭证或仅一端删除，仍按迁移损坏处理。"""
    retired: dict[str, str] = {}
    records = runtime_root / "migration_deletions"
    if not records.is_dir():
        return manifest, frozenset()
    if any(records.glob("*.pending")):
        raise ValueError("迁移运行删除未完成")
    digest = _digest(runtime_root / "migration_manifest.json")
    runs = require_json_map(manifest["run_hashes"]).copy()
    approvals = require_json_map(manifest["approval_hashes"]).copy()
    for path in records.glob("*.json"):
        record = load_json_map(path)
        session = validate_path_segment(get_string(record, "session_id"), "session_id")
        run = validate_path_segment(path.stem, "run_id")
        if (run not in runs or record != migration_deletion(digest, session, run)
                or (session_root / session).exists() or (runtime_root / "runs" / run).exists()):
            raise ValueError("迁移运行删除未完成或凭证不一致")
        retired[run] = session
        del runs[run]
    # 会话删除不会移走旧版扁平审批源。只跳过原始字节未变、发布端也已删除的那一条。
    ignored: set[str] = set()
    for path in (session_root / "approvals").glob("*.json"):
        original = load_json_map(path)
        run = get_string(original, "run_id")
        if run not in retired:
            continue
        if (original.get("session_id") != retired[run] or approvals.get(path.stem) != _digest(path)
                or (runtime_root / "approvals" / path.name).exists()):
            raise ValueError("已删除迁移运行的原审批不一致")
        ignored.add(path.stem)
        del approvals[path.stem]
    return {**manifest, "run_hashes": runs, "approval_hashes": approvals,
            "run_count": get_integer(manifest, "run_count") - len(retired),
            "approval_count": get_integer(manifest, "approval_count") - len(ignored),
            "session_count": get_integer(manifest, "session_count") - len(set(retired.values()))}, frozenset(ignored)


def verify_migrated_backup(session_root: Path, runtime_root: Path, database: Path) -> None:
    """只读核对调用方指定的旧源、迁移清单及已发布记录。绝不按清单提供的路径打开文件。"""
    path = runtime_root / "migration_manifest.json"
    if not path.is_file():
        if (runtime_root / "migration_deletions").exists():
            raise ValueError("删除凭证缺少原迁移清单")
        if any((session_root / "approvals").glob("*.json")):
            raise ValueError("旧审批缺少迁移清单")
        return
    manifest, retired = _remaining_migration(session_root, runtime_root, load_json_map(path))
    runs, _, approvals = (_scan(session_root, runtime_root, published=True, retired_approvals=retired)
                          if session_root.is_dir() else ([], [], []))
    source_runs, source_approvals = _legacy_hashes(runs, approvals)
    if (manifest.get("run_count") != len(runs) or manifest.get("approval_count") != len(approvals)
            or manifest["run_hashes"] != source_runs or manifest["approval_hashes"] != source_approvals):
        raise ValueError("旧运行或审批与迁移清单不一致")
    _verify_followup_bindings(database, runs)
    _validate_legacy_payloads(runs, approvals)
    _verify_published(runtime_root, runs, approvals, source_approvals)


def _migrate_resolved(project_root: Path, session_root: Path, runtime_root: Path, database: Path, apply: bool) -> JSONMap:
    """写模式从扫描到核验或发布结束持续持锁，检查模式不触碰锁文件。"""
    if _inside(runtime_root, session_root) or _inside(session_root, runtime_root):
        raise ValueError("旧 Session 根和目标 Runtime 根不能嵌套")
    if not session_root.is_dir():
        raise FileNotFoundError(f"旧 Session 根不存在：{session_root}")
    manifest_path = runtime_root / "migration_manifest.json"
    original = load_json_map(manifest_path) if manifest_path.is_file() else None
    remaining, retired = (_remaining_migration(session_root, runtime_root, original)
                          if original is not None else ({}, frozenset()))
    runs, session_dirs, approval_files = _scan(session_root, project_root, retired_approvals=retired)
    _verify_followup_bindings(database, runs)
    _validate_legacy_payloads(runs, approval_files)
    run_hashes, approval_hashes = _legacy_hashes(runs, approval_files)
    summary: JSONMap = {"schema_version": 1, "session_count": len(session_dirs), "run_count": len(runs),
                        "approval_count": len(approval_files), "run_hashes": run_hashes,
                        "approval_hashes": approval_hashes,
                        "database_files": ({path.name: _digest(path) for path in (database, Path(str(database) + "-wal"), Path(str(database) + "-shm")) if path.is_file()}),
                        "source_root": str(session_root), "target_root": str(runtime_root)}
    if not apply:
        return summary
    if runtime_root.exists():
        if original is not None:
            if (isinstance(remaining.get("database_files"), dict)
                    and all(remaining.get(key) == value for key, value in summary.items()
                            if key != "database_files")):
                _verify_published(runtime_root, runs, approval_files, approval_hashes)
                return original
            raise FileExistsError("目标 Runtime 已有迁移清单，但输入不一致；拒绝覆盖")
        raise FileExistsError("目标 Runtime 已存在且没有完成清单；拒绝覆盖")
    backup = runtime_root.with_name(runtime_root.name + ".backup-" + uuid.uuid4().hex)
    staging = runtime_root.with_name(runtime_root.name + ".staging-" + uuid.uuid4().hex)
    shutil.copytree(session_root, backup)
    if database.is_file() and not _inside(database, session_root):
        database_backup = backup / "business_database"
        database_backup.mkdir()
        _backup_database(database, database_backup / database.name)
    staging.mkdir(parents=True)
    for run_dir, session_id, run, binding in runs:
        target = staging / "runs" / str(run["run_id"])
        shutil.copytree(run_dir, target)
        write_json_atomic(target / "legacy_binding.json", binding.to_dict())
        expected_hashes = run_hashes[str(run["run_id"])]
        for file_name, expected_digest in expected_hashes.items():
            if _digest(target / file_name) != expected_digest:
                raise ValueError(f"迁移暂存文件与旧源字节不一致：{target / file_name}")
    from .adapters.checkpoint_repository import CheckpointRepositoryAdapter
    from .adapters.run_repository import RunRepositoryAdapter
    migrated_runs = RunRepositoryAdapter(staging)
    migrated_checkpoints = CheckpointRepositoryAdapter(staging)
    for _, _, raw_run, binding in runs:
        run_id = str(raw_run["run_id"])
        migrated_run = migrated_runs._load_run_sync(binding.scope, run_id)
        if migrated_run is None:
            raise ValueError(f"迁移后运行缺失：{run_id}")
        migrated_runs._load_messages_sync(binding.scope, run_id)
        migrated_runs._load_context_versions_sync(binding.scope, run_id)
        migrated_runs._load_events_sync(binding.scope, run_id)
        migrated_runs._load_tool_ledger_sync(binding.scope, run_id)
        cancellation_record = migrated_runs._load_cancellation_sync(binding.scope, run_id)
        cancellation_intent = migrated_runs._load_cancellation_intent_sync(binding.scope, run_id)
        success_intent = migrated_runs._load_success_commit_intent_sync(binding.scope, run_id)
        if success_intent is not None and (cancellation_record is not None or cancellation_intent is not None):
            raise ValueError(f"运行同时包含相冲突的成功与取消控制记录：{run_id}")
        migrated_checkpoints._load_sync(binding.scope, run_id)
    approvals = session_root / "approvals"
    if approvals.is_dir():
        shutil.copytree(approvals, staging / "approvals")
        for approval_path in approval_files:
            if _digest(staging / "approvals" / approval_path.name) != approval_hashes[approval_path.stem]:
                raise ValueError(f"迁移暂存审批与旧源字节不一致：{approval_path.name}")
    manifest = {**summary, "status": "complete", "backup_root": str(backup)}
    write_json_atomic(staging / "migration_manifest.json", manifest)
    os.replace(staging, runtime_root)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="离线迁移 Runtime v4 文件到独立目录")
    parser.add_argument("--config", required=True, help="配置文件路径")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="只扫描并输出文件哈希清单")
    mode.add_argument("--apply", action="store_true", help="备份并发布迁移目录")
    args = parser.parse_args(argv)
    result = migrate(args.config, args.apply)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
