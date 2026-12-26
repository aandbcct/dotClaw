"""显式启用的本地 Docker 验收，只使用已安装镜像和当前测试的合成文件。"""

import json
import os
import time
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from dotclaw.config.settings import SandboxSettings
from dotclaw.tools.file_access_guard import FileAccessGuard
from dotclaw.tools.process_supervisor import OutputLimitExceeded
from dotclaw.tools.sandbox.docker_backend import DockerBackend, DockerError
from dotclaw.tools.sandbox.service import Permit, SandboxService

pytestmark = pytest.mark.skipif(
    not os.getenv("DOTCLAW_TEST_SANDBOX_IMAGE"), reason="未指定本地沙箱验收镜像"
)


async def test_container_reuse_isolation_and_release(tmp_path: Path):
    backend = DockerBackend(tmp_path / "client")
    image = await backend.image_id(os.environ["DOTCLAW_TEST_SANDBOX_IMAGE"])
    inputs = tmp_path / "input"
    inputs.mkdir()
    (inputs / "数据.csv").write_bytes(b"n,k\n2,3\n5,8\n")
    (tmp_path / "outside.txt").write_text("outside", encoding="utf-8")
    script = tmp_path / "program"
    name = "dotclaw-sbx-" + uuid4().hex
    container = None
    try:
        container = await backend.create(name, image, inputs)
        script.write_text("""
import csv, json, os
from pathlib import Path
p = Path('/input/数据.csv')
assert set(os.listdir('/input')) == {p.name}
assert not Path('/var/run/docker.sock').exists()
assert not Path('/input/../outside.txt').exists()
for file in (p, Path('/input/extra'), Path('/host-write')):
    try:
        file.write_text('bad')
    except OSError:
        pass
    else:
        raise AssertionError(file)
assert os.getuid() == 65534
assert os.listdir('/sys/class/net') == ['lo']
status = Path('/proc/self/status').read_text()
assert 'NoNewPrivs:\\t1' in status and 'CapEff:\\t0000000000000000' in status
cgroup = Path('/sys/fs/cgroup')
if (cgroup/'cgroup.controllers').is_file():
    assert int((cgroup/'memory.max').read_text()) == 512 * 1024**2
    assert int((cgroup/'pids.max').read_text()) == 64
    quota, period = (cgroup/'cpu.max').read_text().split()
    assert int(quota) == int(period)
Path('intermediate').write_text(str(sum(int(x['n']) for x in csv.DictReader(p.open()))))
print(json.dumps({'uid':os.getuid(), 'net':os.listdir('/sys/class/net')}))
""", encoding="utf-8")
        result = await backend.execute(container, "python", script, 12)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"uid": 65534, "net": ["lo"]}
        script.write_bytes(b"cat intermediate > /output/result.txt\nln -s /etc/passwd /output/link\nmkfifo /output/fifo\n")
        result = await backend.execute(container, "sh", script, 12)
        assert result.returncode == 0, result.stderr
        assert await backend.read_output(container, "result.txt", 16) == b"7"
        for invalid in ("link", "fifo", "missing", "../outside.txt"):
            with pytest.raises(DockerError):
                await backend.read_output(container, invalid, 1024)
        script.write_bytes(b"print('x' * 100000)\n")
        with pytest.raises(OutputLimitExceeded):
            await backend.execute(container, "python", script, 10)
        script.write_bytes(b"import time; time.sleep(20)\n")
        with pytest.raises(TimeoutError):
            await backend.execute(container, "python", script, 1)
    finally:
        await backend.remove(name, container)
    await backend.remove(name, container)
    assert (inputs / "数据.csv").read_bytes() == b"n,k\n2,3\n5,8\n"


async def test_lost_host_recovery_two_tasks_and_interrupt_cleanup(tmp_path):
    root = tmp_path / "state"
    service = SandboxService(root, SandboxSettings(), FileAccessGuard())
    image = await service.backend.image_id(os.environ["DOTCLAW_TEST_SANDBOX_IMAGE"])
    first = Permit("first", uuid4().hex, "python", image, (), (), True, tmp_path, tmp_path, None)
    second = replace(first, run_id="second", sandbox_id=uuid4().hex)
    try:
        await service.open(first, {})
        assert (await service.execute("first", "sh", "echo 3 > intermediate"))["exit_code"] == 0
        await service.open(second, {})
        assert (await service.execute("second", "sh", "test ! -e intermediate"))["exit_code"] == 0
        second_id = service._tasks["second"].container_id
        with pytest.raises(OutputLimitExceeded):
            await service.execute("second", "python", "print('x'*100000)")
        assert service.active("second") is None
        status = await service.backend._run("container", "inspect", "--format={{.Id}}", second_id)
        assert service.backend._missing(status, second_id)
        assert (await service.execute("first", "sh", "cat intermediate"))["stdout"].strip() == "3"
        await service.open(second, {})
        service._tasks["second"].deadline = time.monotonic() + 1
        with pytest.raises(TimeoutError):
            await service.execute("second", "python", "import time; time.sleep(30)")
        assert not service.active("second")
        # 模拟创建返回后宿主异常退出，持久化的容器标识只写了一半。
        lost = service._tasks["first"]
        (lost.directory / "container").write_bytes(b"123")
        restarted = SandboxService(root, SandboxSettings(), FileAccessGuard())
        await restarted.recover()
        assert (await service.execute("first", "sh", "cat intermediate"))["stdout"].strip() == "3"
        lost.expiry.cancel()
        lost.lease.close()
        await restarted.recover()
        service._tasks.pop("first")
        assert not restarted.active("first")
        assert not list(root.glob("dotclaw-sbx-*"))
        status = await restarted.backend._run("container", "inspect", "--format={{.Id}}", lost.container_id)
        assert restarted.backend._missing(status, lost.container_id)
    finally:
        await service.shutdown()
