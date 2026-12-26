"""通过真实运行账本核对沙箱纠错和未知副作用的边界。"""

import errno
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from dotclaw.common.tool_replay import ToolExecutionEvidence
from dotclaw.runtime.domain.facts import ToolCall
from dotclaw.runtime.domain.state import RunOutcome
from dotclaw.runtime.domain.tool_recovery import ToolCallState
from dotclaw.tools.policy import PolicyDecision
from dotclaw.tools.sandbox.docker_backend import DockerError
from dotclaw.tools.sandbox.tools import EXECUTE, EXPORT, IMPORT
from tests.tools.test_sandbox_runtime import import_call, scenario

CODE = {"language": "python", "code": "print('synthetic')"}
OUTPUT = {"filename": "result.txt"}


@pytest.mark.parametrize("phase", ["first", "replacement", "cleanup"])
async def test_snapshot_staging_failure_requires_intact_prior_state(tmp_path, monkeypatch, phase):
    source = import_call()
    smaller = replace(source, call_id="smaller", arguments={**source.arguments, "inputs": []})
    calls = [source, smaller]
    if phase == "replacement":
        calls.insert(0, replace(smaller, call_id="old"))
    engine, request, service, _ = scenario(tmp_path, calls)
    original = Path.open
    unlink = Path.unlink

    def fill_disk(path, mode="r", *args, **kwargs):
        if mode == "xb" and path.parent.name == "input" and path.is_relative_to(service.root):
            with original(path, mode, *args, **kwargs) as stream:
                stream.write(b"n")
            raise OSError(errno.ENOSPC, "模拟私有盘余量不足")
        return original(path, mode, *args, **kwargs)

    def occupied(path, *args, **kwargs):
        if path.name == "owner" and path.is_relative_to(service.root):
            raise PermissionError("模拟撤下归属失败")
        return unlink(path, *args, **kwargs)

    try:
        waiting = await engine.execute(request)
        if phase == "replacement":
            waiting = await engine.resolve_approval(waiting.approval_id, True)
            assert service.active(waiting.run_id)
        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", fill_disk)
            if phase == "cleanup":
                patch.setattr(Path, "unlink", occupied)
            result = await engine.resolve_approval(waiting.approval_id, True)
        if phase == "cleanup":
            pending, = engine._cancellation_service.pending_operations(waiting.run_id)
            assert pending.cleanup_error == "sandbox_cleanup_unverified"
            assert not result.state.is_ended()
            service.backend.create.assert_not_awaited()
            return
        assert not list(service.root.glob("dotclaw-sbx-*"))
        ledger = await engine._run_repository.load_tool_ledger(request.scope, waiting.run_id)
        failed, retry = ledger.calls[-2:]
        assert failed.result.tool_error_code == "EXECUTION_ERROR"
        if phase == "replacement":
            assert failed.result.execution_evidence is ToolExecutionEvidence.UNKNOWN
            assert retry.result.tool_error_code == "TOOL_BLOCKED_UNCERTAIN"
            service.backend.remove.assert_awaited_once()
        else:
            assert failed.result.execution_evidence is ToolExecutionEvidence.NOT_STARTED, retry.result
            service.backend.create.assert_not_awaited()
            assert result.state.is_waiting_approval() and result.approval_id != waiting.approval_id
            assert (await engine.resolve_approval(result.approval_id, True)).state.outcome() is RunOutcome.COMPLETED
        service.backend.create.assert_awaited_once()
    finally:
        await service.shutdown()


@pytest.mark.parametrize("discarded", [True, False])
async def test_program_staging_failure_can_retry_after_discard(tmp_path, monkeypatch, discarded):
    calls = [import_call(), ToolCall("bad", EXECUTE, CODE), ToolCall("fixed", EXECUTE, CODE)]
    engine, request, service, _ = scenario(tmp_path, calls)
    original = Path.write_bytes
    unlink = Path.unlink
    writes = []

    def write(path, data):
        if path.name == "program" and path.is_relative_to(service.root):
            assert not path.exists()
            writes.append(path)
            if len(writes) == 1:
                original(path, data[:1])
                raise OSError(errno.ENOSPC, "模拟程序暂存失败")
        return original(path, data)

    def remove(path, *args, **kwargs):
        # 仅在程序暂存后第一次删除时制造占用，环境回收仍能完成。
        if not discarded and writes and path == writes[0] and service.active(run_id):
            raise PermissionError("模拟程序暂存文件被占用")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_bytes", write)
    try:
        waiting = await engine.execute(request)
        run_id = waiting.run_id
        monkeypatch.setattr(Path, "unlink", remove)
        result = await engine.resolve_approval(waiting.approval_id, True)
        ledger = await engine._run_repository.load_tool_ledger(request.scope, result.run_id)
        failed, retry = ledger.calls[-2:]
        service.backend.create.assert_awaited_once()
        if not discarded:
            assert failed.result.execution_evidence is ToolExecutionEvidence.UNKNOWN
            assert retry.result.tool_error_code == "TOOL_BLOCKED_UNCERTAIN"
            service.backend.execute.assert_not_awaited()
            return
        assert failed.result.execution_evidence is ToolExecutionEvidence.NOT_STARTED, retry.result
        assert failed.result.tool_error_code == "EXECUTION_ERROR"
        assert retry.state is ToolCallState.SUCCEEDED and len(writes) == 2
        service.backend.execute.assert_awaited_once()
    finally:
        await service.shutdown()


