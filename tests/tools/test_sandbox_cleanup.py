"""从运行账本和取消记录核对多宿主及清理失败的实际结果。"""

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from dotclaw.common.resource_errors import ResourceCleanupError
from dotclaw.runtime.application.run_coordinator import RunCoordinator
from dotclaw.runtime.application.sandbox import SANDBOX_TOOLS
from dotclaw.runtime.domain.cancellation import CancellationPhase
from dotclaw.runtime.domain.facts import ToolCall
from dotclaw.runtime.domain.state import RunOutcome
from dotclaw.tools.file_access_guard import FileAccessGuard
from dotclaw.tools.sandbox.service import SandboxService
from dotclaw.tools.sandbox.tools import EXECUTE
from tests.runtime_v2.test_runtime_engine import _engine
from tests.tools.test_sandbox_runtime import import_call, scenario


def _calls() -> list[ToolCall]:
    return [import_call(), ToolCall("code", EXECUTE, {"language": "python", "code": "print(7)"})]


@pytest.mark.parametrize("docker", [False, pytest.param(True, marks=pytest.mark.skipif(
    not os.getenv("DOTCLAW_TEST_SANDBOX_IMAGE"), reason="未指定本地验收镜像"))])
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
        service.confirm_cleanup("unrelated")
        await engine.request_cancel(run_id, "稍后停止")
        assert not (await engine.complete_cancellation(run_id)).state.is_ended()
        blocked = await engine.refresh_cancellation_progress(run_id)
        assert blocked.diagnostic_code == "sandbox_process_cleanup_unverified"
        assert not list(service.root.glob("dotclaw-sbx-*"))
        assert (await engine.confirm_cancellation_cleanup(run_id, "已核实句柄释放")).state.outcome() is RunOutcome.CANCELLED
    finally:
        await service.shutdown()


async def test_failed_client_and_failed_removal_keep_process_evidence(tmp_path: Path) -> None:
    engine, request, service, _ = scenario(tmp_path, _calls())
    engine._confirm_sandbox = service.confirm_cleanup
    service.backend.execute.side_effect = ResourceCleanupError("process_tree", "process_termination_failed", "客户端未退出")
    service.backend.remove.side_effect = [ResourceCleanupError("container", "docker_remove_failed", "容器未移除"), None]
    try:
        first = await engine.execute(request)
        result = await engine.resolve_approval(first.approval_id, True)
        assert not result.state.is_ended() and result.control_status != "cancelling"
        run_id = result.run_id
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
