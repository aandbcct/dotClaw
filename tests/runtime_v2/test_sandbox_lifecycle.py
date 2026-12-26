"""合成运行验证沙箱释放顺序、取消竞争和清理失败证据。"""

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from dotclaw.common.resource_errors import ResourceCleanupError
from dotclaw.runtime.application.operation import RunOperationCleanupError, RunOperationKind
from dotclaw.runtime.application.sandbox import sandbox_binding
from dotclaw.runtime.domain.cancellation import CancellationPhase
from dotclaw.runtime.domain.state import RunOutcome
from tests.runtime_v2.test_runtime_engine import ApprovalLLM, ApprovalTool, _engine, _request as ordinary_request


def _request(session_id: str):
    return replace(ordinary_request(session_id), execution_binding=sandbox_binding())


async def test_approval_keeps_sandbox_until_success(tmp_path: Path) -> None:
    engine = _engine(tmp_path, context_tool_names=("dangerous",))
    engine._llm_port, engine._tool_port = ApprovalLLM(), ApprovalTool()

    async def release(run_id: str) -> None:
        assert not engine._cancellation_service.gate(run_id).locked()
        run = await engine._run_repository.find_run(run_id)
        assert not run.state.is_ended()
        assert not await engine._run_repository.has_pending_success_commit(run.scope, run_id)

    engine._release_sandbox = AsyncMock(side_effect=release)
    waiting = await engine.execute(_request("sandbox-approval"))
    assert waiting.state.is_waiting_approval()
    engine._release_sandbox.assert_not_awaited()
    result = await engine.resolve_approval(waiting.approval_id, True)
    assert result.state.outcome() is RunOutcome.COMPLETED
    engine._release_sandbox.assert_awaited_once_with(waiting.run_id)


