"""从运行账本和取消记录核对多宿主及清理失败的实际结果。"""

import asyncio
import errno
import os
import shutil
import threading
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from dotclaw.common.resource_errors import ResourceCleanupError
from dotclaw.runtime.application.run_coordinator import RunCoordinator
from dotclaw.runtime.application.sandbox import SANDBOX_TOOLS
from dotclaw.runtime.domain.cancellation import CancellationPhase
from dotclaw.runtime.domain.context import SuccessCommitIntent
from dotclaw.runtime.domain.events import RunEventType
from dotclaw.runtime.domain.facts import ToolCall
from dotclaw.runtime.domain.state import RunOutcome
from dotclaw.tools.file_access_guard import FileAccessGuard
from dotclaw.tools.process_supervisor import ProcessResult
from dotclaw.tools.sandbox import files, service as sandbox_module
from dotclaw.tools.sandbox.service import Permit, SandboxNotStarted, SandboxService
from dotclaw.tools.sandbox.tools import EXECUTE, EXPORT, INSPECT
from tests.runtime_v2.test_runtime_engine import _engine
from tests.tools.test_sandbox_runtime import import_call, scenario

_BACKENDS = pytest.mark.parametrize("docker", [False, pytest.param(True, marks=pytest.mark.skipif(
    not os.getenv("DOTCLAW_TEST_SANDBOX_IMAGE"), reason="未指定本地验收镜像"))])


def _calls() -> list[ToolCall]:
    return [import_call(), ToolCall("code", EXECUTE, {"language": "python", "code": "print(7)"})]


@pytest.mark.parametrize("abandon", [True, False], ids=["abandon", "success"])
async def test_sandbox_commit_excludes_other_host_creation(tmp_path, monkeypatch, abandon):
    engine, request, service, workspace = scenario(tmp_path, [])
    run_id = await engine.prepare_run(request)
    other = SandboxService(service.root, service.settings, FileAccessGuard())
    other.run_repository = _engine(tmp_path / "runtime")._run_repository
    other.backend = AsyncMock()
    other.backend.create.return_value = "b" * 64
    permit = Permit(run_id, request.execution_binding.sandbox_id, "python", "sha256:" + "c" * 64,
                    (), (), False, workspace, workspace, None)
    method = "save_run" if abandon else "commit_success"
    save = getattr(engine._run_repository, method)
    refused = []

    async def during_commit(run, *args):
        # 模拟另一宿主已经获批、恰好在终态落盘前取得创建机会。
        if run.state.is_ended():
            try:
                await other.open(permit, {})
            except ResourceCleanupError as error:
                refused.append(error.diagnostic_code)
        await save(run, *args)

    monkeypatch.setattr(engine._run_repository, method, during_commit)
    try:
        if abandon:
            coordinator = RunCoordinator(engine, run_change_notifier=engine._run_change_notifier)
            result = await coordinator.abandon_run(run_id)
        else:
            result = await engine.start_prepared(run_id)
        assert result.state.outcome() is (RunOutcome.ABANDONED if abandon else RunOutcome.COMPLETED)
        other.backend.create.assert_not_awaited()
        assert refused == ["sandbox_cleanup_unverified"]
        with pytest.raises(PermissionError, match="停止"):
            await other.open(permit, {})
    finally:
        await other.shutdown()
        await service.shutdown()


async def test_pending_success_cannot_start_new_sandbox_client(tmp_path):
    engine, request, service, _ = scenario(tmp_path, [])
    run_id = await engine.prepare_run(request)
    run = await engine._run_repository.find_run(run_id)
    intent = SuccessCommitIntent("conversation", None, RunOutcome.COMPLETED, run_id, run.projection_session_id)
    await engine._run_repository.save_success_commit_intent(run.scope, run_id, intent)
    with pytest.raises(PermissionError, match="停止"):
        await service.image_id(run_id, request.execution_binding.sandbox_id, "local")
    service.backend.image_id.assert_not_awaited()
    assert await engine._run_repository.has_pending_success_commit(run.scope, run_id)


async def test_abandon_rechecks_success_intent_after_release(tmp_path):
    engine, request, service, _ = scenario(tmp_path, [])
    run_id = await engine.prepare_run(request)
    run = await engine._run_repository.find_run(run_id)
    other = _engine(tmp_path / "runtime")._run_repository

    async def release(key):
        await service.release(key)
        intent = SuccessCommitIntent("conversation", None, RunOutcome.COMPLETED, key, run.projection_session_id)
        await other.save_success_commit_intent(run.scope, key, intent)

    engine._release_sandbox = release
    result = await engine.abandon_run(run_id)
    assert not result.state.is_ended()
    assert not (await other.find_run(run_id)).state.is_ended()
    assert await other.has_pending_success_commit(run.scope, run_id)
    assert await engine._checkpoint_repository.load(run.scope, run_id)
    assert not engine._cancellation_service.has_driver(run_id)


