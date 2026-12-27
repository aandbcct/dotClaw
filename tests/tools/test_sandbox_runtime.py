"""从运行时冻结的权限和真实审批账本走到沙箱，模型只返回预定的合成调用。"""

import asyncio
import hashlib
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from dotclaw.agent.identity import AgentIdentity
from dotclaw.background.artifacts import BackgroundArtifactService
from dotclaw.bootstrap._host_components import _build_tools
from dotclaw.bootstrap.session_interaction import SessionInteractionService
from dotclaw.channel.web.activity import _run_activity
from dotclaw.channel.web.app import create_app
from dotclaw.config.settings import Config, ModelConfig, PermissionRole, RouterConfig
from dotclaw.main import _resolve_pending_approvals
from dotclaw.runtime.adapters.agent_policy_resolver import AgentPolicyResolver
from dotclaw.runtime.adapters.tool_executor_adapter import ToolExecutorAdapter
from dotclaw.runtime.application.run_coordinator import RunCoordinator
from dotclaw.runtime.application.sandbox import SANDBOX_TOOLS, sandbox_binding
from dotclaw.runtime.domain.cancellation import CancellationEffect, CancellationPhase
from dotclaw.runtime.domain.facts import MessageRole, RunMessage, RunMessageKind, RunOrigin, RunOriginKind, ToolCall
from dotclaw.runtime.domain.scope import ExecutionBinding, RunProfile, RunScope, RunScopeKind
from dotclaw.runtime.domain.state import RunOutcome
from dotclaw.tools.process_supervisor import ArgvResult
from dotclaw.tools.file_access_guard import FileAccessGuard
from dotclaw.tools.sandbox.service import Permit, SandboxService
from dotclaw.tools.sandbox.tools import EXECUTE, EXPORT, IMPORT
from dotclaw.trace.tool_redaction import display_tool_arguments
from tests.runtime_v2.test_runtime_engine import _engine, _request


def scenario(tmp_path, calls, *, docker=False):
    config = Config()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config.tools.policy.workspace_root = str(workspace)
    config.rbac.bindings["agent-1"] = "test"
    config.rbac.roles["test"] = PermissionRole((*SANDBOX_TOOLS, "builtin.process.execute", "builtin.files.write_text"), {})
    service = SandboxService(tmp_path / "private", config.tools.sandbox, FileAccessGuard())
    executor = _build_tools(config, None, sandbox=service)
    if not docker:
        service.backend = AsyncMock()
        service.backend.image_id.return_value = "sha256:" + "c" * 64
        service.backend.create.return_value = "a" * 64
        service.backend.execute.return_value = ArgvResult(0, b"ok", b"")
        service.backend.read_output.return_value = b"7"
    else:
        config.tools.sandbox.environments["python"] = os.environ["DOTCLAW_TEST_SANDBOX_IMAGE"]
    engine = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
    router = RouterConfig(models={"synthetic": ModelConfig(tokenizer_encoding="cl100k_base")})
    engine._policy_port = AgentPolicyResolver(AgentIdentity("agent-1"), config, executor, tmp_path, router_config=router)
    engine._tool_port = ToolExecutorAdapter(executor, run_repository=engine._run_repository)
    engine._release_sandbox = service.release
    engine._sandbox_commit_guard = service.commit_guard
    service.run_repository = engine._run_repository
    steps = iter(calls)

    async def model(*_):
        call = next(steps, None)
        return RunMessage(call.call_id + "-msg" if call else "done", 0, RunMessageKind.LLM_RESPONSE,
                          MessageRole.ASSISTANT, "" if call else "已结束", tool_calls=(call,) if call else ())

    engine._llm_port = SimpleNamespace(complete=model)
    request = replace(_request("isolated"), profile=RunProfile(("identity", "tools", "run_messages"), "", 12, False),
                      model_id="synthetic", execution_binding=sandbox_binding())
    (workspace / "数据.csv").write_bytes(b"n\n2\n5\n")
    return engine, request, service, workspace


def import_call():
    return ToolCall("import-1", IMPORT, {"environment": "python", "inputs": ["数据.csv"],
                                        "outputs": ["result.txt"], "return_output": True})


