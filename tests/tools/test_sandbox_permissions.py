"""只用合成工作区和引擎替身验证任务授权、撤权与真实文件边界。"""

import asyncio
import hashlib
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from dotclaw.background.artifacts import BackgroundArtifactService
from dotclaw.bootstrap._host_components import _build_tools
from dotclaw.bootstrap import application_host
from dotclaw.common.resource_errors import ResourceCleanupError
from dotclaw.common.tool_replay import ToolExecutionEvidence
from dotclaw.config.settings import Config, PermissionRole, SandboxJobGrant
from dotclaw.runtime.application.sandbox import SANDBOX_TOOLS, requests_sandbox, sandbox_binding
from dotclaw.runtime.domain.scope import ExecutionBinding, RunScope, RunScopeKind
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.file_access_guard import FileAccessGuard
from dotclaw.tools.policy import PolicyDecision
from dotclaw.tools.process_supervisor import ArgvResult
from dotclaw.tools.sandbox.docker_backend import DockerBackend, DockerError
from dotclaw.tools.sandbox.files import INPUT_LIMIT, read_regular, relative_file
from dotclaw.tools.sandbox.service import SandboxService
from dotclaw.tools.sandbox.tools import EXECUTE, EXPORT, IMPORT, INSPECT

IMAGE = "sha256:" + "a" * 64
ARGS = {"environment": "python", "inputs": ["reports/data.csv"], "outputs": ["sum.txt"], "return_output": False}
CODE = {"language": "python", "code": "print('synthetic')"}
CREATE = "background.artifact.create"
ORDINARY = ("builtin.files.read_text", "builtin.files.write_text", "builtin.files.list_directory")


@pytest.fixture
async def rig(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "reports").mkdir(parents=True)
    (workspace / "reports/data.csv").write_bytes(b"a\n1\n2")
    config = Config()
    config.tools.policy.workspace_root = str(workspace)
    config.tools.policy.rules[CREATE] = "allow"
    config.rbac.bindings["alice"] = "test"
    config.rbac.roles["test"] = PermissionRole((*SANDBOX_TOOLS, *ORDINARY, "builtin.process.execute"), {CREATE: "allow"})
    config.runtime.directory = str(workspace / "data/[run]")
    service = SandboxService(workspace / "data/[run]/sandbox", config.tools.sandbox, FileAccessGuard())
    executor = _build_tools(config, None, sandbox=service)
    service.backend = AsyncMock()
    service.backend.image_id.return_value = IMAGE
    service.backend.create.return_value = "b" * 64
    service.backend.execute.return_value = ArgvResult(0, b"private", b"more private")
    service.backend.read_output.return_value = b"3\n"
    context = ToolExecutionContext(
        agentrun_id="run", agent_id="alice", scope=RunScope(RunScopeKind.SESSION, "s", "s"),
        execution_binding=sandbox_binding(), available_tool_names=SANDBOX_TOOLS,
        frozen_policy=executor.policy_snapshot("alice"),
    )
    job = SimpleNamespace(id="job", version=2)
    execution = SimpleNamespace(id="exec", run_id="run", job_id=job.id, job_version=2,
                                job_snapshot=SimpleNamespace(job=job))
    repository = SimpleNamespace(find_execution_by_run_id=AsyncMock(return_value=execution),
                                 register_artifact=AsyncMock(side_effect=lambda value: value))
    artifacts = BackgroundArtifactService(repository, workspace)
    service.guard.artifacts = artifacts
    binding = ExecutionBinding(str(workspace), str(artifacts.artifact_root_for(execution)), SANDBOX_TOOLS, (), True)
    background = replace(context, scope=RunScope(RunScopeKind.BACKGROUND, "job", "exec"),
                         execution_binding=sandbox_binding(binding, execution_id=execution.id))
    service.settings.background_jobs["job"] = SandboxJobGrant(version=2, image_id=IMAGE, **ARGS)
    yield SimpleNamespace(executor=executor, service=service, context=context, background=background,
                          execution=execution, workspace=workspace, config=config)
    await service.shutdown()


async def preflight(rig, context, args=ARGS, name=IMPORT):
    base = await rig.executor.preflight_for_runtime(name, args, context, approved=context.approved)
    if base.is_error:
        return base
    return await rig.executor.get_handler(name).preflight(args, context, base)


async def invoke(rig, context, name=IMPORT, args=ARGS):
    return await rig.executor.execute_for_runtime(name, args, context, approved=context.approved)


async def approve(rig, args=ARGS):
    proposal = await preflight(rig, rig.context, args)
    assert proposal.approval_required, proposal
    return replace(rig.context, approved=True, approval_operation_keys=proposal.approval_operation_keys)