async def test_preflight_rechecks_run_after_interrupted_success_recovers(tmp_path, monkeypatch):
    engine, request, service, _ = scenario(tmp_path, [])
    run_id = await engine.prepare_run(request)
    repository = engine._run_repository
    other = _engine(tmp_path / "runtime")._run_repository
    # 事务文件已写，运行摘要还没来得及标明成功意图。
    with monkeypatch.context() as patch:
        patch.setattr(repository, "save_success_commit_intent", AsyncMock(side_effect=OSError("中断提交")))
        with pytest.raises(OSError, match="中断提交"):
            await engine.start_prepared(run_id)
    assert await other.has_pending_success_commit(request.scope, run_id)
    pending = repository.has_pending_success_commit

    async def after_recovery(scope, key):
        assert (await other.load_run(scope, key)).state.outcome() is RunOutcome.COMPLETED
        return await pending(scope, key)

    monkeypatch.setattr(repository, "has_pending_success_commit", after_recovery)
    with pytest.raises(PermissionError, match="停止"):
        await service.image_id(run_id, request.execution_binding.sandbox_id, "local")
    service.backend.image_id.assert_not_awaited()
    assert not await other.has_pending_success_commit(request.scope, run_id)


async def test_abandon_after_final_release_failure_appends_to_actual_events(tmp_path):
    engine, request, service, _ = scenario(tmp_path, [])
    run_id = await engine.prepare_run(request)
    engine._release_sandbox = AsyncMock(side_effect=ResourceCleanupError(
        "container", "sandbox_cleanup_unverified", "首次回收失败"))
    with pytest.raises(ResourceCleanupError):
        await engine.start_prepared(run_id)
    engine._release_sandbox = service.release
    result = await engine.abandon_run(run_id)
    assert result.state.outcome() is RunOutcome.ABANDONED
    events = await engine._run_repository.load_events(request.scope, run_id)
    assert [event.sequence for event in events] == list(range(1, len(events) + 1))
    assert events[-1].event_type is RunEventType.RUN_ABANDONED
    assert await engine._checkpoint_repository.load(request.scope, run_id) is None


async def test_abandon_rechecks_client_failure_between_release_and_commit(tmp_path):
    engine, request, service, _ = scenario(tmp_path, [])
    run_id = await engine.prepare_run(request)

    async def release(run):
        await service.release(run)
        service._process_marker(run).touch()

    engine._release_sandbox = release
    with pytest.raises(ResourceCleanupError, match="客户端"):
        await engine.abandon_run(run_id)
    assert not (await engine._run_repository.find_run(run_id)).state.is_ended()
    assert await engine._checkpoint_repository.load(request.scope, run_id)
    assert not engine._cancellation_service.has_driver(run_id)


async def test_probe_requires_reserved_evidence_before_client_start(tmp_path, monkeypatch):
    engine, request, service, _ = scenario(tmp_path, [])
    run_id = await engine.prepare_run(request)
    identity = request.execution_binding.sandbox_id
    with monkeypatch.context() as patch:
        patch.setattr(Path, "touch", Mock(side_effect=OSError(errno.ENOSPC, "无法预留标记")))
        with pytest.raises(OSError):
            await service.image_id(run_id, identity, "local")
    service.backend.image_id.assert_not_awaited()
    assert await service.image_id(run_id, identity, "local") == service.backend.image_id.return_value
    assert not service._process_marker(run_id).exists()


async def test_preflight_client_failure_survives_full_disk_and_restart(tmp_path, monkeypatch):
    engine, request, service, _ = scenario(tmp_path, [import_call()])
    run_id = await engine.prepare_run(request)
    touch = Path.touch
    full = False

    def reserve(path, *args, **kwargs):
        if full and path.parent == service.root:
            raise OSError(errno.ENOSPC, "模拟已无空间补写客户端故障证据")
        return touch(path, *args, **kwargs)

    async def lookup(image):
        nonlocal full
        full = True
        raise ResourceCleanupError("process_tree", "process_handle_close_failed", "镜像检查句柄未关闭")

    service.backend.image_id.side_effect = lookup
    with monkeypatch.context() as patch:
        patch.setattr(Path, "touch", reserve)
        with pytest.raises(ResourceCleanupError):
            await engine.start_prepared(run_id)
    service.backend.create.assert_not_awaited()
    assert not engine._cancellation_service.pending_operations(run_id)
    recovered = SandboxService(service.root, service.settings, FileAccessGuard())
    recovered.backend = AsyncMock()
    await recovered.recover()
    other = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
    other._release_sandbox = recovered.release
    other._confirm_sandbox = recovered.confirm_cleanup
    await other.request_cancel(run_id, "释放空间后停止")
    assert not (await other.complete_cancellation(run_id)).state.is_ended()
    assert (await other.refresh_cancellation_progress(run_id)).diagnostic_code == "sandbox_process_cleanup_unverified"
    result = await other.confirm_cancellation_cleanup(run_id, "已核实预检进程和句柄退出")
    assert result.state.outcome() is RunOutcome.CANCELLED


