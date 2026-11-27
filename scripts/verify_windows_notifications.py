"""手工验证 Windows-Toasts 的原生通知与验证 AUMID 清理。"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit


VERIFICATION_AUMID = "dotClaw.PersonalAssistant.Verification"
VERIFICATION_DISPLAY_NAME = "dotClaw Personal Assistant Verification"


def main() -> int:
    parser = argparse.ArgumentParser(description="发送一条明确标记的 Windows 开发验证通知")
    parser.add_argument("origin", nargs="?", help="dotClaw 本地 Web origin，例如 http://127.0.0.1:8765")
    parser.add_argument("notification_id", nargs="?", type=int, help="人工验证用通知 ID")
    parser.add_argument("--cleanup", action="store_true", help="只清理独立的验证 AUMID")
    args = parser.parse_args()

    if sys.platform != "win32":
        parser.error("此验证入口只能在 Windows 上运行")
    if args.cleanup and (args.origin is not None or args.notification_id is not None):
        parser.error("--cleanup 不接受 origin 或 notification_id")
    if not args.cleanup and (args.origin is None or args.notification_id is None):
        parser.error("发送通知时必须提供 origin 和 notification_id")
    if not args.cleanup and args.notification_id <= 0:
        parser.error("notification_id 必须是正整数")

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="dotclaw-toast-verification") as executor:
        if args.cleanup:
            executor.submit(_cleanup_verification_aumid).result()
        else:
            executor.submit(_send_verification_toast, args.origin, args.notification_id).result()
    return 0


def _send_verification_toast(origin: str, notification_id: int) -> None:
    from windows_toasts import InteractableWindowsToaster, Toast
    from windows_toasts.register_hkey_aumid import register_hkey

    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError("origin 必须是 localhost 或 127.0.0.1 的 HTTP(S) 地址")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment or parsed.username is not None:
        raise ValueError("origin 只能包含 scheme、localhost、port")

    register_hkey(VERIFICATION_AUMID, VERIFICATION_DISPLAY_NAME)
    toaster = InteractableWindowsToaster(VERIFICATION_DISPLAY_NAME, VERIFICATION_AUMID)
    url = f"{origin.rstrip('/')}/?workspace=assistant&notification={notification_id}"
    toast = Toast(["开发验证通知", f"通知 ID：{notification_id}；点击应打开 dotClaw 助理。"], launch_action=url)
    toaster.show_toast(toast)
    print(f"已调用 Windows-Toasts；请确认弹窗、通知中心历史和点击目标：{url}")


def _cleanup_verification_aumid() -> None:
    from windows_toasts.register_hkey_aumid import unregister_hkey

    unregister_hkey(VERIFICATION_AUMID)
    print("已清理独立验证 AUMID；正式 dotClaw AUMID 未触碰。")


if __name__ == "__main__":
    raise SystemExit(main())
