"""单次命令的进程树所有权和幂等清理，不持有其他调用的资源。"""

from __future__ import annotations

import asyncio
import math
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from ..common.resource_errors import ResourceCleanupError


@dataclass(frozen=True)
class ArgvResult:
    """直启进程的退出码和两路原始输出。"""

    returncode: int
    stdout: bytes
    stderr: bytes


class OutputLimitExceeded(RuntimeError):
    """两路输出的合计字节数超过调用方上限。"""


def _close_handle(close: Callable[..., None], *args: int) -> None:
    """父端文件和句柄的关闭故障不能被调用方当作普通通信失败。"""
    try:
        close(*args)
    except OSError as error:
        raise ResourceCleanupError("process_tree", "process_handle_close_failed", "命令资源句柄关闭失败") from error


@dataclass
class _OwnedProcess:
    """本次调用独占的进程及平台句柄。"""

    pid: int
    process: asyncio.subprocess.Process | None = None
    job_handle: int | None = None
    process_handle: int | None = None
    stdout_handle: int | None = None
    stderr_handle: int | None = None
    closed: bool = False
    startup_handles: ExitStack = field(default_factory=ExitStack)


_OUTPUT_LIMIT = 64 * 1024


@dataclass(frozen=True)
class ProcessResult:
    """分别保留两个流的前缀，截断后仍继续排空管道。"""

    exit_code: int
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool


