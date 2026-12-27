"""用受控读取器核对试读、授权、事务回执和工具接入。"""

from dataclasses import replace
import json

import pytest

from dotclaw.assistant.models import SourceReceipt
from dotclaw.assistant.sqlite_repository import SqliteAssistantRepository
from dotclaw.awareness.mapping import SourceConfig
from dotclaw.awareness.reader import AwarenessReader, GrantBinding, SourceReadError
from dotclaw.awareness.sources import (
    SourceCreate, SourceList, SourcePatch, SourcePreview, SourceService, SourceStop, SourceUpdate,
)
from dotclaw.common.tool_replay import ToolReplayPolicy
from dotclaw.config.settings import ReadGrant
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
from dotclaw.tools.awareness_tools import register_awareness_tools
from dotclaw.tools.base import ToolExecutionContext
from dotclaw.tools.discovery import _discover, _load
from dotclaw.tools.registry import ToolRegistry


CONFIG = SourceConfig.model_validate({
    "grant_id": "mail", "tool": "mcp.mail.list", "interval_seconds": 60, "items": ["messages"],
    "id": ["id"], "revision": ["rev"], "fields": {"title": ["subject"]},
    "page": {"kind": "none"}, "sync": {"kind": "snapshot"},
})
CTX = ToolExecutionContext(agent_id="personal-assistant", agentrun_id="run", tool_call_id="call",
                          idempotency_key="preview", input_message_id="msg",
                          scope=RunScope(RunScopeKind.ASSISTANT, "personal", "foreground"))


class Reader(AwarenessReader):
    def __init__(self):
        grant = ReadGrant(id="mail", agent_id=CTX.agent_id, server="mail", original_tool="list",
                          account_binding="account", fixed_args={"folder": "inbox"},
                          allowed_item_fields=["id", "rev", "subject"], min_interval_seconds=600)
        self.binding = GrantBinding(grant, CONFIG.tool, "definition", "fingerprint", "scope", None)
        self.calls = 0
        self.data = {"messages": [{"id": 1, "rev": "1", "subject": "私密标题", "private": "私密正文"}]}

    def list_grants(self, actor, *, scope_key=None):
        if actor == self.binding.grant.agent_id and scope_key in (None, self.binding.scope_key):
            return (self.binding,)
        return ()

    def describe(self, actor, grant_id):
        if actor != self.binding.grant.agent_id or grant_id != self.binding.grant.id:
            raise SourceReadError("grant_unavailable")
        return self.binding

    async def read(self, actor, grant_id, **kwargs):
        self.calls += 1
        return self.data


@pytest.fixture
async def sources(tmp_path):
    path = tmp_path / "pa8.db"
    db = SqlitePersonalTaskRepository(path)
    await db.initialize(new_standalone=True)
    reader = Reader()
    return SourceService(path, reader), reader, db


async def test_preview_receipt_and_same_scope(sources):
    service, reader, db = sources
    preview = await service.preview(SourcePreview(config=CONFIG), CTX)
    assert preview["count"] == 1 and preview["interval_seconds"] == 600
    assert preview["sample"] == {"title": "***"}
    assert "私密" not in json.dumps(preview, ensure_ascii=False)
    assert "sample" not in await service.preview(SourcePreview(config=CONFIG), CTX)
    assert reader.calls == 1
    operation = await SqliteAssistantRepository(service.db_path).get_operation("preview")
    assert operation is not None and isinstance(operation.result.data, SourceReceipt)
    assert operation.result.data.preview_ref == preview["preview_ref"]
    with db._connection_scope() as c:
        row = c.execute("SELECT owner,actor,result_json FROM awareness_previews").fetchone()
        assert (row["owner"], row["actor"]) == ("personal", CTX.agent_id)
        assert "私密" not in row["result_json"]
    request = SourceCreate(config=CONFIG, preview_ref=preview["preview_ref"])
    create = replace(CTX, tool_call_id="create", idempotency_key="create")
    source = await service.write(request, create)
    assert source["status"] == "baselining" and not source["reused"]
    assert await service.write(request, create) == source
    reused = await service.write(request, replace(create, idempotency_key="another"))
    assert reused["id"] == source["id"] and reused["reused"]
    assert service.visible_source_ids(CTX.agent_id) == {source["id"]}
    assert not service.visible_source_ids("other")
    assert len(service.list(CTX.agent_id, SourceList())["items"]) == 1
    original = reader.binding
    reader.binding = replace(original, grant=original.grant.model_copy(update={"id": "shared", "agent_id": "other"}),
                             grant_fingerprint="other-grant")
    assert service.visible_source_ids("other") == {source["id"]}
    assert service.list("other", SourceList())["items"][0]["grant_id"] == "shared"
    reader.binding = original
    with db._connection_scope() as c:
        row = c.execute("SELECT * FROM awareness_sources").fetchone()
        assert json.loads(row["config_json"])["fixed_args"] == {"folder": "inbox"}
        assert row["interval"] == 600
    reader.binding = replace(reader.binding, grant_fingerprint="revoked")
    assert not service.visible_source_ids(CTX.agent_id)
    with pytest.raises(SourceReadError, match="binding_changed"):
        await service.preview(SourcePreview(config=CONFIG), CTX)
    with pytest.raises(SourceReadError, match="binding_changed"):
        await service.write(request, create)
    with pytest.raises(ValueError, match="重新试读"):
        await service.write(request, replace(create, idempotency_key="new"))


