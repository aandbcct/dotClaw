"""Docker 控制层只使用直启替身，不连接本机引擎。"""

import asyncio
import io
import stat
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from dotclaw.common.resource_errors import ResourceCleanupError
from dotclaw.tools.process_supervisor import OutputLimitExceeded, ProcessResult, ProcessSupervisor
from dotclaw.tools.sandbox import docker_backend as docker

NAME = "dotclaw-sbx-" + "a" * 32
CID = "b" * 64
IMAGE = "sha256:" + "c" * 64
ID_RESULT = ProcessResult(0, f"{CID}\n".encode(), b"")
OWNED = ProcessResult(0, f"{CID} /{NAME} {NAME}\n".encode(), b"")
ERROR = ProcessResult(1, b"", b"private daemon diagnostic")


@pytest.fixture
def run(monkeypatch):
    for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_AUTH_CONFIG", "HTTP_PROXY", "TOKEN"):
        monkeypatch.setenv(key, "private")
    mock = AsyncMock()
    monkeypatch.setattr(ProcessSupervisor, "run_argv", mock)
    return mock


@pytest.fixture
def backend(tmp_path, run):
    return docker.DockerBackend(tmp_path)


@pytest.mark.parametrize("resource", ["TemporaryDirectory", "NamedTemporaryFile"])
async def test_temporary_cleanup_does_not_replace_process_failure(backend, run, monkeypatch, resource):
    original = getattr(docker.tempfile, resource)

    @contextmanager
    def occupied(*args, **kwargs):
        try:
            with original(*args, **kwargs) as temporary:
                yield temporary
        finally:
            raise PermissionError("模拟客户端仍占用临时文件")

    monkeypatch.setattr(docker.tempfile, resource, occupied)
    run.side_effect = ResourceCleanupError("process_tree", "process_termination_failed", "客户端未退出")
    with pytest.raises(ResourceCleanupError) as raised:
        await backend.read_output(CID, "result.txt", 100)
    assert raised.value.resource_kind == "process_tree"
    assert raised.value.diagnostic_code == "process_termination_failed"


async def test_local_image_and_empty_config(backend, run, tmp_path):
    async def inspect(argv, timeout, *, stdin, max_output_bytes, env):
        assert argv[:3] == (docker._CLI, f"--host={docker._HOST}", "--config")
        config = Path(argv[3])
        assert config.parent == tmp_path and not list(config.iterdir())
        assert argv[4:6] == ("image", "inspect") and ".Config.Volumes" in argv[6]
        assert argv[-2:] == ("--", "python:3.13-slim")
        assert set(env) <= {"SystemRoot"} and stdin is None
        return ProcessResult(0, f"{IMAGE} linux 0\r\n".encode(), b"")

    run.side_effect = inspect
    assert await backend.image_id("python:3.13-slim") == IMAGE
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("line", [f"{IMAGE} windows 0", f"{IMAGE} linux 1", "sha256:abc linux 0", ""])
async def test_reject_image(backend, run, line):
    run.return_value = ProcessResult(0, f"{line}\n".encode(), b"")
    with pytest.raises(docker.DockerError):
        await backend.image_id("local")
    assert run.await_count == 1


async def test_create_then_start(backend, run, tmp_path):
    inputs = tmp_path / "private snapshot"
    inputs.mkdir()
    (inputs / "a").write_bytes(b"a")
    run.side_effect = [ID_RESULT, ID_RESULT]
    assert await backend.create(NAME, IMAGE, inputs) == CID
    create, start = [call.args[0][4:] for call in run.await_args_list]
    assert create[0] == "create" and start == ("start", CID)
    assert {
        f"--name={NAME}", f"--label=dotclaw.sandbox={NAME}", "--network=none", "--pull=never",
        "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=65534:65534",
        "--cpus=1", "--memory=512m", "--memory-swap=512m", "--pids-limit=64", "--workdir=/work",
        "--entrypoint=python", IMAGE, "--no-healthcheck", "--init", "--rm", "--log-driver=none",
    } <= set(create)
    assert "sleep(1800)" in create[-1]
    assert [a for a in create if a.startswith(("--mount", "--volume", "-v"))] == [
        f"--mount=type=bind,source={inputs},target=/input,readonly",
    ]
    assert {a.split(":")[0] for a in create if a.startswith("--tmpfs=") and "size=" in a} == {
        "--tmpfs=/tmp", "--tmpfs=/work", "--tmpfs=/output",
    }