async def test_failed_run_releases_sandbox(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    engine._llm_port = ApprovalLLM()
    engine._release_sandbox = AsyncMock()
    result = await engine.execute(_request("sandbox-failure"))
    assert result.state.outcome() is RunOutcome.FAILED
    engine._release_sandbox.assert_awaited_once_with(result.run_id)


@pytest.mark.parametrize("abandon", [False, True])
async def test_release_error_prevents_terminal_commit(tmp_path: Path, abandon: bool) -> None:
    engine = _engine(tmp_path)
    run_id = await engine.prepare_run(_request("sandbox-cleanup-error"))
    engine._release_sandbox = AsyncMock(side_effect=ResourceCleanupError(
        "sandbox", "sandbox_cleanup_unverified", "无法确认释放"))
    with pytest.raises(ResourceCleanupError):
        await (engine.abandon_run(run_id) if abandon else engine.start_prepared(run_id))
    run = await engine._run_repository.find_run(run_id)
    assert not run.state.is_ended()
    assert not await engine._run_repository.has_pending_success_commit(run.scope, run_id)
    assert not engine._cancellation_service.has_driver(run_id)
    if abandon:
        engine._release_sandbox = AsyncMock()
        assert (await engine.abandon_run(run_id)).state.outcome() is RunOutcome.ABANDONED
        engine._release_sandbox.assert_awaited_once_with(run_id)


@pytest.mark.parametrize("abandon", [False, True])
async def test_cancel_during_release_wins(tmp_path: Path, abandon: bool) -> None:
    engine = _engine(tmp_path)
    run_id = await engine.prepare_run(_request("sandbox-race"))

    async def release(target: str) -> None:
        assert target == run_id
        assert not engine._cancellation_service.gate(target).locked()
        await engine.request_cancel(target, "释放时请求停止")

    engine._release_sandbox = release
    result = await (engine.abandon_run(run_id) if abandon else engine.start_prepared(run_id))
    if result.control_status == "cancelling":
        result = await engine.complete_cancellation(run_id)
    assert result.state.outcome() is RunOutcome.CANCELLED
    assert (await engine.complete_cancellation(run_id)).state.outcome() is RunOutcome.CANCELLED


async def test_cancel_repeatedly_during_failed_release_preserves_evidence(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    run_id = await engine.prepare_run(_request("sandbox-blocked"))
    entered, finish = asyncio.Event(), asyncio.Event()

    async def release(target: str) -> None:
        assert target == run_id
        assert not engine._cancellation_service.gate(target).locked()
        entered.set()
        await finish.wait()
        raise ResourceCleanupError("sandbox", "sandbox_cleanup_unverified", "无法确认释放")

    engine._release_sandbox = release
    await engine.request_cancel(run_id, "停止")
    task = asyncio.create_task(engine.complete_cancellation(run_id))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await engine.request_cancel(run_id, "再次停止")
    result = await engine.complete_cancellation(run_id)
    assert result.control_status == "cancelling" and not result.state.is_ended()
    engine = _engine(tmp_path)
    assert run_id in await engine.recover_cancellations()
    assert not (await engine.complete_cancellation(run_id)).state.is_ended()
    record = await engine.refresh_cancellation_progress(run_id)
    assert record.phase is CancellationPhase.BLOCKED
    assert record.diagnostic_code == "orphaned_tool_cleanup_unverified"
    engine._release_sandbox = AsyncMock()
    assert not (await engine.complete_cancellation(run_id)).state.is_ended()
    engine._release_sandbox.assert_not_awaited()
    result = await engine.confirm_cancellation_cleanup(run_id, "已核对容器与快照不存在")
    assert result.state.outcome() is RunOutcome.CANCELLED
    assert (await engine.refresh_cancellation_progress(run_id)).phase is CancellationPhase.SETTLED


@pytest.mark.parametrize("diagnostic", ["sandbox_cleanup_unverified", "process_cleanup_unverified"])
async def test_retry_can_only_clear_finished_sandbox_operation(tmp_path: Path, diagnostic: str) -> None:
    engine = _engine(tmp_path)
    run_id = await engine.prepare_run(_request("sandbox-operation"))
    service = engine._cancellation_service
    failed = AsyncMock(side_effect=ResourceCleanupError("tool", diagnostic, "工具清理失败"))
    with pytest.raises(RunOperationCleanupError):
        await service.run_operation(run_id, RunOperationKind.TOOL, failed)
    await engine.request_cancel(run_id, "停止")
    engine._release_sandbox = AsyncMock()
    result = await engine.complete_cancellation(run_id)
    if diagnostic == "sandbox_cleanup_unverified":
        engine._release_sandbox.assert_awaited_once_with(run_id)
        assert not service.pending_operations(run_id)
        assert result.state.outcome() is RunOutcome.CANCELLED
    else:
        assert not result.state.is_ended()
        assert service.pending_operations(run_id)[0].cleanup_error == diagnostic
        engine._release_sandbox.assert_not_awaited()


async def test_manual_confirmation_after_restart_without_service(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    run_id = await engine.prepare_run(_request("sandbox-confirm"))
    engine._release_sandbox = AsyncMock(side_effect=ResourceCleanupError(
        "sandbox", "sandbox_cleanup_unverified", "无法确认释放"))
    await engine.request_cancel(run_id, "停止")
    assert not (await engine.complete_cancellation(run_id)).state.is_ended()
    engine = _engine(tmp_path)
    result = await engine.confirm_cancellation_cleanup(run_id, "管理员已核实容器退出")
    assert result.state.outcome() is RunOutcome.CANCELLED


@pytest.mark.parametrize("abandon", [False, True])
async def test_cancel_during_failed_release_records_blocked(tmp_path: Path, abandon: bool) -> None:
    engine = _engine(tmp_path)
    run_id = await engine.prepare_run(_request("sandbox-race-failed"))

    async def release(target: str) -> None:
        await engine.request_cancel(target, "清理中取消")
        raise ResourceCleanupError("sandbox", "sandbox_cleanup_unverified", "无法确认释放")

    engine._release_sandbox = release
    with pytest.raises(ResourceCleanupError):
        await (engine.abandon_run(run_id) if abandon else engine.start_prepared(run_id))
    record = await engine.refresh_cancellation_progress(run_id)
    assert record.phase is CancellationPhase.BLOCKED
    assert record.diagnostic_code == "sandbox_cleanup_unverified"
    assert not (await engine._run_repository.find_run(run_id)).state.is_ended()


@pytest.mark.parametrize("browser_fails,sandbox_fails,diagnostic", [
    (False, False, None),
    (True, False, "browser_cleanup_unverified"),
    (False, True, "sandbox_cleanup_unverified"),
    (True, True, "browser_and_sandbox_cleanup_unverified"),
])
async def test_cancel_releases_both_and_preserves_each_failure(
    tmp_path: Path, browser_fails: bool, sandbox_fails: bool, diagnostic: str | None,
) -> None:
    engine = _engine(tmp_path)
    request = _request("joint-cleanup")
    run_id = await engine.prepare_run(request)
    browser = AsyncMock(side_effect=ResourceCleanupError(
        "browser", "browser_cleanup_unverified", "关页失败") if browser_fails else None)
    sandbox = AsyncMock(side_effect=ResourceCleanupError(
        "container", "sandbox_cleanup_unverified", "容器释放失败") if sandbox_fails else None)
    engine._release_run_tools, engine._release_sandbox = browser, sandbox
    await engine.request_cancel(run_id, "停止")
    result = await engine.complete_cancellation(run_id)
    browser.assert_awaited_once_with(run_id)
    sandbox.assert_awaited_once_with(run_id)
    record = await engine.refresh_cancellation_progress(run_id)
    assert record.diagnostic_code == diagnostic
    if diagnostic is None:
        assert record.phase is CancellationPhase.SETTLED
        assert result.state.outcome() is RunOutcome.CANCELLED
        return
    assert record.phase is CancellationPhase.BLOCKED and not result.state.is_ended()
    sandbox.side_effect = None
    retry = await engine.complete_cancellation(run_id)
    if not browser_fails:
        assert retry.state.outcome() is RunOutcome.CANCELLED
        assert sandbox.await_count == 2
        return
    assert not retry.state.is_ended()
    browser.assert_awaited_once()
    assert (await engine.refresh_cancellation_progress(run_id)).diagnostic_code == diagnostic
    # 换宿主后，容器的成功回执只能解除沙箱部分，不能清掉失败的浏览器记录。
    restarted = _engine(tmp_path)
    assert run_id in await restarted.recover_cancellations()
    assert (await restarted.refresh_cancellation_progress(run_id)).diagnostic_code == diagnostic
    restarted._recovered_sandboxes = frozenset({(run_id, request.execution_binding.sandbox_id)})
    await restarted.recover_cancellations()
    assert not (await restarted.complete_cancellation(run_id)).state.is_ended()
    assert (await restarted.refresh_cancellation_progress(run_id)).diagnostic_code == "browser_cleanup_unverified"
    result = await restarted.confirm_cancellation_cleanup(run_id, "已核实浏览器退出")
    assert result.state.outcome() is RunOutcome.CANCELLED


async def test_failed_run_reports_both_cleanup_errors(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    engine._llm_port = ApprovalLLM()
    browser = ResourceCleanupError("browser", "browser_cleanup_unverified", "关页失败")
    sandbox = ResourceCleanupError("container", "sandbox_cleanup_unverified", "容器释放失败")
    engine._release_run_tools = AsyncMock(side_effect=browser)
    engine._release_sandbox = AsyncMock(side_effect=sandbox)
    with pytest.raises(ResourceCleanupError) as failed:
        await engine.execute(_request("joint-failure"))
    assert failed.value.diagnostic_code == "browser_and_sandbox_cleanup_unverified"
    assert failed.value.__cause__.exceptions == (browser, sandbox)