def test_binding_roundtrip_legacy_and_command():
    original = ExecutionBinding(None, None, (*SANDBOX_TOOLS, "builtin.process.execute"), ("secret-ref",), False)
    assert requests_sandbox("  /sandbox\n测试") and not requests_sandbox("/sandboxed")
    assert not requests_sandbox("引用 /sandbox") and not requests_sandbox("")
    assert "sandbox_id" not in original.to_dict()
    assert ExecutionBinding.from_dict(original.to_dict()) == original
    binding = sandbox_binding(original, execution_id="exec")
    assert binding == sandbox_binding(original, execution_id="exec")
    assert binding.sandbox_id != sandbox_binding(original, execution_id="exec2").sandbox_id
    assert binding.credential_refs == () and binding.allowed_tool_names == SANDBOX_TOOLS
    assert ExecutionBinding.from_dict(binding.to_dict()) == binding
    with pytest.raises(ValueError):
        ExecutionBinding.from_dict({**binding.to_dict(), "sandbox_id": "../../x"})


@pytest.mark.parametrize("value", [
    "", ".", "..", "../file", "a/../x", "a//x", "/abs", "\\\\server\\file", "C:relative", "C:\\x",
    "x:stream", "nul.txt", "con", "a\nb", "trailing. ", "bad*", "report?.txt", "a" * 241,
])
def test_unsafe_path_is_rejected(value):
    with pytest.raises(ValueError):
        relative_file(value)


@pytest.mark.parametrize("change", [
    {"inputs": [".env"]}, {"inputs": [".git/config"]}, {"inputs": ["a.csv", "sub/A.csv"]},
    {"outputs": ["../x.txt"]}, {"outputs": ["x.cmd"]}, {"outputs": ["x.txt", "X.txt"]},
    {"environment": "--privileged"}, {"network": "bridge"}, {"mounts": ["/"]}, {"image": "latest"},
    {"inputs": ["jobs/job/executions/exec/artifacts/a.txt"]}, {"return_output": "true"},
])
async def test_invalid_or_denied_request_cannot_create_environment(rig, change):
    result = await preflight(rig, rig.context, {**ARGS, **change})
    assert result.is_error and not result.approval_required
    rig.service.backend.create.assert_not_awaited()


async def test_binding_required_and_host_process_and_injected_fields_denied(rig):
    binding = rig.context.execution_binding
    for malformed in (None, replace(binding, sandbox_id=None), replace(binding, credential_refs=("other",)),
                      replace(binding, policy_ceiling=()), replace(binding, allowed_tool_names=(*SANDBOX_TOOLS, "delegate"))):
        assert (await preflight(rig, replace(rig.context, execution_binding=malformed))).is_error
    for args in ({**CODE, "command": "host"}, {**CODE, "language": "cmd"}, {**CODE, "timeout": 990}):
        assert (await invoke(rig, rig.context, EXECUTE, args)).is_error
    host = await rig.executor.preflight_for_runtime("builtin.process.execute", {"command": "unreachable"},
                                                     rig.context, approved=True)
    assert host.is_error
    assert (await invoke(rig, rig.context)).is_error
    assert (await invoke(rig, rig.context, EXECUTE, CODE)).is_error
    rig.service.backend.create.assert_not_awaited()
    rig.service.backend.execute.assert_not_awaited()


async def test_import_rechecks_generic_and_sandbox_keys_independently(rig, monkeypatch):
    # 注入非空通用键，防止校验沙箱键时意外吞掉通用资源的变更。
    monkeypatch.setattr(rig.executor, "_approval_operation_keys", lambda requests: ("generic",))
    approved = await approve(rig)
    generic, sandbox = approved.approval_operation_keys
    assert generic == "generic"
    for keys in (None, (), (generic,), (sandbox,), ("changed", sandbox), (generic, "changed"),
                 (generic, sandbox, sandbox)):
        invalid = replace(approved, approval_operation_keys=keys)
        assert (await preflight(rig, invalid)).is_error
        assert (await invoke(rig, invalid)).is_error
    rig.service.backend.create.assert_not_awaited()
    assert not (await preflight(rig, approved)).is_error
    assert not (await invoke(rig, approved)).is_error


async def test_background_grant_cannot_override_frozen_artifact_denial(rig):
    context = rig.background
    assert not (await preflight(rig, context)).approval_required
    parent = {**context.frozen_policy, "denied_paths": ["**/sum.txt"]}
    context = replace(context, frozen_policy={**context.frozen_policy, "parents": [parent]})
    assert (await preflight(rig, context)).is_error
    assert (await invoke(rig, context)).is_error
    rig.service.backend.create.assert_not_awaited()


