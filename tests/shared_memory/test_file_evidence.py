"""沿真实展示引用按需取证。模型决策和 HTTP 传输均由合成样本驱动。"""

from dataclasses import replace
import json

import httpx
import pytest

from dotclaw.shared_memory.port import HubError, SourceRequest
from tests.shared_memory.test_change import LOOKUP, runtime  # noqa: F401


async def test_report_author_subject_and_mixed_sources(live, hub_examples):
    recall = hub_examples["recall"]
    recall.pop("objects")
    item = recall["memories"]["normal"].pop()
    item.update(
        kind="trait", content="本人具备现场验收经验。", mood="inferred", role="assistant",
        actor="assistant-A", creator_id="report-editor", objects=["me", "peer"], path=[],
        entities=[{"id": "me", "role": "subject"}, {"id": "peer", "role": "participant"}],
        evidence=[{"file_version": "T1", "page": 1, "span": [0, 5]},
                  {"file_version": "T1", "page": 2, "span": [0, 8]},
                  {"source_id": "R1", "span": [2, 9]}, {"file_version": "certificate"}],
    )
    recall["memories"]["profile"].append(item)
    report = hub_examples["file"]
    report["file_version"] = "T1"
    report["items"][0]["memory_ids"] = ["V1"]
    first = dict(report, items=[dict(page=1, span=[0, 5], content="本人参与。", memory_ids=["V1"])])
    live.responses.extend([recall, first, report, hub_examples["conversation"]])

    async def answer():
        data = [json.loads(messages[-1].content) for messages, _ in live.model.inputs[1:]]
        inferred = data[0]["memories"]["profile"][0]
        assert inferred == dict(item, ref="M1")
        assert data[1]["items"] == first["items"]
        page = data[2]["items"][0]
        assert page["memory_ids"] == [inferred["memory_id"]]
        raw = data[3]["conversations"][0]
        assert raw["role"] == "user"
        return (f'{inferred["actor"]} 对本人的归纳〔M1〕，非本人确认。'
                f'{data[2]["file_version"]} 第{page["page"]}页 {page["span"]} {page["content"]}'
                f'本人原话为「{raw["content"]}」')

    live.model.steps.extend([
        (LOOKUP, {"query": "本人的现场验收经历"}),
        (LOOKUP, {"ref": "M1", "view": "file"}),
        (LOOKUP, {"ref": "M1", "view": "file", "evidence": 1}),
        (LOOKUP, {"ref": "M1", "view": "source", "evidence": 2}), answer,
    ])
    async with live.open() as host:
        desk = host.session_interaction
        result = await desk.submit(await desk.create_session(), "核对报告两页与我说过的话。")
        assert result.final_message.content == (
            "assistant-A 对本人的归纳〔M1〕，非本人确认。T1 第2页 [0, 8] 已完成两轮验收。本人原话为「青禾周五试用。」"
        )
        await host._memory_dispatch.drain()
        assert [path for path, _ in live.foreground] == [
            "identity", "recall", "files/T1/passages", "files/T1/passages", "conversations/R1",
        ]
        assert len(live.automatic) == 1


@pytest.mark.parametrize("change", [
    {"page": 1}, {"span": [1, 8]}, {"span": [2, 9]}, {"span": [4, 3]}, {"span": [2, 3], "content": "越界"},
])
async def test_no_other_page_or_out_of_range_text(fake_hub, hub_examples, change):
    hub, responses, calls = fake_hub
    reply = hub_examples["file"]
    reply["items"][0].update(span=[2, 8], content="已完成验收。")
    reply["items"][0].update(change)
    responses.append(reply)
    with pytest.raises(HubError, match="protocol_error"):
        await hub.source(SourceRequest(file_version="F2", page=2, start=2, end=8))
    assert len(calls) == 2


@pytest.mark.parametrize("use,purpose,quote", [
    ("normal", "auto", {}), ("quiet", "explicit", {"named": "青禾"}),
    ("outdated", "history", {"history_quote": "青禾"}), ("archived", "history", {"history_quote": "青禾"}),
])
async def test_fixed_evidence_and_current_user_purpose(runtime, fake_hub, hub_examples, use, purpose, quote):
    executor, context, runs, run = runtime
    _, responses, calls = fake_hub
    item = dict(ref="M1", memory_id="V1", use=use, evidence=[{"file_version": "T1", "page": 2, "span": None}])
    await runs.save_run(replace(run, memory={**run.memory, "previous": [item]}))
    args = dict(ref="M1", view="file")
    for patch in ({"view": "source"}, {"file_version": "T2"}, {"path": "../private"}, {"page": 1},
                  {"purpose": "history"}, {"evidence": 1}, {"named": "没有说过"}):
        assert (await executor.execute_for_runtime(LOOKUP, {**args, **patch}, context, approved=False)).is_error
    assert not calls
    reply = dict(hub_examples["file"], file_version="T1", truncated=True, next_cursor="more")
    reply["items"][0]["content"] = "password=synthetic"
    reply["items"][0]["span"] = [0, 18]
    responses.append(reply)
    result = await executor.execute_for_runtime(LOOKUP, {**args, **quote}, context, approved=False)
    assert not result.is_error, result.output
    value = json.loads(result.output)
    assert value["truncated"] and "截断" in value["notice"] and "synthetic" not in result.output
    assert len(calls) == 2 and calls[-1].url.path.endswith("/files/T1/passages")
    assert dict(calls[-1].url.params) == {"purpose": purpose, "page": "2"}


@pytest.mark.parametrize("status", [403, 404, "empty", "wrong_version"])
async def test_missing_evidence_never_switches_to_latest(runtime, fake_hub, hub_examples, status):
    executor, context, runs, run = runtime
    _, responses, calls = fake_hub
    item = dict(ref="M1", memory_id="V1", use="quiet", evidence=[{"file_version": "T1"}])
    await runs.save_run(replace(run, memory={**run.memory, "previous": [item]}))
    if isinstance(status, int):
        responses.append(httpx.Response(status))
    else:
        responses.append(dict(hub_examples["file"], file_version="T1", items=[]) if status == "empty"
                         else dict(hub_examples["file"], file_version="T2"))
    result = await executor.execute_for_runtime(LOOKUP, {"ref": "M1", "view": "file"}, context, approved=False)
    assert "无法核实" in result.output and "已完成两轮" not in result.output
    assert len(calls) == 2 and calls[-1].url.path.endswith("/files/T1/passages")
    assert dict(calls[-1].url.params) == {"purpose": "auto"}
