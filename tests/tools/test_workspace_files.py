"""只使用临时工作区，覆盖前台版本、审批恢复和递归过滤。"""

import asyncio
import hashlib
import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from dotclaw.common.tool_replay import ToolExecutionEvidence
from dotclaw.runtime.domain.scope import ExecutionBinding
from dotclaw.tools import file_operations
from dotclaw.tools.base import ToolContext, ToolResult
from dotclaw.tools.builtin import file_tool as files
from dotclaw.tools.file_access_guard import FileAccessGuard, prepare_file_keys

pytestmark = pytest.mark.asyncio


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(
        agentrun_id="front", file_access_guard=FileAccessGuard(),
        execution_binding=ExecutionBinding(str(tmp_path), None, (), (), False),
    )


def approved(ctx, operation, **args):
    keys = prepare_file_keys("builtin.files." + operation, args, ctx.file_access_guard, ctx.agentrun_id, None)
    assert Path(json.loads(keys[0])[1]) == Path(args["path"]).resolve()
    return replace(ctx, approval_operation_keys=keys)


def rejected(result):
    assert isinstance(result, ToolResult) and result.is_error
    assert result.execution_evidence == ToolExecutionEvidence.NOT_STARTED


async def test_invalid_text_never_becomes_a_lossy_write_source(tmp_path, ctx):
    target = tmp_path / "binary"
    raw = b"a\xffb"
    target.write_bytes(raw)
    rejected(await files.read_text(str(target), context=ctx))
    assert ctx.file_access_guard.expected(ctx.agentrun_id, target) is None
    assert target.read_bytes() == raw


async def test_checksum_binds_file_version_without_granting_text_overwrite(tmp_path, ctx):
    path = tmp_path / "item"
    path.write_bytes(b"draft")
    args = {"path": str(path), "content": "new"}
    rejected(await files.info(str(tmp_path), checksum=True, context=ctx))
    await files.info(str(path), context=ctx)
    with pytest.raises(ValueError, match="未读取"):
        approved(ctx, "delete", path=str(path))
    info = await files.info(str(path), checksum=True, context=ctx)
    assert hashlib.sha256(b"draft").hexdigest() in info
    with pytest.raises(ValueError, match="未读取"):
        approved(ctx, "write_text", **args)
    with pytest.raises(ValueError, match="未读取"):
        approved(replace(ctx, agentrun_id="other"), "delete", path=str(path))
    await files.read_text(str(path), context=ctx)
    await files.info(str(path), checksum=True, context=ctx)
    approved(ctx, "write_text", **args)
    path.write_bytes(b"unseen")
    with pytest.raises(ValueError, match="已变化"):
        approved(ctx, "delete", path=str(path))
    await files.info(str(path), checksum=True, context=ctx)
    with pytest.raises(ValueError, match="未读取"):
        approved(ctx, "write_text", **args)
    old = approved(ctx, "delete", path=str(path))
    path.write_bytes(b"changed")
    rejected(await files.delete(str(path), context=old))
    assert path.read_bytes() == b"changed"


async def test_line_slice_and_append_use_whole_raw_version(tmp_path, ctx):
    target = tmp_path / "draft.txt"
    raw = "甲\r\n乙\n丙".encode()
    target.write_bytes(raw)
    path = str(target)
    args = dict(path=path, content="丁", append=True)
    with pytest.raises(ValueError, match="未读取"):
        approved(ctx, "write_text", **args)
    assert await files.read_text(path, 2, 2, context=ctx) == "乙\n"
    rejected(await files.read_text(path, 3, 1, context=ctx))
    grant = approved(ctx, "write_text", **args)
    op, _, before, after = json.loads(grant.approval_operation_keys[0])
    assert op == "file.write" and before == hashlib.sha256(raw).hexdigest()
    assert after == hashlib.sha256(raw + "丁".encode()).hexdigest()
    rejected(await files.write_text(path, "丁", context=grant))
    rejected(await files.write_text(path, "丙", append=True, context=grant))
    assert target.read_bytes() == raw
    restarted = replace(grant, file_access_guard=FileAccessGuard())
    assert isinstance(await files.write_text(**args, context=restarted), str)
    assert target.read_bytes() == raw + "丁".encode()
    rejected(await files.write_text(**args, context=grant))


@pytest.mark.parametrize("args", [{}, {"content": "x", "content_ref": "id"}, {"content_ref": "id"}])
async def test_unresolved_or_ambiguous_write_refused(tmp_path, args):
    path = tmp_path / "unused"
    rejected(await files.write_text(str(path), context=ToolContext(), **args))
    assert not path.exists()