async def test_preview_cannot_be_replayed_or_applied_by_another_owner(sources):
    service, _, db = sources
    preview = await service.preview(SourcePreview(config=CONFIG), CTX)
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_previews SET owner='other' WHERE id=?", (preview["preview_ref"],))
    with pytest.raises(SourceReadError, match="binding_changed"):
        await service.preview(SourcePreview(config=CONFIG), CTX)
    with pytest.raises(ValueError, match="重新试读"):
        await service.write(SourceCreate(config=CONFIG, preview_ref=preview["preview_ref"]),
                            replace(CTX, tool_call_id="create", idempotency_key="create"))
    assert service.list(CTX.agent_id, SourceList())["items"] == []


async def test_invalid_probe_expiry_and_changed_args(sources):
    service, reader, db = sources
    command = SourcePreview.model_validate({"config": {"grant_id": "mail", "tool": CONFIG.tool}})
    probe = await service.preview(command, CTX)
    assert not probe["preview_ref"] and "private" not in str(probe)
    assert await service.preview(command, CTX) == probe
    binding = reader.binding
    reader.binding = replace(binding, grant_fingerprint="changed")
    with pytest.raises(SourceReadError, match="binding_changed"):
        await service.preview(command, CTX)
    reader.binding = binding
    with pytest.raises(ValueError, match="冲突"):
        await service.preview(SourcePreview(config=CONFIG), CTX)
    invalid = CONFIG.model_copy(update={"fixed_args": {"folder": "other"}})
    failed = await service.preview(SourcePreview(config=invalid), replace(CTX, idempotency_key="invalid"))
    assert failed["error_code"] == "grant_mismatch" and reader.calls == 1
    reader.data = {"messages": []}
    valid = await service.preview(SourcePreview(config=CONFIG), replace(CTX, idempotency_key="empty"))
    assert valid["count"] == 0
    with db._connection_scope(write=True) as c:
        c.execute("UPDATE awareness_previews SET created_at='2000-01-01T00:00:00.000000Z'")
    with pytest.raises(ValueError, match="重新试读"):
        await service.write(SourceCreate(config=CONFIG, preview_ref=valid["preview_ref"]),
                            replace(CTX, idempotency_key="expired"))
    assert service.list(CTX.agent_id, SourceList())["items"] == []


async def test_interval_cas_and_stop(sources):
    service, _, db = sources
    preview = await service.preview(SourcePreview(config=CONFIG), CTX)
    source = await service.write(SourceCreate(config=CONFIG, preview_ref=preview["preview_ref"]),
                                 replace(CTX, idempotency_key="create"))
    with db._connection_scope(write=True) as c:
        c.execute("""UPDATE awareness_sources SET last_success='2030-01-01T00:00:00.000000Z',
            next_due='2030-01-01T02:00:00.000000Z',status='active',sync_position='123',last_error='rate_limited'""")
    update = SourceUpdate(id=source["id"], expected_version=1, patch=SourcePatch(interval_seconds=900))
    result = await service.write(update, replace(CTX, idempotency_key="update"))
    assert result["status"] == "active" and result["version"] == 2
    with db._connection_scope() as c:
        assert tuple(c.execute("SELECT sync_position,next_due FROM awareness_sources").fetchone()) == (
            "123", "2030-01-01T02:00:00.000000Z")
    with pytest.raises(ValueError, match="版本"):
        await service.write(update, replace(CTX, idempotency_key="conflict"))
    stopped = await service.write(SourceStop(id=source["id"], expected_version=2),
                                  replace(CTX, idempotency_key="stop"))
    assert stopped["status"] == "stopped" and stopped["version"] == 3


async def test_invalid_cursor_requires_explicit_resync(sources):
    service, reader, db = sources
    reader.binding = replace(reader.binding, grant=reader.binding.grant.model_copy(update={"sync_arg": "since"}))
    reader.data["token"] = "old"
    config = SourceConfig.model_validate({**CONFIG.model_dump(exclude_unset=True),
        "sync": {"kind": "cursor", "arg": "since", "next": ["token"]}})
    preview = await service.preview(SourcePreview(config=config), CTX)
    source = await service.write(SourceCreate(config=config, preview_ref=preview["preview_ref"]),
                                 replace(CTX, idempotency_key="create"))
    with db._connection_scope(write=True) as c:
        c.execute("""UPDATE awareness_sources SET status='blocked',gap=1,last_error='invalid_cursor',
            sync_position='"old"',last_success='2030-01-01T00:00:00.000000Z',next_due=NULL""")
    command = SourceUpdate(id=source["id"], expected_version=1, patch=SourcePatch(action="resume"))
    with pytest.raises(ValueError, match="缺口"):
        await service.write(command, replace(CTX, idempotency_key="resume"))
    await service.write(command.model_copy(update={"patch": SourcePatch(action="resync")}),
                        replace(CTX, idempotency_key="resync"))
    with db._connection_scope() as c:
        assert tuple(c.execute("SELECT status,gap,sync_position FROM awareness_sources").fetchone()) == (
            "active", 1, None)