async def test_creation_requires_durable_name_before_launch(tmp_path, monkeypatch):
    engine, request, service, workspace = scenario(tmp_path, [])
    run_id = await engine.prepare_run(request)
    permit = Permit(run_id, request.execution_binding.sandbox_id, "python", "sha256:" + "c" * 64,
                    (), (), False, workspace, workspace, None)
    original = Path.write_text

    def write(path, *args, **kwargs):
        if path == service._process_marker(run_id):
            raise OSError(errno.ENOSPC, "无法记录容器名")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)
    with pytest.raises(SandboxNotStarted, match="无法记录容器名"):
        await service.open(permit, {})
    service.backend.create.assert_not_awaited()
    service.backend.remove.assert_not_awaited()
    assert not service._process_marker(run_id).exists()
    assert not list(service.root.glob("dotclaw-sbx-*"))


@pytest.mark.parametrize("fault", [None, "absent", "label", "handle"])
async def test_restart_rechecks_late_creation_after_client_confirmation(tmp_path, fault):
    engine, request, service, _ = scenario(tmp_path, [import_call()])
    first = await engine.execute(request)
    run_id = first.run_id
    lost = tmp_path / "lost"

    async def creating(name, image, inputs):
        # 截取创建已发起、容器还未登记的真实文件状态。失主后的宿主不继承活锁。
        shutil.copytree(service.root, lost / "private", ignore=shutil.ignore_patterns("lease", "admission-*"))
        shutil.copytree(tmp_path / "runtime", lost / "runtime")
        return "a" * 64

    service.backend.create.side_effect = creating
    await engine.resolve_approval(first.approval_id, True)
    await service.shutdown()
    recovery = SandboxService(lost / "private", service.settings, FileAccessGuard())
    directory, = recovery.root.glob("dotclaw-sbx-*")
    assert (directory / "owner").exists() and not (directory / "container").exists()
    name, cid = directory.name, "b" * 64
    containers = set()
    checks = []

    async def cli(*args):
        if args[:2] == ("container", "inspect"):
            assert args[-1] == name
            checks.append(name)
            if len(checks) == 1:
                assert (directory / "input").is_dir()
                # 重启查询取得不存在的响应后，旧客户端才完成创建。
                if fault != "absent":
                    containers.add(cid)
                return ProcessResult(1, b"", f"Error: No such container: {name}\n".encode())
            if not containers:
                return ProcessResult(1, b"", f"Error: No such container: {name}\n".encode())
            if len(checks) == 2 and fault == "handle":
                raise ResourceCleanupError("process_tree", "process_handle_close_failed", "复查句柄未关闭")
            label = "other" if len(checks) == 2 and fault == "label" else name
            return ProcessResult(0, f"{cid} /{name} {label}\n".encode(), b"")
        assert args == ("rm", "-f", cid)
        containers.remove(cid)
        return ProcessResult(0, f"{cid}\n".encode(), b"")

    recovery.backend._run = AsyncMock(side_effect=cli)
    await recovery.recover()
    assert containers == (set() if fault == "absent" else {cid})
    restarted = _engine(lost / "runtime", context_tool_names=SANDBOX_TOOLS)
    restarted._release_sandbox = recovery.release
    restarted._confirm_sandbox = recovery.confirm_cleanup
    restarted._recovered_sandboxes = frozenset(recovery.recovered)
    await restarted.request_cancel(run_id, "重启后停止")
    await restarted.recover_cancellations()
    assert not (await restarted.complete_cancellation(run_id)).state.is_ended()
    if fault in {"label", "handle"}:
        with pytest.raises(ResourceCleanupError):
            await restarted.confirm_cancellation_cleanup(run_id, "旧创建客户端已退出")
        assert (await restarted.refresh_cancellation_progress(run_id)).phase is CancellationPhase.BLOCKED
        assert recovery._process_marker(run_id).exists() and containers == {cid}
    result = await restarted.confirm_cancellation_cleanup(run_id, "已核实客户端全部退出")
    assert result.state.outcome() is RunOutcome.CANCELLED
    assert not containers
    assert not recovery._process_marker(run_id).exists()
    assert len(checks) == (3 if fault in {"label", "handle"} else 2)


async def test_confirmation_audit_excludes_new_removal_failure(tmp_path, monkeypatch):
    engine, request, service, _ = scenario(tmp_path, _calls())
    engine._tool_port._executor._approval_commands.add(EXECUTE)
    engine._confirm_sandbox = service.confirm_cleanup
    first = await engine.execute(request)
    waiting = await engine.resolve_approval(first.approval_id, True)
    run_id = waiting.run_id
    service.backend.remove.side_effect = ResourceCleanupError(
        "process_tree", "process_handle_close_failed", "移除客户端未退出")
    await engine.request_cancel(run_id, "停止")
    assert not (await engine.complete_cancellation(run_id)).state.is_ended()
    with monkeypatch.context() as patch:
        patch.setattr(engine, "_event", AsyncMock(side_effect=OSError("审计写入失败")))
        with pytest.raises(OSError, match="审计写入失败"):
            await engine.confirm_cancellation_cleanup(run_id, "写入确认依据")
    assert service._process_marker(run_id, removing=True).exists()
    assert (await engine.refresh_cancellation_progress(run_id)).phase is CancellationPhase.BLOCKED
    event = engine._event
    attempts = []

    async def during_audit(run, sequence, event_type, *args):
        result = await event(run, sequence, event_type, *args)
        if event_type is RunEventType.CANCELLATION_CLEANUP_CONFIRMED:
            # 人工核实的是旧故障，不能顺便确认宿主关闭重试产生的新故障。
            with pytest.raises(ResourceCleanupError):
                await service.release(run_id)
            attempts.append(service.backend.remove.await_count)
            service.backend.remove.side_effect = None
        return result

    monkeypatch.setattr(engine, "_event", during_audit)
    try:
        result = await engine.confirm_cancellation_cleanup(run_id, "已核实旧客户端退出")
        assert attempts == [1]
        assert result.state.outcome() is RunOutcome.CANCELLED
        assert service.backend.remove.await_count == 2
    finally:
        service.backend.remove.side_effect = None
        async with service.confirm_cleanup(run_id):
            pass
        await service.shutdown()


