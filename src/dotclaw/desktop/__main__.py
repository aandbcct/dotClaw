"""桌面宿主使用的单次启动管道。标准输出只发送一行 JSON，关闭标准输入表示退出。"""

from __future__ import annotations

import asyncio
import os
import secrets
import socket
import sqlite3
import sys
import threading
from contextlib import AsyncExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import yaml
from pydantic import BaseModel, ValidationError

from ..common.logging_setup import exception_diagnostic
from ..personal_tasks.repository import PersonalTaskStorageError
from .profile import Connection, ConnectionMode, Profile, ProfileError, Settings

if TYPE_CHECKING:
    import uvicorn
    from ..bootstrap.application_host import ApplicationHost


class Launch(BaseModel):
    """目录和版本由原生进程提供，页面只能提交连接参数。"""

    root: Path
    resources: Path
    version: str
    connection: Connection | None = None


class Reply(BaseModel):
    """就绪回执只含短期访问令牌和可展示配置。"""

    state: Literal["setup", "ready", "error"]
    settings: Settings | None = None
    hasSecret: bool = False
    scope: str = ""
    port: int = 0
    token: str = ""
    message: str = ""
    workspace: str = ""

    def send(self) -> None:
        sys.stdout.buffer.write(self.model_dump_json().encode() + b"\n")
        sys.stdout.buffer.flush()


def _wait_for_close(server: uvicorn.Server, update: threading.Event) -> None:
    """关闭管道表示停机，只有已验签的更新才要求额外的离线备份。"""
    if os.read(sys.stdin.fileno(), 1) == b"U":
        update.set()
    server.should_exit = True


def previous_profile(path: Path, request: Connection | None) -> Profile | None:
    try:
        return Profile.load(path)
    except ProfileError:
        if request is None or request.reuseSecret:
            raise
        # 仅在用户明确重填配置后允许替代损坏的密文。
        return None


async def serve(launch: Launch, profile: Profile) -> None:
    # 首次配置不加载工作区和模型依赖，避免未选择服务时就初始化整套宿主。
    import uvicorn
    from .gateway import protect, relay

    root = launch.root.resolve()
    resources = launch.resources.resolve()
    workspace = root / "workspace.txt"
    update = threading.Event()
    async with AsyncExitStack() as stack:
        if profile.settings.mode == ConnectionMode.LOCAL:
            from ..bootstrap.storage_lock import StorageInUseError
            from ..channel.web.app import create_app
            from .local import record_index_route, start_local

            async def factory() -> ApplicationHost:
                try:
                    return await start_local(profile, root, resources, launch.version)
                except StorageInUseError as error:
                    raise ProfileError(str(error)) from error

            app = create_app(host_factory=factory, frontend_dir=resources)
        else:
            app = await stack.enter_async_context(relay(profile))

        # 显式托管生命周期，让初始化异常能返回给桌面，停止后等待业务收尾。
        await stack.enter_async_context(app.router.lifespan_context(app))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            token = secrets.token_urlsafe(32)
            server = uvicorn.Server(uvicorn.Config(
                protect(app, token, port, local=profile.settings.mode == ConnectionMode.LOCAL),
                lifespan="off", access_log=False, log_config=None,
                ws="none", proxy_headers=False, timeout_graceful_shutdown=2,
            ))
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                while not server.started and not serving.done():
                    await asyncio.sleep(0.01)
                if not server.started:
                    await serving
                    raise ProfileError("本机连接未能启动。")
                if launch.connection is not None:
                    profile.save(root / "profile.bin")
                if profile.settings.mode == ConnectionMode.LOCAL:
                    record_index_route(app.state.host)
                threading.Thread(target=_wait_for_close, args=(server, update), daemon=True).start()
                Reply(
                    state="ready", settings=profile.settings, hasSecret=bool(profile.secret),
                    port=port, token=token, scope=profile.scope,
                    workspace=workspace.read_text(encoding="utf-8") if workspace.exists() else "",
                ).send()
                await serving
            finally:
                server.should_exit = True
                await serving
    if update.is_set() and profile.settings.mode == ConnectionMode.LOCAL:
        from .local import prepare_update
        await asyncio.to_thread(prepare_update, app.state.host)


def main() -> None:
    """不将第三方异常内容、表单原文或配置凭据回传到界面。"""
    previous = None
    bound = ""
    try:
        launch = Launch.model_validate_json(sys.stdin.buffer.readline())
        root = launch.root.resolve()
        root.mkdir(parents=True, exist_ok=True)
        workspace = root / "workspace.txt"
        if workspace.exists():
            bound = workspace.read_text(encoding="utf-8")
        previous = previous_profile(root / "profile.bin", launch.connection)
        profile = Profile.configure(launch.connection, previous) if launch.connection is not None else previous
        if profile is None:
            Reply(state="setup", workspace=bound).send()
            return
        asyncio.run(serve(launch, profile))
        return
    except ProfileError as error:
        message = str(error)
    except ValidationError as error:
        issue = error.errors(include_input=False)[0]
        message = "连接参数无效。" + issue["msg"].removeprefix("Value error, ")
    except (OSError, sqlite3.Error, ValueError, RuntimeError, ImportError, PersonalTaskStorageError, yaml.YAMLError) as error:
        message = "服务启动或关闭失败，请检查数据目录、依赖和配置。" + exception_diagnostic(error)
    Reply(
        state="error", message=message, workspace=bound,
        settings=previous.settings if previous else None, hasSecret=bool(previous and previous.secret),
    ).send()
    raise SystemExit(1)


if __name__ == "__main__":
    main()
