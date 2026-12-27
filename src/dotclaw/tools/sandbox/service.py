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
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO
from uuid import uuid4

from ...common.resource_errors import ResourceCleanupError
from ...config.settings import SandboxSettings
from ..file_access_guard import FileAccessGuard
from ..function_handler import _await_io_completion
from ..process_supervisor import OutputLimitExceeded, _finish_owned_task
from .docker_backend import DockerBackend, DockerError
from .files import OUTPUT_LIMIT, publish, read_regular

if TYPE_CHECKING:
    from ...runtime.application.ports import RunRepository

ENVIRONMENT_LIFETIME = 1800
_PROCESS_UNVERIFIED = "sandbox_process_cleanup_unverified"
logger = logging.getLogger(__name__)


class SandboxNotStarted(Exception):
    """未替换环境、未发起本次操作，已完成必要的本地收尾。"""

    def __init__(self, reason: OSError | ValueError):
        super().__init__(str(reason))
        self.reason = reason


def _claim(path: Path, *, temporary: bool = False) -> BinaryIO | None:
    """以操作系统文件锁区分活跃宿主和异常退出。进程退出自动释放。"""
    flags = os.O_CREAT | os.O_RDWR
    if temporary and os.name == "nt":
        flags |= os.O_TEMPORARY
    lease = os.fdopen(os.open(path, flags, 0o600), "r+b")
    try:
        if os.name == "nt":
            import msvcrt
            lease.seek(0)
            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # 前一持有者可能已在本次打开文件后、取得锁前删除了旧路径。
            if temporary and not os.path.samestat(os.fstat(lease.fileno()), path.stat()):
                lease.close()
                return None
    except OSError as error:
        lease.close()
        if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return None
        raise
    return lease


