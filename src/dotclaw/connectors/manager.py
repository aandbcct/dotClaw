"""按服务独立安装、连接和撤权。只有设置页可改变授权。"""

import asyncio
from dataclasses import asdict, replace
from datetime import UTC, datetime
from urllib.parse import urlsplit
import json
from pathlib import Path
import re

from ..awareness.collector import Collector
from ..awareness.sources import SourceService
from ..common.resource_errors import ResourceCleanupError
from ..config.settings import Config
from ..mcp.client import McpClientState
from ..tools.capability import CapabilityRequest, ResourceKind
from ..tools.executor import ToolExecutor
from ..tools.policy import PolicyDecision
from . import catalog, desktop, feeds, mail, oauth, office, packages, personal
from .access import ACTOR
from .client import GITHUB, ConnectorTool, ManagedClient, build_client
from .contracts import ConnectorError, Spec
from .google_confirmation import GoogleConfirmations
from .store import Installation, PagePermission, Store
from .watches import Watches, grant_for

_MODULES = (mail, feeds, desktop, personal, office)
_NATIVE = {spec.id: module for module in _MODULES for spec in module.SPECS if spec.kind == "native"}
DIRECTORY = {spec.id: spec for spec in (
    GITHUB, *catalog.SPECS, *(s for module in _MODULES for s in module.SPECS),
)}


def _alias(spec: Spec, item: Installation) -> str:
    return f"dc_{spec.id}_{item.binding}"