class ProcessSupervisor:
    """命令退出前收尾整个归属范围；取消与超时共用同一清理出口。"""

    def __init__(self, *, terminate_grace_seconds: float = 1.0) -> None:
        """宽限只用于 POSIX 的 SIGTERM；Windows 仍使用作业对象可靠终止。"""
        if isinstance(terminate_grace_seconds, bool) or not isinstance(terminate_grace_seconds, (int, float)) or not math.isfinite(terminate_grace_seconds) or terminate_grace_seconds < 0:
            raise ValueError("终止宽限必须为非负有限数")
        self._terminate_grace_seconds = float(terminate_grace_seconds)

    async def run(self, command: str, timeout_seconds: float) -> ProcessResult:
        return await self._run_owned(lambda: self._spawn_owned(command), self._communicate, timeout_seconds)

    async def run_argv(
        self, argv: tuple[str, ...], timeout_seconds: float, *, stdin: Path | None = None,
        max_output_bytes: int = 65536, env: dict[str, str] | None = None,
    ) -> ArgvResult:
        """只直启可信程序，输入文件和两路管道均归本次调用所有。"""
        if not isinstance(argv, tuple) or not argv or not argv[0]:
            raise ValueError("必须提供可执行程序及参数元组")
        if max_output_bytes < 0:
            raise ValueError("输出上限不能为负数")
        with ExitStack() as readers:
            pipes: list[int] = []

            async def spawn() -> _OwnedProcess:
                with ExitStack() as writers:
                    source = open(stdin if stdin is not None else os.devnull, "rb")
                    writers.callback(_close_handle, source.close)
                    outputs = []
                    for _ in range(2):
                        read_fd, write_fd = os.pipe()
                        readers.callback(_close_handle, os.close, read_fd)
                        writers.callback(_close_handle, os.close, write_fd)
                        os.set_blocking(read_fd, False)
                        pipes.append(read_fd)
                        outputs.append(write_fd)
                    if os.name == "nt":
                        owned = await asyncio.to_thread(_spawn_windows, argv, (source.fileno(), *outputs), env)
                    else:
                        process = await asyncio.create_subprocess_exec(
                            *argv, stdin=source, stdout=outputs[0], stderr=outputs[1], env=env, start_new_session=True,
                        )
                        owned = _OwnedProcess(process.pid, process=process)
                    owned.startup_handles.callback(writers.pop_all().close)
                    return owned

            async def collect(owned: _OwnedProcess) -> ArgvResult:
                # 每轮各读一次，避免单路持续输出饿死另一路。只多读一个字节判断超限。
                stdout, stderr = bytearray(), bytearray()
                pending = dict(zip(pipes, (stdout, stderr), strict=True))
                remaining = max_output_bytes
                while pending:
                    progressed = False
                    for fd, buffer in tuple(pending.items()):
                        try:
                            chunk = os.read(fd, min(65536, remaining + 1))
                        except BlockingIOError:
                            continue
                        progressed = True
                        if not chunk:
                            del pending[fd]
                            continue
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise OutputLimitExceeded("命令输出超过字节上限")
                        buffer.extend(chunk)
                    await asyncio.sleep(0 if progressed else .002)
                if owned.process is not None:
                    code = await owned.process.wait()
                else:
                    while _winapi.WaitForSingleObject(owned.process_handle, 0) == _winapi.WAIT_TIMEOUT:
                        await asyncio.sleep(.002)
                    code = _winapi.GetExitCodeProcess(owned.process_handle)
                return ArgvResult(code, bytes(stdout), bytes(stderr))

            return await self._run_owned(spawn, collect, timeout_seconds)

    async def _run_owned[T](
        self, spawn: Callable[[], Coroutine[object, object, _OwnedProcess]],
        communicate: Callable[[_OwnedProcess], Coroutine[object, object, T]], timeout_seconds: float,
    ) -> T:
        if timeout_seconds <= 0:
            raise ValueError("命令超时必须为正数")
        deadline = time.monotonic() + timeout_seconds
        creation = asyncio.create_task(spawn())
        owned: _OwnedProcess | None = None
        communication: asyncio.Task[T] | None = None
        cleanup_failed = False
        try:
            try:
                owned = await asyncio.wait_for(asyncio.shield(creation), timeout_seconds)
            except (asyncio.CancelledError, TimeoutError):
                # 创建线程或系统调用仍可能成功；必须取得所有权对象后再退出。
                owned = await _finish_owned_task(creation, propagate_cancel=False)
                raise
            finally:
                # 先让外层清理路径持有进程，再关父端和主线程句柄，失败仍须回收进程树。
                if owned is not None:
                    owned.startup_handles.close()
            communication = asyncio.create_task(communicate(owned))
            return await asyncio.wait_for(asyncio.shield(communication), max(0, deadline - time.monotonic()))
        except ResourceCleanupError:
            cleanup_failed = True
            raise
        finally:
            if owned is not None:
                cleanup = asyncio.create_task(self._cleanup(owned, communication))
                # 已知句柄故障须上报，不能被清理过程中才到达的取消覆盖。
                await _finish_owned_task(cleanup, propagate_cancel=not cleanup_failed)

    async def _spawn_owned(self, command: str) -> _OwnedProcess:
        """先建立 OS 所有权，之后才允许用户命令运行。"""
        if os.name == "nt":
            return await asyncio.to_thread(_spawn_windows, command)
        process = await asyncio.create_subprocess_shell(command, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True)
        return _OwnedProcess(process.pid, process=process)

    async def _communicate(self, owned: _OwnedProcess) -> ProcessResult:
        if owned.process is not None:
            async def drain(stream: asyncio.StreamReader) -> bytes:
                data = bytearray()
                while chunk := await stream.read(16384):
                    data.extend(chunk[:_OUTPUT_LIMIT + 1 - len(data)])
                return bytes(data)

            stdout, stderr = await asyncio.gather(drain(owned.process.stdout), drain(owned.process.stderr))
            code = await owned.process.wait()
        else:
            import msvcrt
            import _winapi

            def read(name: str) -> bytes:
                descriptor = msvcrt.open_osfhandle(getattr(owned, name), os.O_RDONLY | os.O_BINARY)
                setattr(owned, name, None)
                with os.fdopen(descriptor, "rb") as pipe:
                    data = pipe.read(_OUTPUT_LIMIT + 1)
                    while pipe.read(16384):
                        pass
                    return data

            # 每个命令独占两个读取线程，避免堵住负责终止作业的默认线程池。
            loop = asyncio.get_running_loop()
            with ThreadPoolExecutor(max_workers=2) as readers:
                streams = [loop.run_in_executor(readers, read, name) for name in ("stdout_handle", "stderr_handle")]
                await asyncio.wait(streams)
                stdout, stderr = (stream.result() for stream in streams)
                await loop.run_in_executor(readers, _winapi.WaitForSingleObject, owned.process_handle, _winapi.INFINITE)
            code = _winapi.GetExitCodeProcess(owned.process_handle)
        return ProcessResult(
            code, stdout[:_OUTPUT_LIMIT].decode("utf-8", errors="replace"),
            stderr[:_OUTPUT_LIMIT].decode("utf-8", errors="replace"),
            len(stdout) > _OUTPUT_LIMIT, len(stderr) > _OUTPUT_LIMIT,
        )

    async def _terminate_owned(self, owned: _OwnedProcess) -> None:
        """即使主 shell 已退出也终止其所有后代。"""
        if owned.closed:
            return
        try:
            if owned.process is None:
                await asyncio.to_thread(_terminate_windows, owned)
            else:
                try:
                    os.killpg(owned.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + self._terminate_grace_seconds
                while await asyncio.to_thread(_process_group_active, owned.pid):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        try:
                            os.killpg(owned.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        break
                    await asyncio.sleep(min(0.02, remaining))
                await owned.process.wait()
                # 主 shell 的退出不等于后代退出；确认整个归属范围已没有可运行成员。
                deadline = time.monotonic() + 3
                while await asyncio.to_thread(_process_group_active, owned.pid):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("进程组仍有活动成员")
                    await asyncio.sleep(0.01)
        except Exception as error:
            raise ResourceCleanupError("process_tree", "process_termination_failed", "命令进程树终止失败") from error

    async def _close_owned(self, owned: _OwnedProcess) -> None:
        """关闭尚未转移给读取者的句柄；重复清理无副作用。"""
        if owned.closed:
            return
        if owned.process is None:
            import _winapi
            failures = []
            for name in ("stdout_handle", "stderr_handle", "process_handle", "job_handle"):
                handle = getattr(owned, name)
                if handle is not None:
                    try:
                        _winapi.CloseHandle(handle)
                    except OSError as error:
                        failures.append(error)
                    else:
                        setattr(owned, name, None)
            if failures:
                raise ResourceCleanupError(
                    "process_tree", "process_handle_close_failed", "命令资源句柄关闭失败",
                ) from ExceptionGroup("命令资源句柄关闭失败", failures)
        owned.closed = True

    async def _cleanup(self, owned: _OwnedProcess, communication: asyncio.Task[object] | None) -> None:
        failure: ResourceCleanupError | None = None
        try:
            try:
                await self._terminate_owned(owned)
            except ResourceCleanupError as error:
                failure = error
                if owned.process is None and owned.job_handle is not None:
                    # 作业关闭时杀死成员，读取线程仍持有有效的主进程等待句柄。
                    import _winapi
                    try:
                        _close_handle(_winapi.CloseHandle, owned.job_handle)
                    except ResourceCleanupError as close_error:
                        # 无法确认写端退出，不能继续无限等待管道读取。
                        failure = close_error
                        if communication is not None:
                            communication.cancel()
                    else:
                        owned.job_handle = None
                elif communication is not None:
                    communication.cancel()
            if communication is not None:
                try:
                    await communication
                except OutputLimitExceeded:
                    # 主管流程已接收超限异常，收尾时不覆盖先发生的取消、超时或清理失败。
                    pass
                except asyncio.CancelledError:
                    if failure is None:
                        raise
                except OSError as error:
                    if failure is not None:
                        raise failure from error
                    raise
        finally:
            await self._close_owned(owned)
        if failure is not None:
            raise failure


async def _finish_owned_task[T](task: asyncio.Task[T], *, propagate_cancel: bool = True) -> T:
    """保留创建或清理任务，反复取消不能遗失本次调用的资源。"""
    interrupted = False
    while True:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            interrupted = True
            continue
        if interrupted and propagate_cancel:
            raise asyncio.CancelledError()
        return result


def _process_group_active(group_id: int) -> bool:
    """Linux 将已退出的僵尸成员与仍在执行的成员区分；其他 POSIX 使用内核组查询。"""
    try:
        os.killpg(group_id, 0)
    except ProcessLookupError:
        return False
    if not sys.platform.startswith("linux"):
        return True
    unknown = False
    with os.scandir("/proc") as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                with open(os.path.join(entry.path, "stat"), encoding="utf-8") as stream:
                    fields = stream.read().rsplit(") ", 1)[1].split()
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError:
                unknown = True
                continue
            if int(fields[2]) == group_id and fields[0] not in ("Z", "X"):
                return True
    return unknown


if os.name == "nt":
    import ctypes
    import _winapi
    from ctypes import wintypes

    class _BasicLimitInformation(ctypes.Structure):
        """Windows 作业基础限制布局。"""
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class _IoCounters(ctypes.Structure):
        """Windows 作业 I/O 统计布局。"""
        _fields_ = [(name, ctypes.c_ulonglong) for name in ("ReadOperationCount", "WriteOperationCount",
            "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _ExtendedLimitInformation(ctypes.Structure):
        """Windows 作业扩展限制布局。"""
        _fields_ = [("BasicLimitInformation", _BasicLimitInformation), ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class _BasicAccountingInformation(ctypes.Structure):
        """Windows 作业活动进程统计布局。"""
        _fields_ = [(name, ctypes.c_longlong) for name in ("TotalUserTime", "TotalKernelTime",
            "ThisPeriodTotalUserTime", "ThisPeriodTotalKernelTime")] + [(name, wintypes.DWORD)
            for name in ("TotalPageFaultCount", "TotalProcesses", "ActiveProcesses", "TotalTerminatedProcesses")]

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _kernel.SetInformationJobObject.restype = wintypes.BOOL
    _kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel.TerminateJobObject.restype = wintypes.BOOL
    _kernel.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
    _kernel.QueryInformationJobObject.restype = wintypes.BOOL
    _kernel.ResumeThread.argtypes = [wintypes.HANDLE]
    _kernel.ResumeThread.restype = wintypes.DWORD

    def _check_windows(success) -> None:
        if not success:
            raise ctypes.WinError(ctypes.get_last_error())

    def _spawn_windows(
        command: str | tuple[str, ...], descriptors: tuple[int, int, int] | None = None,
        env: dict[str, str] | None = None,
    ) -> _OwnedProcess:
        """暂停创建、加入杀死后代的作业，最后恢复主线程。"""
        job = _kernel.CreateJobObjectW(None, None)
        _check_windows(job)
        owned = _OwnedProcess(0, job_handle=job)
        try:
            limits = _ExtendedLimitInformation()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # 关闭作业句柄时杀死所有成员，不允许脱离。
            _check_windows(_kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
            startup = subprocess.STARTUPINFO()
            startup.dwFlags = subprocess.STARTF_USESTDHANDLES
            if isinstance(command, str):
                read_handle, write_handle = _winapi.CreatePipe(None, 0)
                owned.stdout_handle = read_handle
                owned.startup_handles.callback(_close_handle, _winapi.CloseHandle, write_handle)
                os.set_handle_inheritable(read_handle, False)
                owned.stderr_handle, error_handle = _winapi.CreatePipe(None, 0)
                owned.startup_handles.callback(_close_handle, _winapi.CloseHandle, error_handle)
                os.set_handle_inheritable(owned.stderr_handle, False)
                input_handle = _winapi.CreateFile("NUL", 0x80000000, 3, 0, 3, 0, 0)
                owned.startup_handles.callback(_close_handle, _winapi.CloseHandle, input_handle)
                handles = [input_handle, write_handle, error_handle]
                startup.hStdInput, startup.hStdOutput, startup.hStdError = handles
                program = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
                line = f'"{program}" /d /s /c "{command}"'
            else:
                import msvcrt
                handles = [msvcrt.get_osfhandle(fd) for fd in descriptors]
                startup.hStdInput, startup.hStdOutput, startup.hStdError = handles
                program, line = command[0], subprocess.list2cmdline(command)
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            # 显式继承名单防止并发命令继承另一调用的管道写端，造成相互阻塞。
            startup.lpAttributeList = {"handle_list": handles}
            process, thread, pid, _ = _winapi.CreateProcess(program, line,
                None, None, True, 0x4 | 0x08000000, env, None, startup)
            owned.pid, owned.process_handle = pid, process
            owned.startup_handles.callback(_close_handle, _winapi.CloseHandle, thread)
            _check_windows(_kernel.AssignProcessToJobObject(job, process))
            if _kernel.ResumeThread(thread) == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
            return owned
        except BaseException:
            try:
                with ExitStack() as cleanup:
                    cleanup.callback(_winapi.CloseHandle, job)
                    if owned.stdout_handle is not None:
                        cleanup.callback(_winapi.CloseHandle, owned.stdout_handle)
                    if owned.stderr_handle is not None:
                        cleanup.callback(_winapi.CloseHandle, owned.stderr_handle)
                    cleanup.callback(owned.startup_handles.close)
                    if owned.process_handle is not None:
                        cleanup.callback(_winapi.CloseHandle, owned.process_handle)
                        _winapi.TerminateProcess(owned.process_handle, 1)
                        _winapi.WaitForSingleObject(owned.process_handle, _winapi.INFINITE)
            except Exception as error:
                raise ResourceCleanupError("process_tree", "spawn_cleanup_failed", "创建阶段的命令资源清理失败") from error
            raise

    def _terminate_windows(owned: _OwnedProcess) -> None:
        _check_windows(_kernel.TerminateJobObject(owned.job_handle, 1))
        deadline = time.monotonic() + 3
        accounting = _BasicAccountingInformation()
        while True:
            _check_windows(_kernel.QueryInformationJobObject(owned.job_handle, 1,
                ctypes.byref(accounting), ctypes.sizeof(accounting), None))
            if accounting.ActiveProcesses == 0:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("作业成员未在清理期限内退出")
            time.sleep(0.01)
