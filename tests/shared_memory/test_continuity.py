"""真实宿主接续。提炼、项目归属和模型措辞由合成样本指定，只验证两端传递和使用边界。"""

import asyncio
from dataclasses import replace
import json
from shutil import copyfile

from tests.background.test_execution_contract import _claim_immediate
from tests.shared_memory.live import LOOKUP, ROOT
from tests.shared_memory.test_task_context import _enable_workers


async def _record(live, host, texts, *, last_raw=False):
    desk = host.session_interaction
    for n, text in enumerate(texts, 1):
        # 已归属的事实与后续召回逐版对应。无项目依据的末句沿用夹具的原话回执。
        if not (last_raw and n == len(texts)):
            live.auto_responses.append(dict(
                status="done", attempts=1, raw_only=False, error=None, created_at=1797800000, updated_at=1797800001,
                result=dict(outcome="saved", changes=[dict(memory_id=f"V{n}", fact_id=f"V{n}")]),
            ))
        live.model.steps.append("收到。")
        result = await desk.submit(await desk.create_session(), text)
        assert result.final_message, result
        await host._memory_dispatch.drain()
    writes = live.automatic
    assert len({w["source"]["session"] for w in writes}) == len(texts)
    assert [w["messages"][0]["content"] for w in writes] == texts
    assert all([m["role"] for m in w["messages"]] == ["user", "assistant"] for w in writes)
    return [w["messages"][0] for w in writes]


def _progress(messages):
    # 以宿主实交的原话与时刻构造三条独立依据，召回只含建议，理由须另取。
    items = []
    for n, msg in enumerate(messages, 1):
        items.append(dict(
            memory_id=f"V{n}", fact_id=f"V{n}", content=msg["content"].split("，")[0], kind="progress",
            memory_at=msg["at"], role=msg["role"], mood="proposed" if n == 2 else "reported",
            use="normal", state="current", source_ids=[f"R{n}"], objects=["O1"],
            evidence=[{"source_id": f"R{n}", "span": [0, len(msg["content"])]}],
        ))
    return dict(memories=dict(normal=items, profile=[], procedures=[]), conversations=[], truncated=False,
                objects=[dict(id="O1", name="青禾", basis="V1", snippet=items[0]["content"])])


async def test_another_entry_follows_the_visible_proposal_back_to_its_source(live):
    texts = ["青禾部署频繁中断", "青禾准备试试独立数据目录，因为共享目录存在锁竞争", "青禾现在已稳定一周"]
    async with live.open() as host:
        messages = await _record(live, host, texts)
        live.responses.append(_progress(messages))
        answer = "青禾部署频繁中断。青禾准备试试独立数据目录〔M2〕。青禾现在已稳定一周。是否实施和因果均未知。"
        live.model.steps.extend([(LOOKUP, {"query": "青禾部署进展和当时方案"}), answer])
        result = await live.assistant(host, "青禾现在进展怎样，当时为什么这样选？")
        assert result.final_message.content == answer
        assert all("频繁中断" not in m.content for m in live.model.inputs[-2][0])
        batch = json.loads(live.model.inputs[-1][0][-1].content)
        assert [(i["memory_id"], i["mood"], i["ref"]) for i in batch["memories"]["normal"]] == [
            ("V1", "reported", "M1"), ("V2", "proposed", "M2"), ("V3", "reported", "M3"),
        ]
        assert "锁竞争" not in str(batch)
        assert [path for path, _ in live.foreground] == ["identity", "recall"]
        assert live.foreground[-1][1]["raw_limit"] == 0
        await host._memory_dispatch.drain()
        assert [r["memory_id"] for r in live.automatic[-1]["messages"][1]["references"]] == ["V1", "V2", "V3"]
        proposal = messages[1]
        live.responses.append({
            "memory_id": "R2", "session_id": live.automatic[1]["source"]["session"],
            "conversations": [dict(source_id="R2", role=proposal["role"], memory_at=proposal["at"],
                                   span=[0, len(proposal["content"])], content=proposal["content"], is_anchor=True,
                                   retired_claims=["曾提议换目录"])],
        })
        live.model.steps.extend([(LOOKUP, {"view": "source", "ref": "M2"}), "当时担心锁竞争，尚未证实已换目录。"])
        traced = await live.assistant(host, "帮我看一下提议的原话。")
        assert traced.final_message and "锁竞争" in traced.final_message.content
        assert [path for path, _ in live.foreground] == ["identity", "recall", "conversations/R2"]
        delivered = json.loads(live.model.inputs[-1][0][-1].content)
        assert delivered["conversations"][0]["content"] == texts[1]
        assert delivered["conversations"][0]["retired_claims"] == ["曾提议换目录"]
        assert "已失效" in delivered["notice"]
        await host._memory_dispatch.drain()
        assert len(live.automatic) == 5


