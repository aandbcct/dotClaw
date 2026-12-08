"""准备阶段各持久化窗口的同请求补齐与冲突拒绝。"""

from dataclasses import replace

import pytest

from dotclaw.runtime.application.ports import RunPersistenceError
from dotclaw.runtime.domain.scope import ExecutionBinding
from dotclaw.runtime.domain.state import AgentRunState, Running, RunStage
from tests.runtime_v2.test_delegation_lifecycle import _node, _stack


@pytest.mark.parametrize("step", ["create_run", "save_messages", "checkpoint"])
@pytest.mark.parametrize("after_write", [False, True])
async def test_prepare_retry_completes_each_write_window(tmp_path, monkeypatch, step, after_write):
    """写入前后中断均可用原请求补齐，保留已冻结策略与输入标识。"""
    engine, repository, coordinator, _, _ = _stack(tmp_path)
    request = _node("partial-prepare")
    target = engine._checkpoint_repository if step == "checkpoint" else repository
    method = "save" if step == "checkpoint" else step
    original = getattr(target, method)

    async def interrupted(*args):
        if after_write:
            await original(*args)
        raise RunPersistenceError("准备写入中断")

    monkeypatch.setattr(target, method, interrupted)
    with pytest.raises(RunPersistenceError, match="中断"):
        await coordinator.prepare_run(request)
    monkeypatch.setattr(target, method, original)
    partial = await repository.find_run(request.run_id)
    if partial is not None:
        async def forbidden_policy(*args):
            raise AssertionError("已有摘要不得重新解析运行策略")
        monkeypatch.setattr(engine._policy_port, "resolve", forbidden_policy)
    assert await coordinator.prepare_run(request) == request.run_id
    run = await repository.find_run(request.run_id)
    if partial is not None:
        assert run == partial
    assert run.prepared_request_hash
    messages = await repository.load_messages(request.scope, request.run_id)
    assert len(messages) == 1
    assert messages[0].message_id == request.user_message.message_id
    checkpoint = await engine._checkpoint_repository.load(request.scope, request.run_id)
    assert checkpoint.pending["prepared_request"] == request.to_dict()
    assert await coordinator.prepare_run(request) == request.run_id


@pytest.mark.parametrize("changed", ["scope", "lease", "model", "snapshot", "message", "profile", "binding"])
async def test_partial_prepare_rejects_changed_frozen_request(tmp_path, monkeypatch, changed):
    """摘要存在但其余写入缺失时仍核对完整请求，不能只比运行标识。"""
    engine, repository, coordinator, _, _ = _stack(tmp_path)
    request = _node("prepare-conflict")

    async def interrupted(*args):
        raise RunPersistenceError("输入写入中断")

    monkeypatch.setattr(repository, "save_messages", interrupted)
    with pytest.raises(RunPersistenceError):
        await coordinator.prepare_run(request)
    if changed == "scope":
        changed_request = replace(request, scope=replace(request.scope, owner_id="another-owner"))
    elif changed == "lease":
        changed_request = replace(request, lease_id="another-lease")
    elif changed == "model":
        changed_request = replace(request, model_id="another-model")
    elif changed == "snapshot":
        changed_request = replace(request, input_snapshot=replace(request.input_snapshot, assistant_context_text="其他资料"))
    elif changed == "message":
        changed_request = replace(request, user_message=replace(request.user_message, content="其他内容"))
    elif changed == "profile":
        changed_request = replace(request, profile=replace(request.profile, max_iterations=request.profile.max_iterations + 1))
    else:
        # 执行许可使用现有公开结构，明确区分None与冻结空工具集合。
        changed_request = replace(request, execution_binding=ExecutionBinding(None, None, (), (), False))
    with pytest.raises(ValueError, match="冻结准备请求不一致"):
        await coordinator.prepare_run(changed_request)


async def test_legacy_created_without_hash_requires_frozen_checkpoint(tmp_path):
    """旧摘要不能在冻结证据缺失时根据调用方猜测重建。"""
    engine, repository, coordinator, _, _ = _stack(tmp_path)
    request = _node("legacy-prepare")
    await coordinator.prepare_run(request)
    run = await repository.find_run(request.run_id)
    await repository.save_run(replace(run, prepared_request_hash=None))
    assert await coordinator.prepare_run(request) == request.run_id
    await engine._checkpoint_repository.delete(request.scope, request.run_id)
    with pytest.raises(ValueError, match="缺少准备指纹及冻结检查点"):
        await coordinator.prepare_run(request)


async def test_prepare_never_rewinds_started_run(tmp_path):
    """已开始运行拒绝准备重放，消息和检查点保持原样。"""
    engine, repository, coordinator, _, _ = _stack(tmp_path)
    request = _node("already-started")
    await coordinator.prepare_run(request)
    run = await repository.find_run(request.run_id)
    started = replace(run, state=AgentRunState(Running(RunStage.CALLING_LLM)))
    await repository.save_run(started)
    checkpoint = await engine._checkpoint_repository.load(request.scope, request.run_id)
    with pytest.raises(ValueError, match="不能重复准备"):
        await coordinator.prepare_run(request)
    assert await repository.find_run(request.run_id) == started
    assert await engine._checkpoint_repository.load(request.scope, request.run_id) == checkpoint