@pytest.mark.parametrize("docker", [False, pytest.param(True, marks=pytest.mark.skipif(
    not os.getenv("DOTCLAW_TEST_SANDBOX_IMAGE"), reason="未指定本地验收镜像"))])
async def test_full_csv_task_one_approval_retry_export_and_cleanup(tmp_path, docker):
    calls = [
        import_call(),
        ToolCall("code-1", EXECUTE, {"language": "python", "code": "raise ValueError('retry')"}),
        ToolCall("code-2", EXECUTE, {"language": "python", "code":
            "import csv\nfrom pathlib import Path\n"
            "rows = csv.DictReader(Path('/input/数据.csv').open())\n"
            "Path('value').write_text(str(sum(int(row['n']) for row in rows)))"}),
        ToolCall("code-3", EXECUTE, {"language": "sh", "code": "cat value > /output/result.txt"}),
        ToolCall("export-1", EXPORT, {"filename": "result.txt"}),
    ]
    engine, request, service, workspace = scenario(tmp_path, calls, docker=docker)
    if not docker:
        service.backend.execute.side_effect = [
            ArgvResult(1, b"", b"retry"), ArgvResult(0, b"", b""), ArgvResult(0, b"", b""),
        ]
    try:
        waiting = await engine.execute(request)
        assert waiting.state.is_waiting_approval(), waiting
        assert not list(service.root.glob("dotclaw-sbx-*"))
        result = await engine.resolve_approval(waiting.approval_id, True)
        assert result.state.outcome() is RunOutcome.COMPLETED, result
        ledger = await engine._run_repository.load_tool_ledger(request.scope, result.run_id)
        assert [record.call.name for record in ledger.calls] == [call.name for call in calls]
        assert sum(bool(record.approval_id) for record in ledger.calls) == 1
        assert all(record.state.value == "succeeded" for record in ledger.calls), [
            (record.state, record.result.output) for record in ledger.calls]
        assert json.loads(ledger.calls[1].result.output)["exit_code"] == 1
        assert json.loads(ledger.calls[2].result.output)["exit_code"] == 0
        receipt = json.loads(ledger.calls[-1].result.output)
        assert (workspace / receipt["path"]).read_bytes() == b"7"
        assert receipt["sha256"] == hashlib.sha256(b"7").hexdigest()
        assert not list(service.root.glob("dotclaw-sbx-*"))
        assert service.active(result.run_id) is None
        if not docker:
            service.backend.remove.assert_awaited_once()
    finally:
        await service.shutdown()


async def test_change_after_approval_request_is_rejected(tmp_path):
    engine, request, service, workspace = scenario(tmp_path, [import_call()])
    waiting = await engine.execute(request)
    assert waiting.state.is_waiting_approval()
    (workspace / "数据.csv").write_bytes(b"n\n1\n6\n")
    result = await engine.resolve_approval(waiting.approval_id, True)
    ledger = await engine._run_repository.load_tool_ledger(request.scope, result.run_id)
    assert ledger.calls[0].state.value == "failed"
    service.backend.create.assert_not_awaited()


async def test_rejected_approval_never_creates_container(tmp_path):
    engine, request, service, _ = scenario(tmp_path, [import_call()])
    waiting = await engine.execute(request)
    assert waiting.state.is_waiting_approval()
    await engine.resolve_approval(waiting.approval_id, False)
    service.backend.create.assert_not_awaited()


