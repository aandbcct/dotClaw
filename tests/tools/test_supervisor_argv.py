"""直启可信程序的参数、管道限额与进程树回归。"""

import asyncio
import json
import os
import sys

import pytest

from dotclaw.common.resource_errors import ResourceCleanupError
from dotclaw.tools import process_supervisor as module
from dotclaw.tools.process_supervisor import OutputLimitExceeded, ProcessResult, ProcessSupervisor
from tests.tools.test_process_supervisor import TREE, _assert_stopped, _ready


async def test_literal_argv_private_stdin_environment_and_exit_code(tmp_path, monkeypatch):
    source = tmp_path / "private input"
    source.write_bytes(b"\x00\xff\r\n")
    monkeypatch.setenv("UNWANTED_PARENT_VAR", "secret")
    env = {"EXPLICIT_VAR": "ok"}
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    args = ("", 'a "quoted" value\\', "%EXPLICIT_VAR%", "& | < > ; $(echo bad)", "中文")
    code = """import json, os, sys
assert 'UNWANTED_PARENT_VAR' not in os.environ
sys.stdout.buffer.write(sys.stdin.buffer.read())
sys.stderr.buffer.write(json.dumps([os.environ['EXPLICIT_VAR'], *sys.argv[1:]]).encode())
sys.exit(17)
"""
    result = await ProcessSupervisor().run_argv((sys.executable, "-c", code, *args), 5, stdin=source, env=env)
    assert result == ProcessResult(17, source.read_bytes(), json.dumps(["ok", *args]).encode())


async def test_both_pipes_larger_than_capacity_at_exact_limit():
    code = """import sys
assert sys.stdin.buffer.read() == b''
sys.stderr.buffer.write(b'e' * 200000)
sys.stderr.buffer.flush()
sys.stdout.buffer.write(b'o' * 200000)
"""
    result = await ProcessSupervisor().run_argv((sys.executable, "-c", code), 10, max_output_bytes=400000)
    assert result == ProcessResult(0, b"o" * 200000, b"e" * 200000)


@pytest.mark.parametrize("limit", [0, 9])
async def test_combined_overflow_terminates_before_eof(limit):
    code = "import os,time;os.write(1,b'12345');os.write(2,b'67890');time.sleep(30)"
    with pytest.raises(OutputLimitExceeded):
        await ProcessSupervisor().run_argv((sys.executable, "-c", code), 5, max_output_bytes=limit)


@pytest.mark.parametrize("cause", ["cancel", "timeout", "overflow"])
async def test_reclaims_descendants_holding_both_pipes(tmp_path, cause):
    script = tmp_path / "tree.py"
    script.write_text(TREE.replace("while True:", """while True:
 if (root/'overflow').exists(): os.write(2,b'x'*65536)"""), encoding="utf-8")
    task = asyncio.create_task(ProcessSupervisor().run_argv(
        (sys.executable, str(script), "2", str(tmp_path)), 2 if cause == "timeout" else 10,
        max_output_bytes=100,
    ))
    pids = await _ready(tmp_path, 3)
    if cause == "cancel":
        task.cancel()
    elif cause == "overflow":
        (tmp_path / "overflow").touch()
    with pytest.raises({"cancel": asyncio.CancelledError, "timeout": TimeoutError, "overflow": OutputLimitExceeded}[cause]):
        await task
    await _assert_stopped(pids, tmp_path)


async def test_cleanup_error_takes_priority_over_output_limit(monkeypatch):
    supervisor = ProcessSupervisor()
    original = supervisor._terminate_owned

    async def fail(owned):
        await original(owned)
        raise ResourceCleanupError("process_tree", "cleanup_verification_failed", "清理校验失败")

    monkeypatch.setattr(supervisor, "_terminate_owned", fail)
    with pytest.raises(ResourceCleanupError, match="清理校验失败"):
        await supervisor.run_argv((sys.executable, "-c", "print(1)"), 5, max_output_bytes=0)


async def test_cancel_twice_during_argv_creation_reclaims_tree_once(tmp_path, monkeypatch):
    script = tmp_path / "tree.py"
    script.write_text(TREE, encoding="utf-8")
    supervisor = ProcessSupervisor()
    terminate = supervisor._terminate_owned
    cleaned = []
    release = asyncio.Event()
    name = "to_thread" if os.name == "nt" else "create_subprocess_exec"
    original = getattr(asyncio, name)

    async def delayed(*args, **kwargs):
        result = await original(*args, **kwargs)
        if os.name != "nt" or args[0] is module._spawn_windows:
            await release.wait()
        return result

    async def record(owned):
        cleaned.append(owned.pid)
        await terminate(owned)

    monkeypatch.setattr(asyncio, name, delayed)
    monkeypatch.setattr(supervisor, "_terminate_owned", record)
    task = asyncio.create_task(supervisor.run_argv((sys.executable, str(script), "2", str(tmp_path)), 10))
    try:
        pids = await _ready(tmp_path, 3)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(cleaned) == 1
    await _assert_stopped(pids, tmp_path)


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows 挂起创建")
async def test_windows_argv_job_assignment_precedes_resume(tmp_path, monkeypatch):
    marker = tmp_path / "unexpected"
    monkeypatch.setattr(module._kernel, "AssignProcessToJobObject", lambda *args: False)
    with pytest.raises(OSError):
        await ProcessSupervisor().run_argv((sys.executable, "-c", f"open({str(marker)!r}, 'w')"), 5)
    assert not marker.exists()


@pytest.mark.skipif(os.name == "nt", reason="仅 POSIX 新会话")
async def test_posix_exec_owns_session_without_shell(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("直启不允许调用 shell")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden)
    code = "import os;assert os.getpid()==os.getsid(0)==os.getpgrp()"
    assert await ProcessSupervisor().run_argv((sys.executable, "-c", code), 5) == ProcessResult(0, b"", b"")
