"""真实入口、权限、工具账本与隔离 Hub 传输。模型决策由脚本指定。"""

from dataclasses import replace
from shutil import copytree

import pytest

from dotclaw.runtime.application.tool_permissions import can_delegate_to
from tests.shared_memory.live import CHANGE, LOOKUP


TEXT = "记住青禾周五试用。设备采购也完成了。"
REMEMBER = (CHANGE, dict(mode="remember", instruction="记住青禾周五试用。", statement="青禾周五试用。"))
QUERY = (LOOKUP, dict(query="青禾试用进展"))
CORRECT = (CHANGE, dict(mode="correct", ref="M1", instruction="那就改到周六", replacement="青禾周六开始试用。"))


def test_memory_alone_cannot_enable_delegation():
    assert not can_delegate_to({LOOKUP, CHANGE}, "default", "other", ("tools",), lambda _: (LOOKUP, CHANGE))


@pytest.mark.parametrize("conflict", [False, True])
async def test_shared_across_real_entries(live, hub_examples, conflict):
    live.responses.extend([hub_examples["reused"], hub_examples["recall"],
                           hub_examples["conflict" if conflict else "reused"]])
    answer = "已被改为周日，未覆盖。" if conflict else "已更正。"
    live.model.steps.extend([REMEMBER, "已记住。", QUERY, "青禾周五开始试用。", CORRECT, answer])
    async with live.open() as host:
        desk = host.session_interaction
        session = await desk.create_session()
        first = await desk.submit(session, TEXT)
        assert first.final_message and first.approval_id is None, first
        source = live.foreground[1][1]
        assert source["source"]["message"].startswith(first.run_id + ":")
        assert source["content"] == TEXT and source["span"] == [2, 9]
        found = await live.assistant(host, "青禾试用进展？")
        assert found.final_message and "青禾周五开始试用。" in live.model.inputs[3][0][-1].content, found
        changed = await live.assistant(host, "那就改到周六")
        assert changed.final_message and changed.final_message.content == answer and changed.approval_id is None, changed
        assert all({CHANGE, LOOKUP} <= names for _, names in live.model.inputs)
        assert any("M1" in message.content and "上一答" in message.content for message in live.model.inputs[4][0])
        await host._memory_dispatch.drain()
        assert [path for path, _ in live.foreground] == ["identity", "writes", "recall", "writes"]
        assert len(live.automatic) == 3
        assert live.foreground[-1][1]["target"] == "V1"
        assert live.foreground[-1][1]["replacement"] == "青禾周六开始试用。"
        result = live.model.inputs[-1][0][-1].content
        assert ("conflict" in result and "周日" in result) if conflict else "saved" in result


async def test_disabled_and_explicit_approval(live):
    live.config.tools.approval_commands = [CHANGE]
    live.config.tools.disabled_tools = [LOOKUP]
    live.model.steps.extend([REMEMBER, "未执行明确写入。"])
    async with live.open() as host:
        desk = host.session_interaction
        result = await desk.submit(await desk.create_session(), TEXT)
        assert result.approval_id, result
        assert LOOKUP not in live.model.inputs[0][1]
        assert [path for path, _ in live.calls] == ["identity"]
        rejected = await desk.resolve_approval(result.approval_id, False)
        assert rejected.final_message, rejected
        await host._memory_dispatch.drain()
        await host._memory_dispatch.recover()
        await host._memory_dispatch.drain()
        # 拒绝的明确动作不重投，同轮另一事项仍随消息原文提交。
        assert [path for path, _ in live.foreground] == ["identity"]
        auto, = live.automatic
        user, answer = auto["messages"]
        assert user["content"] == TEXT
        assert user["denied_spans"] == [[0, len(REMEMBER[1]["instruction"])]]
        assert "denied_spans" not in answer