async def test_ask_read_never_opens_before_matching_approval(rig, monkeypatch):
    from dotclaw.tools.sandbox import tools
    source = rig.workspace / ARGS["inputs"][0]
    args = {**ARGS, "input_sha256": {ARGS["inputs"][0]: hashlib.sha256(source.read_bytes()).hexdigest()}}
    read = Mock(wraps=tools.input_snapshot)
    monkeypatch.setattr(tools, "input_snapshot", read)
    rig.executor.policy_engine.scope.global_rules["workspace.read"] = PolicyDecision.ASK
    assert (await preflight(rig, rig.context)).is_error
    approved = await approve(rig, args)
    assert (await invoke(rig, replace(approved, approval_operation_keys=("other",)), args=args)).is_error
    assert (await invoke(rig, rig.background, args=args)).is_error
    read.assert_not_called()
    assert not (await invoke(rig, approved, args=args)).is_error
    read.assert_called_once()


@pytest.mark.parametrize("field", ["environment", "outputs", "return_output", "identity", "image", "run", "contents"])
async def test_approval_cannot_be_transferred(rig, field):
    context = await approve(rig)
    args = dict(ARGS)
    if field == "environment":
        rig.service.settings.environments["other"] = "python:3.13-slim"
        args[field] = "other"
    elif field == "outputs":
        args[field] = ["other.txt"]
    elif field == "return_output":
        args[field] = True
    elif field == "identity":
        context = replace(context, execution_binding=sandbox_binding())
    elif field == "image":
        rig.service.backend.image_id.return_value = "sha256:" + "d" * 64
    elif field == "run":
        context = replace(context, agentrun_id="another")
    else:
        (rig.workspace / ARGS["inputs"][0]).write_bytes(b"changed")
    assert (await invoke(rig, context, args=args)).is_error
    rig.service.backend.create.assert_not_awaited()


async def test_hidden_logs_revocation_and_only_declared_export_once(rig):
    assert not (await invoke(rig, await approve(rig))).is_error
    output = await invoke(rig, rig.context, EXECUTE, CODE)
    assert json.loads(output.output) == {"exit_code": 0}
    assert (await invoke(rig, rig.context, EXPORT, {"filename": "other.txt"})).is_error
    rig.service.backend.read_output.assert_not_awaited()
    receipt = await invoke(rig, rig.context, EXPORT, {"filename": "sum.txt"})
    target = rig.workspace / json.loads(receipt.output)["path"]
    assert target.read_bytes() == b"3\n"
    rig.service.backend.read_output.return_value = b"changed"
    assert (await invoke(rig, rig.context, EXPORT, {"filename": "sum.txt"})).is_error
    assert target.read_bytes() == b"3\n"
    revoked = replace(rig.context, available_tool_names=(EXECUTE, EXPORT))
    assert (await invoke(rig, revoked, EXECUTE, CODE)).is_error
    rig.executor.policy_engine.scope.denied_paths.append("reports/**")
    assert (await invoke(rig, rig.context, EXECUTE, CODE)).is_error
    rig.service.backend.execute.assert_awaited_once()


async def test_frozen_and_parent_policy_cannot_be_loosened(rig):
    denied = {**rig.context.frozen_policy, "denied_paths": ["reports/**"]}
    for policy in (denied, {**rig.context.frozen_policy, "parents": [denied]}):
        result = await preflight(rig, replace(rig.context, frozen_policy=policy))
        assert result.is_error and not result.approval_required
    rig.service.backend.create.assert_not_awaited()


@pytest.mark.parametrize(("tool", "args", "operation"), [
    (EXECUTE, CODE, "execute"), (EXPORT, {"filename": "sum.txt"}, "read_output"),
])
@pytest.mark.parametrize("during", ["binding", "run"])
async def test_expiry_during_background_check_allows_authorized_retry(rig, monkeypatch, tool, args, operation, during):
    assert not (await invoke(rig, rig.background)).is_error
    target, method = ((rig.service.guard.artifacts, "resolve_execution") if during == "binding"
                      else (rig.service, "_check_run"))
    check = getattr(target, method)

    async def expire(run_id, *rest):
        task = rig.service._tasks[run_id]
        task.deadline = 0
        rig.service._expire(task)
        await task.cleanup
        return await check(run_id, *rest)

    with monkeypatch.context() as patch:
        patch.setattr(target, method, expire)
        failed = await invoke(rig, rig.background, tool, args)
    backend = getattr(rig.service.backend, operation)
    backend.assert_not_awaited()
    assert failed.execution_evidence is ToolExecutionEvidence.NOT_STARTED
    assert failed.error_code == "POLICY_DENIED"
    assert not (await invoke(rig, rig.background)).is_error
    assert not (await invoke(rig, rig.background, tool, args)).is_error
    backend.assert_awaited_once()