@pytest.mark.parametrize("kind", ["nested", "hardlink", "comma"])
async def test_reject_bad_snapshot(backend, run, tmp_path, kind):
    inputs = tmp_path / ("input,ro" if kind == "comma" else "input")
    inputs.mkdir()
    if kind == "nested":
        (inputs / "directory").mkdir()
    elif kind == "hardlink":
        (tmp_path / "file").touch()
        (inputs / "link").hardlink_to(tmp_path / "file")
    with pytest.raises(docker.DockerError):
        await backend.create(NAME, IMAGE, inputs)
    run.assert_not_awaited()


@pytest.mark.parametrize("results", [[ERROR], [ProcessResult(0, b"abc\n", b"")], [ID_RESULT, ERROR]])
async def test_creation_error_is_redacted_and_left_for_owner(backend, run, tmp_path, results):
    run.side_effect = results
    with pytest.raises(docker.DockerError) as exc:
        await backend.create(NAME, IMAGE, tmp_path)
    assert "private" not in str(exc.value) and run.await_count == len(results)


@pytest.mark.parametrize("language", ["python", "sh"])
async def test_script_only_via_stdin(backend, run, tmp_path, language):
    script = tmp_path / "script"
    script.write_bytes(b"secret-code")
    result = ProcessResult(3, b"stdout", b"stderr")
    run.side_effect = [result, ProcessResult(0, b"true\n", b"")]
    assert await backend.execute(CID, language, script, 3.5) == result
    called = run.await_args_list[0]
    argv, timeout = called.args
    assert argv[4:9] == ("exec", "-i", "--workdir=/work", CID, language)
    assert timeout == 3.5 and called.kwargs["stdin"] == script
    assert called.kwargs["max_output_bytes"] == 65536
    assert str(script) not in argv and "secret-code" not in str(argv) and "-c" not in argv


async def test_engine_failure_does_not_leak_diagnostic(backend, run, tmp_path):
    run.return_value = ERROR
    with pytest.raises(docker.DockerError) as failure:
        await backend.execute(CID, "python", tmp_path / "script", 3.5)
    assert "private" not in str(failure.value)


@pytest.mark.parametrize("exc", [TimeoutError(), OutputLimitExceeded(), asyncio.CancelledError()])
async def test_execution_interrupts_are_preserved(backend, run, tmp_path, exc):
    run.side_effect = exc
    with pytest.raises(type(exc)):
        await backend.execute(CID, "sh", tmp_path / "script", 2)
    assert run.await_count == 1


async def test_invalid_language_and_identity(backend, run, tmp_path):
    for target, language in [(CID, "bash"), (NAME, "python")]:
        with pytest.raises(docker.DockerError):
            await backend.execute(target, language, tmp_path, 1)
    run.assert_not_awaited()


@pytest.mark.parametrize("name", ["", ".", "..", "../a", "/input/file", "a/b", "a\\b", "x\0"])
async def test_flat_output_only(backend, run, name):
    with pytest.raises(docker.DockerError):
        await backend.read_output(CID, name, 1024)
    run.assert_not_awaited()