async def test_denied_instruction_must_have_one_location(live):
    live.config.tools.approval_commands = [CHANGE]
    live.model.steps.extend([REMEMBER, "未执行。", "审批被拒绝。"])
    async with live.open() as host:
        desk = host.session_interaction
        result = await desk.submit(await desk.create_session(), TEXT + TEXT)
        assert result.approval_id
        assert (await desk.resolve_approval(result.approval_id, False)).final_message
        await host._memory_dispatch.drain()
        run = await host.run_repository.find_run(result.run_id)
        entry, = run.memory["delivery"]
        assert entry["status"] == "stopped" and entry["reason"] == "denied_unlocated"
        await host._memory_dispatch.recover()
        await host._memory_dispatch.drain()
        assert not live.automatic
        # 新轮没有实际拒批，不能从助手措辞猜拒绝。
        assert (await desk.submit(await desk.create_session(), TEXT)).final_message
        await host._memory_dispatch.drain()
        auto, = live.automatic
        assert all("denied_spans" not in message for message in auto["messages"])


class Interrupted(BaseException):
    """在传输边界中断，保留调用中账本，模拟进程丢失执行栈。"""


@pytest.mark.parametrize("stage", ["missing", "done", "running", "changed"])
async def test_restart_started_write(live, hub_examples, stage):
    def interrupt(_):
        raise Interrupted()

    live.responses.append(interrupt)
    live.model.steps.extend([REMEMBER, "收到。"])
    async with live.open() as host:
        desk = host.session_interaction
        session = await desk.create_session()
        with pytest.raises(Interrupted):
            await desk.submit(session, TEXT)
        first = live.foreground[-1][1]
        run_id = first["source"]["message"].split(":")[0]
        # 正常关闭会取消活动运行，重启必须使用中断瞬间的持久快照。
        snapshot = live.root / "interrupted"
        copytree(live.config.runtime.directory, snapshot)
    live.config.runtime.directory = str(snapshot)
    receipt = {**hub_examples["reused"], "request_id": first["request_id"]}
    if stage == "missing":
        live.responses.extend([404, receipt])
    elif stage == "running":
        live.responses.append({**receipt, "status": "running", "result": None})
    elif stage == "done":
        live.responses.append(receipt)
    else:
        live.identity["instance_id"] = "second"
        live.config.shared_memory = replace(live.config.shared_memory, instance_id="second")
    async with live.open() as host:
        result = await host.session_interaction.resume_run(run_id)
        assert result.final_message, result
        await host._memory_dispatch.drain()
        paths = [path for path, _ in live.foreground]
        expected = ["identity", "writes", "identity"]
        if stage != "changed":
            expected.append("writes/" + first["request_id"])
        if stage == "missing":
            expected.append("writes")
            assert live.foreground[-1][1] == first
        assert paths == expected


async def test_assistant_to_desk_nondatetime_and_stale_reference(live, hub_examples):
    text = "记住青禾负责人是林青。"
    remember = (CHANGE, dict(mode="remember", instruction=text, statement=text[2:]))
    update = "负责人换成了周明"
    change = (CHANGE, dict(mode="correct", ref="M1", instruction=update, replacement="青禾负责人是周明。"))
    found = hub_examples["recall"]
    found["memories"]["normal"][0]["content"] = text[2:]
    live.responses.extend([hub_examples["reused"], found, hub_examples["reused"]])
    live.model.steps.extend([
        remember, "已记录。", (LOOKUP, dict(query="青禾负责人")), "负责人是林青〔M1〕。",
        change, "已更新。", "没有查档案。", change, "请重新定位记录。",
    ])
    async with live.open() as host:
        first = await live.assistant(host, text)
        assert first.final_message and not first.approval_id
        desk = host.session_interaction
        session = await desk.create_session()
        assert (await desk.submit(session, "青禾谁在负责？")).final_message
        changed = await desk.submit(session, update)
        assert changed.final_message and not changed.approval_id
        assert live.foreground[-1][1]["replacement"] == "青禾负责人是周明。"
        assert (await desk.submit(session, "本轮别查记忆。")).final_message
        # 故意让模型重用隔轮引用，宿主不能再提交。
        stale = await desk.submit(session, update)
        assert stale.final_message and not stale.approval_id
        await host._memory_dispatch.drain()
        assert [path for path, _ in live.foreground] == ["identity", "writes", "recall", "writes"]
        assert len(live.automatic) == 5