async def test_background_grant_exact_scope_reconcile_and_revocation(rig):
    context = rig.background
    proposal = await preflight(rig, context)
    assert not proposal.is_error and not proposal.approval_required, proposal
    assert not (await invoke(rig, context)).is_error
    exported = await invoke(rig, context, EXPORT, {"filename": "sum.txt"})
    receipt = json.loads(exported.output)
    assert receipt["execution_id"] == "exec" and receipt["relative_path"] == "sum.txt"
    call = SimpleNamespace(call=SimpleNamespace(name=EXPORT, call_id="export"), state=SimpleNamespace(value="succeeded"),
                           result=SimpleNamespace(status=SimpleNamespace(value="completed"), output=exported.output,
                                                  observed_at="2026-10-12T00:00:00Z"))
    inspection = SimpleNamespace(run=SimpleNamespace(run_id="run", execution_binding=context.execution_binding),
                                 ledger=SimpleNamespace(calls=[call]))
    artifacts, failed = await rig.service.guard.artifacts.reconcile(rig.execution, (inspection,))
    assert not failed and len(artifacts) == 1 and artifacts[0].id == receipt["artifact_id"]
    rig.service.settings.background_jobs.clear()
    assert (await invoke(rig, context, EXECUTE, CODE)).is_error
    rig.service.backend.execute.assert_not_awaited()


@pytest.mark.parametrize("change", [
    {"inputs": []}, {"version": 3}, {"outputs": []}, {"image_id": "sha256:" + "0" * 64},
    {"return_output": True}, {"environment": "different"},
])
async def test_background_mismatch_needs_explicit_approval(rig, change):
    grants = rig.service.settings.background_jobs
    grants["job"] = grants["job"].model_copy(update=change)
    assert (await preflight(rig, rig.background)).approval_required
    assert (await invoke(rig, rig.background)).is_error
    rig.service.backend.create.assert_not_awaited()


async def test_background_policy_and_mandatory_approval_win(rig):
    rig.executor._approval_commands.add(IMPORT)
    assert (await preflight(rig, rig.background)).approval_required
    rig.executor._approval_commands.clear()
    rig.executor.policy_engine.scope.global_rules[CREATE] = PolicyDecision.ASK
    assert (await preflight(rig, rig.background)).approval_required
    rig.executor.policy_engine.scope.global_rules["workspace.write"] = PolicyDecision.DENY
    assert (await preflight(rig, rig.background)).is_error
    rig.service.backend.create.assert_not_awaited()


async def test_missing_docker_no_host_fallback(rig):
    rig.service.backend.image_id.side_effect = DockerError("缺少本地镜像")
    info = await invoke(rig, rig.context, INSPECT, {})
    assert "缺少本地镜像" in info.output
    assert (await preflight(rig, rig.context)).is_error
    rig.service.backend.create.assert_not_awaited()
    rig.service.backend.execute.assert_not_awaited()


async def test_link_and_oversized_input_rejected(rig):
    source = rig.workspace / ARGS["inputs"][0]
    os.link(source, rig.workspace / "alias")
    assert (await preflight(rig, rig.context)).is_error
    (rig.workspace / "alias").unlink()
    with source.open("wb") as handle:
        handle.truncate(INPUT_LIMIT + 1)
    with pytest.raises(ValueError):
        read_regular(source, INPUT_LIMIT)
    assert (await preflight(rig, rig.context)).is_error
    rig.service.backend.create.assert_not_awaited()


async def test_failed_cleanup_revokes_access_and_retry_is_single_flight(rig):
    assert not (await invoke(rig, await approve(rig))).is_error
    rig.service.backend.remove.side_effect = ResourceCleanupError("container", "remove_failure", "模拟失败")
    with pytest.raises(ResourceCleanupError):
        await rig.service.release("run")
    assert not rig.service.active("run")
    assert list(rig.service.root.glob("dotclaw-sbx-*"))
    rig.service.backend.remove.side_effect = None
    await asyncio.gather(rig.service.release("run"), rig.service.release("run"))
    assert rig.service.backend.remove.await_count == 2
    assert not list(rig.service.root.glob("dotclaw-sbx-*"))