class ConnectorManager:
    def __init__(self, config: Config, executor: ToolExecutor, sources: SourceService, collector: Collector):
        self.config = config
        self.executor = executor
        self.access = executor.connectors
        self.store = Store(sources.db_path)
        self.watches = Watches(sources, self.access)
        self.collector = collector
        self.records: dict[str, Installation] = {}
        self.clients: dict[str, ManagedClient] = {}
        self.errors: dict[str, str] = {}
        self.locks = {key: asyncio.Lock() for key in DIRECTORY}
        self.closing = False
        self.confirmations = GoogleConfirmations()
        self.pending_disabled: set[str] = set()
        self.migrated: set[str] = set()
        self.previews: dict[str, str] = {}
        self.access.exploration_page = self.exploration_page

    def exploration_page(self) -> Installation | None:
        """只核对已授予的固定页面，不将单次许可加入可持续读取的来源列表。"""
        item = self.records.get("webpage")
        client = self.clients.get("webpage")
        if (self.closing or not item or not item.enabled or not item.exploration
                or not client or not client.active or client.state != McpClientState.CONNECTED
                or client.server_name != _alias(DIRECTORY["webpage"], item)
                or item.exploration.url != item.values["url"] or urlsplit(item.values["url"]).query
                or not self.config.tools.mcp_enabled):
            return None
        grant = grant_for(DIRECTORY["webpage"], item, client.server_name)
        with self.access.preview(grant):
            if self.executor.granted_mcp_handler(grant) is None:
                return None
        return item

    async def start(self, preferences: Path | None = None) -> None:
        # 旧版通用工具开关在宿主启动后才装载。先迁移关闭标记，不能让采集器抢跑。
        if preferences and preferences.exists():
            try:
                payload = json.loads(preferences.read_text(encoding="utf-8"))
                if not isinstance(payload, dict) or not isinstance(payload.get("disabled_tools", []), list):
                    raise ValueError
                custom = {s.name for s in self.config.tools.mcp_servers}
                self.pending_disabled = {name for name in payload.get("disabled_tools", [])
                                         if isinstance(name, str) and is_managed_name(name)
                                         and name.split(".")[1] not in custom}
            except (OSError, ValueError):
                self.errors = {key: "无法核对旧工具开关，请修复本机设置后重启" for key in DIRECTORY}
                return

        async def restore(spec: Spec) -> None:
            try:
                item = self.store.load(spec.id)
                if item:
                    self.records[spec.id] = item
                    prefix = "mcp." + _alias(spec, item) + "."
                    disabled = {name for name in self.pending_disabled if name.startswith(prefix)}
                    if disabled:
                        item = item.model_copy(update={"disabled_tools": tuple(sorted(disabled.union(item.disabled_tools)))})
                        # 即使首次迁移写盘失败，同一进程内重连也只能沿用收紧后的授权。
                        self.records[spec.id] = item
                        self.store.save(spec.id, item)
                        self.migrated.update(disabled)
                        self.pending_disabled.difference_update(disabled)
                    if item.enabled:
                        await self._open(spec, item, "restore")
            except (ConnectorError, OSError) as error:
                await self._close(spec.id)
                self.errors[spec.id] = str(error) if isinstance(error, ConnectorError) else "无法读取本机授权"

        await asyncio.gather(*(restore(spec) for spec in DIRECTORY.values()))

    async def shutdown(self) -> None:
        self.closing = True
        for key, lock in self.locks.items():
            async with lock:
                await self._close(key)

    def _save(self, key: str, item: Installation) -> None:
        self.store.save(key, item)
        self.records[key] = item

    def _policy(self, alias: str) -> bool:
        tools = self.config.tools
        if (not tools.mcp_enabled or ACTOR not in self.config.rbac.bindings
                or any(s.name == alias for s in tools.mcp_servers)):
            raise ConnectorError("请检查 MCP 总开关、服务名称和个人助理身份")
        scope = self.executor._agent_scope(ACTOR)
        request = CapabilityRequest(kind=ResourceKind.MCP_CONNECT, profile="mcp.connect", server=alias)
        allowed = replace(scope, allowed_mcp_servers=[*scope.allowed_mcp_servers, alias])
        if (self.executor.policy_engine.evaluate([request], allowed).decision is not PolicyDecision.ALLOW
                or scope.agent_rules.get("mcp.connect", PolicyDecision.ALLOW) is not PolicyDecision.ALLOW
                or scope.decision("mcp.call") is PolicyDecision.DENY):
            raise ConnectorError("当前策略不允许个人助理连接或调用此服务")
        return scope.global_rules.get("mcp.call", PolicyDecision.ASK) is PolicyDecision.ASK

    async def _install(self, spec: Spec, values: dict[str, str], write_enabled: bool) -> Installation:
        fields = oauth.fields(spec)
        if (values.keys() - {f.key for f in fields} or (write_enabled and not spec.writes)
                or any(f.required and not values.get(f.key, "").strip() for f in fields)
                or any(len(v) > 16384 or any(c in v for c in "\0\r\n") for v in values.values())):
            raise ConnectorError("请检查连接参数和写入范围")
        values = {k: v for k, v in values.items() if v}
        if spec.id == "github" and (not re.fullmatch("[a-zA-Z0-9-]+", values["owner"])
                                    or not re.fullmatch(r"[a-zA-Z0-9_.-]+", values["repo"])
                                    or values["repo"] in (".", "..")):
            raise ConnectorError("请分别填写仓库所有者和仓库名")
        item = Installation(values=values, write_enabled=write_enabled, version=spec.package)
        self._policy(_alias(spec, item))
        values = await oauth.authorize(spec, values, write_enabled)
        item = item.model_copy(update={"values": values})
        self._validate(spec, item)
        return item

    @staticmethod
    def _validate(spec: Spec, item: Installation) -> None:
        if (any(f.required and not item.values.get(f.key) for f in spec.fields)
                or (item.write_enabled and not spec.writes)):
            raise ConnectorError("服务所需授权已变化，请重新授权")
        if spec.kind == "native":
            _NATIVE[spec.id].validate(spec.id, item.values)

    async def _open(self, spec: Spec, item: Installation, action: str) -> None:
        key, alias = spec.id, _alias(spec, item)
        global_approval = self._policy(alias)
        self._validate(spec, item)
        client, server = await build_client(spec, item, alias, self.config.tools.mcp_global,
                                            _NATIVE.get(key), self.store, action)

        def persist(values: dict[str, str]) -> None:
            current = self.records.get(key)
            if current and current.binding == item.binding and current.enabled:
                self._save(key, current.model_copy(update={"values": values}))

        client.save_tokens = persist
        if key.startswith("google_"):
            client.confirmations = self.confirmations
            client.elicitation_callback = self.confirmations.elicitation_callback
            server.tool_timeout = max(130, client.get_tool_timeout())
        try:
            if not await client.connect():
                raise ConnectorError("无法连接，请核对服务状态、授权和运行环境后重连")
            handlers = [ConnectorTool(client, info, global_approval) for info in client.tools if info.name in client.allowed]
            handlers = [h for h in handlers if h.name not in self.config.tools.disabled_tools
                        and h.name not in item.disabled_tools]
            names = tuple(h.name for h in handlers)
            registry = self.executor.registry
            if not names or len(set(names)) != len(names) or set(names).intersection(registry.all_names()):
                raise ConnectorError("没有匹配的可用工具或工具名冲突，请检查服务版本和禁用设置")
            if spec.package and action in ("install", "update"):
                packages.activate(self.store.root, spec, server.command, server.args[:len(server.args) - len(spec.args)])
            # 恢复来源需要本地工具定义。全部恢复成功前禁止从其他运行发出调用。
            client.active = False
            for handler in handlers:
                registry.register(handler)
            self.clients[key] = client
            self.access.servers[alias] = server
            self.access.tools[alias] = names
            if item.source_id and spec.watch:
                grant = grant_for(spec, item, alias)
                await self.watches.switch(grant, item.source_id, resume=True)
                self.access.grants[alias] = grant
            client.active = True
            self.errors.pop(key, None)
        finally:
            if key not in self.clients:
                await client.shutdown()
            elif not client.active:
                await self._close(key)

    async def _close(self, key: str) -> None:
        client = self.clients.pop(key, None)
        if not client:
            return
        alias = client.server_name
        client.active = False
        self.previews.pop(key, None)
        self.confirmations.cancel(key)
        self.access.grants.pop(alias, None)
        self.access.servers.pop(alias)
        for name in self.access.tools.pop(alias):
            self.executor.registry.unregister(name)
        try:
            await client.shutdown()
        except ResourceCleanupError:
            self.errors[key] = "已撤销访问，服务退出异常，请检查本机进程"

    async def list_items(self) -> list[dict]:
        return [await self._describe(spec) for spec in DIRECTORY.values()]

    async def _describe(self, spec: Spec) -> dict:
        key = spec.id
        item, client = self.records.get(key), self.clients.get(key)
        detail = self.errors.get(key, "")
        source = None
        if item and item.source_id:
            try:
                source = await self.watches.status(_alias(spec, item), item.source_id)
            except ConnectorError as error:
                detail = str(error)
        if detail:
            state = "failed"
        elif not item:
            state = "available"
        elif not item.enabled:
            state = "disconnected"
        elif not client:
            state = "connecting"
        elif client.state != McpClientState.CONNECTED:
            state, detail = "failed", "连接已中断，请重连"
        else:
            state = "connected"
            if spec.kind == "native":
                detail = "本机工具已就绪，首次读取时验证实际服务或文件。"
        if source:
            source.pop("version")
            source["status"] = {"baselining": "正在建立基线", "blocked": "已阻塞", "stopped": "已停止",
                                "active": "运行中"}[source["status"]] if state == "connected" else "已暂停"
        return dict(id=key, name=spec.name, category=spec.category, description=spec.description,
                    kind=spec.kind, help_url=spec.help_url, fields=[asdict(f) for f in oauth.fields(spec)],
                    can_write=bool(spec.writes), can_watch=bool(spec.watch), state=state, detail=detail,
                    disabled_tools=list(item.disabled_tools) if item else [],
                    tools=[n for n in self.access.tools.get(client.server_name, ()) if self.executor.registry.is_enabled(n)] if client else [],
                    write_enabled=bool(item and item.write_enabled), watch_enabled=bool(item and item.source_id),
                    exploration_subject=item.exploration.subject if item and item.exploration else None,
                    page_binding=item.binding if key == "webpage" and item else None,
                    page_url=item.values["url"] if key == "webpage" and item and not urlsplit(item.values["url"]).query else None,
                    source=source)

    async def change(self, key: str, action: str, *, values: dict[str, str] | None = None,
                     write_enabled: bool = False, preview_ref: str = "", page_binding: str = "",
                     subject: str = "") -> dict:
        if key not in DIRECTORY:
            raise ConnectorError("未找到内置服务")
        async with self.locks[key]:
            if self.closing:
                raise ConnectorError("宿主正在关闭")
            spec, item = DIRECTORY[key], self.records.get(key)
            extra = {}
            if action == "uninstall":
                await self._close(key)
                self.store.remove(key)
                self.records.pop(key, None)
                self.errors.pop(key, None)
                if spec.package:
                    try:
                        await packages.uninstall(self.store.root, spec)
                    except ConnectorError as error:
                        self.errors[key] = str(error)
            elif action in ("install", "reconnect", "update"):
                if action == "install":
                    item = await self._install(spec, values or {}, write_enabled)
                elif not item or (action == "update" and not spec.package):
                    raise ConnectorError("请先安装对应服务")
                elif action == "reconnect":
                    item = item.model_copy(update={"enabled": True})
                elif not item.enabled:
                    raise ConnectorError("更新需启动候选服务核验工具，请先重新连接")
                self._save(key, item)
                await self._close(key)
                try:
                    await self._open(spec, item, action)
                except ConnectorError as error:
                    await self._close(key)
                    self.errors[key] = str(error)
            elif item and action == "disconnect":
                self._save(key, item.model_copy(update={"enabled": False, "exploration": None}))
                self.errors.pop(key, None)
                await self._close(key)
            elif key == "webpage" and item and action in ("explore", "unexplore"):
                if page_binding != item.binding:
                    raise ConnectorError("页面已替换，请刷新后重新确认")
                permission = None
                if action == "explore":
                    if (item.exploration or not self.config.scheduler.enabled or key not in self.clients
                            or urlsplit(item.values["url"]).query or not 2 <= len(subject.strip()) <= 40):
                        raise ConnectorError("请开启调度、连接不带查询参数的公开页面并填写页面主题")
                    permission = PagePermission(url=item.values["url"], subject=subject.strip(),
                                                since=datetime.now(UTC).isoformat())
                self._save(key, item.model_copy(update={"exploration": permission}))
            elif item and spec.watch:
                extra = await self._watch(spec, item, action, preview_ref)
            else:
                raise ConnectorError("当前连接不支持此操作")
            return await self._describe(spec) | extra

    async def _watch(self, spec: Spec, item: Installation, action: str, ref: str) -> dict:
        key, alias = spec.id, _alias(spec, item)
        grant = grant_for(spec, item, alias)
        if action == "unwatch" and item.source_id:
            self._save(key, item.model_copy(update={"source_id": None}))
            self.access.grants.pop(alias, None)
            if alias in self.access.servers:
                try:
                    await self.watches.switch(grant, item.source_id, resume=False)
                except ConnectorError:
                    # 撤权已经持久化，失效来源下次到期只会被标记为阻塞，不再发出请求。
                    return {"detail": "持续授权已撤销，来源不可访问，停止状态未同步"}
            return {}
        if (item.source_id or key not in self.clients or action not in ("preview", "watch")
                or (action == "watch" and not ref)):
            raise ConnectorError("请先连接服务并完成试读，已有来源需先停止")
        if action == "preview":
            self.previews.pop(key, None)
            preview = await self.watches.confirm(grant, None)
            self.previews[key] = preview["preview_ref"]
            return preview
        if self.previews.get(key) != ref:
            raise ConnectorError("请在当前连接重新试读")
        if not self.config.scheduler.enabled:
            raise ConnectorError("请先开启调度器，再确认持续读取")
        receipt = await self.watches.confirm(grant, ref)
        self._save(key, item.model_copy(update={"source_id": receipt["id"]}))
        self.access.grants[alias] = grant
        self.previews.pop(key, None)
        await self.collector.wake()
        return {}


def is_managed_name(name: str) -> bool:
    match = re.fullmatch(r"mcp\.dc_([a-z0-9_]+)_[0-9a-f]{16}\.[a-zA-Z0-9_]+", name)
    return bool(match and match[1] in DIRECTORY)