def _owner(directory: Path) -> tuple[str, str]:
    """运行和沙箱的身份由创建容器前原子写入的归属记录确定。"""
    owner = json.loads(read_regular(directory / "owner", 4096))
    if (not isinstance(owner, list) or len(owner) != 2 or not all(isinstance(item, str) for item in owner)
            or not owner[0] or not re.fullmatch("[0-9a-f]{32}", owner[1])):
        raise ValueError("沙箱归属记录无效")
    return owner[0], owner[1]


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
    remove_pending: bool = False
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
        self.run_repository: RunRepository | None = None
        self._tasks: dict[str, _Task] = {}
        self.recovered: set[tuple[str, str]] = set()

    @contextmanager
    def _admission(self, run_id: str, *, removing: bool = False) -> Iterator[None]:
        """按运行互斥。到期移除可与执行并行，人工确认必须同时排除两种在途客户端。"""
        prefix = "removal-lock-" if removing else "admission-"
        path = self.root / (prefix + hashlib.sha256(run_id.encode()).hexdigest())
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.root.resolve() != self.root:
                raise PermissionError("沙箱私有目录被重定向")
            lease = _claim(path, temporary=True)
        except OSError as error:
            raise ResourceCleanupError("container", "sandbox_cleanup_unverified", "无法核实沙箱运行锁") from error
        if lease is None:
            raise ResourceCleanupError("container", "sandbox_cleanup_unverified", "沙箱操作尚未结束")
        with lease:
            try:
                yield
            finally:
                if os.name != "nt":
                    path.unlink()

    async def _check_run(self, run_id: str, sandbox_id: str) -> None:
        """在运行锁内读持久状态，取消或已进入成功提交的任务不得启动客户端。"""
        if self._process_marker(run_id).exists():
            raise ResourceCleanupError("process_tree", _PROCESS_UNVERIFIED, "沙箱客户端进程或句柄尚未确认释放")
        if self.run_repository is not None:
            run = await self.run_repository.find_run(run_id)
            if run is None or await self.run_repository.has_pending_success_commit(run.scope, run_id):
                raise PermissionError("沙箱任务已停止或正在提交结果")
            # 既有成功事务可由其他宿主补偿，意图消失后须读取已落盘的终态。
            run = await self.run_repository.load_run_snapshot(run.scope, run_id)
            if (run is None or run.state.is_ended() or not run.execution_binding
                    or run.execution_binding.sandbox_id != sandbox_id
                    or await self.run_repository.load_cancellation(run.scope, run_id) is not None):
                raise PermissionError("沙箱任务已停止或绑定失效")

    @asynccontextmanager
    async def operation(self, run_id: str, sandbox_id: str) -> AsyncIterator[None]:
        """尚未登记容器的操作也必须先持锁核实运行，完成后才允许取消结案。"""
        with self._admission(run_id):
            await self._check_run(run_id, sandbox_id)
            yield

    async def image_id(self, run_id: str, sandbox_id: str, image: str) -> str:
        """预检早于工具操作登记，查询本地镜像也要保留客户端故障。"""
        async with self.operation(run_id, sandbox_id):
            try:
                with self._client(run_id):
                    return await self.backend.image_id(image)
            except ResourceCleanupError as error:
                await self._abort(run_id, error)
                raise

    async def open(self, permit: Permit, snapshots: dict[str, bytes]) -> None:
        """先关闭旧授权，再落盘本次归属。创建期间收到取消也要先取得容器身份。"""
        async with self.operation(permit.run_id, permit.sandbox_id):
            replacing = permit.run_id in self._tasks
            await self._release_local(permit.run_id)
            await asyncio.to_thread(self._verify_absent, permit.run_id)
            await self._open(permit, snapshots, replacing=replacing)

    async def _open(self, permit: Permit, snapshots: dict[str, bytes], *, replacing: bool) -> None:
        directory = self.root / ("dotclaw-sbx-" + uuid4().hex)
        inputs = directory / "input"
        task = _Task(permit, directory, time.monotonic() + ENVIRONMENT_LIFETIME)

        def prepare() -> None:
            task.lease = _claim(directory / "lease")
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
            with self._client(permit.run_id):
                # 失主后的第一次按名查询可能早于容器登记。客户端退出前须保留复查依据。
                self._process_marker(permit.run_id).write_text(directory.name, encoding="ascii")
                task.remove_pending = True
                task.container_id = await self.backend.create(directory.name, permit.image_id, inputs)
            (directory / "container").write_text(task.container_id, encoding="ascii")

        try:
            if directory.resolve() != directory:
                raise PermissionError("沙箱私有目录被重定向")
            directory.mkdir(mode=0o700, parents=True)
            self._tasks[permit.run_id] = task
            await _await_io_completion(asyncio.to_thread(prepare))
            await self._check_run(permit.run_id, permit.sandbox_id)
            await _finish_owned_task(asyncio.create_task(start()))
            task.expiry = asyncio.get_running_loop().call_later(task.deadline - time.monotonic(), self._expire, task)
        except BaseException as error:
            # 清理成功会清除待删除标记，须在清理前确定是否已经发起创建。
            not_started = not replacing and not task.remove_pending
            await self._abort(permit.run_id, error)
            if not_started and isinstance(error, (OSError, ValueError)):
                raise SandboxNotStarted(error) from error
            raise

    def active(self, run_id: str) -> Permit | None:
        task = self._tasks.get(run_id)
        return task.permit if task and task.container_id and task.cleanup is None else None

    def _current(self, run_id: str) -> _Task:
        """后台策略复核中途可能到期，使用容器前再检查一次。"""
        if self.active(run_id) is None:
            raise SandboxNotStarted(PermissionError("沙箱已结束，请重新申请"))
        return self._tasks[run_id]

    async def _remaining_before_start(self, task: _Task) -> float:
        """读取持久状态期间可能已触发回收，启动客户端前以当前许可为准。"""
        await self._check_run(task.permit.run_id, task.permit.sandbox_id)
        remaining = task.deadline - time.monotonic()
        if task.cleanup is not None or remaining <= 0:
            await self._release_local(task.permit.run_id)
            raise SandboxNotStarted(PermissionError("沙箱已结束，请重新申请"))
        return remaining

    async def execute(self, run_id: str, language: str, code: str) -> dict[str, int | str]:
        """每次执行独立进程，程序失败保留工作目录，受控中断则销毁整个环境。"""
        with self._admission(run_id):
            task = self._current(run_id)
            script = task.directory / "program"
            try:
                timeout = min(60.0, await self._remaining_before_start(task))
                try:
                    script.write_bytes(code.replace("\r\n", "\n").encode())
                except (OSError, ValueError) as error:
                    # 仍须经过下方的文件清理，清理失败时不得视为可以安全重试。
                    raise SandboxNotStarted(error) from error
                with self._client(run_id, staging=True):
                    result = await self.backend.execute(task.container_id, language, script, timeout)
            except (asyncio.CancelledError, TimeoutError, DockerError, OutputLimitExceeded, ResourceCleanupError) as error:
                await self._abort(run_id, error)
                raise
            finally:
                # 开始回收后由目录清理统一删除，避免仍在占用的输入文件覆盖进程故障。
                if task.cleanup is None:
                    script.unlink(missing_ok=True)
        output: dict[str, int | str] = {"exit_code": result.returncode}
        if task.permit.return_output:
            output["stdout"] = result.stdout.decode(errors="replace")
            output["stderr"] = result.stderr.decode(errors="replace")
        return output

    async def export(self, run_id: str, name: str) -> bytes:
        """只取回白名单中的单个平面文件，不从容器解包目录或归档。"""
        with self._admission(run_id):
            task = self._current(run_id)
            if name not in task.permit.outputs:
                raise PermissionError("该产物未获授权")
            try:
                await self._remaining_before_start(task)
                with self._client(run_id, staging=True):
                    data = await self.backend.read_output(task.container_id, name, OUTPUT_LIMIT)
                await self._check_run(run_id, task.permit.sandbox_id)
                if self.active(run_id) is not task.permit:
                    raise PermissionError("沙箱已结束，无法发布结果")
                await _await_io_completion(asyncio.to_thread(publish, task.permit.destination / name, data, self.guard))
                return data
            except (asyncio.CancelledError, TimeoutError, OutputLimitExceeded, ResourceCleanupError) as error:
                await self._abort(run_id, error)
                raise

    async def _abort(self, run_id: str, error: BaseException) -> None:
        """先尝试删除容器，不能用删除结果覆盖原命令的客户端清理故障。"""
        if not isinstance(error, ResourceCleanupError) or error.resource_kind != "process_tree":
            await self._release_local(run_id)
            return
        try:
            await self._release_local(run_id)
        except ResourceCleanupError as cleanup:
            raise ResourceCleanupError(
                "process_tree", _PROCESS_UNVERIFIED, "沙箱客户端与容器清理均未确认",
            ) from ExceptionGroup("沙箱操作及回收失败", [error, cleanup])
        raise ResourceCleanupError("process_tree", _PROCESS_UNVERIFIED, str(error)) from error

    def _process_marker(self, run_id: str, *, removing: bool = False) -> Path:
        # 到期回收可与在途操作并存，不能由一个客户端的正常退出抹掉另一个的故障。
        prefix = "removal-unverified-" if removing else "process-unverified-"
        return self.root / (prefix + hashlib.sha256(run_id.encode()).hexdigest())

    @contextmanager
    def _client(self, run_id: str, *, removing: bool = False, staging: bool = False) -> Iterator[None]:
        """启动前预留证据，磁盘耗尽或宿主异常退出时仍能识别未确认的客户端。"""
        marker = self._process_marker(run_id, removing=removing)
        if removing and marker.exists():
            # 删除容器可以重试，但不能代为确认上一次客户端已退出。
            yield
            return
        try:
            marker.touch(mode=0o600, exist_ok=False)
        except OSError as error:
            if staging:
                raise SandboxNotStarted(error) from error
            raise
        unverified = False
        try:
            yield
        except ResourceCleanupError as error:
            unverified = error.resource_kind == "process_tree"
            raise
        finally:
            if not unverified:
                try:
                    marker.unlink()
                except OSError as error:
                    raise ResourceCleanupError("process_tree", _PROCESS_UNVERIFIED, "无法撤下客户端待核记录") from error

    @asynccontextmanager
    async def confirm_cleanup(self, run_id: str) -> AsyncIterator[None]:
        """审计及复查期间锁住两种客户端，全部成功后才能撤下标记。"""
        with self._admission(run_id), self._admission(run_id, removing=True):
            yield
            marker = self._process_marker(run_id)
            try:
                pending_name = read_regular(marker, 64)
            except FileNotFoundError:
                pending_name = b""
            if pending_name:
                # 只有创建客户端会留下名称。仍由后端核实名称和标签，再按实际 ID 删除。
                await self.backend.remove(pending_name.decode("ascii"), None)
            marker.unlink(missing_ok=True)
            self._process_marker(run_id, removing=True).unlink(missing_ok=True)

    async def _remove(
        self, run_id: str, directory: Path, container_id: str | None, lease: BinaryIO | None, *, local: _Task | None = None,
    ) -> None:
        if directory.parent != self.root or directory.resolve() != directory or not re.fullmatch(
            r"dotclaw-sbx-[0-9a-f]{32}", directory.name
        ):
            raise ResourceCleanupError("container", "sandbox_cleanup_unverified", "沙箱清理归属异常")

        def discard() -> None:
            # 先清空私有数据并撤下归属，再交还租约。此后接管者不得再次操作 Docker。
            inputs = directory / "input"
            if inputs.exists():
                shutil.rmtree(inputs)
            for name in ("program", "owner.tmp", "container", "owner"):
                (directory / name).unlink(missing_ok=True)
            if lease is not None:
                lease.close()
            shutil.rmtree(directory)

        try:
            if local is None or local.remove_pending:
                with self._admission(run_id, removing=True), self._client(run_id, removing=True):
                    await self.backend.remove(directory.name, container_id)
                # 一旦确认容器已删除，目录清理失败也不能在撤下归属后重新启动客户端。
                if local is not None:
                    local.remove_pending = False
            await _await_io_completion(asyncio.to_thread(discard))
        except (OSError, ResourceCleanupError) as error:
            if isinstance(error, ResourceCleanupError) and error.resource_kind == "process_tree":
                raise ResourceCleanupError("process_tree", _PROCESS_UNVERIFIED, str(error)) from error
            raise ResourceCleanupError("container", "sandbox_cleanup_unverified", "沙箱清理未确认") from error

    def _begin_cleanup(self, task: _Task) -> asyncio.Task[None]:
        async def finish() -> None:
            await self._remove(task.permit.run_id, task.directory, task.container_id, task.lease, local=task)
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

    async def _release_local(self, run_id: str) -> None:
        task = self._tasks.get(run_id)
        if task is not None:
            await _finish_owned_task(self._begin_cleanup(task))

    async def release(self, run_id: str) -> None:
        """删除本地容器后仍要核实同一运行的其他租约及客户端清理证据。"""
        # 取消已持久化。锁释放后，新的创建和查询还会在锁内重查该记录。
        with self._admission(run_id):
            task = self._tasks.get(run_id)
            cleanup = self._begin_cleanup(task) if task is not None else None
        if cleanup is not None:
            await _finish_owned_task(cleanup)
        await asyncio.to_thread(self._verify_absent, run_id)

    @asynccontextmanager
    async def commit_guard(self, run_id: str) -> AsyncIterator[None]:
        """释放后到取得运行锁之间可能出现新的归属，复查后保持互斥直到终态落盘。"""
        with self._admission(run_id):
            await _await_io_completion(asyncio.to_thread(self._verify_absent, run_id))
            yield

    def _verify_absent(self, run_id: str) -> None:
        """另一个宿主可能仍持有租约。这里只检查，不接管也不删除它的资源。"""
        try:
            try:
                directories = tuple(self.root.iterdir())
            except FileNotFoundError:
                return
            for directory in directories:
                if not re.fullmatch(r"dotclaw-sbx-[0-9a-f]{32}", directory.name):
                    continue
                try:
                    owner_run, _ = _owner(directory)
                except FileNotFoundError:
                    # 归属发布前不会创建容器，删除归属前已经确认容器退出。
                    continue
                if owner_run == run_id:
                    raise ResourceCleanupError("container", "sandbox_cleanup_unverified", "其他宿主的沙箱尚未确认释放")
            # 归属消失前可能刚写入故障标记，不能用枚举目录时的旧快照判断。
            if self._process_marker(run_id).exists() or self._process_marker(run_id, removing=True).exists():
                raise ResourceCleanupError("process_tree", _PROCESS_UNVERIFIED, "沙箱客户端进程或句柄尚未确认释放")
        except (OSError, ValueError) as error:
            raise ResourceCleanupError("container", "sandbox_cleanup_unverified", "无法核实沙箱归属") from error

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
                try:
                    lease = _claim(directory / "lease")
                except FileNotFoundError:
                    # 上一个持有者已在检查和取锁之间移除目录。
                    continue
                if lease is None:
                    continue
                with lease:
                    if not (directory / "owner").is_file():
                        continue
                    owner = _owner(directory)
                    # 创建后还未写完标识就断电时，改用随机名称和标签重新核对归属。
                    raw = read_regular(identity, 64) if identity.exists() else b""
                    container_id = raw.decode("ascii") if re.fullmatch(rb"[0-9a-f]{64}", raw) else None
                    # 失主后不能断言尚未创建，标识缺失时仍要按名称和标签回收。
                    await self._remove(owner[0], directory, container_id, lease)
                    self.recovered.add(owner)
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