async def test_edit_unique_including_overlap_and_invalid_bytes(tmp_path, ctx):
    path = tmp_path / "edit"
    path.write_bytes(b"aaa\r\nxyz")
    await files.read_text(str(path), context=ctx)
    for old in ("", "aa", "missing"):
        with pytest.raises(ValueError, match="唯一"):
            approved(ctx, "edit", path=str(path), old_text=old, new_text="")
    args = dict(path=str(path), old_text="xyz", new_text="A")
    grant = approved(ctx, "edit", **args)
    rejected(await files.edit(str(path), "xyz", "B", context=grant))
    assert isinstance(await files.edit(**args, context=grant), str)
    assert path.read_bytes() == b"aaa\r\nA"
    path.write_bytes(b"\xffxyz")
    rejected(await files.edit(**args, context=ToolContext()))
    assert path.read_bytes() == b"\xffxyz"


@pytest.mark.parametrize("op", ["copy", "move"])
async def test_pair_revalidates_both_paths(tmp_path, ctx, op):
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.write_bytes(b"draft")
    args = dict(path=str(source), destination=str(dest))
    if op == "move":
        with pytest.raises(ValueError, match="未读取"):
            approved(ctx, op, **args)
    await files.read_text(str(source), context=ctx)
    grant = approved(ctx, op, **args)
    handler = getattr(files, op)
    rejected(await handler(str(source), str(tmp_path / "other"), context=grant))
    source.write_bytes(b"changed")
    rejected(await handler(**args, context=grant))
    source.write_bytes(b"draft")
    dest.write_bytes(b"competing")
    rejected(await handler(**args, context=grant))
    assert dest.read_bytes() == b"competing" and source.read_bytes() == b"draft"
    dest.unlink()
    assert isinstance(await handler(**args, context=grant), str)
    assert dest.read_bytes() == b"draft" and source.exists() == (op == "copy")
    rejected(await handler(str(tmp_path), str(tmp_path / "folder"), context=ToolContext()))


async def test_delete_empty_directory_only_and_no_workspace_root(tmp_path, ctx):
    directory = tmp_path / "sub"
    args = dict(path=str(directory))
    grant = approved(ctx, "make_directory", **args)
    assert isinstance(await files.make_directory(**args, context=grant), str)
    grant = approved(ctx, "delete", **args)
    nested = directory / "draft"
    nested.write_bytes(b"test")
    rejected(await files.delete(**args, context=grant))
    with pytest.raises(ValueError, match="未读取"):
        approved(ctx, "delete", path=str(nested))
    await files.read_text(str(nested), context=ctx)
    delete = approved(ctx, "delete", path=str(nested))
    nested.write_bytes(b"other")
    rejected(await files.delete(str(nested), context=delete))
    nested.write_bytes(b"test")
    assert isinstance(await files.delete(str(nested), context=delete), str)
    create = approved(ctx, "write_text", path=str(nested), content="again")
    assert create.approval_operation_keys
    assert isinstance(await files.delete(**args, context=approved(ctx, "delete", **args)), str)
    rejected(await files.delete(str(tmp_path), context=ctx))
    assert tmp_path.is_dir()


async def test_filtered_pages_scan_and_managed_files(tmp_path, ctx, monkeypatch):
    root = str(tmp_path)
    historic = tmp_path / "jobs/past/executions/old/artifacts"
    for directory in (historic, tmp_path / "hidden", tmp_path / "ok"):
        directory.mkdir(parents=True)
        (directory / "secret.txt").write_bytes(b"test")
    (tmp_path / "a.txt").write_bytes(b"x\ntest")
    (tmp_path / "b.txt").write_bytes(b"test")
    (tmp_path / "link").mkdir()
    (tmp_path / "link" / "linked.txt").write_bytes(b"test")
    original = Path.is_junction
    monkeypatch.setattr(Path, "is_junction", lambda p: p.name == "link" or original(p))
    ctx.entry_allowed = lambda p: p.name not in ("hidden", "b.txt")
    assert "jobs/" in await files.list_directory(root, offset=1, limit=1, context=ctx)
    assert "bytes" in await files.info(str(tmp_path / "a.txt"), context=ctx)
    found = await files.find(root, "*.txt", context=ctx)
    assert set(found.splitlines()) == {"a.txt", "ok/secret.txt"}
    matches = await files.search(root, "test", context=ctx)
    assert set(matches.splitlines()) == {"a.txt:2: test", "ok/secret.txt:1: test"}
    assert ctx.file_access_guard.expected("front", tmp_path / "a.txt") == hashlib.sha256(b"x\ntest").hexdigest()
    rejected(await files.search(str(historic), "test", context=ctx))
    rejected(await files.copy(str(historic / "secret.txt"), str(tmp_path / "leak"), context=ctx))
    rejected(await files.info(str(historic / "secret.txt"), context=ctx))
    rejected(await files.read_text(str(tmp_path / "missing"), context=ctx))
    monkeypatch.setattr(file_operations, "MAX_ENTRIES", 1)
    assert "结果不完整" in await files.find(root, context=ctx)


