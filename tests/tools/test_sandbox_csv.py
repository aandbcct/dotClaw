"""单次 CSV 工具的权限、快照、固定程序和生命周期回归。"""

import asyncio
import io
import json
import re
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from dotclaw.common.resource_errors import ResourceCleanupError
from dotclaw.runtime.domain.scope import ExecutionBinding, RunScope, RunScopeKind
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.discovery import ToolDiscovery
from dotclaw.tools.executor import ToolExecutor
from dotclaw.tools.policy import PolicyEngine, default_policy_scope
from dotclaw.tools.registry import ToolRegistry
from dotclaw.tools.sandbox import csv_summary

NAME = "builtin.sandbox.summarize_csv"


@pytest.fixture
def handler():
    return next(item for item in ToolDiscovery.discover_builtin() if item.name == NAME)


@pytest.fixture(autouse=True)
def run(monkeypatch):
    monkeypatch.setattr(csv_summary, "which", lambda path: path)
    mock = AsyncMock(return_value="1 2\nSUCCESS\r\n")
    monkeypatch.setattr(csv_summary.ProcessSupervisor, "run", mock)
    return mock


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "secret & %PATH% $(echo).csv"
    path.write_bytes(b"a,b\n1,2\n")
    return path.resolve()


@pytest.fixture
def executor(handler, source):
    registry = ToolRegistry()
    registry.register(handler)
    return ToolExecutor(registry, policy_engine=PolicyEngine(default_policy_scope(str(source.parent))))


@pytest.fixture
def approve(executor):
    async def preflight(path):
        context = ToolExecutionContext(available_tool_names=(NAME,), frozen_policy=executor.policy_snapshot("test"))
        result = await executor.preflight_for_runtime(NAME, {"path": str(path)}, context)
        assert result.approval_required and len(result.approval_operation_keys) == 1
        return replace(context, approved=True, approval_operation_keys=result.approval_operation_keys)

    return preflight


async def test_executor_approval_resolution_and_isolation(handler, source, run, executor, approve):
    definition = handler.definition()
    assert definition.policy_profile == "workspace.read" and definition.needs_approval
    assert definition.parameters["required"] == ["path"]
    assert set(definition.parameters["properties"]) == {"path"}
    args = {"path": source.name}
    assert (await executor.execute(NAME, args)).error_code == "APPROVAL_DENIED"
    for path in ("../outside.csv", ".git/private.csv"):
        denied = await executor.preflight_for_runtime(NAME, {"path": path}, ToolExecutionContext())
        assert denied.error_code == "POLICY_DENIED"
    run.assert_not_awaited()
    snapshots = []

    async def inspect_command(command, timeout):
        assert timeout == 15
        assert source.name not in command and "--mount" not in command and "--volume" not in command
        assert "--host=unix:///var/run/docker.sock" in command or "--host=npipe:////./pipe/docker_engine" in command
        for flag in ("--rm", "--pull=never", "--platform=linux/amd64", "--network=none", "--read-only",
                     "--user=65534:65534", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                     "--memory=64m", "--pids-limit=16", "--cpus=0.5", "--interactive", "python:3.12-alpine"):
            assert flag in command
        snapshot = Path(re.search(r'< "([^"]+)" && echo SUCCESS$', command)[1])
        snapshots.append(snapshot)
        assert not snapshot.samefile(source)
        source.write_bytes(b"replacement")
        assert snapshot.read_bytes() == b"a,b\n1,2\n"
        return "1 2\nSUCCESS\r\n"

    run.side_effect = inspect_command
    result = await executor.execute_for_runtime(NAME, args, await approve(source.name), approved=True)
    assert not result.is_error and json.loads(result.output) == {"rows": 1, "columns": 2}
    assert len(snapshots) == 1 and not snapshots[0].parent.exists()


@pytest.mark.parametrize("key", ["command", "image", "output_path", "approved", "context"])
async def test_extra_arguments_rejected(handler, source, run, key):
    result = await handler.execute({"path": str(source), key: "private-input"})
    assert result.error_code == "INVALID_ARGUMENTS" and "private-input" not in result.output
    run.assert_not_awaited()


