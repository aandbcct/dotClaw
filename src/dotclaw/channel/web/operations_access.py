"""运行维护及其站内通知使用同一条本机授权边界。"""

from fastapi import Request

from .connectors import _local


def maintenance_access(request: Request) -> bool:
    """桌面标记只能由受保护的服务端入口注入。普通浏览器须同时满足三项条件。"""
    if request.scope.get("dotclaw.local_desktop") is True:
        return True
    if (request.headers.getlist("x-dotclaw-operations") != ["1"]
            or len(request.headers.getlist("host")) != 1
            or len(request.headers.getlist("origin")) > 1
            or len(request.headers.getlist("sec-fetch-site")) > 1
            or any(name == "forwarded" or name.startswith("x-forwarded-") for name in request.headers)):
        return False
    try:
        return (_local(request) and request.url.username is None and request.url.password is None
                and request.url.netloc == request.headers["host"]
                and (request.url.port is None or request.url.port > 0))
    except ValueError:
        return False
