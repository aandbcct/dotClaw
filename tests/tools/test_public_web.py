"""在内存模拟 DNS、TCP 和 TLS，仅在临时工作区写文件。"""

import asyncio
import hashlib
import json
import os
import ssl
import threading
from unittest.mock import AsyncMock

import pytest
from httpcore._backends.auto import AutoBackend
from httpcore._backends.mock import AsyncMockStream
from pydantic import ValidationError

from dotclaw.common.tool_replay import ToolExecutionEvidence
from dotclaw.runtime.domain.scope import ExecutionBinding
from dotclaw.tools import public_web
from dotclaw.tools.base import ToolContext
from dotclaw.tools.builtin import web_tool
from dotclaw.tools.discovery import ToolDiscovery, _infer_args_model
from dotclaw.tools.file_access_guard import FileAccessGuard

URL = "https://example.test/doc?q=secret"
IP = "93.184.216.34"


@pytest.fixture
def ctx(tmp_path):
    return ToolContext(
        agentrun_id="run", file_access_guard=FileAccessGuard(),
        execution_binding=ExecutionBinding(str(tmp_path), None, (), (), False),
    )


@pytest.fixture
async def net(monkeypatch):
    dns = AsyncMock(return_value=[(2, 1, 6, "", (IP, 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    stream = AsyncMockStream([])
    stream.write = AsyncMock()
    stream.start_tls = AsyncMock(return_value=stream)
    connect = AsyncMock(return_value=stream)
    monkeypatch.setattr(AutoBackend, "connect_tcp", connect)
    stream.connect = connect
    stream.dns = dns
    return stream


@pytest.mark.parametrize("url", [
    "https://[bad", "http://example.test", "https://user@example.test", "https://example.test:8443",
    "https://example.test/#", "https://example.test:bad", "https://[fe80::1%25eth0]",
    "https://example.test/\n", "https://example.test\\@other.test", "https://example.test：80",
])
def test_url_validation_before_broker(url):
    for func in (web_tool.read, web_tool.download):
        meta = func.__tool_meta__
        assert meta.policy.value == "web.read"
        assert meta.needs_approval == (func is web_tool.download)
        model = _infer_args_model(func, meta.name)
        args = {"path": "x"} if func is web_tool.download else {}
        model(url=URL, **args)
        with pytest.raises(ValidationError):
            model(url=url, **args)


@pytest.mark.parametrize("private", [
    "127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1", "::1", "fc00::1",
    "224.0.0.1", "ff02::1", "fec0::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1",
])
async def test_mixed_dns_forbidden(net, private):
    net.dns.return_value.append((2, 1, 6, "", (private, 443)))
    result = await web_tool.read(URL)
    assert result.error_code == "POLICY_DENIED"
    assert result.execution_evidence == ToolExecutionEvidence.NOT_STARTED
    net.connect.assert_not_called()


async def test_tls_pin_and_article(net, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://bad.test")
    monkeypatch.setenv("SSL_CERT_FILE", "nonexistent-test-cert")
    net._buffer.extend([
        b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n\r\n",
        "<head><title>标题</title></head><nav>导航</nav><main>其他<article>甲<script>隐藏</script>"
        "<p>乙</p></article></main><footer>版权</footer>".encode(),
    ])
    result = await web_tool.read(URL)
    assert result.execution_evidence == ToolExecutionEvidence.RETURNED
    data = json.loads(result.output)
    assert data["url"] == URL.split("?")[0] and "不可信" in data["warning"]
    assert data["text"] == "甲 乙" and data["title"] == "标题"
    assert not data["truncated"] and data["length"] == 3
    net.dns.assert_awaited_once()
    assert net.connect.await_args.kwargs["host"] == IP
    tls = net.start_tls.await_args.kwargs
    assert tls["server_hostname"] == "example.test"
    assert tls["ssl_context"].check_hostname and tls["ssl_context"].verify_mode == ssl.CERT_REQUIRED
    sent = b"".join(call.args[0] for call in net.write.await_args_list).lower()
    assert b"host: example.test" in sent and b"get /doc?q=secret " in sent
    assert b"accept-encoding: identity" in sent and b"authorization" not in sent


@pytest.mark.parametrize("response", [
    b"302 Found\r\nLocation: https://127.0.0.1/",
    b"200 OK\r\nContent-Type: image/png",
    b"200 OK\r\nContent-Type: text/plain\r\nContent-Encoding: gzip",
    b"200 OK\r\nContent-Type: text/plain\r\nContent-Length: 9999999",
    b"200 OK\r\nContent-Type: text/html\r\n\r\n<script>only()</script>",
])
async def test_reject_response(net, response):
    net._buffer.append(b"HTTP/1.1 " + response + b"\r\n\r\n")
    result = await web_tool.read(URL)
    assert result.is_error and net._closed
    net.connect.assert_awaited_once()


async def test_plain_truncated(net, monkeypatch):
    monkeypatch.setattr(public_web, "MAX_TEXT", 3)
    net._buffer.append(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nabcdef")
    data = json.loads((await web_tool.read(URL)).output)
    assert data["truncated"] and data["length"] == 6 and data["text"] == "abc"


async def test_dns_timeout(net, monkeypatch):
    monkeypatch.setattr(public_web, "TIMEOUT", 0.01)

    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()
    net.dns.side_effect = stalled
    assert (await web_tool.read(URL)).error_code == "TIMEOUT"
    net.connect.assert_not_called()


async def test_download_limit(net, tmp_path, ctx, monkeypatch):
    monkeypatch.setattr(public_web, "MAX_FILE_SIZE", 3)
    net._buffer.extend([b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n\r\n", b"ab", b"cd", b"ef"])
    result = await web_tool.download(URL, str(tmp_path / "x"), context=ctx)
    assert result.error_code == "RESPONSE_TOO_LARGE" and net._closed and net._buffer == [b"ef"]
    assert not list(tmp_path.iterdir())


async def test_download_exclusive(net, tmp_path, ctx):
    target = tmp_path / "x"
    net._buffer.append(b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n\r\nbytes")
    result = await web_tool.download(URL, str(target), context=ctx)
    assert result.execution_evidence == ToolExecutionEvidence.RETURNED
    assert json.loads(result.output)["sha256"] == hashlib.sha256(b"bytes").hexdigest()
    conflict = await web_tool.download(URL, str(target), context=ctx)
    assert conflict.is_error and conflict.execution_evidence == ToolExecutionEvidence.NOT_STARTED
    net.connect.assert_awaited_once()
    assert target.read_bytes() == b"bytes" and list(tmp_path.iterdir()) == [target]


async def test_denied_before_network(net, tmp_path, ctx):
    for target in (tmp_path.parent / "outside", tmp_path / "jobs/a/executions/b/artifacts/x"):
        result = await web_tool.download(URL, str(target), context=ctx)
        assert result.error_code == "POLICY_DENIED"
    net.dns.assert_not_called()


async def test_concurrent_create(net, tmp_path, ctx, monkeypatch):
    target = tmp_path / "x"
    link = os.link

    def create_first(source, dest):
        target.write_bytes(b"winner")
        link(source, dest)

    monkeypatch.setattr(os, "link", create_first)
    net._buffer.append(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nother")
    conflict = await web_tool.download(URL, str(target), context=ctx)
    assert conflict.is_error and conflict.execution_evidence == ToolExecutionEvidence.RETURNED
    assert "未发布" in conflict.output
    assert target.read_bytes() == b"winner" and list(tmp_path.iterdir()) == [target]


async def test_parent_changed(net, tmp_path, ctx):
    parent = tmp_path / "dir"
    parent.mkdir()

    async def replace_directory(*args, **kwargs):
        parent.rename(tmp_path / "old")
        parent.mkdir()
        return net

    net.start_tls.side_effect = replace_directory
    net._buffer.append(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nother")
    result = await web_tool.download(URL, str(parent / "x"), context=ctx)
    assert result.is_error and result.execution_evidence == ToolExecutionEvidence.RETURNED
    assert not list(parent.iterdir()) and not list((tmp_path / "old").iterdir())


def test_search_and_public_tools_discovered():
    tools = {h.name: h.definition() for h in ToolDiscovery.discover_builtin()}
    assert tools["builtin.web.search"].network_service == "tavily"
    assert tools["builtin.web.read"].policy_profile == "web.read"
    assert tools["builtin.web.download"].needs_approval


async def test_cancel_during_temp_write(tmp_path, ctx, monkeypatch):
    monkeypatch.setattr(public_web, "fetch", AsyncMock(return_value=(b"abc", "text/plain", "utf-8")))
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    fdopen = os.fdopen

    def blocked_open(*args):
        stream = fdopen(*args)
        write = stream.write

        def blocked_write(data):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return write(data)

        stream.write = blocked_write
        return stream

    monkeypatch.setattr(os, "fdopen", blocked_open)
    task = asyncio.create_task(web_tool.download(URL, str(tmp_path / "x"), context=ctx))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(tmp_path.iterdir())


async def test_replaced_temp_not_published_or_deleted(tmp_path, ctx, monkeypatch):
    monkeypatch.setattr(public_web, "fetch", AsyncMock(return_value=(b"abc", "text/plain", "utf-8")))
    lock = ctx.file_access_guard.lock

    def replace_temp(path):
        temporary, = tmp_path.iterdir()
        temporary.rename(tmp_path / "moved")
        temporary.write_bytes(b"unrelated")
        return lock(path)

    monkeypatch.setattr(ctx.file_access_guard, "lock", replace_temp)
    target = tmp_path / "x"
    result = await web_tool.download(URL, str(target), context=ctx)
    assert result.is_error and not target.exists()
    assert sorted(item.read_bytes() for item in tmp_path.iterdir()) == [b"abc", b"unrelated"]


async def test_temp_modified_in_place(tmp_path, ctx, monkeypatch):
    monkeypatch.setattr(public_web, "fetch", AsyncMock(return_value=(b"abc", "text/plain", "utf-8")))
    lock = ctx.file_access_guard.lock

    def change_bytes(path):
        temporary, = tmp_path.iterdir()
        original = temporary.stat()
        temporary.write_bytes(b"xyz")
        assert os.path.samestat(original, temporary.stat())
        return lock(path)

    monkeypatch.setattr(ctx.file_access_guard, "lock", change_bytes)
    result = await web_tool.download(URL, str(tmp_path / "x"), context=ctx)
    assert result.is_error and result.execution_evidence == ToolExecutionEvidence.RETURNED
    assert "内容变化" in result.output and not list(tmp_path.iterdir())


async def test_target_appears_during_fetch(tmp_path, ctx, monkeypatch):
    target = tmp_path / "x"

    async def fetch(url, *, download):
        target.write_bytes(b"other")
        return b"abc", "text/plain", "utf-8"

    monkeypatch.setattr(public_web, "fetch", fetch)
    result = await web_tool.download(URL, str(target), context=ctx)
    assert result.is_error and result.execution_evidence == ToolExecutionEvidence.RETURNED
    assert "未发布" in result.output and target.read_bytes() == b"other"


@pytest.mark.parametrize("stage", ["link", "cleanup"])
async def test_uncertain_publication(tmp_path, ctx, monkeypatch, stage):
    monkeypatch.setattr(public_web, "fetch", AsyncMock(return_value=(b"abc", "text/plain", "utf-8")))
    target = tmp_path / "x"
    link = os.link

    def fail_after_link(source, dest):
        link(source, dest)
        raise OSError("发布结果未知")

    def fail_cleanup(path):
        raise OSError("清理失败")

    if stage == "link":
        monkeypatch.setattr(os, "link", fail_after_link)
    else:
        monkeypatch.setattr(type(target), "unlink", fail_cleanup)
    result = await web_tool.download(URL, str(target), context=ctx)
    assert result.is_error and result.execution_evidence == ToolExecutionEvidence.UNKNOWN
    assert target.read_bytes() == b"abc" and "未发布" not in result.output


@pytest.mark.skipif(os.name != "nt", reason="仅验证 Windows 字节范围锁")
async def test_publish_holds_write_lock(tmp_path, ctx, monkeypatch):
    monkeypatch.setattr(public_web, "fetch", AsyncMock(return_value=(b"abc", "text/plain", "utf-8")))
    link = os.link

    def attempt_write(source, dest):
        with source.open("r+b", buffering=0) as writer:
            with pytest.raises(OSError):
                writer.write(b"xyz")
        link(source, dest)

    monkeypatch.setattr(os, "link", attempt_write)
    target = tmp_path / "x"
    result = await web_tool.download(URL, str(target), context=ctx)
    assert not result.is_error and target.read_bytes() == b"abc"


async def test_cleanup_leaves_replacement(tmp_path, ctx, monkeypatch):
    monkeypatch.setattr(public_web, "fetch", AsyncMock(return_value=(b"abc", "text/plain", "utf-8")))
    target = tmp_path / "x"
    lstat = type(target).lstat
    link = os.link
    published = False

    def publish(source, dest):
        nonlocal published
        link(source, dest)
        published = True

    def replace_before_cleanup(path):
        nonlocal published
        if published and path.parent == tmp_path and path != target:
            published = False
            path.unlink()
            path.write_bytes(b"unrelated")
        return lstat(path)

    monkeypatch.setattr(os, "link", publish)
    monkeypatch.setattr(type(target), "lstat", replace_before_cleanup)
    result = await web_tool.download(URL, str(target), context=ctx)
    assert not result.is_error and target.read_bytes() == b"abc"
    assert sorted(item.read_bytes() for item in tmp_path.iterdir()) == [b"abc", b"unrelated"]