async def test_runtime_approval_is_bound_to_one_target(handler, source, run, executor, approve):
    approved = await approve(source)
    args = {"path": str(source)}
    for context in (
        replace(approved, approved=False),
        replace(approved, approval_operation_keys=None),
        replace(approved, approval_operation_keys=approved.approval_operation_keys * 2),
        replace(approved, approval_operation_keys=(approved.approval_operation_keys[0].replace("file.read", "file.write"),)),
        replace(approved, frozen_policy=None),
        replace(approved, frozen_policy={"workspace_root": str(source.parent / "elsewhere")}),
    ):
        assert (await handler.execute(args, context)).error_code == "POLICY_DENIED"
    other = source.with_name("changed.csv")
    other.write_bytes(source.read_bytes())
    changed = await executor.execute_for_runtime(NAME, {"path": other.name}, approved, approved=True)
    assert changed.error_code == "POLICY_DENIED"
    assert (await executor.execute_approved(NAME, args)).error_code == "POLICY_DENIED"
    run.assert_not_awaited()


async def test_unattended_skip_is_not_approval(handler, source, run):
    registry = ToolRegistry()
    registry.register(handler)
    executor = ToolExecutor(registry, policy_engine=PolicyEngine(default_policy_scope(str(source.parent))),
                            unattended_allow_profiles={"workspace.read"})
    context = ToolExecutionContext(available_tool_names=(NAME,), frozen_policy=executor.policy_snapshot("test"))
    args = {"path": source.name}
    preflight = await executor.preflight_for_runtime(NAME, args, context)
    assert not preflight.is_error and not preflight.approval_required
    result = await executor.execute_for_runtime(NAME, args, context, approved=False)
    assert result.error_code == "POLICY_DENIED"
    run.assert_not_awaited()


async def test_background_and_managed_files_denied(handler, source, run, approve):
    approved = await approve(source)
    binding = ExecutionBinding(str(source.parent), None, (NAME,), (), False)
    for context in (
        replace(approved, scope=RunScope(RunScopeKind.BACKGROUND, "job", "run")),
        replace(approved, execution_binding=replace(binding, file_guard_required=True)),
        replace(approved, execution_binding=replace(binding, artifact_root=str(source.parent))),
        replace(approved, execution_binding=replace(binding, workspace_root=str(source.parent / "other"))),
    ):
        assert (await handler.execute({"path": str(source)}, context)).error_code == "POLICY_DENIED"
    managed = source.parent / "jobs/j/executions/e/artifacts/private.csv"
    managed.parent.mkdir(parents=True)
    managed.write_bytes(source.read_bytes())
    assert (await handler.execute({"path": str(managed)}, await approve(managed))).error_code == "POLICY_DENIED"
    run.assert_not_awaited()
    bound = replace(approved, execution_binding=binding, frozen_policy=None)
    assert not (await handler.execute({"path": str(source)}, bound)).is_error
    run.assert_awaited_once()


async def test_reject_invalid_sources_before_docker(handler, source, run, approve):
    directory = source.parent / "folder.csv"
    directory.mkdir()
    other = source.with_suffix(".txt")
    other.write_bytes(b"a")
    for path in (directory, other):
        result = await handler.execute({"path": str(path)}, await approve(path))
        assert result.error_code == "INVALID_ARGUMENTS" and path.name not in result.output
    missing = source.parent / "missing.csv"
    result = await handler.execute({"path": str(missing)}, await approve(missing))
    assert result.error_code == "EXECUTION_ERROR" and "无法读取" in result.output and missing.name not in result.output
    assert (await handler.execute({"path": source.name}, await approve(source))).error_code == "POLICY_DENIED"
    for data in (b"", b"a" * (csv_summary.MAX_BYTES + 1)):
        source.write_bytes(data)
        assert (await handler.execute({"path": str(source)}, await approve(source))).error_code == "INVALID_ARGUMENTS"
    run.assert_not_awaited()


@pytest.mark.parametrize(("data", "expected"), [
    (b"a,b\n", "0 2"), (b'a,b\r\n"one\ntwo","x,y"\r\n', "1 2"),
    (b"", "INVALID"), (b"\n", "INVALID"), (b"a,b\n1\n", "INVALID"),
    (b'a\n"unterminated', "INVALID"), (b"\xff", "INVALID"),
])
def test_fixed_container_program(data, expected, capsys, monkeypatch):
    # 只对固定容器源码做纯内存单元测试，不调用 Docker 或读取真实文件。
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    exec(csv_summary._PROGRAM, {})
    assert capsys.readouterr().out == expected + "\n"


async def test_missing_cli(handler, source, run, approve, monkeypatch):
    monkeypatch.setattr(csv_summary, "which", lambda path: None)
    result = await handler.execute({"path": str(source)}, await approve(source))
    assert result.error_code == "EXECUTION_ERROR" and "CLI 缺失" in result.output
    run.assert_not_awaited()


