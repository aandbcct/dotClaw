"""当前宿主内独立授予个人助理的连接权限，不修改配置文件或共享角色。"""

from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Callable, Iterator

from ..config.settings import McpServerConfig, ReadGrant
from .store import Installation


ACTOR = "personal-assistant"


class ConnectorAccess:
    """连接和工具按实例绑定，试读授权只在当前异步调用中生效。"""

    def __init__(self) -> None:
        self.exploration_page: Callable[[], Installation | None] = lambda: None
        self.servers: dict[str, McpServerConfig] = {}
        self.tools: dict[str, tuple[str, ...]] = {}
        self.grants: dict[str, ReadGrant] = {}
        self._preview = ContextVar[ReadGrant | None]("connector_preview", default=None)

    def names(self, actor: str) -> tuple[str, ...]:
        if actor != ACTOR:
            return ()
        return tuple(name for names in self.tools.values() for name in names)

    def aliases(self, actor: str) -> tuple[str, ...]:
        return tuple(self.servers) if actor == ACTOR else ()

    def reads(self) -> tuple[ReadGrant, ...]:
        preview = self._preview.get()
        active = tuple(self.grants.values())
        return (*active, preview) if preview is not None else active

    @contextmanager
    def preview(self, grant: ReadGrant) -> Iterator[None]:
        token = self._preview.set(grant)
        try:
            yield
        finally:
            self._preview.reset(token)