async def test_missing_deferred_input_can_be_corrected_with_new_approval(tmp_path):
    source = import_call()
    digest = hashlib.sha256(b"n\n2\n5\n").hexdigest()
    first = replace(source, arguments={**source.arguments, "input_sha256": {"数据.csv": digest}})
    retry = replace(source, call_id="corrected", arguments={
        **source.arguments, "inputs": ["new.csv"], "input_sha256": {"new.csv": digest},
    })
    engine, request, service, workspace = scenario(tmp_path, [first, retry])
    engine._tool_port._executor.policy_engine.scope.global_rules["workspace.read"] = PolicyDecision.ASK
    try:
        pending = await engine.execute(request)
        assert pending.state.is_waiting_approval()
        (workspace / "数据.csv").rename(workspace / "new.csv")
        corrected = await engine.resolve_approval(pending.approval_id, True)
        ledger = await engine._run_repository.load_tool_ledger(request.scope, pending.run_id)
        failed, next_call = ledger.calls
        assert failed.result.execution_evidence is ToolExecutionEvidence.NOT_STARTED, next_call.result
        assert failed.result.tool_error_code == "EXECUTION_ERROR"
        assert corrected.state.is_waiting_approval() and corrected.approval_id != pending.approval_id
        assert failed.approval_operation_keys != next_call.approval_operation_keys
        service.backend.create.assert_not_awaited()
        assert (await engine.resolve_approval(corrected.approval_id, True)).state.outcome() is RunOutcome.COMPLETED
        service.backend.create.assert_awaited_once()
    finally:
        await service.shutdown()


@pytest.mark.parametrize(("tool", "initial", "corrected", "expected"), [
    pytest.param(EXECUTE, CODE, CODE, ("POLICY_DENIED", "policy"), id="import-before-retry"),
    pytest.param(EXPORT, {"filename": "other.txt"}, OUTPUT, ("POLICY_DENIED", "policy"), id="approved-output"),
    pytest.param(EXPORT, {"filename": "../result.txt"}, OUTPUT, ("INVALID_ARGUMENTS", "validation"), id="flat-name"),
])
async def test_refusal_before_effect_allows_correction(tmp_path, tool, initial, corrected, expected):
    first = ToolCall("first", tool, initial)
    calls = [first, import_call()] if tool == EXECUTE else [import_call(), first]
    engine, request, service, workspace = scenario(tmp_path, [*calls, ToolCall("retry", tool, corrected)])
    try:
        waiting = await engine.execute(request)
        assert waiting.state.is_waiting_approval()
        pending = await engine._run_repository.load_tool_ledger(request.scope, waiting.run_id)
        proposal = pending.calls[-1]
        assert proposal.call.name == IMPORT and proposal.approval_operation_keys
        service.backend.create.assert_not_awaited()
        service.backend.execute.assert_not_awaited()
        service.backend.read_output.assert_not_awaited()
        result = await engine.resolve_approval(waiting.approval_id, True)
        assert result.state.outcome() is RunOutcome.COMPLETED
        ledger = await engine._run_repository.load_tool_ledger(request.scope, result.run_id)
        approved, = [record for record in ledger.calls if record.approval_id]
        assert approved.approval_id == waiting.approval_id and approved.approval_decision is True
        assert approved.approval_operation_keys == proposal.approval_operation_keys
        refused, retry = [record for record in ledger.calls if record.call.name == tool]
        assert (refused.result.tool_error_code, refused.result.tool_error_type) == expected
        assert refused.result.execution_evidence is ToolExecutionEvidence.NOT_STARTED
        assert refused.state is ToolCallState.FAILED
        assert retry.state is ToolCallState.SUCCEEDED
        assert retry.result.execution_evidence is ToolExecutionEvidence.RETURNED
        service.backend.create.assert_awaited_once()
        if tool == EXECUTE:
            service.backend.execute.assert_awaited_once()
        else:
            service.backend.read_output.assert_awaited_once()
            assert service.backend.read_output.await_args.args[1] == "result.txt"
            assert (workspace / json.loads(retry.result.output)["path"]).read_bytes() == b"7"
    finally:
        await service.shutdown()


