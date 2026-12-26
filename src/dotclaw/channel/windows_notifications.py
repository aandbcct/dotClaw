"""同进程 Windows 原生通知投递适配器。"""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

if TYPE_CHECKING:
    from windows_toasts import InteractableWindowsToaster


APPLICATION_ID = "dotClaw.PersonalAssistant"
APPLICATION_NAME = "dotClaw"


class WindowsNotificationDelivery:
    """在单一后台线程中注册 AUMID 并同步投递原生通知。"""

    def __init__(self, web_origin: str, *, desktop_activation: bool = False) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Windows 原生通知只能在 Windows 后端启用")

        parsed = urlsplit(web_origin)
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.hostname not in {"localhost", "127.0.0.1"}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("web_origin 必须是无路径的 localhost 或 127.0.0.1 HTTP(S) origin")
        port = parsed.port
        authority = parsed.hostname if port is None else f"{parsed.hostname}:{port}"
        self._web_origin = f"{parsed.scheme}://{authority}"
        self._desktop_activation = desktop_activation
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dotclaw-windows-toast")
        try:
            self._toaster: InteractableWindowsToaster = self._executor.submit(self._initialize_toaster).result()
        except Exception:
            self._executor.shutdown(wait=True)
            raise

    def _initialize_toaster(self) -> InteractableWindowsToaster:
        from windows_toasts import InteractableWindowsToaster
        from windows_toasts.register_hkey_aumid import register_hkey

        application_id = "app.dotclaw.desktop" if self._desktop_activation else APPLICATION_ID
        register_hkey(application_id, APPLICATION_NAME)
        return InteractableWindowsToaster(APPLICATION_NAME, application_id)

    def deliver(self, notification_id: int, title: str, body: str, url: str) -> None:
        """仅接受由配置 origin 和本次通知 ID 确定的本机回复 URL。"""
        if type(notification_id) is not int or notification_id <= 0:
            raise ValueError("notification_id 必须是正整数")
        assistant_url = f"{self._web_origin}/?workspace=assistant&notification={notification_id}"
        parsed = urlsplit(url)
        query = parse_qs(parsed.query, strict_parsing=True)
        background_url = (
            parsed.scheme in {"http", "https"}
            and f"{parsed.scheme}://{parsed.netloc}" == self._web_origin
            and parsed.path == "/"
            and parsed.fragment == ""
            and set(query) == {"workspace", "job", "execution"}
            and query["workspace"] == ["background"]
            and len(query["job"]) == 1
            and len(query["execution"]) == 1
            and bool(query["job"][0])
            and bool(query["execution"][0])
        )
        if url != assistant_url and not background_url:
            raise ValueError("原生通知 URL 必须与受信 origin 和通知目标完全匹配")
        # 桌面端只传通知编号，点击时从原宿主重读种类和当前权限。
        target = f"dotclaw://notification/{notification_id}" if self._desktop_activation else url
        self._executor.submit(self._deliver_on_worker, title, body, target).result()

    def _deliver_on_worker(self, title: str, body: str, url: str) -> None:
        from windows_toasts import Toast

        toast = Toast(text_fields=[title, body], launch_action=url)
        self._toaster.show_toast(toast)

    def close(self) -> None:
        """等待单线程执行器退出；PyWinRT 在该线程结束时释放其 MTA。"""
        self._executor.shutdown(wait=True)