async def test_other_host_cannot_confirm_a_removal_still_in_progress(tmp_path):
    engine, request, service, _ = scenario(tmp_path, _calls())
    engine._tool_port._executor._approval_commands.add(EXECUTE)
    first = await engine.execute(request)
    waiting = await engine.resolve_approval(first.approval_id, True)
    run_id = waiting.run_id
    other = SandboxService(service.root, service.settings, FileAccessGuard())
    fault = ResourceCleanupError("process_tree", "process_handle_close_failed", "移除客户端未退出")
    service.backend.remove.side_effect = fault
    with pytest.raises(ResourceCleanupError):
        await service.release(run_id)

    async def retry(*args):
        # 另一宿主对上次故障的人工确认不能撤下本次回收所需的证据。
        with pytest.raises(ResourceCleanupError, match="尚未结束"):
            async with other.confirm_cleanup(run_id):
                pytest.fail("仍在移除时不能写入确认审计")
        raise fault

    try:
        service.backend.remove.side_effect = retry
        with pytest.raises(ResourceCleanupError):
            await service.release(run_id)
        service.backend.remove.side_effect = None
        with pytest.raises(ResourceCleanupError, match="客户端"):
            await service.release(run_id)
        async with other.confirm_cleanup(run_id):
            assert other._process_marker(run_id, removing=True).exists()
        await service.release(run_id)
    finally:
        service.backend.remove.side_effect = None
        async with other.confirm_cleanup(run_id):
            pass
        await service.shutdown()


async def test_cancel_during_first_snapshot_waits_and_stops_next_read(tmp_path: Path, monkeypatch):
    call = import_call()
    call = replace(call, arguments={**call.arguments, "inputs": ["数据.csv", "next.csv"]})
    engine, request, service, workspace = scenario(tmp_path, [call])
    (workspace / "next.csv").write_bytes(b"n\n9\n")
    other = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
    second = SandboxService(service.root, service.settings, FileAccessGuard())
    second.backend = AsyncMock()
    other._release_sandbox = second.release
    loop = asyncio.get_running_loop()
    entered, resume = asyncio.Event(), threading.Event()
    reads = []
    original = files.read_regular

    def read(path, limit):
        reads.append(path.name)
        if len(reads) == 1:
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(15)
        return original(path, limit)

    monkeypatch.setattr(files, "read_regular", read)
    run_id = await engine.prepare_run(request)
    driver = asyncio.create_task(engine.start_prepared(run_id))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        await other.request_cancel(run_id, "读取中停止")
        early = await other.complete_cancellation(run_id)
        resume.set()
        await driver
        assert not early.state.is_ended()
        assert reads == ["数据.csv"]
        service.backend.image_id.assert_not_awaited()
        assert (await other.complete_cancellation(run_id)).state.outcome() is RunOutcome.CANCELLED
    finally:
        resume.set()
        if not driver.done():
            await driver
        await service.shutdown()


async def test_recovery_cannot_reclaim_while_owner_removes_private_files(tmp_path: Path, monkeypatch):
    engine, request, service, _ = scenario(tmp_path, _calls())
    engine._tool_port._executor._approval_commands.add(EXECUTE)
    first = await engine.execute(request)
    waiting = await engine.resolve_approval(first.approval_id, True)
    directory = service._tasks[waiting.run_id].directory
    second = SandboxService(service.root, service.settings, FileAccessGuard())
    second.backend = AsyncMock()
    second.backend.remove.side_effect = ResourceCleanupError("container", "duplicate", "不能重复接管")
    entered, resume = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    original = sandbox_module.shutil.rmtree

    def remove(path, *args, **kwargs):
        if path == directory:
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(15)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(sandbox_module.shutil, "rmtree", remove)
    releasing = asyncio.create_task(service.release(waiting.run_id))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        await second.recover()
        second.backend.remove.assert_not_awaited()
        assert not second.recovered
    finally:
        resume.set()
        await releasing
        await service.shutdown()


