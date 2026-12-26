"""本机 Docker 单次 CSV 汇总。宿主只制作限长快照，不解析记录。"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import stat
import tempfile
from pathlib import Path
from shutil import which
from uuid import uuid4

from dotclaw.common.resource_errors import ResourceCleanupError
from dotclaw.tools.file_access_guard import is_managed_artifact
from dotclaw.tools.function_handler import _await_io_completion
from dotclaw.tools.process_supervisor import ProcessSupervisor, _finish_owned_task

MAX_BYTES = 1024 * 1024
_CLI = r"C:\Program Files\Docker\Docker\resources\bin\docker.exe" if os.name == "nt" else "/usr/bin/docker"
_HOST = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
# 固定源码编码后只含安全字符，避免 cmd 与 POSIX 对引号、换行的不同解释。
_PROGRAM = """import csv, io, sys
csv.field_size_limit(1048576)
reader = csv.reader(io.TextIOWrapper(sys.stdin.buffer, encoding='utf-8-sig', newline=''), strict=True)
try:
    columns = len(next(reader, []))
    if not columns:
        raise ValueError
    rows = 0
    for row in reader:
        if len(row) != columns:
            raise ValueError
        rows += 1
    print(rows, columns)
except (csv.Error, ValueError):
    print('INVALID')
"""
_ENCODED = base64.b64encode(_PROGRAM.encode()).decode("ascii")


class DockerError(RuntimeError):
    """只携带固定的本地诊断，禁止附带后端输出。"""


def _snapshot(source: Path, target: Path) -> int:
    # 执行器已回填真实路径。审批后路径被替换或通过硬链接指向其他文件时拒绝。
    if not source.is_absolute() or source.suffix.lower() != ".csv" or ":" in source.name:
        raise ValueError
    if any(is_managed_artifact(root, source) for root in source.parents):
        raise PermissionError
    before = source.lstat()
    if source.resolve(strict=True) != source:
        raise PermissionError
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= MAX_BYTES:
        raise ValueError
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(source, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened) or opened.st_nlink != 1:
            raise PermissionError
        data = stream.read(MAX_BYTES + 1)
    if len(data) != before.st_size:
        raise ValueError
    target.write_bytes(data)
    return len(data)


async def _remove(supervisor: ProcessSupervisor, docker: str, name: str) -> None:
    try:
        output = await supervisor.run(f"{docker} rm -f {name} && echo REMOVED", 5)
    except OSError as error:
        raise ResourceCleanupError("container", "docker_remove_failed", "隔离容器清理失败") from error
    if not re.fullmatch(
        rf"(?:{name}\r?\nREMOVED|Error response from daemon: No such container: {name}(?:\r?\nREMOVED)?)\r?\n", output
    ):
        raise ResourceCleanupError("container", "docker_remove_unconfirmed", "本机 Docker 后端异常，隔离容器清理未确认")


async def summarize(source: Path) -> dict[str, int]:
    with tempfile.TemporaryDirectory(prefix="dotclaw-") as directory:
        # 临时根受系统环境影响，严格限制可进入 shell 的字符，拒绝网络共享。
        root = Path(directory)
        pattern = r"[A-Za-z]:\\[A-Za-z0-9_. \\-]+" if os.name == "nt" else r"/[A-Za-z0-9_. /-]+"
        if not re.fullmatch(pattern, directory):
            raise OSError
        snapshot = root / "input.csv"
        size = await _await_io_completion(asyncio.to_thread(_snapshot, source, snapshot))
        if which(_CLI) != _CLI:
            raise DockerError("本机 Docker CLI 缺失或不可执行")
        name = f"dotclaw-csv-{uuid4().hex}"
        docker = f'"{_CLI}" --host={_HOST} --config "{directory}"'
        command = (
            f"{docker} run --rm --name {name} --pull=never --platform=linux/amd64 "
            "--network=none --user=65534:65534 --cap-drop=ALL --security-opt=no-new-privileges "
            "--read-only --memory=64m --memory-swap=64m --cpus=0.5 --pids-limit=16 "
            "--interactive --entrypoint=python python:3.12-alpine "
            f"""-I -B -c "import base64;exec(base64.b64decode('{_ENCODED}'))" """
            f'< "{snapshot}" && echo SUCCESS'
        )
        supervisor = ProcessSupervisor()
        try:
            output = await supervisor.run(command, 15)
            if not re.search(r"(?:^|\n)SUCCESS\r?\n\Z", output):
                raise DockerError("本机 Docker 后端或镜像不可用，或容器异常退出")
        except (asyncio.CancelledError, OSError, ResourceCleanupError, DockerError) as interrupted:
            # 客户端退出不代表容器退出。清理失败必须直接交给运行时记录，二次取消不能掩盖它。
            cleanup = asyncio.create_task(_remove(supervisor, docker, name))
            await _finish_owned_task(
                cleanup, propagate_cancel=not isinstance(interrupted, (asyncio.CancelledError, ResourceCleanupError))
            )
            if isinstance(interrupted, OSError) and not isinstance(interrupted, TimeoutError):
                raise DockerError("本机 Docker 客户端启动或通信失败") from None
            raise

        if re.fullmatch(r"INVALID\r?\nSUCCESS\r?\n", output):
            raise ValueError
        match = re.fullmatch(r"(0|[1-9][0-9]{0,6}) ([1-9][0-9]{0,6})\r?\nSUCCESS\r?\n", output)
        if not match:
            raise DockerError("隔离汇总结果无效")
        rows, columns = map(int, match.groups())
        if (rows + 1) * columns > size + 1:
            raise DockerError("隔离汇总结果无效")
        return {"rows": rows, "columns": columns}