async def test_list_guides_loading_authorized_preview_then_create(sources):
    service, reader, _ = sources
    registry = ToolRegistry()
    register_awareness_tools(registry, service, set())
    listing = registry.get("builtin.awareness.sources.list")
    assert listing is not None
    description = listing.definition().description
    steps = ["builtin.awareness.sources.preview", "builtin.awareness.sources.create"]
    assert description.index(steps[0]) < description.index(steps[1])
    grants = {}
    for step in steps:
        handler = registry.get(step)
        assert handler is not None
        grants[step] = handler.definition().description
    ctx = replace(CTX, granted_tool_descriptions=grants)
    receipt = json.loads(await _load([*steps, CONFIG.tool], context=ctx))
    assert receipt["loaded"] == steps and receipt["unavailable"] == [CONFIG.tool]
    assert reader.calls == 0


async def test_dynamic_tools_and_current_turn_binding(sources):
    service, _, db = sources
    registry = ToolRegistry()
    disabled = "builtin.awareness.sources.stop"
    register_awareness_tools(registry, service, {disabled})
    assert registry.get(disabled) is None
    name = "builtin.awareness.attention.create"
    handler = registry.get(name)
    assert handler is not None
    assert handler.definition().policy_profile == "assistant.write"
    assert handler.definition().replay_policy == ToolReplayPolicy.KEYED_IDEMPOTENT
    list_tool = registry.get("builtin.awareness.sources.list")
    assert list_tool is not None and list_tool.definition().policy_profile == "assistant.read"
    ctx = replace(CTX, granted_tool_descriptions={name: handler.definition().description})
    assert json.loads(await _discover("attention", context=ctx))["tools"][0]["name"] == name
    assert json.loads(await _load([name, disabled], context=ctx))["unavailable"] == [disabled]
    args = {"goal": "等录用", "end_condition": "通知", "basis": {"quote": "等录用"}}
    assert (await handler.execute(args, ctx)).is_error
    with db._connection_scope(write=True) as c:
        c.execute("""INSERT INTO assistant_episodes(id,assistant_id,title,title_kind,started_at,revision)
            VALUES('e','personal','录用','fallback','2030-01-01T00:00:00Z',1)""")
        c.execute("""INSERT INTO assistant_turns(id,assistant_id,episode_id,client_request_id,request_hash,
            user_message_id,run_id,user_text,accepted_at,phase,raw_revision,tokenizer_encoding,fragment_state,
            context_manifest_json) VALUES('t','personal','e','req','hash','msg','run','帮我等录用和报销',
            '2030-01-01T00:00:00Z','active',1,'o200k_base','pending','{}')""")
    one = await handler.execute(args, ctx)
    assert not one.is_error and one.output == (await handler.execute(args, ctx)).output
    two = await handler.execute({**args, "goal": "报销", "basis": {"quote": "报销"}},
                                replace(ctx, tool_call_id="second", idempotency_key="second"))
    assert not two.is_error and json.loads(one.output)["id"] != json.loads(two.output)["id"]


async def test_authorized_sources_outrank_weak_matches_even_with_empty_attention(sources):
    service, reader, _ = sources
    preview = await service.preview(SourcePreview(config=CONFIG), CTX)
    source = await service.write(
        SourceCreate(config=CONFIG, preview_ref=preview["preview_ref"]),
        replace(CTX, idempotency_key="create", tool_call_id="create"),
    )
    registry = ToolRegistry()
    register_awareness_tools(registry, service, set())
    descriptions = {d.name: d.description for d in registry.get_definitions()}
    descriptions.update({f"a.weak.{i}": "关注清单查询：合成标签" for i in range(12)})
    ctx = replace(CTX, granted_tool_descriptions=descriptions,
                  granted_tool_parameters={d.name: d.parameters for d in registry.get_definitions()})
    attention = registry.get("builtin.awareness.attention.list")
    target = "builtin.awareness.sources.list"
    assert target in attention.definition().description
    assert json.loads((await attention.execute({}, ctx)).output)["items"] == []
    for query in (
        "授权 来源 持续读取 关注 清单 source subscription", "我授权了哪些持续读取的来源？",
        "subscription", "subscriptions", "sources",
    ):
        result = json.loads(await _discover(query, context=ctx))
        if "关注" in query:
            assert result["total"] > 10 and result["has_more"]
        assert result["tools"] and result["tools"][0]["name"] == target, query
    for query in ("关注事项", "watch", "focus"):
        by_topic = json.loads(await _discover(query, context=ctx))
        assert by_topic["tools"] and by_topic["tools"][0]["name"] == "builtin.awareness.attention.list", query
    evidence = json.loads((await registry.get(target).execute({}, ctx)).output)
    assert [item["id"] for item in evidence["items"]] == [source["id"]]
    assert reader.calls == 1