async def test_directory_retry_does_not_start_an_unowned_client(tmp_path: Path, monkeypatch):
    owner, request, service, _ = scenario(tmp_path, _calls())
    owner._tool_port._executor._approval_commands.add(EXECUTE)
    other = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
    second = SandboxService(service.root, service.settings, FileAccessGuard())
    second.backend = AsyncMock()
    other._release_sandbox = second.release
    first = await owner.execute(request)
    waiting = await owner.resolve_approval(first.approval_id, True)
    run_id = waiting.run_id
    task = service._tasks[run_id]
    original = sandbox_module.shutil.rmtree
    early = []

    def occupied(path, *args, **kwargs):
        if path == task.directory:
            raise PermissionError("模拟目录短暂被占用")
        return original(path, *args, **kwargs)

    async def unexpected_remove(*args):
        # 没有归属记录时，另一宿主无法知道又有新的客户端在运行。
        early.append((await other.complete_cancellation(run_id)).state.outcome())
        raise ResourceCleanupError("process_tree", "process_handle_close_failed", "重复查询未收尾")

    try:
        await owner.request_cancel(run_id, "回收中停止")
        with monkeypatch.context() as patch:
            patch.setattr(sandbox_module.shutil, "rmtree", occupied)
            assert not (await owner.complete_cancellation(run_id)).state.is_ended()
        assert task.lease.closed and not (task.directory / "owner").exists()
        service.backend.remove.side_effect = unexpected_remove
        result = await owner.complete_cancellation(run_id)
        assert not early, early
        assert result.state.outcome() is RunOutcome.CANCELLED
        assert not task.directory.exists()
        service.backend.remove.assert_awaited_once()
    finally:
        service.backend.remove.side_effect = None
        async with service.confirm_cleanup(run_id):
            pass
        await service.shutdown()


@pytest.mark.parametrize("operation", [EXECUTE, EXPORT])
async def test_expiry_cannot_settle_before_client_or_publication_finishes(tmp_path: Path, monkeypatch, operation):
    call = _calls()[1] if operation == EXECUTE else ToolCall("output", EXPORT, {"filename": "result.txt"})
    engine, request, service, _ = scenario(tmp_path, [import_call(), call])
    other = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
    second = SandboxService(service.root, service.settings, FileAccessGuard())
    second.backend = AsyncMock()
    other._release_sandbox = second.release
    other._confirm_sandbox = second.confirm_cleanup
    loop = asyncio.get_running_loop()
    entered, resume = asyncio.Event(), threading.Event()
    original = sandbox_module.publish

    def publish(*args):
        loop.call_soon_threadsafe(entered.set)
        assert resume.wait(15)
        return original(*args)

    async def execute(*args):
        entered.set()
        assert await asyncio.to_thread(resume.wait, 15)
        raise ResourceCleanupError("process_tree", "process_handle_close_failed", "客户端未关闭")

    monkeypatch.setattr(sandbox_module, "publish", publish)
    service.backend.execute.side_effect = execute
    first = await engine.execute(request)
    run_id = first.run_id
    driver = asyncio.create_task(engine.resolve_approval(first.approval_id, True))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        task = service._tasks[run_id]
        service._expire(task)
        await task.cleanup
        assert not task.directory.exists()
        await other.request_cancel(run_id, "环境已到期")
        early = await other.complete_cancellation(run_id)
        resume.set()
        await driver
        assert not early.state.is_ended()
        result = await other.complete_cancellation(run_id)
        if operation == EXECUTE:
            assert not result.state.is_ended()
            assert (await other.refresh_cancellation_progress(run_id)).diagnostic_code == "sandbox_process_cleanup_unverified"
            result = await other.confirm_cancellation_cleanup(run_id, "已核实客户端退出")
        assert result.state.outcome() is RunOutcome.CANCELLED
    finally:
        resume.set()
        if not driver.done():
            await driver
        await service.shutdown()


async def test_process_marker_after_directory_snapshot_blocks_settlement(tmp_path: Path, monkeypatch):
    _, _, service, _ = scenario(tmp_path, [])
    original = Path.iterdir

    def entries(path):
        yield from original(path)
        if path == service.root:
            service._process_marker("run").touch()

    monkeypatch.setattr(Path, "iterdir", entries)
    with pytest.raises(ResourceCleanupError, match="客户端"):
        await service.release("run")


async def test_cancel_during_output_read_rejects_publish_and_late_execution(tmp_path: Path):
    engine, request, service, workspace = scenario(tmp_path, _calls())
    engine._tool_port._executor._approval_commands.add(EXECUTE)
    other = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
    first = await engine.execute(request)
    run_id = first.run_id

    async def cancel_while_reading(*args):
        await other.request_cancel(run_id, "取回文件时取消")
        return b"7"

    service.backend.read_output.side_effect = cancel_while_reading
    try:
        waiting = await engine.resolve_approval(first.approval_id, True)
        assert waiting.state.is_waiting_approval()
        with pytest.raises(PermissionError, match="停止"):
            await service.export(run_id, "result.txt")
        assert not (workspace / "sandbox-results").exists()
        with pytest.raises(PermissionError, match="停止"):
            await service.execute(run_id, "python", "print(1)")
        service.backend.execute.assert_not_awaited()
    finally:
        await service.shutdown()