async def test_other_session_cannot_list_read_or_replace_approved_snapshot(rig):
    assert not (await invoke(rig, await approve(rig))).is_error
    task = rig.service._tasks["run"]
    target = task.directory / "input/data.csv"
    other = replace(rig.context, agentrun_id="other", scope=RunScope(RunScopeKind.SESSION, "other", "other"),
                    execution_binding=None, available_tool_names=ORDINARY)
    read, write, listing = ORDINARY
    first = await invoke(rig, other, read, {"path": str(target)})
    assert first.is_error and "1\n2" not in first.output
    assert (await invoke(rig, other, listing, {"path": str(rig.service.root)})).is_error
    parent = await invoke(rig, other, listing, {"path": str(rig.service.root.parent)})
    assert not parent.is_error and "sandbox" not in parent.output
    change = {"path": str(target), "content": "changed"}
    assert (await rig.executor.preflight_for_runtime(write, change, other, approved=False)).is_error
    assert (await invoke(rig, replace(other, approved=True), write, change)).is_error
    assert target.read_bytes() == b"a\n1\n2"
    assert (await invoke(rig, other, read, {"path": "reports/data.csv"})).output == "a\n1\n2"


@pytest.mark.parametrize("disable_builtins", [True, False])
async def test_disabled_sandbox_is_recovered_before_tool_registration(rig, monkeypatch, disable_builtins):
    assert not (await invoke(rig, await approve(rig))).is_error
    old = rig.service._tasks.pop("run")
    old.expiry.cancel()
    old.lease.close()
    rig.config.tools.builtin_enabled = not disable_builtins
    rig.config.tools.disabled_tools = list(SANDBOX_TOOLS)
    remove = AsyncMock()
    monkeypatch.setattr(DockerBackend, "remove", remove)
    monkeypatch.setattr(application_host, "configure_logging", Mock())
    monkeypatch.setattr(application_host, "_build_llm", Mock(side_effect=RuntimeError("停止后续装配")))
    host = application_host.ApplicationHost(rig.config, rig.workspace)
    with pytest.raises(RuntimeError, match="停止后续装配"):
        await host.initialize()
    remove.assert_awaited_once_with(old.directory.name, old.container_id)
    assert not old.directory.exists()


async def test_second_host_cannot_reap_active_environment(rig):
    assert not (await invoke(rig, await approve(rig))).is_error
    active = rig.service._tasks["run"]
    restarted = SandboxService(rig.service.root, rig.service.settings, FileAccessGuard())
    restarted.backend = rig.service.backend
    await restarted.recover()
    restarted.backend.remove.assert_not_awaited()
    assert not restarted.recovered and (active.directory / "input/data.csv").exists()


async def test_idle_environment_expires_while_waiting_for_next_call(rig, monkeypatch):
    from dotclaw.tools.sandbox import service
    monkeypatch.setattr(service, "ENVIRONMENT_LIFETIME", 0.2)
    assert not (await invoke(rig, await approve(rig))).is_error
    async with asyncio.timeout(4):
        while rig.service._tasks:
            await asyncio.sleep(0.02)
    rig.service.backend.remove.assert_awaited_once()
    assert not list(rig.service.root.glob("dotclaw-sbx-*"))
    assert (await invoke(rig, rig.context, EXECUTE, CODE)).is_error


async def test_new_scope_needs_new_approval_and_destroys_the_previous_environment(rig):
    approved = await approve(rig)
    assert not (await invoke(rig, approved)).is_error
    previous = rig.service._tasks["run"]
    change = {**ARGS, "inputs": [], "outputs": ["changed.txt"]}
    assert (await invoke(rig, approved, args=change)).is_error
    assert previous.directory.exists()
    second = await approve(rig, change)
    assert not (await invoke(rig, second, args=change)).is_error
    assert not previous.directory.exists()
    assert not list((rig.service._tasks["run"].directory / "input").iterdir())
    assert (await invoke(rig, rig.context, EXPORT, {"filename": "sum.txt"})).is_error
    rig.service.backend.read_output.assert_not_awaited()
    rig.service.backend.remove.assert_awaited_once_with(previous.directory.name, previous.container_id)


async def test_background_grant_cannot_skip_per_call_approval_or_revoked_role(rig):
    assert not (await invoke(rig, rig.background)).is_error
    rig.executor._approval_commands.update((EXECUTE, EXPORT))
    assert (await invoke(rig, rig.background, EXECUTE, CODE)).approval_required
    assert (await invoke(rig, rig.background, EXPORT, {"filename": "sum.txt"})).approval_required
    rig.config.tools.disabled_tools.append(EXECUTE)
    assert (await invoke(rig, replace(rig.background, approved=True), EXECUTE, CODE)).is_error
    rig.service.backend.execute.assert_not_awaited()
    rig.service.backend.read_output.assert_not_awaited()