@pytest.mark.parametrize(("first", "operation", "error", "expected"), [
    pytest.param(import_call(), "create", PermissionError("创建结果未知"), ("POLICY_DENIED", "policy"), id="create"),
    pytest.param(ToolCall("first", EXECUTE, CODE), "execute", TimeoutError(), ("TIMEOUT", "timeout"), id="execute"),
    pytest.param(ToolCall("first", EXPORT, OUTPUT), "read_output", ValueError("读取结果未知"),
                 ("INVALID_ARGUMENTS", "validation"), id="export"),
])
async def test_backend_failure_still_blocks_retry(tmp_path, first, operation, error, expected):
    calls = [first] if first.name == IMPORT else [import_call(), first]
    engine, request, service, workspace = scenario(tmp_path, [*calls, replace(first, call_id="retry")])
    backend_call = getattr(service.backend, operation)
    backend_call.side_effect = error
    try:
        waiting = await engine.execute(request)
        assert waiting.state.is_waiting_approval()
        result = await engine.resolve_approval(waiting.approval_id, True)
        ledger = await engine._run_repository.load_tool_ledger(request.scope, result.run_id)
        uncertain, blocked = ledger.calls[-2:]
        backend_call.assert_awaited_once()
        if operation == "create":
            service.backend.remove.assert_awaited_once_with(backend_call.await_args.args[0], None)
        assert uncertain.state is ToolCallState.UNCERTAIN
        assert uncertain.result.execution_evidence is ToolExecutionEvidence.UNKNOWN
        assert (uncertain.result.tool_error_code, uncertain.result.tool_error_type) == expected
        assert blocked.attempt == 0 and blocked.result.tool_error_code == "TOOL_BLOCKED_UNCERTAIN"
        assert not (workspace / "sandbox-results").exists()
    finally:
        await service.shutdown()


@pytest.mark.parametrize("missing", [False, True], ids=["changed", "missing"])
async def test_changed_image_after_preflight_requires_new_approval(tmp_path, missing):
    calls = [import_call(), replace(import_call(), call_id="retry")]
    engine, request, service, _ = scenario(tmp_path, calls)
    try:
        waiting = await engine.execute(request)
        assert waiting.state.is_waiting_approval()
        # 审批复检通过后镜像被移除或更换，下一次申请必须绑定新版本。
        image_id = service.backend.image_id
        changed = "sha256:" + "d" * 64
        image_id.side_effect = [image_id.return_value, DockerError("缺少本地镜像") if missing else changed, changed]
        pending = await engine.resolve_approval(waiting.approval_id, True)
        service.backend.create.assert_not_awaited()
        ledger = await engine._run_repository.load_tool_ledger(request.scope, pending.run_id)
        refused, retry = ledger.calls
        assert refused.attempt == 1 and refused.result.execution_evidence is ToolExecutionEvidence.NOT_STARTED, retry.result
        assert pending.state.is_waiting_approval() and pending.approval_id != waiting.approval_id
        expected = ("EXECUTION_ERROR", "execution") if missing else ("POLICY_DENIED", "policy")
        assert (refused.result.tool_error_code, refused.result.tool_error_type) == expected
        assert refused.approval_operation_keys != retry.approval_operation_keys
        image_id.side_effect = None
        image_id.return_value = changed
        result = await engine.resolve_approval(pending.approval_id, True)
        assert result.state.outcome() is RunOutcome.COMPLETED
        service.backend.create.assert_awaited_once()
        assert service.backend.create.await_args.args[1] == changed
    finally:
        await service.shutdown()


@pytest.mark.parametrize("approve", [True, False], ids=["revoked", "rejected"])
async def test_mandatory_approval_and_revocation_prevent_execution(tmp_path, approve):
    calls = [import_call(), ToolCall("execute", EXECUTE, CODE)]
    if not approve:
        calls.append(ToolCall("retry", EXECUTE, CODE))
    engine, request, service, _ = scenario(tmp_path, calls)
    engine._tool_port._executor._approval_commands.add(EXECUTE)
    try:
        waiting = await engine.execute(request)
        assert waiting.state.is_waiting_approval()
        pending = await engine.resolve_approval(waiting.approval_id, True)
        assert pending.state.is_waiting_approval() and pending.approval_id != waiting.approval_id
        service.backend.create.assert_awaited_once()
        service.backend.execute.assert_not_awaited()
        if approve:
            service.settings.environments.clear()
        result = await engine.resolve_approval(pending.approval_id, approve)
        ledger = await engine._run_repository.load_tool_ledger(request.scope, result.run_id)
        refused = ledger.calls[1]
        assert refused.approval_decision is approve
        assert refused.state is ToolCallState.FAILED
        assert refused.result.execution_evidence is ToolExecutionEvidence.NOT_STARTED
        if approve:
            assert (refused.result.tool_error_code, refused.result.tool_error_type) == ("POLICY_DENIED", "policy")
        else:
            assert refused.result.tool_error_code == "APPROVAL_DENIED"
            retry = ledger.calls[2]
            assert retry.attempt == 0 and retry.result.tool_error_code == "APPROVAL_DENIED"
        service.backend.execute.assert_not_awaited()
        service.backend.read_output.assert_not_awaited()
    finally:
        await service.shutdown()
