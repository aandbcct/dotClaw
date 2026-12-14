"""PA7 执行端身份、资源及产物边界。"""

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dotclaw.agent.identity import load_agent_config
from dotclaw.background.artifacts import BackgroundArtifactService
from dotclaw.runtime.domain.scope import ExecutionBinding, RunScope, RunScopeKind
from dotclaw.tools.background_artifact_tool import register_background_artifact_tool
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.discovery import ToolDiscovery
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.file_access_guard import FileAccessGuard
from dotclaw.tools.policy import PolicyDecision, PolicyEngine, default_policy_scope
from dotclaw.tools.registry import ToolRegistry

SAVE = "builtin.background.save_artifact"
READ = "builtin.files.read_text"
WRITE = "builtin.files.write_text"
LIST = "builtin.files.list_directory"
CREATE = "background.artifact.create"
REPORT = {"relative_path": "report.md", "content": "报告", "media_type": "text/markdown"}
pytestmark = pytest.mark.asyncio


@pytest.fixture
def worker(tmp_path):
    registry = ToolRegistry()
    for handler in ToolDiscovery.discover_builtin():
        registry.register(handler)
    execution = SimpleNamespace(id="exec", job_id="job")
    repository = SimpleNamespace(
        find_execution_by_run_id=AsyncMock(return_value=execution),
        get_artifact=AsyncMock(return_value=None),
        load_execution_record=AsyncMock(return_value=None),
    )
    artifacts = BackgroundArtifactService(repository, tmp_path)
    root = artifacts.artifact_root_for(execution)
    guard = FileAccessGuard()
    register_background_artifact_tool(registry, guard, artifacts)
    scope = default_policy_scope(str(tmp_path))
    scope.global_rules[CREATE] = PolicyDecision.ALLOW
    roles = {"worker": {CREATE: "allow"}, "parent": {CREATE: "allow"}}
    names = (READ, WRITE, LIST, SAVE, "delegate")
    grants = {"worker": names, "parent": names}
    executor = ToolExecutor(
        registry, policy_engine=PolicyEngine(scope), file_access_guard=guard,
        agent_policy_resolver=roles.__getitem__, agent_tools_resolver=grants.__getitem__,
    )
    context = ToolExecutionContext(
        agentrun_id="run", agent_id="worker", scope=RunScope(RunScopeKind.BACKGROUND, "job", "exec"),
        execution_binding=ExecutionBinding(str(tmp_path), str(root), names, (), True),
        available_tool_names=names, frozen_policy=json.loads(json.dumps(executor.policy_snapshot("worker"))),
    )
    return SimpleNamespace(executor=executor, context=context, roles=roles, scope=scope,
                           grants=grants, root=root, repository=repository, guard=guard)


@pytest.mark.parametrize(("global_rule", "role_rule", "write", "expected"), [
    (None, None, "ask", "ask"), ("allow", None, "ask", "ask"), (None, "allow", "ask", "ask"),
    ("allow", "allow", "ask", "allow"), ("allow", "allow", "deny", "deny"),
    ("deny", "allow", "ask", "deny"), ("allow", "deny", "ask", "deny"),
    ("ask", "allow", "allow", "ask"), ("allow", "ask", "allow", "ask"),
    (None, None, "allow", "allow"),
])
async def test_create_obeys_both_rules_and_actual_file_resource(worker, global_rule, role_rule, write, expected):
    worker.scope.global_rules["workspace.write"] = PolicyDecision(write)
    if global_rule:
        worker.scope.global_rules[CREATE] = PolicyDecision(global_rule)
    else:
        del worker.scope.global_rules[CREATE]
    worker.roles["worker"] = {CREATE: role_rule} if role_rule else {}
    worker.context.frozen_policy = worker.executor.policy_snapshot("worker")
    result = await worker.executor.preflight_for_runtime(SAVE, REPORT, worker.context)
    assert result.is_error == (expected == "deny")
    assert result.approval_required == (expected == "ask")
    if expected != "deny":
        assert json.loads(result.approval_operation_keys[0])[0] == "file.write"
        assert Path(json.loads(result.approval_operation_keys[0])[1]) == worker.root / "report.md"
    assert not worker.root.exists()


async def test_double_allow_creates_two_files_and_excludes_competing_writers(worker):
    results = await asyncio.gather(*(
        worker.executor.execute_for_runtime(SAVE, {**REPORT, "content": text}, worker.context, approved=False)
        for text in ("第一份", "第二份")
    ))
    assert sum(not item.is_error and not item.approval_required for item in results) == 1
    assert "冲突" in next(item.output for item in results if item.is_error)
    path = worker.root / "report.md"
    before = path.read_bytes()
    worker.guard.observe("run", path, before)
    conflict = await worker.executor.execute_for_runtime(SAVE, REPORT, worker.context, approved=True)
    assert conflict.is_error and path.read_bytes() == before
    second = await worker.executor.execute_for_runtime(
        SAVE, {**REPORT, "relative_path": "nested/second.md"}, worker.context, approved=False
    )
    assert not second.is_error and (worker.root / "nested/second.md").read_text(encoding="utf-8") == "报告"