async def test_concurrent_writes_only_one_still_matches_version(tmp_path, ctx):
    target = tmp_path / "draft"
    target.write_bytes(b"old")
    path = str(target)
    await files.read_text(path, context=ctx)
    grants = [approved(ctx, "write_text", path=path, content=value) for value in ("a", "b")]
    results = await asyncio.gather(*(
        files.write_text(path, value, context=grant) for value, grant in zip(("a", "b"), grants)
    ))
    assert sum(isinstance(item, str) for item in results) == 1
    rejected(next(item for item in results if isinstance(item, ToolResult)))
    assert target.read_bytes() in (b"a", b"b")


async def test_limited_search_and_io_error_evidence(tmp_path, ctx, monkeypatch):
    path = tmp_path / "draft"
    path.write_bytes(b"x" * 700 + b"needle\nneedle")
    result = await files.search(str(tmp_path), "needle", limit=1, context=ctx)
    assert result.count("needle") == 1 and "上限" in result
    monkeypatch.setattr(file_operations, "MAX_SEARCH_BYTES", 10)
    result = await files.search(str(tmp_path), "needle", context=ctx)
    assert "结果不完整" in result and "needle" not in result
    grant = approved(ctx, "write_text", path=str(path), content="a")

    def fail_write(*args):
        raise OSError("模拟写入中断")

    monkeypatch.setattr(ctx.file_access_guard, "atomic_write", fail_write)
    failed = await files.write_text(str(path), "a", context=grant)
    assert failed.is_error and failed.execution_evidence == ToolExecutionEvidence.UNKNOWN


async def test_nested_artifact_index_cannot_be_searched_or_copied(tmp_path, ctx):
    indexed = tmp_path / "nested"
    ctx.file_access_guard.artifacts = SimpleNamespace(workspace_root=indexed)
    historical = indexed / "jobs/job/executions/old/artifacts/report"
    historical.parent.mkdir(parents=True)
    historical.write_bytes(b"private")
    assert "private" not in await files.search(str(tmp_path), "private", context=ctx)
    assert "report" not in await files.find(str(tmp_path), context=ctx)
    args = dict(path=str(historical), destination=str(tmp_path / "copy"))
    rejected(await files.copy(**args, context=approved(ctx, "copy", **args)))
    assert not (tmp_path / "copy").exists()


@pytest.mark.parametrize("race", ["source", "temporary", "interrupt", "external"])
async def test_copy_only_publishes_approved_complete_bytes(tmp_path, ctx, monkeypatch, race):
    source, destination = tmp_path / "source", tmp_path / "dest"
    source.write_bytes(b"original")
    args = dict(path=str(source), destination=str(destination))
    grant = approved(ctx, "copy", **args)
    copy = shutil.copyfileobj

    def interfere(reader, writer):
        if race == "source":
            # 同一文件原位覆写，保留文件身份和长度。
            source.write_bytes(b"modified")
        if race == "interrupt":
            writer.write(b"orig")
            raise OSError("模拟写入中断")
        copy(reader, writer)
        if race == "temporary":
            writer.seek(0)
            writer.write(b"modified")
        if race == "external":
            with destination.open("xb") as external:
                external.write(b"external")

    monkeypatch.setattr(shutil, "copyfileobj", interfere)
    result = await files.copy(**args, context=grant)
    assert isinstance(result, ToolResult) and result.is_error
    if race in ("source", "temporary"):
        assert "file_changed" in result.output
    if race == "external":
        assert destination.read_bytes() == b"external"
        assert set(tmp_path.iterdir()) == {source, destination}
    else:
        assert list(tmp_path.iterdir()) == [source]
