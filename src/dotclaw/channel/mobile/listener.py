"""嵌入本机 Web 生命周期的独立移动 HTTPS 端口。"""

from __future__ import annotations

import asyncio
from ipaddress import IPv4Address
import logging
from pathlib import Path
import socket
import sqlite3

import uvicorn

from ...bootstrap.application_host import ApplicationHost
from .boundary import NETWORKS
from .devices import Devices, MobileError
from .identity import tls_identity

logger = logging.getLogger(__name__)


class MobileAccess:
    """监听器只与原 Web 共享主机和运行任务集合，不接管进程信号或调度。"""

    def __init__(self, host: ApplicationHost, tasks: set[asyncio.Task[None]],
                 directory: Path, port: int = 8766) -> None:
        self.devices = Devices(directory)
        self._host = host
        self._tasks = tasks
        self._port = port
        self._server: uvicorn.Server | None = None
        self._loop: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self.url: str | None = None
        self.error: str | None = None
        self._damaged = False

    async def restore(self) -> None:
        try:
            self.devices.load()
        except (OSError, sqlite3.Error, ValueError) as exc:
            logger.error("移动绑定资料无法载入，已停用（%s）", type(exc).__name__)
            self._damaged = True
            self.error = "绑定资料异常，移动访问已停用"
            return
        if self.devices.address:
            try:
                await self.configure(self.devices.address)
            except (ValueError, MobileError):
                self.error = "已保存的局域网地址无效，请重新选择"

    async def configure(self, address: str | None) -> None:
        """先收回旧监听，启动失败保持普通 Web 和 CLI 可用。"""
        # 手机视图复用 web 包的活动投影，延后装配以避开 Web 包入口的循环导入。
        from .api import create_mobile_app

        async with self._lock:
            if self._damaged:
                raise MobileError(503, "unavailable", "请先修复本机移动绑定资料")
            if address is not None:
                ip = IPv4Address(address)
                if not any(ip in net for net in NETWORKS):
                    raise MobileError(400, "invalid_address", "请选择本机局域网 IPv4 地址")
                if self.url and self.devices.address == address:
                    return
            await self._stop()
            self.error = None
            if address is None:
                if self.devices.pin:
                    self.devices.configure(self.devices.pin, None)
                return
            try:
                context, pin = tls_identity(self.devices.directory, ip, self.devices.pin)
                # 保存身份后才尝试监听，端口被占用时也可沿用原身份重试。
                self.devices.configure(pin, None)
                app = create_mobile_app(self._host, self.devices, self._tasks)
                # 前台每 15 秒同步。留出两轮余量，避免手机拿上次的空闲连接发送时恰逢服务端关闭。
                config = uvicorn.Config(app, lifespan="off", ws="none", proxy_headers=False,
                                        access_log=False, log_config=None, timeout_keep_alive=45,
                                        timeout_graceful_shutdown=2)
                config.load()
                config.ssl = context
                server = uvicorn.Server(config)
                # 显式管理启动和关闭，跳过 serve() 的进程信号捕获。
                server.lifespan = config.lifespan_class(config)
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    sock.bind((address, self._port))
                    # 自行绑定，避免嵌入的服务器因地址被占用而退出整个宿主。
                    await server.startup(sockets=[sock])
                except (OSError, ValueError, asyncio.CancelledError):
                    sock.close()
                    raise
                self._server = server
                self._loop = asyncio.create_task(server.main_loop(), name="mobile-https")
                self.devices.configure(pin, address)
                self.url = f"https://{address}:{sock.getsockname()[1]}"
            except (OSError, ValueError, sqlite3.Error) as exc:
                await self._stop()
                self.error = "移动访问未启动，请检查网卡、端口、绑定资料和主机私钥"
                logger.error("移动访问启动失败（%s）", type(exc).__name__)

    async def _stop(self) -> None:
        self.url = None
        self.devices.invalidate()
        if self._server and self._loop:
            self._server.should_exit = True
            await self._loop
            # 不等待已停用设备的 TLS 长连接主动发回关闭确认。
            for listener in self._server.servers:
                listener.close()
                listener.abort_clients()
            await self._server.shutdown()
            self._loop = None
            self._server = None

    async def close(self) -> None:
        async with self._lock:
            await self._stop()
            self.devices.close()