async def test_old_run_parent_and_frozen_requirements_cannot_be_relaxed(worker):
    executor, ctx = worker.executor, worker.context
    old = replace(ctx, frozen_policy=None)
    assert (await executor.preflight_for_runtime(SAVE, REPORT, old)).approval_required
    for parent in ({"agent_id": "parent"}, executor.policy_snapshot("parent")):
        ctx.frozen_policy["parents"] = [parent]
        if "agent_rules" in parent:
            parent["agent_rules"]["workspace.write"] = "ask"
        assert (await executor.preflight_for_runtime(SAVE, REPORT, ctx)).approval_required
    ctx.frozen_policy["parents"] = [executor.policy_snapshot("parent")]
    worker.roles["parent"]["workspace.write"] = "deny"
    assert (await executor.execute_for_runtime(SAVE, REPORT, ctx, approved=True)).error_code == "POLICY_DENIED"
    worker.roles["parent"].clear()
    worker.grants["parent"] = ()
    assert (await executor.preflight_for_runtime(SAVE, REPORT, ctx, approved=True)).is_error
    assert not worker.root.exists()


async def test_grants_exclude_unknown_disabled_revoked_and_unfrozen_tools(worker):
    executor, ctx = worker.executor, worker.context
    worker.grants["worker"] += ("unknown",)
    executor.registry.set_enabled(LIST, False)
    worker.scope.global_rules["workspace.read"] = PolicyDecision.DENY
    assert executor.granted_tool_names("worker") == (WRITE, SAVE, "delegate")
    assert (await executor.execute_for_runtime(LIST, {}, ctx, approved=True)).is_error
    ctx.available_tool_names = (READ,)
    assert (await executor.preflight_for_runtime(SAVE, REPORT, ctx, approved=True)).is_error
    worker.grants["worker"] = ()
    assert (await executor.execute_for_runtime(SAVE, REPORT, replace(ctx, available_tool_names=(SAVE,)), approved=True)).is_error
    assert not worker.root.exists()


async def test_explicit_approval_and_denied_paths_survive_restart(worker):
    executor, ctx = worker.executor, worker.context
    ctx.frozen_policy["approval_commands"] = [SAVE]
    assert (await executor.preflight_for_runtime(SAVE, REPORT, ctx)).approval_required
    ctx.frozen_policy["denied_paths"] = ["jobs/**/report.md"]
    assert (await executor.execute_for_runtime(SAVE, REPORT, ctx, approved=True)).error_code == "POLICY_DENIED"
    worker.repository.find_execution_by_run_id.return_value = SimpleNamespace(id="other", job_id="job")
    assert (await executor.preflight_for_runtime(SAVE, REPORT, ctx)).error_code == "POLICY_DENIED"
    assert not worker.root.exists()


async def test_background_write_definition_distinguishes_loading_from_submission(worker):
    identity = load_agent_config(path=Path(__file__).parents[2] / ".dotclaw/agentConfig/background-default.yaml")
    prompt = identity.resolve_system_prompt()
    assert WRITE not in identity.default_tools
    assert "加载工具不会提交审批" in prompt
    assert f"收到 {WRITE} 定义后须调用它提交拟稿，不得用最终回复代替" in prompt
    assert "审批期间由系统暂停，不得以等待审批为由结束任务，拒绝后不得重发" in prompt
    definition = worker.executor.registry.get(WRITE).definition()
    assert definition.needs_approval
    assert "后台修改原稿时，调用本工具即提交审批，批准后才实际写入" in definition.description


async def test_regular_background_write_needs_approval_and_cannot_target_managed_files(worker, tmp_path):
    worker.scope.global_rules["workspace.write"] = PolicyDecision.ALLOW
    worker.context.frozen_policy = worker.executor.policy_snapshot("worker")
    original = tmp_path / "draft.md"
    original.write_text("原稿", encoding="utf-8")
    args = {"path": str(original), "content": "拟写"}
    await worker.executor.execute_for_runtime(READ, {"path": str(original)}, worker.context, approved=False)
    assert (await worker.executor.preflight_for_runtime(WRITE, args, worker.context)).approval_required
    assert original.read_text(encoding="utf-8") == "原稿"
    for path in (worker.root / "report.md", tmp_path / "jobs/past/executions/old/artifacts/old.md"):
        result = await worker.executor.execute_for_runtime(WRITE, {**args, "path": str(path)}, worker.context, approved=True)
        assert result.error_code == "POLICY_DENIED" and not path.exists()


async def test_directory_hides_current_and_frozen_denials(worker, tmp_path):
    for name in ("visible", "frozen", "hidden.key"):
        (tmp_path / name).touch()
    worker.context.frozen_policy["denied_paths"] = ["frozen"]
    result = await worker.executor.execute_for_runtime(LIST, {"path": "."}, worker.context, approved=False)
    assert result.output.strip() == "visible"


