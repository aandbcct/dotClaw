"""仅通过本机 Docker 引擎操作按任务隔离的 Linux 容器。"""

from __future__ import annotations

import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path

from dotclaw.common.resource_errors import ResourceCleanupError
from dotclaw.tools.process_supervisor import OutputLimitExceeded, ProcessResult, ProcessSupervisor

_CLI = r"C:\Program Files\Docker\Docker\resources\bin\docker.exe" if os.name == "nt" else "/usr/bin/docker"
_HOST = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
_NAME = re.compile(r"dotclaw-sbx-[0-9a-f]{32}")
_ID = re.compile(r"[0-9a-f]{64}")
_LABEL = "dotclaw.sandbox"
# 固定目录是独立挂载点。打开时不跟随链接、不等待管道，检查和读取使用同一文件描述符。
_READER = b"""import os, stat, sys
name, limit = sys.argv[1], int(sys.argv[2])
fd = os.open('/output/' + name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
with os.fdopen(fd, 'rb') as stream:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        sys.exit(1)
    data = stream.read(limit + 1)
    if len(data) != info.st_size:
        sys.exit(1)
    sys.stdout.buffer.write(data)
"""


class DockerError(RuntimeError):
    """后端固定诊断，不回传引擎原始信息。"""


@contextmanager
def _client_temporary[T](resource: AbstractContextManager[T]) -> Iterator[T]:
    """客户端未退出时可能占用临时文件，删除失败不能掩盖进程故障。"""
    with ExitStack() as files:
        value = files.enter_context(resource)
        try:
            yield value
        except ResourceCleanupError as error:
            try:
                files.close()
            except OSError as cleanup:
                raise ResourceCleanupError(
                    error.resource_kind, error.diagnostic_code, str(error),
                ) from ExceptionGroup("客户端与临时文件清理均失败", [error, cleanup])
            raise


