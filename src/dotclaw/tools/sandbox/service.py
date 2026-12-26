"""一个运行持有一个临时授权和容器。持久记录只可用于清理，不能恢复授权。"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from ...common.resource_errors import ResourceCleanupError
from ...config.settings import SandboxSettings
from ..file_access_guard import FileAccessGuard
from ..function_handler import _await_io_completion
from ..process_supervisor import OutputLimitExceeded, _finish_owned_task
from .docker_backend import DockerBackend, DockerError
from .files import OUTPUT_LIMIT, publish, read_regular

ENVIRONMENT_LIFETIME = 1800
logger = logging.getLogger(__name__)


def _claim(directory: Path) -> BinaryIO | None:
    """以操作系统文件锁区分活跃宿主和异常退出。进程退出自动释放。"""
    lease = (directory / "lease").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            lease.seek(0)
            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        lease.close()
        if error.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    return lease


@dataclass(frozen=True)
class Permit:
    """只绑定当前运行、输入字节版本、镜像和已经批准的结果范围。"""

    run_id: str
    sandbox_id: str
    environment: str
    image_id: str
    inputs: tuple[tuple[str, str], ...]
    outputs: tuple[str, ...]
    return_output: bool
    workspace: Path
    destination: Path
    job_version: int | None
    automatic: bool = False

    @property
    def key(self) -> str:
        """将镜像、文件版本写入审批依据，宿主根目录只参与摘要计算。"""
        payload = json.dumps([
            1, self.run_id, self.sandbox_id, self.environment, self.image_id, self.inputs, self.outputs,
            self.return_output, str(self.workspace), str(self.destination), self.job_version,
        ], separators=(",", ":"))
        return json.dumps(["sandbox.import", self.sandbox_id, hashlib.sha256(payload.encode()).hexdigest(),
                           self.image_id, self.inputs],
                          separators=(",", ":"))


@dataclass
class _Task:
    """本次创建意图、已取得的容器身份及任务的绝对时限。"""

    permit: Permit
    directory: Path
    deadline: float
    container_id: str | None = None
    lease: BinaryIO | None = None
    expiry: asyncio.TimerHandle | None = None
    cleanup: asyncio.Task[None] | None = None


class SandboxService:
    """运行时独占的沙箱管理器。工具调用由运行时串行驱动。"""

    def __init__(self, root: Path, settings: SandboxSettings, guard: FileAccessGuard):
        self.root = root.absolute()
        self.settings = settings
        self.guard = guard
        self.backend = DockerBackend(self.root / "client")
        self._tasks: dict[str, _Task] = {}
        self.recovered: set[tuple[str, str]] = set()

    async def open(self, permit: Permit, snapshots: dict[str, bytes]) -> None:
        """先关闭旧授权，再落盘本次归属。创建期间收到取消也要先取得容器身份。"""
        await self.release(permit.run_id)
        directory = self.root / ("dotclaw-sbx-" + uuid4().hex)
        if directory.resolve() != directory:
            raise PermissionError("沙箱私有目录被重定向")
        inputs = directory / "input"
        directory.mkdir(mode=0o700, parents=True)
        task = _Task(permit, directory, time.monotonic() + ENVIRONMENT_LIFETIME)
        self._tasks[permit.run_id] = task

        def prepare() -> None:
            task.lease = _claim(directory)
            if task.lease is None:
                raise PermissionError("无法取得本次沙箱的所有权")
            pending = directory / "owner.tmp"
            pending.write_text(json.dumps([permit.run_id, permit.sandbox_id]), encoding="utf-8")
            pending.replace(directory / "owner")
            inputs.mkdir(mode=0o700)
            for name, data in snapshots.items():
                target = inputs / name
                with target.open("xb") as stream:
                    stream.write(data)
                if os.name != "nt":
                    target.chmod(0o444)
            if os.name != "nt":
                inputs.chmod(0o755)

        async def start() -> None:
            task.container_id = await self.backend.create(directory.name, permit.image_id, inputs)
            (directory / "container").write_text(task.container_id, encoding="ascii")

        try:
            await _await_io_completion(asyncio.to_thread(prepare))
            await _finish_owned_task(asyncio.create_task(start()))
            task.expiry = asyncio.get_running_loop().call_later(task.deadline - time.monotonic(), self._expire, task)
        except BaseException:
            # 任何退出路径都要交还已登记的资源，保留原异常或更严重的清理失败。
            await self.release(permit.run_id)
            raise

    def active(self, run_id: str) -> Permit | None:
        task = self._tasks.get(run_id)
        return task.permit if task and task.container_id and task.cleanup is None else None

    def _current(self, run_id: str) -> _Task:
        """后台策略复核中途可能到期，使用容器前再检查一次。"""
        if self.active(run_id) is None:
            raise PermissionError("沙箱已结束，请重新申请")
        return self._tasks[run_id]

    async def execute(self, run_id: str, language: str, code: str) -> dict[str, int | str]:
        """每次执行独立进程，程序失败保留工作目录，受控中断则销毁整个环境。"""
        task = self._current(run_id)
        script = task.directory / "program"
        try:
            timeout = min(60.0, task.deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError
            script.write_bytes(code.replace("\r\n", "\n").encode())
            result = await self.backend.execute(task.container_id, language, script, timeout)
        except (asyncio.CancelledError, TimeoutError, DockerError, OutputLimitExceeded, ResourceCleanupError):
            await self.release(run_id)
            raise
        finally:
            script.unlink(missing_ok=True)
        output: dict[str, int | str] = {"exit_code": result.returncode}
        if task.permit.return_output:
            output["stdout"] = result.stdout.decode(errors="replace")
            output["stderr"] = result.stderr.decode(errors="replace")
        return output

    async def export(self, run_id: str, name: str) -> bytes:
        """只取回白名单中的单个平面文件，不从容器解包目录或归档。"""
        task = self._current(run_id)
        if name not in task.permit.outputs:
            raise PermissionError("该产物未获授权")
        try:
            data = await self.backend.read_output(task.container_id, name, OUTPUT_LIMIT)
            if self.active(run_id) is not task.permit:
                raise PermissionError("沙箱已结束，无法发布结果")
            await _await_io_completion(asyncio.to_thread(publish, task.permit.destination / name, data, self.guard))
            return data
        except (asyncio.CancelledError, TimeoutError, OutputLimitExceeded, ResourceCleanupError):
            await self.release(run_id)
            raise

    async def _remove(self, directory: Path, container_id: str | None, lease: BinaryIO | None) -> None:
        if directory.parent != self.root or directory.resolve() != directory or not re.fullmatch(
            r"dotclaw-sbx-[0-9a-f]{32}", directory.name
        ):
            raise ResourceCleanupError("container", "sandbox_cleanup_unverified", "沙箱清理归属异常")
        try:
            if container_id or (directory / "owner").exists():
                await self.backend.remove(directory.name, container_id)
            if lease is not None:
                lease.close()
            await asyncio.to_thread(shutil.rmtree, directory)
        except (OSError, ResourceCleanupError) as error:
            raise ResourceCleanupError("container", "sandbox_cleanup_unverified", "沙箱清理未确认") from error

    def _begin_cleanup(self, task: _Task) -> asyncio.Task[None]:
        async def finish() -> None:
            await self._remove(task.directory, task.container_id, task.lease)
            del self._tasks[task.permit.run_id]

        # 取消收尾、宿主关闭可能同时到达。回收开始即撤权，失败保留任务供重试。
        if task.expiry is not None:
            task.expiry.cancel()
        if task.cleanup is None or task.cleanup.done():
            task.cleanup = asyncio.create_task(finish())
        return task.cleanup

    def _expire(self, task: _Task) -> None:
        """等待模型或审批期间也有总时限，失败留给终态收尾重试。"""
        def report(cleanup: asyncio.Task[None]) -> None:
            if not cleanup.cancelled() and cleanup.exception() is not None:
                logger.error("沙箱到期清理未确认，已撤销执行权限并保留清理记录")

        self._begin_cleanup(task).add_done_callback(report)

    async def release(self, run_id: str) -> None:
        """只有容器和快照都清理成功才允许忘记本任务。"""
        task = self._tasks.get(run_id)
        if task is not None:
            await _finish_owned_task(self._begin_cleanup(task))

    async def recover(self) -> None:
        """启动时按随机名称和标签核对遗留容器，绝不恢复旧的执行许可。"""
        failures = []
        for directory in self.root.glob("dotclaw-sbx-*"):
            if not re.fullmatch(r"dotclaw-sbx-[0-9a-f]{32}", directory.name):
                continue
            try:
                if directory.resolve() != directory or not directory.is_dir():
                    raise ResourceCleanupError("container", "sandbox_cleanup_unverified", "沙箱记录目录异常")
                identity = directory / "container"
                if not (directory / "owner").is_file():
                    continue
                lease = _claim(directory)
                if lease is None:
                    continue
                with lease:
                    owner = json.loads(read_regular(directory / "owner", 4096))
                    if (not isinstance(owner, list) or len(owner) != 2 or not all(isinstance(item, str) for item in owner)
                            or not owner[0] or not re.fullmatch("[0-9a-f]{32}", owner[1])):
                        raise ValueError("沙箱归属记录无效")
                    # 创建后还未写完标识就断电时，改用随机名称和标签重新核对归属。
                    raw = read_regular(identity, 64) if identity.exists() else b""
                    container_id = raw.decode("ascii") if re.fullmatch(rb"[0-9a-f]{64}", raw) else None
                    await self._remove(directory, container_id, lease)
                    self.recovered.add((owner[0], owner[1]))
            except (ResourceCleanupError, OSError, ValueError) as error:
                failures.append(error)
        if failures:
            raise ExceptionGroup("遗留沙箱未完整清理", failures)

    async def shutdown(self) -> None:
        failures = []
        for run_id in tuple(self._tasks):
            try:
                await self.release(run_id)
            except ResourceCleanupError as error:
                failures.append(error)
        if failures:
            raise ExceptionGroup("仍有未清理的沙箱", failures)
