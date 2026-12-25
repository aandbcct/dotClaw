"""两类主动判断沿用真实业务仓储、冻结请求、运行及提交校验。"""

from dataclasses import replace
from datetime import timedelta
import json
import sqlite3

import pytest

from dotclaw.assistant.followup_coordinator import FollowupCoordinator
from dotclaw.assistant.followup_ports import FollowupBindingMismatch
from dotclaw.assistant.followup_runner import RuntimeFollowupRunner, _snapshot_json
from dotclaw.awareness.reader import SourceReadError
from dotclaw.personal_tasks.attention_repository import create_watch
from dotclaw.personal_tasks.followup_models import (
    FollowupCheckpointInput, FollowupNodeKind, FollowupSetInput, FollowupSource, FollowupSourceKind,
)
from dotclaw.personal_tasks.models import PersonalTaskStatus
from dotclaw.personal_tasks.service import PersonalTaskService
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from tests.awareness.test_runtime_review import DUE, ZONE, _seed
from tests.shared_memory.live import LOOKUP


async def _check(path, scenario):
    store, service, task_id, _, _ = await _seed(path, task=scenario == "fixed")
    if scenario == "fixed":
        return store, service, await service.prepare_check(task_id, DUE)
    if scenario == "event":
        with sqlite3.connect(path) as c:
            create_watch(c, goal_key="message:1:0", goal="关注甲公司面试", end_condition="面试有结果",
                         source_ids=["s"], now=DUE)
        return store, service, await store.prepare_next(DUE)
    now = DUE - timedelta(minutes=1)
    tasks = PersonalTaskService(SqlitePersonalTaskRepository(path, ZONE), timezone=ZONE, clock=lambda: now)
    task = (await tasks.create(title="青禾交付", description="内部电话不发送")).task
    await service.set(FollowupSetInput(
        task_id=task.id, expected_task_version=task.version, expected_followup_version=None,
        agreement="跟进青禾的试用", source_quote="跟进青禾",
        first_checkpoint=FollowupCheckpointInput(kind=FollowupNodeKind.PROGRESS, at=DUE,
                                               purpose="检查试用进度", explicit_time=False),
    ), FollowupSource(FollowupSourceKind.WEB_INPUT, now, request_id="request"), "set")
    check = await service.prepare_check(task.id, DUE)
    if scenario in ("completed", "cancelled"):
        latest = await tasks.get(task.id)
        await tasks.change_status(task.id, status=PersonalTaskStatus(scenario), expected_version=latest.task.version)
    return store, service, check


@pytest.mark.parametrize("scenario", ["task", "event"])
@pytest.mark.parametrize("online", [True, False])
async def test_frozen_review_replay(live, hub_examples, scenario, online):
    live.config.scheduler.enabled = False
    path = live.root / "review.db"
    store, service, check = await _check(path, scenario)
    if scenario == "event":
        decision = dict(schema="awareness_v1", summary="无须联系", evidence=["e1"],
                        relation=dict(kind="new", prior=None), changes=[], contact=None, suggestion=None)
        owner = store
        goal = "关注甲公司面试"
    else:
        decision = dict(action="wait", reason="没有新的联系依据", evidence_refs=[], message=None,
                        node_results=[dict(node_id=check.input.due_checkpoints[0].id, outcome="wait", reason="等待")],
                        next_plan=None, waiting_reason="等本人说明")
        owner = service
        goal = "青禾交付"
    live.model.steps.append(json.dumps(decision, ensure_ascii=False))
    live.responses.append(hub_examples["recall"] if online else 503)
    async with live.open() as host:
        runner = RuntimeFollowupRunner(
            host._runtime_services.coordinator, service, "fixture", clock=lambda: DUE, review_store=store,
            memory_use=host._followup_coordinator._runner._memory_use,
        )
        frozen = await runner._prepare_and_bind(check.input, check.run_id)
        assert frozen and frozen.memory_input is None
        assert frozen.profile.max_iterations == 1 and not frozen.profile.allow_model_fallback
        assert frozen.execution_binding.allowed_tool_names == ()
        body = json.loads(frozen.user_message.content)
        if online:
            assert body.pop("shared_memory")["memories"]["normal"][0]["memory_id"] == "V1"
        assert body == json.loads(_snapshot_json(check.input))
        assert goal in live.calls[1][1]["query"]
        assert live.calls[1][1]["purpose"] == "auto"
        assert not any(s in str(live.calls) for s in ("面试通过", "event-id", "内部电话", "SYNTHETIC"))
        bad = replace(frozen, user_message=replace(frozen.user_message, content=json.dumps({**body, "timezone": "bad"})))
        with pytest.raises(FollowupBindingMismatch):
            runner._validate_frozen_request(bad, check.input, check.run_id)

        # 已绑定、尚未开始时重建驱动，真实运行只能使用当时的快照。
        restored = RuntimeFollowupRunner(
            host._runtime_services.coordinator, service, "fixture", clock=lambda: DUE, review_store=store,
            memory_use=runner._memory_use,
        )
        coordinator = FollowupCoordinator(service, restored, clock=lambda: DUE, review_store=store)
        await coordinator._process(await owner.load_check(check.id))
        saved = await owner.load_check(check.id)
        assert saved.state.value == "applied" and saved.notification_id is None, saved.error_message
        assert saved.request == frozen.to_dict()
        assert len(live.model.inputs) == 1 and not live.model.inputs[0][1]
        assert any(m.content == frozen.user_message.content for m in live.model.inputs[0][0])
        assert [path for path, _ in live.calls] == ["identity", "recall"]


@pytest.mark.parametrize("scenario", ["fixed", "completed", "cancelled", "disabled", "task", "event"])
async def test_skip_unneeded_or_ungranted_review(live, scenario):
    live.config.scheduler.enabled = False
    if scenario in ("task", "event"):
        live.config.tools.approval_commands = [LOOKUP]
    store, service, check = await _check(live.root / "review.db", scenario)
    async with live.open() as host:
        if scenario == "disabled":
            host.tool_executor.registry.set_enabled(LOOKUP, False)
        runner = RuntimeFollowupRunner(
            host._runtime_services.coordinator, service, "fixture", clock=lambda: DUE, review_store=store,
            memory_use=host._followup_coordinator._runner._memory_use,
        )
        request = await runner._prepare_and_bind(check.input, check.run_id)
        if scenario in ("completed", "cancelled"):
            assert request is None
        else:
            assert request.user_message.content == _snapshot_json(check.input)
        assert [path for path, _ in live.calls] == ["identity"]


@pytest.mark.parametrize("before", [True, False])
async def test_event_source_revoked_before_or_during_lookup(live, hub_examples, before):
    live.config.scheduler.enabled = False
    store, service, check = await _check(live.root / "review.db", "event")

    def revoke(_):
        store._reader.describe.side_effect = SourceReadError("grant_unavailable")
        return hub_examples["recall"]

    if before:
        revoke(None)
    else:
        live.responses.append(revoke)
    async with live.open() as host:
        runner = RuntimeFollowupRunner(
            host._runtime_services.coordinator, service, "fixture", clock=lambda: DUE, review_store=store,
            memory_use=host._followup_coordinator._runner._memory_use,
        )
        assert await runner._prepare_and_bind(check.input, check.run_id) is None
        saved = await store.load_check(check.id)
        assert saved.state.value == "stale" and saved.request is None
        assert [path for path, _ in live.calls] == (["identity"] if before else ["identity", "recall"])
        assert not live.model.inputs