async def test_unanchored_statement_stays_raw_between_two_deployments(live):
    texts = ["青禾部署频繁中断", "白露部署缺少证书", "现在已稳定一周"]
    async with live.open() as host:
        messages = await _record(live, host, texts, last_raw=True)
        last = live.automatic[-1]
        assert "context" not in last and "青禾" not in str(last) and "白露" not in str(last)
        assert set(last["source"]) == {"client", "session"}
        raw = messages[-1]
        live.responses.append(dict(
            objects=[dict(id=f"O{n}", name=text[:2], basis=f"V{n}", snippet=text)
                     for n, text in enumerate(texts[:2], 1)],
            conversations=[dict(source_id="R3", role="user", content=raw["content"], memory_at=raw["at"],
                                span=[0, len(raw["content"])])],
            memories=dict(normal=[], profile=[], procedures=[]), truncated=False,
        ))
        live.model.steps.extend([(LOOKUP, {"query": "部署稳定一周的原话", "raw": True}), "是青禾还是白露？"])
        result = await live.assistant(host, "我说部署稳定一周的是哪个项目？查下原话。")
        assert result.final_message.content == "是青禾还是白露？"
        batch = json.loads(live.model.inputs[-1][0][-1].content)
        assert [o["name"] for o in batch["objects"]] == ["青禾", "白露"]
        assert not batch["memories"]["normal"] and batch["conversations"][0]["content"] == texts[-1]
        assert [path for path, _ in live.foreground] == ["identity", "recall"]
        assert live.foreground[-1][1]["raw_limit"] > 0
        await host._memory_dispatch.drain()
        assert "references" not in live.automatic[-1]["messages"][1]


async def test_background_and_delegate_receive_same_progress_without_internal_uploads(live):
    _enable_workers(live)
    copyfile(ROOT / ".dotclaw/agentConfig/background-default.yaml",
             live.root / ".dotclaw/agentConfig/background-default.yaml")
    _, _, execution = await _claim_immediate(live.root)
    snapshot = execution.job_snapshot
    goal = "核对青禾部署是否需要继续观察"
    execution = replace(execution, job_snapshot=replace(snapshot, job=replace(snapshot.job, objective=goal)))
    async with live.open() as host:
        messages = await _record(live, host, ["青禾部署频繁中断", "青禾准备试试独立数据目录", "青禾现在已稳定一周"])
        live.responses.extend([_progress(messages), _progress(messages)])
        live.model.steps.extend([
            "内部结论甲", ("delegate", {"target_agent_id": "reviewer", "title": "部署", "objective": goal}),
            "内部结论乙", "青禾已稳定一周，建议继续观察。",
        ])
        coordinator = host._runtime_services.coordinator
        request = host._background_coordinator._runtime.build_request(execution, None)
        background = await coordinator.submit(request)
        assert background.final_message.content == "内部结论甲"
        desk = host.session_interaction
        parent = await desk.submit(await desk.create_session(), "请转交复核青禾部署情况")
        async with asyncio.timeout(10):
            child = await coordinator.wait_terminal(parent.child_run_id)
        assert child.final_message.content == "内部结论乙"
        final = await coordinator.resume_delegation(parent.child_run_id)
        assert final.final_message.content == "青禾已稳定一周，建议继续观察。"
        await host._memory_dispatch.drain()
        queries = [body for path, body in live.foreground if path == "recall"]
        assert [q["context"]["role"] for q in queries] == ["background-default", "reviewer"]
        assert all(q["purpose"] == "auto" and goal in q["query"] for q in queries)
        for index in (-4, -2):
            context = "".join(m.content for m in live.model.inputs[index][0])
            assert all(value in context for value in ("青禾现在已稳定一周", "proposed", "V2", "V3"))
        assert len(live.automatic) == 4 and "内部结论" not in str(live.automatic)
        assert live.automatic[-1]["messages"][1]["content"] == final.final_message.content


async def test_raw_query_marks_old_decision_without_rewriting_the_reason(live):
    text = "因为北楼漏水，摄影展改到东楼。"
    async with live.open() as host:
        live.responses.append(dict(
            conversations=[dict(source_id="R1", role="user", content=text, memory_at=1797800000,
                                span=[0, len(text)], retired_claims=["摄影展在东楼", "原口令 fixture-token"])],
            memories=dict(normal=[], profile=[], procedures=[]), truncated=False,
        ))
        live.model.steps.extend([(LOOKUP, {"query": "摄影展为什么搬走", "raw": True}), "当时北楼漏水。"])
        await live.assistant(host, "摄影展为什么搬走？")
        batch = json.loads(live.model.inputs[-1][0][-1].content)
        row, = batch["conversations"]
        assert row["content"] == text
        assert row["retired_claims"] == ["摄影展在东楼", "原口令 [redacted]"]
        assert "已失效" in batch["notice"]
        assert [path for path, _ in live.foreground] == ["identity", "recall"]
        assert live.foreground[-1][1]["purpose"] == "auto"