async def test_bounded_binary_reader(backend, run, tmp_path):
    async def extract(argv, timeout, *, stdin, max_output_bytes, env):
        assert argv[4:] == ("exec", "-i", "--workdir=/", CID, "python", "-I", "-B", "-S", "-", "数据", "3")
        assert max_output_bytes == 3
        source = stdin.read_bytes()
        compile(source, "<reader>", "exec")
        for check in (b"O_NOFOLLOW", b"O_NONBLOCK", b"fstat", b"S_ISREG", b"st_nlink", b"read(limit + 1)"):
            assert check in source
        return ProcessResult(0, b"\0\xff\n", b"")

    run.side_effect = extract
    assert await backend.read_output(CID, "数据", 3) == b"\0\xff\n"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("known", [CID, None])
async def test_remove_only_verified_id(backend, run, known):
    run.side_effect = [OWNED, ID_RESULT]
    await backend.remove(NAME, known)
    inspect, remove = [call.args[0][4:] for call in run.await_args_list]
    assert inspect[:2] == ("container", "inspect") and inspect[-1] == (known or NAME)
    assert "dotclaw.sandbox" in inspect[2]
    assert remove == ("rm", "-f", CID)


@pytest.mark.parametrize("before", [True, False])
async def test_exact_missing_is_idempotent(backend, run, before):
    missing = ProcessResult(1, b"", f"Error response from daemon: No such container: {CID}\n".encode())
    run.side_effect = [missing] if before else [OWNED, missing]
    await backend.remove(NAME, CID)


@pytest.mark.parametrize("result", [
    ERROR, OSError("private"), TimeoutError(), OutputLimitExceeded(),
    ProcessResult(1, b"", f"Error: No such container: {NAME}\n".encode()),
    ProcessResult(0, f"{CID} /{NAME} other\n".encode(), b""),
    ProcessResult(0, f"{CID} /other {NAME}\n".encode(), b""),
    ProcessResult(0, f"{'d' * 64} /{NAME} {NAME}\n".encode(), b""),
])
async def test_remove_requires_verified_ownership(backend, run, result):
    run.side_effect = [result]
    with pytest.raises(ResourceCleanupError) as exc:
        await backend.remove(NAME, CID)
    assert "private" not in str(exc.value)
    assert run.await_count == 1


async def test_remove_requires_confirmation(backend, run):
    run.side_effect = [OWNED, ERROR]
    with pytest.raises(ResourceCleanupError):
        await backend.remove(NAME, CID)


@pytest.mark.parametrize(("mode", "links", "size", "data", "success"), [
    (stat.S_IFREG, 1, 3, b"abc", True),
    (stat.S_IFREG, 1, 0, b"", True),
    (stat.S_IFREG, 2, 3, b"abc", False),
    (stat.S_IFIFO, 1, 0, b"", False),
    (stat.S_IFREG, 1, 4, b"abcd", False),
    (stat.S_IFREG, 1, 3, b"abcd", False),
])
def test_reader_checks_open_descriptor(monkeypatch, mode, links, size, data, success):
    stream = io.BytesIO(data)
    info = SimpleNamespace(st_mode=mode, st_nlink=links, st_size=size)
    fake_os = SimpleNamespace(
        O_RDONLY=0, O_NOFOLLOW=1, O_NONBLOCK=2, open=Mock(return_value=7),
        fdopen=Mock(return_value=stream), fstat=Mock(return_value=info),
    )
    output = io.BytesIO()
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "os", fake_os)
        patch.setattr(sys, "argv", ["-", "result", "3"])
        patch.setattr(sys, "stdout", SimpleNamespace(buffer=output))
        if success:
            exec(docker._READER, {})
        else:
            with pytest.raises(SystemExit):
                exec(docker._READER, {})
    fake_os.open.assert_called_once_with("/output/result", 3)
    fake_os.fstat.assert_called_once_with(7)
    assert output.getvalue() == (data if success else b"")


@pytest.mark.parametrize("result", [ERROR, ProcessResult(0, b"1234", b"")])
async def test_output_rejected_and_reader_removed(backend, run, tmp_path, result):
    run.return_value = result
    with pytest.raises(docker.DockerError):
        await backend.read_output(CID, "a", 3)
    assert not list(tmp_path.iterdir())
