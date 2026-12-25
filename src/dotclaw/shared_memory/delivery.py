"""运行中与终态恢复共用同号投递规则。"""

from collections.abc import Awaitable, Callable

from dotclaw.config.settings import SharedMemoryConfig

from .port import HubError, Receipt, SharedMemoryPort, WriteRequest


def target_for(config: SharedMemoryConfig) -> dict:
    return {key: getattr(config, key) for key in ("instance_id", "app_id", "user_id", "client_id")}


def check_target(config: SharedMemoryConfig, target: dict) -> None:
    if target != target_for(config):
        raise HubError("identity_mismatch")


async def deliver(
    hub: SharedMemoryPort, config: SharedMemoryConfig, target: dict, request: WriteRequest | str,
    *, sent: bool = False, cancelled: bool = False, retry_failed: bool = False,
    before_submit: Callable[[], Awaitable[WriteRequest]] | None = None,
) -> Receipt:
    """已发先查，取消只查，只有原库缺号或允许重排的失败能补交一次。"""
    check_target(config, target)
    request_id = request if isinstance(request, str) else request.request_id
    if cancelled:
        return await hub.receipt(request_id)
    if sent:
        try:
            receipt = await hub.receipt(request_id)
        except HubError as exc:
            if exc.code != "not_found":
                raise
        else:
            if not (retry_failed and receipt.status == "failed" and receipt.retryable):
                return receipt
    if isinstance(request, str):
        # 待交接的运行只存请求号。原库可连且确定需要写时才构建正文。
        assert before_submit is not None
        if not sent:
            await hub.connect()
        request = await before_submit()
        if request.request_id != request_id:
            raise HubError("invalid_request")
    return await hub.submit(request)