@pytest.mark.parametrize("background", [False, True])
async def test_hidden_sandbox_details_only_allow_rejection(tmp_path, background):
    name = "token=private-demo.txt"
    call = replace(import_call(), arguments={**import_call().arguments, "inputs": [name]})
    engine, request, service, workspace = scenario(tmp_path, [call])
    (workspace / name).write_bytes(b"n\n7\n")
    if background:
        job = SimpleNamespace(id="job", version=1)
        execution = SimpleNamespace(id="exec", job_id=job.id, job_version=1, job_snapshot=SimpleNamespace(job=job))

        async def find_execution(run_id):
            return SimpleNamespace(**vars(execution), run_id=run_id)

        artifacts = BackgroundArtifactService(SimpleNamespace(find_execution_by_run_id=find_execution), workspace)
        service.guard.artifacts = artifacts
        binding = ExecutionBinding(str(workspace), str(artifacts.artifact_root_for(execution)), SANDBOX_TOOLS, (), True)
        request = replace(request, scope=RunScope(RunScopeKind.BACKGROUND, "job", "exec"),
                          origin=RunOrigin(RunOriginKind.SCHEDULED, "exec"), projection_session_id=None,
                          execution_binding=sandbox_binding(binding, execution_id="exec"))
    runs = engine._run_repository
    coordinator = RunCoordinator(engine, run_change_notifier=engine._run_change_notifier)
    waiting = await coordinator.submit(request)
    assert waiting.state.is_waiting_approval(), waiting
    with pytest.raises(ValueError, match="缺少操作详情"):
        await coordinator.resolve_approval(waiting.approval_id, True)
    if background:
        assert await coordinator.inspect_approval(waiting.approval_id) == (None, None, None)
    else:
        interaction = SessionInteractionService(SimpleNamespace(load=AsyncMock(return_value=True)), None, coordinator,
                                                run_repository=runs, approval_repository=engine._approval_service._repository)
        original, preview = await interaction.approval_details(waiting.approval_id)
        assert original == call and preview == ""
        channel = SimpleNamespace(ask_user=AsyncMock(return_value="y"))
        assert await _resolve_pending_approvals(channel, interaction, waiting) == waiting
        prompt = channel.ask_user.await_args.args[0]
        assert "private-demo" not in prompt and "无法完整核对" in prompt
        activity = _run_activity(await runs.find_run(waiting.run_id), await runs.load_events(request.scope, waiting.run_id),
                                 await runs.load_messages(request.scope, waiting.run_id), False)
        assert activity.tools[0].arguments == {}
    await coordinator.resolve_approval(waiting.approval_id, False)
    ledger = await runs.load_tool_ledger(request.scope, waiting.run_id)
    assert ledger.calls[0].approval_decision is False
    service.backend.create.assert_not_awaited()


@pytest.mark.parametrize(("tool", "args"), [
    (EXECUTE, {"language": "sh", "code": "echo token=private-demo"}),
    (EXPORT, {"filename": "token=private-demo.txt"}),
])
def test_hide_entire_sandbox_operation_when_redacted(tool, args):
    assert display_tool_arguments(tool, args) == {}


async def test_restart_cancel_requires_matching_cleanup_evidence(tmp_path):
    engine, request, service, workspace = scenario(tmp_path, [import_call()])
    waiting = await engine.execute(request)
    run_id = waiting.run_id
    run = await engine._run_repository.find_run(run_id)
    checkpoint = await engine._checkpoint_repository.load(run.scope, run_id)
    async with engine._cancellation_service.gate(run_id):
        await engine._tool_recovery.decide_approval(run, waiting.approval_id, True, checkpoint)
    run = await engine._run_repository.find_run(run_id)
    checkpoint = await engine._checkpoint_repository.load(run.scope, run_id)
    async with engine._cancellation_service.gate(run_id):
        await engine._tool_recovery.begin_attempt(run, "import-1", checkpoint)
    identity = run.execution_binding.sandbox_id
    await service.open(Permit(run_id, identity, "python", "sha256:" + "c" * 64, (), (), False,
                              workspace, workspace / "sandbox-results" / identity, None), {})
    await engine.request_cancel(run_id, "模拟创建期间宿主退出")
    lost = service._tasks.pop(run_id)
    lost.expiry.cancel()
    lost.lease.close()
    recovery = SandboxService(service.root, service.settings, FileAccessGuard())
    recovery.backend = service.backend
    await recovery.recover()
    assert recovery.recovered == {(run_id, identity)}
    recovery.backend.remove.assert_awaited_once()
    for evidence in (frozenset(), frozenset({("other", identity), (run_id, "0" * 32)}), frozenset(recovery.recovered)):
        restarted = _engine(tmp_path / "runtime", context_tool_names=SANDBOX_TOOLS)
        restarted._release_sandbox = recovery.release
        restarted._recovered_sandboxes = evidence
        await restarted.recover_cancellations()
        result = await restarted.complete_cancellation(run_id)
        record = await restarted._run_repository.load_cancellation(run.scope, run_id)
        if (run_id, identity) in evidence:
            assert record.phase is CancellationPhase.SETTLED and result.state.outcome() is RunOutcome.CANCELLED
        else:
            assert record.phase is CancellationPhase.BLOCKED and not result.state.is_ended()