@_BACKENDS
async def test_other_host_cancels_before_owner_is_published(tmp_path: Path, monkeypatch, docker: bool) -> None:
    engine, request, service, _ = scenario(tmp_path, [import_call()], docker=docker)
    if docker:
        service.backend.create = AsyncMock(wraps=service.backend.create)
        service.backend.remove = AsyncMock(wraps=service.backend.remove)
    other = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
    second = SandboxService(service.root, service.settings, FileAccessGuard())
    second.backend = AsyncMock()
    other._release_sandbox = second.release
    first = await engine.execute(request)
    entered, resume = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    original = Path.replace

    def pause_owner(path, target):
        if path.name == "owner.tmp":
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(15)
        return original(path, target)

    monkeypatch.setattr(Path, "replace", pause_owner)
    driver = asyncio.create_task(engine.resolve_approval(first.approval_id, True))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        await other.request_cancel(first.run_id, "创建期间停止")
        result = await other.complete_cancellation(first.run_id)
        resume.set()
        await driver
        assert not result.state.is_ended()
        service.backend.create.assert_not_awaited()
        service.backend.remove.assert_not_awaited()
        second.backend.remove.assert_not_awaited()
        assert (await other.complete_cancellation(first.run_id)).state.outcome() is RunOutcome.CANCELLED
        assert not list(service.root.glob("admission-*"))
        assert not list(service.root.glob("dotclaw-sbx-*"))
    finally:
        resume.set()
        if not driver.done():
            await driver
        await service.shutdown()


async def test_image_check_holds_lease_and_cancel_prevents_late_admission(tmp_path: Path) -> None:
    engine, request, service, workspace = scenario(tmp_path, [import_call()])
    first = await engine.execute(request)
    run_id, identity = first.run_id, request.execution_binding.sandbox_id
    entered, resume = asyncio.Event(), asyncio.Event()
    image_id = service.backend.image_id.return_value

    async def lookup(image):
        entered.set()
        await resume.wait()
        return image_id

    service.backend.image_id = AsyncMock(side_effect=lookup)
    other = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
    second = SandboxService(service.root, service.settings, FileAccessGuard())
    second.backend = AsyncMock()
    other._release_sandbox = second.release
    query = asyncio.create_task(service.image_id(run_id, identity, "local"))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        await other.request_cancel(run_id, "预检期间停止")
        assert not (await other.complete_cancellation(run_id)).state.is_ended()
        await second.release("unrelated")
    finally:
        resume.set()
        await query
    assert (await other.complete_cancellation(run_id)).state.outcome() is RunOutcome.CANCELLED
    with pytest.raises(PermissionError, match="停止"):
        await service.image_id(run_id, identity, "local")
    permit = Permit(run_id, identity, "python", image_id, (), (), False, workspace, workspace, None)
    with pytest.raises(PermissionError, match="停止"):
        await service.open(permit, {})
    service.backend.image_id.assert_awaited_once()
    service.backend.create.assert_not_awaited()
    service.backend.remove.assert_not_awaited()
    assert not list(service.root.glob("admission-*"))


@_BACKENDS
@pytest.mark.parametrize("query", ["preflight", "inspect"])
async def test_image_check_failure_survives_removal_and_restart(tmp_path: Path, query: str, docker: bool) -> None:
    next_call = replace(import_call(), call_id="again") if query == "preflight" else ToolCall("inspect", INSPECT, {})
    engine, request, service, _ = scenario(tmp_path, [import_call(), next_call], docker=docker)
    if docker:
        service.backend.create = AsyncMock(wraps=service.backend.create)
    first = await engine.execute(request)
    run_id = first.run_id
    original = service.backend.image_id

    async def lookup(image):
        ident = await original(image)
        # 即便使用真实镜像，句柄关闭失败也只通过注入诊断模拟。
        if service.active(run_id):
            raise ResourceCleanupError("process_tree", "process_handle_close_failed", "镜像检查句柄未关闭")
        return ident

    service.backend.image_id = AsyncMock(side_effect=lookup)
    try:
        if query == "preflight":
            with pytest.raises(ResourceCleanupError, match="句柄"):
                await engine.resolve_approval(first.approval_id, True)
        else:
            result = await engine.resolve_approval(first.approval_id, True)
            assert result.error and not result.state.is_ended()
        assert await engine._run_repository.load_cancellation(request.scope, run_id) is None
        assert run_id not in service._tasks
        assert not list(service.root.glob("dotclaw-sbx-*"))
        restarted = SandboxService(service.root, service.settings, FileAccessGuard())
        restarted.backend = service.backend
        await restarted.recover()
        other = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
        other._release_sandbox = restarted.release
        other._confirm_sandbox = restarted.confirm_cleanup
        other._recovered_sandboxes = frozenset(restarted.recovered)
        await other.request_cancel(run_id, "重启后停止")
        assert not (await other.complete_cancellation(run_id)).state.is_ended()
        assert (await other.refresh_cancellation_progress(run_id)).diagnostic_code == "sandbox_process_cleanup_unverified"
        assert (await other.confirm_cancellation_cleanup(run_id, "已核实镜像客户端退出")).state.outcome() is RunOutcome.CANCELLED
        assert not list(service.root.glob("dotclaw-sbx-*"))
        service.backend.create.assert_awaited_once()
    finally:
        await service.shutdown()