class DockerBackend:
    """本机容器控制与受限文件读取，生命周期由调用方管理。"""

    def __init__(self, config_dir: Path):
        self._config_dir = config_dir
        self._supervisor = ProcessSupervisor()

    async def _run(
        self, *args: str, timeout: float = 15, stdin: Path | None = None, limit: int = 65536,
    ) -> ProcessResult:
        # 不继承上下文、代理、凭据、插件搜索路径或远端端点。
        env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
        try:
            self._config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            with _client_temporary(tempfile.TemporaryDirectory(dir=self._config_dir)) as config:
                return await self._supervisor.run_argv(
                    (_CLI, f"--host={_HOST}", "--config", config, *args),
                    timeout, stdin=stdin, max_output_bytes=limit, env=env,
                )
        except TimeoutError:
            raise
        except OSError:
            raise DockerError("本机 Docker 客户端启动或通信失败") from None

    async def image_id(self, image: str) -> str:
        result = await self._run(
            "image", "inspect", "--format={{.Id}} {{.Os}} {{if .Config.Volumes}}1{{else}}0{{end}}", "--", image,
        )
        match = re.fullmatch(rb"(sha256:[0-9a-f]{64}) linux 0\r?\n", result.stdout)
        if result.returncode or not match:
            raise DockerError("需要无隐式卷的本地 Linux 镜像")
        return match[1].decode("ascii")

    async def create(self, name: str, image_id: str, inputs: Path) -> str:
        if not _NAME.fullmatch(name) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise DockerError("隔离容器名称或镜像标识无效")
        # 只接受调用方制作的私有快照，拒绝挂载参数注入、共享路径和嵌套文件树。
        if (
            not inputs.is_absolute() or inputs == inputs.parent or str(inputs).startswith(("\\\\", "//"))
            or any(c in str(inputs) for c in ',"\r\n') or inputs.resolve(strict=True) != inputs
        ):
            raise DockerError("输入快照路径无效")
        for child in inputs.iterdir():
            info = child.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise DockerError("输入快照只允许独立普通文件")
        created = await self._run(
            "create", f"--name={name}", f"--label={_LABEL}={name}", "--pull=never",
            "--network=none", "--user=65534:65534", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--read-only", "--cpus=1", "--memory=512m", "--memory-swap=512m", "--pids-limit=64",
            "--no-healthcheck", "--init", "--rm", "--log-driver=none", "--workdir=/work",
            "--tmpfs=/work:rw,nosuid,nodev,size=128m,mode=1777",
            "--tmpfs=/output:rw,nosuid,nodev,size=128m,mode=1777",
            "--tmpfs=/tmp:rw,nosuid,nodev,size=64m,mode=1777",
            f"--mount=type=bind,source={inputs},target=/input,readonly",
            "--entrypoint=python", image_id, "-I", "-B", "-S", "-c", "import time; time.sleep(1800)",
        )
        match = re.fullmatch(rb"([0-9a-f]{64})\r?\n", created.stdout)
        if created.returncode or not match:
            raise DockerError("隔离容器创建失败")
        container_id = match[1].decode("ascii")
        started = await self._run("start", container_id)
        if started.returncode or started.stdout.rstrip(b"\r\n") != match[1]:
            raise DockerError("隔离容器启动失败")
        return container_id

    async def execute(
        self, container_id: str, language: str, script: Path, timeout_seconds: float,
    ) -> ProcessResult:
        if not _ID.fullmatch(container_id) or language not in ("python", "sh"):
            raise DockerError("隔离容器标识或执行语言无效")
        command = ("python", "-B", "-") if language == "python" else ("sh", "-s")
        result = await self._run(
            "exec", "-i", "--workdir=/work", container_id, *command, timeout=timeout_seconds, stdin=script,
        )
        if result.returncode:
            # 容器已退出或引擎不可用时，避免把客户端诊断当成程序标准错误返回。
            state = await self._run("container", "inspect", "--format={{.State.Running}}", container_id)
            if state.returncode or state.stdout.rstrip(b"\r\n") != b"true":
                raise DockerError("沙箱环境已停止或无法连接，请重新申请")
        return result

    async def read_output(self, container_id: str, filename: str, limit: int) -> bytes:
        if (
            not _ID.fullmatch(container_id) or filename in ("", ".", "..")
            or any(c in filename for c in "/\\\0") or limit < 0
        ):
            raise DockerError("隔离输出参数无效")
        with _client_temporary(tempfile.NamedTemporaryFile(dir=self._config_dir, delete_on_close=False)) as reader:
            reader.write(_READER)
            reader.close()
            result = await self._run(
                "exec", "-i", "--workdir=/", container_id, "python", "-I", "-B", "-S", "-", filename, str(limit),
                stdin=Path(reader.name), limit=max(limit, 1),
            )
        if result.returncode or len(result.stdout) > limit:
            raise DockerError("隔离输出不可读取或超出限制")
        return result.stdout

    async def remove(self, name: str, container_id: str | None) -> None:
        if not _NAME.fullmatch(name) or (container_id is not None and not _ID.fullmatch(container_id)):
            raise ResourceCleanupError("container", "docker_identity_invalid", "隔离容器身份无效")
        target = container_id or name
        try:
            checked = await self._run(
                "container", "inspect", '--format={{.Id}} {{.Name}} {{index .Config.Labels "dotclaw.sandbox"}}', target,
            )
            if self._missing(checked, target):
                return
            match = re.fullmatch(rb"([0-9a-f]{64}) /" + name.encode() + b" " + name.encode() + rb"\r?\n", checked.stdout)
            if checked.returncode or not match or (container_id and match[1].decode() != container_id):
                raise ResourceCleanupError("container", "docker_identity_unverified", "隔离容器归属未确认")
            actual = match[1].decode()
            removed = await self._run("rm", "-f", actual)
            if self._missing(removed, actual):
                return
            if removed.returncode or removed.stdout.rstrip(b"\r\n") != match[1]:
                raise ResourceCleanupError("container", "docker_remove_unconfirmed", "隔离容器清理未确认")
        except (DockerError, TimeoutError, OutputLimitExceeded):
            raise ResourceCleanupError("container", "docker_remove_failed", "隔离容器清理失败") from None

    @staticmethod
    def _missing(result: ProcessResult, target: str) -> bool:
        return (
            result.returncode == 1 and not result.stdout.strip()
            and result.stderr.rstrip(b"\r\n") in (
                f"Error: No such container: {target}".encode(),
                f"Error response from daemon: No such container: {target}".encode(),
            )
        )