async def test_cli_approval_and_web_download_use_the_approved_session_and_receipt(tmp_path):
    calls = [import_call(), ToolCall("export", EXPORT, {"filename": "result.txt"})]
    engine, request, service, workspace = scenario(tmp_path, calls)
    sessions = SimpleNamespace(load=AsyncMock(return_value=True))
    coordinator = RunCoordinator(engine, run_change_notifier=engine._run_change_notifier)
    interaction = SessionInteractionService(sessions, None, coordinator, run_repository=engine._run_repository,
                                            approval_repository=engine._approval_service._repository)
    waiting = await coordinator.submit(request)
    call, preview = await interaction.approval_details(waiting.approval_id)
    assert call == calls[0]
    for part in ("多次", "离线", "数据.csv", "result.txt", "返回模型", "sha256:" + "c" * 64,
                 hashlib.sha256(b"n\n2\n5\n").hexdigest()):
        assert part in preview
    result = await coordinator.resolve_approval(waiting.approval_id, True)
    ledger = await engine._run_repository.load_tool_ledger(request.scope, result.run_id)
    receipt = json.loads(ledger.calls[-1].result.output)
    app = create_app(frontend_dir=tmp_path / "no-dist")
    app.state.host = SimpleNamespace(session_manager=sessions, session_interaction=interaction,
                                     run_repository=engine._run_repository)
    href = receipt["href"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
        response = await client.get(href)
        assert response.status_code == 200 and response.content == b"7", response.text
        assert response.headers["content-disposition"].startswith("attachment;")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert (await client.get(href.replace("/isolated/", "/other/"))).status_code == 404
        assert (await client.get(href + "0")).status_code == 404
        target = workspace / receipt["path"]
        target.write_bytes(b"8")
        assert (await client.get(href)).status_code == 404
        target.write_bytes(b"7")
        os.link(target, workspace / "other")
        assert (await client.get(href)).status_code == 404
    assert service.active(result.run_id) is None


@pytest.mark.skipif(not os.getenv("DOTCLAW_TEST_SANDBOX_IMAGE"), reason="未指定本地验收镜像")
async def test_cancel_real_running_program_before_cancellation_commit(tmp_path):
    calls = [import_call(), ToolCall("long", EXECUTE, {"language": "python", "code":
             "from pathlib import Path\nimport time\nPath('running').touch()\ntime.sleep(45)"})]
    engine, request, service, _ = scenario(tmp_path, calls, docker=True)
    coordinator = RunCoordinator(engine, run_change_notifier=engine._run_change_notifier)
    waiting = await coordinator.submit(request)
    assert waiting.state.is_waiting_approval()
    driver = asyncio.create_task(coordinator.resolve_approval(waiting.approval_id, True))
    try:
        async with asyncio.timeout(25):
            while not service.active(waiting.run_id):
                assert not driver.done()
                await asyncio.sleep(0.05)
            cid = service._tasks[waiting.run_id].container_id
            while (await service.backend._run("exec", cid, "test", "-f", "/work/running")).returncode:
                assert not driver.done()
                await asyncio.sleep(0.1)
            await coordinator.cancel(waiting.run_id, "中断合成任务")
            await driver
            await coordinator.wait_terminal(waiting.run_id)
            await asyncio.gather(*tuple(coordinator._cancellation_jobs.values()))
        run = await engine._run_repository.find_run(waiting.run_id)
        assert run.state.outcome() is RunOutcome.CANCELLED
        cancellation = await engine._run_repository.load_cancellation(request.scope, waiting.run_id)
        assert cancellation.effect is CancellationEffect.LOCAL_ONLY
        assert not service.active(waiting.run_id) and not list(service.root.glob("dotclaw-sbx-*"))
        status = await service.backend._run("container", "inspect", "--format={{.Id}}", cid)
        assert service.backend._missing(status, cid)
    finally:
        if not driver.done():
            await coordinator.cancel(waiting.run_id, "合成任务收尾")
            await driver
        await service.shutdown()