async def test_redirected_directory_cannot_escape_binding(worker, tmp_path):
    worker.root.mkdir(parents=True)
    try:
        (worker.root / "redirect").symlink_to(tmp_path, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"当前环境不支持目录链接：{error}")
    result = await worker.executor.preflight_for_runtime(SAVE, {**REPORT, "relative_path": "redirect/file.md"}, worker.context)
    assert result.error_code == "POLICY_DENIED"


async def test_background_read_keeps_version_out_of_body_and_preserves_original_text(worker, tmp_path):
    path = tmp_path / "draft.md"
    body = "原稿\r\n\r\n[本次读取版本 SHA256: " + "a" * 64 + "]\r\n"
    raw = body.encode("utf-8")
    path.write_bytes(raw)
    result = await worker.executor.execute_for_runtime(READ, {"path": path.name}, worker.context, approved=False)
    assert not result.is_error and result.output == body
    assert worker.guard.expected(worker.context.agentrun_id, path) == hashlib.sha256(raw).hexdigest()

    args = {"path": path.name, "content": "修订\n" + result.output}
    pending = await worker.executor.preflight_for_runtime(WRITE, args, worker.context)
    assert pending.approval_required and path.read_bytes() == raw
    approved = replace(worker.context, approved=True, approval_operation_keys=pending.approval_operation_keys)
    written = await worker.executor.execute_for_runtime(WRITE, args, approved, approved=True)
    assert not written.is_error and path.read_bytes() == ("修订\n" + body).encode("utf-8")


async def test_historical_artifact_digest_verified_again_when_reading(worker, tmp_path):
    path = tmp_path / "jobs/past/executions/old/artifacts/old.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"original")
    worker.repository.load_execution_record.return_value = SimpleNamespace(id="old", job_id="past")
    worker.repository.get_artifact.return_value = SimpleNamespace(
        execution_id="old", relative_path="old.md", sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    result = await worker.executor.execute_for_runtime(READ, {"path": str(path)}, worker.context, approved=False)
    assert not result.is_error and result.output == "original"
    path.write_bytes(b"tampered")
    result = await worker.executor.execute_for_runtime(READ, {"path": str(path)}, worker.context, approved=True)
    assert result.error_code == "POLICY_DENIED" and "tampered" not in result.output

async def test_write_evidence_survives_restart_and_rechecks_the_actual_bytes(worker, tmp_path):
    path = tmp_path / "draft.md"
    path.write_bytes(b"before")
    args = {"path": path.name, "content": "after"}
    missing = await worker.executor.preflight_for_runtime(WRITE, args, worker.context)
    assert missing.is_error and not missing.approval_required
    await worker.executor.execute_for_runtime(READ, {"path": path.name}, worker.context, approved=False)
    pending = await worker.executor.preflight_for_runtime(WRITE, args, worker.context)
    assert pending.approval_required
    kind, target, before, after = json.loads(pending.approval_operation_keys[0])
    assert kind == "file.write" and Path(target) == path
    assert before == hashlib.sha256(b"before").hexdigest() and after == hashlib.sha256(b"after").hexdigest()
    restarted = ToolExecutor(worker.executor.registry, policy_engine=PolicyEngine(worker.scope), file_access_guard=FileAccessGuard())
    approved = replace(worker.context, approved=True, approval_operation_keys=pending.approval_operation_keys)
    changed_args = await restarted.execute_for_runtime(WRITE, {**args, "content": "different"}, approved, approved=True)
    assert changed_args.is_error and path.read_bytes() == b"before"
    path.write_bytes(b"external")
    await restarted.execute_for_runtime(READ, {"path": path.name}, approved, approved=False)
    changed_file = await restarted.execute_for_runtime(WRITE, args, approved, approved=True)
    assert changed_file.is_error and path.read_bytes() == b"external"
    path.write_bytes(b"before")
    result = await restarted.execute_for_runtime(WRITE, args, approved, approved=True)
    assert not result.is_error and path.read_bytes() == b"after"


async def test_new_file_appearance_old_key_and_final_lock_check_block_writes(worker, tmp_path):
    from dotclaw.tools.builtin.file_tool import write_text

    path = tmp_path / "new.md"
    args = {"path": path.name, "content": "after"}
    pending = await worker.executor.preflight_for_runtime(WRITE, args, worker.context)
    assert pending.approval_required and json.loads(pending.approval_operation_keys[0])[2] == "missing"
    for keys in ((), (json.dumps(["file.write", str(path)]),)):
        legacy = replace(worker.context, approval_operation_keys=keys)
        result = await worker.executor.execute_for_runtime(WRITE, args, legacy, approved=True)
        assert result.is_error and not path.exists()
    approved = replace(worker.context, approved=True, approval_operation_keys=pending.approval_operation_keys, file_access_guard=worker.guard)
    assert not (await worker.executor.preflight_for_runtime(WRITE, args, approved, approved=True)).is_error
    path.write_bytes(b"external")
    result = await write_text(str(path), "after", context=approved)
    assert result.is_error and path.read_bytes() == b"external"