@_BACKENDS
async def test_other_host_cannot_settle_active_sandbox(tmp_path: Path, docker: bool) -> None:
    owner, request, service, _ = scenario(tmp_path, _calls(), docker=docker)
    owner._tool_port._executor._approval_commands.add(EXECUTE)
    other = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
    second = SandboxService(service.root, service.settings, FileAccessGuard())
    second.backend = AsyncMock()
    other._release_sandbox = second.release
    try:
        first = await owner.execute(request)
        waiting = await owner.resolve_approval(first.approval_id, True)
        assert waiting.state.is_waiting_approval()
        run_id = waiting.run_id
        active = service._tasks[run_id]
        await second.recover()
        assert not second.recovered
        await other.request_cancel(run_id, "另一宿主关闭")
        result = await other.complete_cancellation(run_id)
        assert service.active(run_id) and (active.directory / "input/数据.csv").exists()
        second.backend.remove.assert_not_awaited()
        assert result.control_status == "cancelling" and not result.state.is_ended()
        assert (await other.refresh_cancellation_progress(run_id)).phase is CancellationPhase.BLOCKED
        assert not (await other.complete_cancellation(run_id)).state.is_ended()
        assert not (await other.confirm_cancellation_cleanup(run_id, "只核对了本宿主")).state.is_ended()
        await second.release("unrelated")
        assert service.active(run_id)
        await service.release(run_id)
        assert (await other.complete_cancellation(run_id)).state.outcome() is RunOutcome.CANCELLED
    finally:
        await service.shutdown()


@pytest.mark.parametrize("code,browser_failed", [
    ("process_termination_failed", False), ("process_handle_close_failed", False), ("spawn_cleanup_failed", True),
])
async def test_container_retry_does_not_confirm_client_cleanup(tmp_path: Path, code: str, browser_failed: bool) -> None:
    engine, request, service, _ = scenario(tmp_path, _calls())
    engine._tool_port._executor._approval_commands.add(EXECUTE)
    try:
        first = await engine.execute(request)
        waiting = await engine.resolve_approval(first.approval_id, True)
        assert waiting.state.is_waiting_approval()
        run_id = waiting.run_id
        service.backend.remove.side_effect = [ResourceCleanupError("process_tree", code, "客户端未退出"), None]
        if browser_failed:
            engine._release_run_tools = AsyncMock(side_effect=ResourceCleanupError(
                "browser", "browser_cleanup_unverified", "浏览器未关闭"))
        await engine.request_cancel(run_id, "停止")
        assert not (await engine.complete_cancellation(run_id)).state.is_ended()
        # 单独确认容器已删除，不能由此认定宿主进程和句柄也已回收。
        with pytest.raises(ResourceCleanupError, match="客户端"):
            await service.release(run_id)
        assert not list(service.root.glob("dotclaw-sbx-*"))
        assert not (await engine.complete_cancellation(run_id)).state.is_ended()
        blocked = await engine.refresh_cancellation_progress(run_id)
        assert blocked.phase is CancellationPhase.BLOCKED
        assert "process" in blocked.diagnostic_code
        assert ("browser" in blocked.diagnostic_code) is browser_failed
        restarted = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
        restarted._release_sandbox = service.release
        restarted._confirm_sandbox = service.confirm_cleanup
        restarted._confirm_run_tools = Mock()
        restarted._recovered_sandboxes = frozenset({(run_id, request.execution_binding.sandbox_id)})
        await restarted.recover_cancellations()
        assert not (await restarted.complete_cancellation(run_id)).state.is_ended()
        assert (await restarted.refresh_cancellation_progress(run_id)).diagnostic_code == blocked.diagnostic_code
        result = await restarted.confirm_cancellation_cleanup(run_id, "已核对浏览器、客户端进程和句柄")
        assert result.state.outcome() is RunOutcome.CANCELLED
        if browser_failed:
            restarted._confirm_run_tools.assert_called_once_with(run_id)
        else:
            restarted._confirm_run_tools.assert_not_called()
    finally:
        await service.shutdown()


@pytest.mark.parametrize("restart", [False, True])
async def test_client_failure_before_cancel_still_requires_confirmation(tmp_path: Path, restart: bool) -> None:
    engine, request, service, _ = scenario(tmp_path, _calls())
    engine._tool_port._executor._approval_commands.add(EXECUTE)
    engine._confirm_sandbox = service.confirm_cleanup
    try:
        first = await engine.execute(request)
        waiting = await engine.resolve_approval(first.approval_id, True)
        run_id = waiting.run_id
        service.backend.remove.side_effect = [
            ResourceCleanupError("process_tree", "process_handle_close_failed", "关闭句柄失败"), None,
        ]
        with pytest.raises(ResourceCleanupError, match="句柄"):
            await engine.abandon_run(run_id)
        assert await engine._run_repository.load_cancellation(request.scope, run_id) is None
        if restart:
            # 模拟失主，启动清理可以证明容器消失，但没有客户端退出证据。
            service._tasks.pop(run_id).lease.close()
            restarted = SandboxService(service.root, service.settings, FileAccessGuard())
            restarted.backend = service.backend
            await restarted.recover()
            engine = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
            engine._release_sandbox = restarted.release
            engine._confirm_sandbox = restarted.confirm_cleanup
            engine._recovered_sandboxes = frozenset(restarted.recovered)
        await service.release("unrelated")
        async with service.confirm_cleanup("unrelated"):
            assert service._process_marker(run_id, removing=True).exists()
        await engine.request_cancel(run_id, "稍后停止")
        assert not (await engine.complete_cancellation(run_id)).state.is_ended()
        blocked = await engine.refresh_cancellation_progress(run_id)
        assert blocked.diagnostic_code == "sandbox_process_cleanup_unverified"
        assert not list(service.root.glob("dotclaw-sbx-*"))
        assert (await engine.confirm_cancellation_cleanup(run_id, "已核实句柄释放")).state.outcome() is RunOutcome.CANCELLED
    finally:
        await service.shutdown()


