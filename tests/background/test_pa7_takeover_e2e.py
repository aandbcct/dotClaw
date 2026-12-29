"""在隔离工作区中跨宿主验证后台交付、审批和文件版本保护。"""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from dotclaw.bootstrap.application_host import ApplicationHost
from dotclaw.channel.web.app import create_app
from dotclaw.runtime.domain.tool_recovery import ToolCallState
from dotclaw.tools.file_access_guard import FileAccessGuard

from .test_host_e2e import answer, call, live_client, wait_execution

pytestmark = pytest.mark.asyncio
READ = "builtin.files.read_text"
WRITE = "builtin.files.write_text"
LOAD = "builtin.tools.load"
SAVE = "builtin.background.save_artifact"
ORIGINAL = "原稿：第一版"
PROPOSED = "新稿：仅限本次审批的文字"


def _scenario(user, outputs):
    if not outputs:
        return call(READ, path="原稿.txt")
    if "另存报告" in user:
        if len(outputs) == 1:
            return call(SAVE, relative_path="报告.md", content="# 根据原稿整理\n" + outputs[0],
                        media_type="text/markdown")
        return None
    if len(outputs) == 1:
        return call(LOAD, names=[WRITE])
    if len(outputs) == 2:
        return call(WRITE, path="原稿.txt", content=PROPOSED)
    if len(outputs) == 3 and "再次修改" in user:
        second = call(WRITE, path="原稿.txt", content=PROPOSED + "，第二次变更")
        return replace(second, tool_calls=(replace(second.tool_calls[0], id="second-write"),))
    written = "成功写入" in outputs[-1]
    return answer(json.dumps({
        "schema_version": 1, "completion": "completed" if written else "blocked",
        "answer": "已更新" if written else "没有写入", "completed_items": [], "remaining_items": [],
        "conclusions": [], "artifact_ids": [], "made_progress": written,
    }, ensure_ascii=False))