@pytest.mark.parametrize("output", ["docker: image missing PRIVATE", "1 2\n", "1 2\nSUCCESS\nPRIVATE"])
async def test_abnormal_exit_requires_confirmed_removal(handler, source, run, approve, output):
    async def simulate(command, timeout):
        if " run " in command:
            return output
        name = re.search(r"--name (dotclaw-csv-[0-9a-f]{32}) ", run.await_args_list[0].args[0])[1]
        assert command.endswith(f" rm -f {name} && echo REMOVED") and timeout == 5
        return f"Error response from daemon: No such container: {name}\n"

    run.side_effect = simulate
    result = await handler.execute({"path": str(source)}, await approve(source))
    assert result.error_code == "EXECUTION_ERROR" and "后端或镜像" in result.output
    assert "PRIVATE" not in result.output and source.name not in result.output and run.await_count == 2


@pytest.mark.parametrize("cleanup", ["Error response from daemon: No such container: other\n", TimeoutError()])
async def test_abnormal_exit_cleanup_unconfirmed(handler, source, run, approve, cleanup):
    run.side_effect = ["PRIVATE", cleanup]
    with pytest.raises(ResourceCleanupError) as caught:
        await handler.execute({"path": str(source)}, await approve(source))
    assert "PRIVATE" not in str(caught.value) and run.await_count == 2


@pytest.mark.parametrize("output", [
    "0 0\nSUCCESS\n", "-1 2\nSUCCESS\n", "100 200\nSUCCESS\n", "9" * 10000 + " 1\nSUCCESS\n",
    "PRIVATE\nSUCCESS\n", "INVALID\nSUCCESS\n",
])
async def test_reject_untrusted_output(handler, source, run, output, approve):
    run.return_value = output
    result = await handler.execute({"path": str(source)}, await approve(source))
    if output.startswith("INVALID"):
        assert result.error_code == "INVALID_ARGUMENTS"
    else:
        assert result.error_code == "EXECUTION_ERROR" and "结果无效" in result.output
    assert "PRIVATE" not in result.output and source.name not in result.output
    run.assert_awaited_once()


@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("cleanup_failure", [True, False])
async def test_cleanup_only_owned_container(handler, source, run, cancel, cleanup_failure, approve):
    names = []

    async def simulate(command, timeout):
        if " run " in command:
            names.append(re.search(r"--name (dotclaw-csv-[0-9a-f]{32}) ", command)[1])
            if cancel:
                raise asyncio.CancelledError
            raise TimeoutError
        assert command.endswith(f" rm -f {names[-1]} && echo REMOVED") and timeout == 5
        return "PRIVATE" if cleanup_failure else f"{names[-1]}\nREMOVED\r\n"

    run.side_effect = simulate
    for _ in range(2):
        call = handler.execute({"path": str(source)}, await approve(source))
        if cleanup_failure:
            with pytest.raises(ResourceCleanupError, match="清理未确认"):
                await call
        elif cancel:
            with pytest.raises(asyncio.CancelledError):
                await call
        else:
            assert (await call).error_code == "TIMEOUT"
    assert len(set(names)) == 2 and run.await_count == 4


async def test_repeated_cancellation_keeps_cleanup_failure(executor, source, run, approve):
    running, removing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def simulate(command, timeout):
        if " run " in command:
            running.set()
            await asyncio.Future()
        removing.set()
        await release.wait()
        return "PRIVATE"

    run.side_effect = simulate
    context = await approve(source)
    task = asyncio.create_task(executor.execute_for_runtime(NAME, {"path": source.name}, context, approved=True))
    async with asyncio.timeout(5):
        await running.wait()
        task.cancel()
        await removing.wait()
        task.cancel()
        release.set()
        with pytest.raises(ResourceCleanupError, match="清理未确认"):
            await task
    assert run.await_count == 2


async def test_hard_link_and_unsafe_temp_root(handler, source, run, monkeypatch, approve):
    alias = source.with_name("alias.csv")
    alias.hardlink_to(source)
    assert (await handler.execute({"path": str(alias)}, await approve(alias))).error_code == "INVALID_ARGUMENTS"
    alias.unlink()
    unsafe = source.parent / "temp & %PATH%"
    unsafe.mkdir()
    monkeypatch.setattr(csv_summary.tempfile, "tempdir", str(unsafe))
    result = await handler.execute({"path": str(source)}, await approve(source))
    assert result.error_code == "EXECUTION_ERROR"
    assert not list(unsafe.iterdir())
    run.assert_not_awaited()


async def test_limit_and_header_only(handler, source, run, approve):
    source.write_bytes(b"x" * csv_summary.MAX_BYTES)
    run.return_value = "0 1\nSUCCESS\n"
    result = await handler.execute({"path": str(source)}, await approve(source))
    assert json.loads(result.output) == {"rows": 0, "columns": 1}
    run.assert_awaited_once()