async def test_failed_client_and_failed_removal_keep_process_evidence(tmp_path: Path, monkeypatch) -> None:
    engine, request, service, _ = scenario(tmp_path, _calls())
    engine._confirm_sandbox = service.confirm_cleanup
    service.backend.execute.side_effect = ResourceCleanupError("process_tree", "process_termination_failed", "客户端未退出")
    service.backend.remove.side_effect = [ResourceCleanupError("container", "docker_remove_failed", "容器未移除"), None]
    original = Path.unlink

    def occupied(path, *args, **kwargs):
        if path.name == "program" and service.backend.remove.await_count == 1:
            raise PermissionError("客户端仍持有程序输入")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", occupied)
    try:
        first = await engine.execute(request)
        result = await engine.resolve_approval(first.approval_id, True)
        assert not result.state.is_ended() and result.control_status != "cancelling"
        run_id = result.run_id
        pending, = engine._cancellation_service.pending_operations(run_id)
        assert pending.cleanup_error == "sandbox_process_cleanup_unverified"
        await engine.request_cancel(run_id, "停止")
        with pytest.raises(ResourceCleanupError, match="客户端"):
            await service.release(run_id)
        assert not (await engine.complete_cancellation(run_id)).state.is_ended()
        blocked = await engine.refresh_cancellation_progress(run_id)
        assert blocked.phase is CancellationPhase.BLOCKED and "process" in blocked.diagnostic_code
        assert (await engine.confirm_cancellation_cleanup(run_id, "已核实客户端退出")).state.outcome() is RunOutcome.CANCELLED
    finally:
        await service.shutdown()


async def test_actual_cancel_during_execution_keeps_requested_cleanup(tmp_path: Path) -> None:
    engine, request, service, _ = scenario(tmp_path, _calls())
    started = asyncio.Event()

    async def execute(*args) -> None:
        started.set()
        await asyncio.Event().wait()

    service.backend.execute.side_effect = execute
    service.backend.remove.side_effect = [ResourceCleanupError("container", "docker_remove_failed", "未移除"), None]
    first = await engine.execute(request)
    driver = asyncio.create_task(engine.resolve_approval(first.approval_id, True))
    try:
        await asyncio.wait_for(started.wait(), 10)
        await engine.request_cancel(first.run_id, "执行时取消")
        result = await driver
        assert result.control_status == "cancelling"
        record = await engine.refresh_cancellation_progress(first.run_id)
        assert record.phase is CancellationPhase.BLOCKED
        assert record.diagnostic_code == "sandbox_cleanup_unverified"
        assert (await engine.complete_cancellation(first.run_id)).state.outcome() is RunOutcome.CANCELLED
        assert service.backend.remove.await_count == 2
    finally:
        if not driver.done():
            driver.cancel()
            await asyncio.gather(driver, return_exceptions=True)
        await service.shutdown()


async def test_timeout_cleanup_failure_without_cancel_stays_blocked(tmp_path: Path) -> None:
    engine, request, service, _ = scenario(tmp_path, _calls())
    service.backend.execute.side_effect = TimeoutError
    service.backend.remove.side_effect = [ResourceCleanupError("container", "docker_remove_failed", "未移除"), None]
    coordinator = RunCoordinator(engine, run_change_notifier=engine._run_change_notifier)
    engine.complete_cancellation = AsyncMock(wraps=engine.complete_cancellation)
    try:
        first = await coordinator.submit(request)
        result = await coordinator.resolve_approval(first.approval_id, True)
        await asyncio.gather(*tuple(coordinator._cancellation_jobs.values()), return_exceptions=True)
        assert await engine._run_repository.load_cancellation(request.scope, result.run_id) is None
        engine.complete_cancellation.assert_not_awaited()
        assert result.control_status != "cancelling" and result.error and not result.state.is_ended()
        pending = engine._cancellation_service.pending_operations(result.run_id)
        assert len(pending) == 1 and pending[0].cleanup_error == "sandbox_cleanup_unverified"
        resumed = await engine.resume_run(result.run_id)
        assert resumed.error and not resumed.state.is_ended()
        service.backend.execute.assert_awaited_once()
        await engine.request_cancel(result.run_id, "明确停止")
        assert (await engine.complete_cancellation(result.run_id)).state.outcome() is RunOutcome.CANCELLED
        assert not engine._cancellation_service.pending_operations(result.run_id)
    finally:
        await service.shutdown()
