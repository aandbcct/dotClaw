"""个人 Hub 的唯一 HTTP 边界。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING
from urllib.parse import quote

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from .port import (
    ConversationResult, Disputed, FileResult, History, HubError, MemoryItem, NoCurrent,
    ReadRequest, ReadResult, RecallRequest, RecallResult, Receipt, SourceRequest,
    SourceResult, WriteRequest,
)

if TYPE_CHECKING:
    from dotclaw.config.settings import SharedMemoryConfig


class _Scope(BaseModel):
    app_id: str
    user_id: str
    agent_id: str


class _Identity(BaseModel):
    instance_id: str
    sdk_version: str
    scope: _Scope
    capabilities: list[str] = []


_ERRORS = {
    401: "unauthorized", 403: "unauthorized", 404: "not_found",
    409: "conflict", 422: "invalid_request",
}
_CURRENT = TypeAdapter(MemoryItem | NoCurrent | Disputed)


def _segment(value: str) -> str:
    if not value or value in (".", ".."):
        raise HubError("invalid_request")
    return quote(value, safe="")


class HubClient:
    def __init__(
        self, config: SharedMemoryConfig, *, token: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._identity = (config.instance_id, config.app_id, config.user_id, "")
        self._client = httpx.AsyncClient(
            base_url=str(config.base_url).rstrip("/") + "/",
            headers={"Authorization": f"Bearer {token}"} if token else {},
            timeout=httpx.Timeout(5, connect=2),
            transport=transport,
            trust_env=False,
        )
        self.on_reconnected: Callable[[], None] | None = None
        self._blocked = None if token else "unauthorized"
        self._connection: asyncio.Task[None] | None = None

    @property
    def connected(self) -> bool | None:
        """仅反映最近握手和调用证据，不为维护查询重新发起连接。"""
        connection = self._connection
        if self._blocked or connection is None:
            return False
        if not connection.done() or connection.cancelled():
            return None
        return connection.exception() is None

    async def _send(self, path: str, *, body=None, params=None, budget=5) -> bytes:
        try:
            async with asyncio.timeout(budget):
                response = await self._client.request(
                    "GET" if body is None else "POST", path, json=body, params=params,
                    timeout=httpx.Timeout(budget, connect=2),
                )
        except (httpx.RequestError, TimeoutError):
            raise HubError("unavailable") from None
        if not response.is_success:
            status = response.status_code
            if status >= 500 or status in (408, 429):
                raise HubError("unavailable")
            raise HubError(_ERRORS.get(status, "protocol_error"))
        return response.content

    async def _handshake(self) -> None:
        try:
            identity = _Identity.model_validate_json(await self._send("identity", budget=2))
            scope = identity.scope
            actual = identity.instance_id, scope.app_id, scope.user_id, scope.agent_id
            if actual != self._identity:
                raise HubError("identity_mismatch")
            if "shared_memory" not in identity.capabilities:
                raise HubError("unsupported")
            if self.on_reconnected:
                self.on_reconnected()
        except ValidationError:
            raise HubError("protocol_error") from None
        except HubError as exc:
            # 只有查回执本身的 404 才能作为同号补交依据。
            if exc.code == "not_found":
                raise HubError("unsupported") from None
            raise

    async def connect(self) -> None:
        if self._blocked:
            raise HubError(self._blocked)
        # 并发首用只发一次身份请求，单个等待者取消不能中断其他调用。
        if self._connection is None:
            self._connection = asyncio.create_task(self._handshake())
        connection = self._connection
        try:
            await asyncio.shield(connection)
        except HubError as exc:
            if not exc.retryable:
                self._blocked = exc.code
            if self._connection is connection:
                self._connection = None
            raise

    async def _request(self, path: str, decoder, *, body=None, params=None, budget=5):
        try:
            async with asyncio.timeout(budget):
                await self.connect()
                connection = self._connection
                try:
                    data = await self._send(path, body=body, params=params, budget=budget)
                except HubError as exc:
                    if exc.code == "unauthorized":
                        self._blocked = exc.code
                    if exc.retryable and connection is self._connection:
                        self._connection = None
                    raise
                return decoder(data)
        except TimeoutError:
            self._connection = None
            raise HubError("unavailable") from None
        except ValidationError:
            raise HubError("protocol_error") from None

    async def recall(self, request: RecallRequest) -> RecallResult:
        return await self._request(
            "recall", RecallResult.model_validate_json, body=request.model_dump(exclude_none=True),
        )

    async def read(self, request: ReadRequest) -> ReadResult:
        decoder = {
            "history": History.model_validate_json,
            "current": _CURRENT.validate_json,
            "exact": MemoryItem.model_validate_json,
        }[request.view]
        result = await self._request(
            f"memories/{_segment(request.memory_id)}", decoder,
            params=request.model_dump(exclude={"memory_id"}, exclude_none=True),
        )
        if request.view == "exact" and result.memory_id != request.memory_id:
            raise HubError("protocol_error")
        return result

    async def source(self, request: SourceRequest) -> SourceResult:
        params = request.model_dump(exclude={"source_id", "file_version"}, exclude_none=True)
        if request.file_version:
            result = await self._request(
                f"files/{_segment(request.file_version)}/passages",
                FileResult.model_validate_json, params=params,
            )
            if result.file_version != request.file_version:
                raise HubError("protocol_error")
            # 允许按可见性缩短摘录，但不能混入别页或越过所选范围。
            for item in result.items:
                start, end = item.span
                if (
                    (request.page is not None and item.page != request.page)
                    or (request.start is not None and (start < request.start or end > request.end))
                    or start < 0 or end <= start or len(item.content) > end - start
                ):
                    raise HubError("protocol_error")
        else:
            result = await self._request(
                f"conversations/{_segment(request.source_id)}",
                ConversationResult.model_validate_json, params=params,
            )
            if result.memory_id != request.source_id:
                raise HubError("protocol_error")
        return result

    async def submit(self, request: WriteRequest) -> Receipt:
        result = await self._request(
            "writes", Receipt.model_validate_json, body=request.model_dump(exclude_none=True),
            budget=10 if request.wait else 5,
        )
        if result.request_id != request.request_id:
            raise HubError("protocol_error")
        return result

    async def receipt(self, request_id: str) -> Receipt:
        result = await self._request(
            f"writes/{_segment(request_id)}", Receipt.model_validate_json,
        )
        if result.request_id != request_id:
            raise HubError("protocol_error")
        return result

    async def close(self) -> None:
        self._blocked = "unavailable"
        if self._connection and not self._connection.done():
            self._connection.cancel()
        await self._client.aclose()