async def _create(client, title, *, operation=None, **deadlines):
    response = await client.post("/api/v1/background/jobs", json={
        "request_id": operation or title, "title": title, "objective": operation or title, "instructions": "读取后处理，无需问我",
        "input_refs": [{"kind": "file", "value": "原稿.txt"}], "schedule": {"kind": "immediate"},
        "notification_mode": "each", **deadlines,
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def _settled_offline(host, job_id):
    """不打开网页、不触发调度，仅观察后台持久状态。"""
    async with asyncio.timeout(20):
        while True:
            page = await host.background_service.list_executions(job_id, None, 1)
            if page.items and page.items[0].state.value == "settled":
                return await host.background_service.get_execution(page.items[0].id)
            await asyncio.sleep(0.1)


async def _wait_card(client, job_id):
    detail = await wait_execution(client, job_id, terminal=False)
    async with asyncio.timeout(15):
        while not detail["controls"]:
            assert detail["state"] != "settled", detail
            await asyncio.sleep(0.1)
            detail = (await client.get(f"/api/v1/background/executions/{detail['id']}")).json()
    card, = detail["controls"]
    assert card["action"] == "approval", detail
    return detail, card


@asynccontextmanager
async def _restart(config, tmp_path):
    """只复用隔离配置和磁盘数据，重新构建宿主、运行协调器和 Web 应用。"""
    host = ApplicationHost(config, tmp_path)

    async def factory():
        await host.initialize()
        host._llm_proxy.scenario = _scenario
        return host

    app = create_app(host_factory=factory)
    async with app.router.lifespan_context(app):
        yield app, host


@pytest.fixture
def draft(tmp_path):
    path = tmp_path / "workspace" / "原稿.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(ORIGINAL.encode())
    return path


async def test_pre_authorized_report_finishes_after_disconnect(live_client, draft):
    client, host = live_client
    host._llm_proxy.scenario = _scenario
    job_id = await _create(client, "另存报告")
    await client.aclose()
    execution = await _settled_offline(host, job_id)
    assert execution.outcome.value == "completed", execution
    assert draft.read_bytes() == ORIGINAL.encode()
    repository = host._runtime_services.run_repository
    run = await repository.find_run(execution.run_id)
    ledger = await repository.load_tool_ledger(run.scope, run.run_id)
    assert [item.call.name for item in ledger.calls] == [READ, SAVE]
    assert all(item.state is ToolCallState.SUCCEEDED and item.approval_id is None for item in ledger.calls)
    artifact_id, = execution.result.artifact_ids
    app = create_app()
    app.state.host = host
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as reopened:
        downloaded = await reopened.get(f"/api/v1/background/artifacts/{artifact_id}/download")
        assert downloaded.status_code == 200 and downloaded.text == "# 根据原稿整理\n" + ORIGINAL


@pytest.mark.parametrize("decision", ["approve", "reject", "changed"])
async def test_original_write_waits_through_shutdown_then_checks_web_decision(live_client, tmp_path, draft, monkeypatch, decision):
    client, host = live_client
    host._llm_proxy.scenario = _scenario
    writes = []
    atomic_write = FileAccessGuard.atomic_write

    def observe_write(path, raw):
        atomic_write(path, raw)
        if path.resolve() == draft.resolve():
            writes.append(raw)

    monkeypatch.setattr(FileAccessGuard, "atomic_write", staticmethod(observe_write))
    job_id = await _create(client, "更新原稿")
    waiting, original_card = await _wait_card(client, job_id)
    assert not writes and draft.read_bytes() == ORIGINAL.encode()
    assert [WRITE in names for _, names, _ in host._llm_proxy.requests] == [False, False, True]
    config = host.config
    await client.aclose()
    await host.shutdown()

    async with _restart(config, tmp_path) as (app, cold):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as web:
            url = f"/api/v1/background/executions/{waiting['id']}"
            detail = (await web.get(url)).json()
            assert detail["run_id"] == waiting["run_id"] and detail["state"] == "dispatched", detail
            card, = detail["controls"]
            assert card["approval_id"] == original_card["approval_id"]
            assert card["target_version"] == original_card["target_version"]
            assert Path(card["target_path"]) == draft
            assert PROPOSED in card["preview"] and hashlib.sha256(ORIGINAL.encode()).hexdigest() in card["preview"]
            assert PROPOSED not in (await web.get(f"/api/v1/background/jobs/{job_id}/executions")).text
            notifications = (await web.get("/api/v1/notifications")).json()["items"]
            notice, = [item for item in notifications if item["background_execution_id"] == waiting["id"]]
            assert (await web.post(f"/api/v1/notifications/{notice['id']}/read")).status_code == 200
            body = {"request_id": "ordinary", "target_version": card["target_version"]}
            assert (await web.post(url + "/resume", json=body)).status_code == 409
            assert not writes and draft.read_bytes() == ORIGINAL.encode()
            if decision == "changed":
                draft.write_bytes("用户另改".encode())
            endpoint = url + "/approvals/" + card["approval_id"]
            body = {**body, "request_id": "choice", "approved": decision != "reject"}
            receipt = await web.post(endpoint, json=body)
            if decision == "changed":
                assert receipt.status_code == 409, receipt.text
            else:
                assert receipt.status_code == 202, receipt.text
                assert (await web.post(endpoint, json=body)).status_code == 202
                opposite = {**body, "approved": not body["approved"], "request_id": "opposite"}
                assert (await web.post(endpoint, json=opposite)).status_code == 409

        final = await _settled_offline(cold, job_id)
        assert final.id == waiting["id"] and final.run_id == waiting["run_id"]
        assert final.outcome.value == ("completed" if decision == "approve" else "needs_attention"), final
        expected = {"approve": PROPOSED, "reject": ORIGINAL, "changed": "用户另改"}[decision]
        assert draft.read_bytes() == expected.encode()
        assert writes == ([PROPOSED.encode()] if decision == "approve" else [])
        repository = cold._runtime_services.run_repository
        run = await repository.find_run(final.run_id)
        ledger = await repository.load_tool_ledger(run.scope, run.run_id)
        assert [item.call.name for item in ledger.calls] == [READ, LOAD, WRITE]
        record = ledger.calls[-1]
        assert record.call.call_id == card["call_id"] and record.approval_id == card["approval_id"]
        assert record.approval_decision is {"approve": True, "reject": False, "changed": None}[decision]
        assert record.state is (ToolCallState.SUCCEEDED if decision == "approve" else ToolCallState.FAILED)
        if decision != "changed":
            assert final.last_control.status == "applied"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as reopened:
            latest = (await reopened.get(url)).json()
            assert latest["controls"] == []
            items = (await reopened.get("/api/v1/notifications")).json()["items"]
            updated, = [item for item in items if item["background_execution_id"] == final.id]
            assert updated["id"] == notice["id"] and updated["read_at"] is None


async def test_waiting_approval_releases_only_slot_and_second_change_needs_its_own_decision(live_client, tmp_path, draft):
    client, original = live_client
    await client.aclose()
    await original.shutdown()
    config = original.config
    config.background.max_concurrent = 1
    config.background.max_run_seconds = 6
    async with _restart(config, tmp_path) as (app, host), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as web:
        first = await _create(web, "同名安排", operation="更新后再次修改")
        waiting, card = await _wait_card(web, first)
        url = f"/api/v1/background/executions/{waiting['id']}"
        other = await _create(web, "同名安排", operation="另存报告")
        report = await wait_execution(web, other)
        assert report["outcome"] == "completed", report
        assert report["id"] != waiting["id"] and draft.read_bytes() == ORIGINAL.encode()

        async def wait_unread():
            async with asyncio.timeout(10):
                while True:
                    items = (await web.get("/api/v1/notifications?unread_only=true")).json()["items"]
                    candidates = [item for item in items if item["background_execution_id"] == waiting["id"]]
                    if candidates:
                        notice, = candidates
                        assert notice["background_job_id"] == first
                        marked = await web.post(f"/api/v1/notifications/{notice['id']}/read")
                        assert marked.status_code == 200
                        return notice["id"]
                    await asyncio.sleep(0.1)

        notification_id = await wait_unread()
        deadline = datetime.fromisoformat(waiting["timeout_at"])
        await asyncio.sleep(max(0, (deadline - datetime.now(UTC)).total_seconds()) + 0.3)
        assert (await web.get(url)).json()["controls"][0]["approval_id"] == card["approval_id"]
        body = {"request_id": "first-decision", "target_version": card["target_version"], "approved": True}
        endpoint = url + "/approvals/" + card["approval_id"]
        accepted = await web.post(endpoint, json=body)
        assert accepted.status_code == 202, accepted.text
        async with asyncio.timeout(15):
            while True:
                detail = (await web.get(url)).json()
                assert detail["state"] != "settled", detail
                if detail["controls"] and detail["controls"][0]["approval_id"] != card["approval_id"]:
                    second, = detail["controls"]
                    break
                await asyncio.sleep(0.1)
        assert second["call_id"] == "second-write" and "第二次变更" in second["preview"]
        assert draft.read_bytes() == PROPOSED.encode()
        assert await wait_unread() == notification_id
        replay = await web.post(endpoint, json=body)
        assert replay.status_code == 202 and replay.json()["status"] == "applied"
        assert (await web.get(url)).json()["controls"][0]["approval_id"] == second["approval_id"]
        rejected = await web.post(url + "/approvals/" + second["approval_id"], json={
            "request_id": "second-decision", "target_version": second["target_version"], "approved": False,
        })
        assert rejected.status_code == 202, rejected.text
        final = await wait_execution(web, first)
        assert final["outcome"] == "needs_attention", final
        assert await wait_unread() == notification_id
        assert draft.read_bytes() == PROPOSED.encode()
        repository = host._runtime_services.run_repository
        run = await repository.find_run(final["run_id"])
        ledger = await repository.load_tool_ledger(run.scope, run.run_id)
        assert [record.approval_decision for record in ledger.calls if record.call.name == WRITE] == [True, False]


async def test_pending_approval_cannot_outlive_hard_deadline_or_occurrence_ttl(live_client, draft):
    web, host = live_client
    host._llm_proxy.scenario = _scenario
    hard = datetime.now(UTC) + timedelta(seconds=10)
    jobs = [
        await _create(web, "硬截止", valid_until=hard.isoformat()),
        await _create(web, "单轮时限", occurrence_ttl_seconds=10),
    ]
    pending = await asyncio.gather(*(_wait_card(web, job_id) for job_id in jobs))
    ttl = datetime.fromisoformat(pending[1][0]["scheduled_last_at"]) + timedelta(seconds=10)
    for (detail, card), deadline in zip(pending, (hard, ttl), strict=True):
        assert datetime.fromisoformat(detail["effective_deadline"]) == deadline
        assert datetime.fromisoformat(card["expires_at"]) == deadline
    await asyncio.sleep(max(0, (max(hard, ttl) - datetime.now(UTC)).total_seconds()) + 0.1)
    for detail, card in pending:
        url = f"/api/v1/background/executions/{detail['id']}"
        assert not (await web.get(url)).json()["controls"]
        stale = await web.post(url + "/approvals/" + card["approval_id"], json={
            "request_id": "expired-" + detail["id"], "approved": True, "target_version": card["target_version"],
        })
        assert stale.status_code == 409, stale.text
    for job_id in jobs:
        final = await wait_execution(web, job_id)
        assert final["outcome"] == "expired" and final["last_control"] is None, final
    assert draft.read_bytes() == ORIGINAL.encode()


async def test_opposite_decisions_racing_for_one_approval_have_one_winner(live_client, draft):
    web, host = live_client
    host._llm_proxy.scenario = _scenario
    job = await _create(web, "并发审批")
    detail, card = await _wait_card(web, job)
    url = f"/api/v1/background/executions/{detail['id']}/approvals/{card['approval_id']}"
    replies = await asyncio.gather(*(web.post(url, json={
        "request_id": key, "approved": approved, "target_version": card["target_version"],
    }) for key, approved in (("approve", True), ("reject", False))))
    assert sorted(reply.status_code for reply in replies) == [202, 409]
    approved = replies[0].status_code == 202
    final = await wait_execution(web, job)
    assert final["last_control"]["request_id"] == ("approve" if approved else "reject")
    assert final["last_control"]["status"] == "applied"
    repository = host._runtime_services.run_repository
    run = await repository.find_run(final["run_id"])
    ledger = await repository.load_tool_ledger(run.scope, run.run_id)
    record, = [item for item in ledger.calls if item.call.name == WRITE]
    assert record.approval_decision is approved
    assert draft.read_bytes() == (PROPOSED if approved else ORIGINAL).encode()


async def test_restart_with_revoked_write_and_disabled_artifact_preapproval(live_client, tmp_path, draft):
    client, original = live_client
    original._llm_proxy.scenario = _scenario
    first = await _create(client, "更新原稿")
    waiting, old = await _wait_card(client, first)
    config = original.config
    await client.aclose()
    await original.shutdown()
    # 模拟仅撤销角色侧新建产物免审，并移除普通写工具。全局的产物许可保持不变。
    role_name = config.rbac.bindings["background-default"]
    role = config.rbac.roles[role_name]
    config.rbac.roles[role_name] = replace(
        role, tools=tuple(name for name in role.tools if name != WRITE),
        rules={name: decision for name, decision in role.rules.items() if name != "background.artifact.create"},
    )
    async with _restart(config, tmp_path) as (app, host), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as web:
        endpoint = f"/api/v1/background/executions/{waiting['id']}/approvals/{old['approval_id']}"
        stale = await web.post(endpoint, json={
            "approved": True, "request_id": "stale", "target_version": old["target_version"],
        })
        assert stale.status_code == 409, stale.text
        final = await wait_execution(web, first)
        assert final["outcome"] == "needs_attention", final
        assert all(WRITE not in names for _, names, _ in host._llm_proxy.requests)
        assert draft.read_bytes() == ORIGINAL.encode()
        job = await _create(web, "另存报告")
        report, card = await _wait_card(web, job)
        assert SAVE in card["summary"] and not report["artifacts"]
        approval = await web.post(f"/api/v1/background/executions/{report['id']}/approvals/{card['approval_id']}", json={
            "approved": True, "request_id": "save", "target_version": card["target_version"],
        })
        assert approval.status_code == 202, approval.text
        finished = await wait_execution(web, job)
        assert finished["outcome"] == "completed" and len(finished["artifacts"]) == 1, finished
        assert draft.read_bytes() == ORIGINAL.encode()


async def test_takeover_invalidates_visible_approval_and_requires_fresh_decision(live_client, draft):
    web, host = live_client
    host._llm_proxy.scenario = _scenario
    job = await _create(web, "接管原稿")
    detail, card = await _wait_card(web, job)
    url = f"/api/v1/background/executions/{detail['id']}/approvals/{card['approval_id']}"
    read = f"/api/v1/background/work/job/{job}"
    view = (await web.get(read)).json()
    command = dict(kind="job", target=job, action="take", request_id="freeze",
                   version=view["version"], progress_version=view["progress_version"])
    taken = await web.post("/api/v1/background/work/control", json=command)
    assert taken.status_code == 200, taken.text
    assert taken.json()["current"]["state"] == "pausing"
    stale = dict(request_id="stale", approved=True, target_version=card["target_version"])
    assert (await web.post(url, json=stale)).status_code == 409
    settled = await wait_execution(web, job)
    view = (await web.get(read)).json()
    assert view["state"] == "user", (settled, view)
    assert draft.read_bytes() == ORIGINAL.encode()
    back = dict(command, request_id="back", action="return", version=view["version"],
                progress_version=view["progress_version"], remaining=view["steps"])
    response = await web.post("/api/v1/background/work/control", json=back)
    assert response.status_code == 200, response.text
    assert response.json()["current"]["generation"] == 2
    retry, next_card = await _wait_card(web, job)
    assert retry["id"] != detail["id"] and next_card["approval_id"] != card["approval_id"]
    assert (await web.post(url, json=stale)).status_code == 409
    assert draft.read_bytes() == ORIGINAL.encode()
