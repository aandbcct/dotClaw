"""单次运行的隔离页面。受控站点须显式声明业务动作及专用端点。"""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from ipaddress import ip_address
import json
from pathlib import Path
import re
import secrets
import socket


class BrowserError(Exception):
    """可直接展示的拒绝或读取失败。"""


class BrowserUncertain(Exception):
    """点击可能已生效，不能据此重试。"""


_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}")
_ORIGIN = re.compile(r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_PATH = re.compile(r"/(?:[a-zA-Z0-9_-][a-zA-Z0-9_.-]*/)*(?:[a-zA-Z0-9_-][a-zA-Z0-9_.-]*)?")
_FIXTURE = {"keyword": "fill", "order": "select", "filter": "click", "next": "click"}
_IMPACT = {"favorite": False, "delete": True}
_READER = Path(__file__).with_name("snapshot.js").read_text(encoding="utf-8")


def validate_sites(sites: dict[str, dict]) -> None:
    """只接收精确来源、路径及内置协议，配置不能传入选择器或修改风险。"""
    if not isinstance(sites, dict):
        raise ValueError("浏览器站点须为映射")
    origins = set()
    for name, rule in sites.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name) or name == "fixture":
            raise ValueError("浏览器站点名称无效")
        if not isinstance(rule, dict) or rule.keys() - {"origin", "paths", "controls", "actions"}:
            raise ValueError("浏览器站点规则无效")
        origin, paths, controls = rule.get("origin"), rule.get("paths"), rule.get("controls", {})
        if (not isinstance(origin, str) or not _ORIGIN.fullmatch(origin)
                or origin.endswith((".local", ".localhost", ".internal"))
                or origin in origins or len(origin) > 261):
            raise ValueError("浏览器站点须有唯一的公开 HTTPS 来源")
        origins.add(origin)
        if not isinstance(paths, list) or not paths or any(
            not isinstance(path, str) or not _PATH.fullmatch(path) for path in paths
        ):
            raise ValueError("浏览器站点须列出精确路径")
        if not isinstance(controls, dict) or len(controls) > 40 or any(
            not isinstance(key, str) or not _NAME.fullmatch(key)
            or action not in ("click", "fill", "select") for key, action in controls.items()
        ):
            raise ValueError("浏览器只读控件规则无效")
        actions = rule.get("actions", {})
        if not isinstance(actions, dict) or any(
            action not in _IMPACT or not isinstance(path, str) or not _PATH.fullmatch(path)
            or path in paths for action, path in actions.items()
        ) or len(set(actions.values())) != len(actions):
            raise ValueError("业务动作须使用独立的同源提交路径")


class BrowserSession:
    """调用方串行访问，一个实例只持有一个活动页面。"""

    def __init__(self, sites: dict[str, dict] | None = None):
        self._sites = {} if sites is None else sites
        validate_sites(self._sites)
        self.site = ""
        self._stack = AsyncExitStack()
        self._page = None
        self._errors = (OSError, TimeoutError)
        self._revision = ""
        self._seen = {}
        self._sequence = 0
        self._pending = None
        self._before_update = None
        self._truncated = False

    @asynccontextmanager
    async def _reading(self):
        # 驱动报错可能包含本地路径、页面片段和请求信息。
        try:
            yield
        except self._errors:
            raise BrowserError("浏览器操作失败，请检查安装、站点限制或重新观察") from None

    async def _route(self, route):
        request = route.request
        if request.method == "POST" and self._pending is not None:
            url, body, done = self._pending
            if (request.url == url and request.resource_type == "fetch"
                    and request.frame == self._page.main_frame and request.frame.url == self._data["source"]
                    and request.post_data_buffer == body and not done.done()):
                # 在任何等待前消费单项许可。重新构造请求，不转发页面提供的头或其他参数。
                self._pending = None
                try:
                    response = await self._page.context.request.post(
                        url, data=body, headers={"Content-Type": "application/json"},
                        max_redirects=0, max_retries=0, timeout=5000,
                    )
                    success = response.status == 200 and await response.body() == b"ok:" + body
                except self._errors:
                    success = False
                if not done.done():
                    done.set_result(success)
                if success:
                    await route.fulfill(status=200, body=b"ok:" + body)
                else:
                    await route.abort()
                return
        if (request.method != "GET" or request.url not in self._allowed
                or request.resource_type not in {"document", "stylesheet", "script", "image", "font", "fetch", "xhr"}
                or (request.is_navigation_request() and request.frame.parent_frame is not None)):
            await route.abort()
            return
        # 不让浏览器自动跟随重定向，避免后续跳转绕过路由检查。
        try:
            response = await route.fetch(max_redirects=0, timeout=8000)
        except self._errors:
            await route.abort()
            return
        if not response.ok or "attachment" in response.headers.get("content-disposition", "").lower():
            await route.abort()
        else:
            await route.fulfill(response=response)

    async def open(self, url: str) -> dict:
        if self._page is not None:
            raise BrowserError("请先关闭已有页面")
        self._allowed = set()
        if url == "fixture":
            site, controls = "fixture", _FIXTURE
        else:
            for site, rule in self._sites.items():
                allowed = {rule["origin"] + path for path in rule["paths"]}
                if url in allowed:
                    self._allowed = allowed
                    controls = rule.get("controls", {})
                    break
            else:
                raise BrowserError("仅可打开 fixture 或已配置的 HTTPS 路径")
            async with self._reading():
                records = await asyncio.get_running_loop().getaddrinfo(
                    rule["origin"][8:], 443, type=socket.SOCK_STREAM
                )
            if any(not ip_address(record[4][0]).is_global or ip_address(record[4][0]).is_multicast
                   for record in records):
                raise BrowserError("站点解析到非公开地址")
        try:
            from playwright.async_api import Error, async_playwright
        except ImportError:
            raise BrowserError("缺少浏览器可选依赖 Playwright") from None
        self._errors = (Error, OSError, TimeoutError)
        async with self._reading(), AsyncExitStack() as stack:
            driver = await stack.enter_async_context(async_playwright())
            browser = await driver.chromium.launch()
            stack.push_async_callback(browser.close)
            context = await browser.new_context(
                offline=site == "fixture", accept_downloads=False, service_workers="block"
            )
            stack.push_async_callback(context.close)
            context.set_default_timeout(5000)
            # 页面级规则优先，弹窗的首次请求只会命中上下文的拒绝规则。
            async def deny(route):
                await route.abort()

            async def deny_socket(ws):
                await ws.close()

            await context.route("**/*", deny)
            await context.route_web_socket("**/*", deny_socket)
            self._page = await context.new_page()
            await self._page.route("**/*", self._route)
            context.on("page", lambda popup: popup.close())
            self._page.on("download", lambda download: download.cancel())
            self.site, self._controls = site, controls
            if site == "fixture":
                await self._page.set_content(Path(__file__).with_name("session.html").read_text(encoding="utf-8"))
            else:
                await self._page.goto(url, wait_until="domcontentloaded")
            snapshot = await self.observe()
            self._stack = stack.pop_all()
            return snapshot

    async def close(self) -> None:
        self._page = None
        self.site = self._revision = ""
        self._seen.clear()
        self._sequence = 0
        self._pending = self._before_update = None
        self._truncated = False
        async with self._reading():
            await self._stack.aclose()

    async def _read(self) -> dict:
        if self._page is None:
            raise BrowserError("没有活动页面")
        fixture = self.site == "fixture"
        async with self._reading():
            url = self._page.url
            if (fixture and url != "about:blank") or (not fixture and url not in self._allowed):
                raise BrowserError("页面来源已改变")
            actions = _IMPACT if fixture else self._sites[self.site].get("actions", {})
            data = await self._page.evaluate(_READER, {
                "controls": self._controls, "fixture": fixture, "actions": list(actions),
            })
            # 仅保留结构角色与公开标题，不输出输入框值、链接属性或原始无障碍树。
            tree = await self._page.locator("body").aria_snapshot()
            roles = []
            for line in tree.splitlines():
                match = re.fullmatch(
                    r'( *)- (heading|main|navigation|article|region|list|listitem|table|row|cell|link|button)'
                    r'(?: "([^"]{1,100})")?(?: \[level=\d\])?:?', line,
                )
                if not match:
                    continue
                indent, role, name = match.groups()
                if name and re.search(r"(?i)password|token|secret|bearer|cookie|密码|验证码|密钥|@|://|[\w-]{24,}", name):
                    name = None
                roles.append(" " * min(len(indent), 12) + role + (" " + name if name else ""))
                if len(roles) == 60:
                    break
            data["accessibility"] = "\n".join(roles)[:2000]
            for link in data["links"]:
                if link["url"] in self._allowed:
                    data["elements"].append({"action": "click", "label": link["title"],
                                             "url": link["url"], "disabled": False})
            if self._page.url != url:
                raise BrowserError("页面正在跳转，请重新观察")
        return {**data, "source": "fixture" if fixture else url}

    async def observe(self) -> dict:
        self._revision = ""
        return self._snapshot(await self._read_update())

    async def _read_update(self) -> dict:
        data = await self._read()
        before = self._before_update
        if before is None or data["busy"]:
            return data
        if data["source"] != before["source"] or (data["version"] and data["version"] != before["version"]):
            self._before_update = None
        elif not before["version"]:
            # 页标移动会让原当前页链接重新进入候选，必须排除旧页的全部地址。
            old = {link["url"] for link in before["links"]}
            new = set(data["resultUrls"])
            if new - old:
                await asyncio.sleep(0.2)
                second = await self._read()
                if (not second["busy"] and second["source"] == data["source"]
                        and set(second["resultUrls"]) == new):
                    self._before_update = None
                return second
        return data

    def _snapshot(self, data: dict) -> dict:
        self._data = data
        self._sequence += 1
        self._revision = secrets.token_hex(16)
        self._refs = {secrets.token_hex(8): item for item in self._data["elements"]}
        elements = [
            {**item, "ref": ref} for ref, item in self._refs.items()
        ]
        snapshot = {**self._data, "site": self.site, "revision": self._revision,
                    "elements": elements, "observation": self._sequence}
        for key in ("documentTime", "nodes", "resultUrls"):
            del snapshot[key]
        snapshot["pending_update"] = self._before_update is not None or data["busy"]
        if snapshot["pending_update"]:
            snapshot["targets"] = [{**target, "actions": []} for target in data["targets"]]
        return snapshot

    async def _check(self, revision: str) -> None:
        if not self._revision or revision != self._revision or self._data != await self._read():
            raise BrowserError("页面或引用已失效，请重新观察")

    async def extract(self, revision: str) -> dict:
        await self._check(revision)
        if self._before_update is not None or self._data["busy"]:
            raise BrowserError("尚未确认新结果，请等待更新后重新观察")
        if self.site == "fixture" and not self._data["page"]:
            raise BrowserError("尚未筛选")
        links = self._data["links"]
        self._truncated |= self._data["truncated"]
        for link in links:
            if len(self._seen) == 200 and link["url"] not in self._seen:
                self._truncated = True
                break
            self._seen.setdefault(link["url"], {
                **link, "source": self._data["source"], "page": self._data["page"],
                "observation": self._sequence,
            })
        return {"site": self.site, "revision": revision, "source": self._data["source"],
                "current_count": len(links), "truncated": self._truncated,
                "results": list(self._seen.values())}

    async def _bound(self, locator, key: str):
        # 定位后核对节点，随后直接操作句柄，禁止自动改投替换节点。
        handle = await locator.element_handle()
        identity = await handle.evaluate(
            'node => node.isConnected && document[Symbol.for("dotclaw.browser.nodes")]?.get(node)'
        )
        if identity != self._data["nodes"][key]:
            await handle.dispose()
            raise BrowserError("页面节点已替换，请重新观察")
        return handle

    async def act(self, revision: str, ref: str, action: str, value: str) -> dict:
        await self._check(revision)
        if action in ("back", "scroll"):
            if ref or (action == "back" and value) or (action == "scroll" and value not in ("up", "down")):
                raise BrowserError("页面动作使用空引用，滚动方向为 up 或 down")
        else:
            item = self._refs.get(ref)
            if not item or action != item["action"] or item["disabled"]:
                raise BrowserError("无效或禁用的只读控件")
            if (len(value) > 256 or (action == "click" and value)
                    or (action == "select" and value not in [o["value"] for o in item["options"]])):
                raise BrowserError("控件参数无效")
            if "url" in item:
                if action != "click" or item["url"] not in self._allowed:
                    raise BrowserError("该链接不在本站访问范围内")
            else:
                if self._controls.get(item["id"]) != action:
                    raise BrowserError("该控件未配置只读操作")
                kind = {"click": 'button[type="button"]', "fill": 'input[type="search"]', "select": "select"}
                control = self._page.locator(
                    f'{kind[action]}#{item["id"]}:not([form]):not(form *):not([data-dotclaw-action])'
                    ':not([data-dotclaw-id] *)'
                )
                async with self._reading():
                    handle = await self._bound(control, "control:" + item["id"])
        self._revision = ""
        if action in ("fill", "select"):
            self._seen.clear()
            self._truncated = False
        if action != "scroll" and self._before_update is None:
            self._before_update = self._data
        async with self._reading():
            if action == "back":
                await self._page.go_back(wait_until="domcontentloaded")
            elif action == "scroll":
                await self._page.mouse.wheel(0, 600 if value == "down" else -600)
            elif "url" in item:
                # 直接导航到从当前页复核过的白名单地址，不触发链接点击脚本。
                await self._page.goto(item["url"], wait_until="domcontentloaded")
            else:
                try:
                    if action == "fill":
                        await handle.fill(value)
                    elif action == "select":
                        await handle.select_option(value=value)
                    else:
                        await handle.click()
                finally:
                    await handle.dispose()
                if self.site == "fixture" and action == "click":
                    await self._page.locator("#filter:enabled").wait_for()
            deadline = asyncio.get_running_loop().time() + 2
            while True:
                data = await self._read_update()
                if action in ("fill", "select"):
                    changed = any(e.get("id") == item["id"] and e["value"] == value for e in data["elements"])
                elif action == "scroll":
                    changed = data["scroll"] != self._data["scroll"]
                else:
                    changed = self._before_update is None
                if changed:
                    return self._snapshot(data)
                if asyncio.get_running_loop().time() >= deadline:
                    raise BrowserError("未确认页面更新，请重新观察")
                await asyncio.sleep(0.05)

    def is_high_impact(self, action: str) -> bool:
        actions = _IMPACT if self.site == "fixture" else self._sites.get(self.site, {}).get("actions", {})
        if action not in actions:
            raise BrowserError("站点未开放此业务动作")
        return _IMPACT[action]

    async def submit(self, revision: str, action: str, target_id: str, summary: str) -> dict:
        self.is_high_impact(action)
        await self._check(revision)
        matches = [row for row in self._data["targets"] if row["target_id"] == target_id]
        if (not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", target_id) or len(matches) != 1
                or matches[0]["summary"] != summary or action not in matches[0]["actions"]):
            raise BrowserError("当前页面无法核对目标、完整摘要或可用动作")
        if self._before_update is not None or self._data["busy"]:
            raise BrowserError("请等待筛选完成并重新观察")
        row = self._page.locator(f'[data-dotclaw-id="{target_id}"]')
        button = row.locator(f':scope > button[type="button"][data-dotclaw-action="{action}"]')
        expected = f"{action}:{target_id}"
        async with self._reading():
            if (await row.locator(":scope > [data-dotclaw-summary]").inner_text() != summary
                    or not await button.is_enabled()):
                raise BrowserError("目标已改变或存在相同回执")
            if self.site == "fixture":
                output = self._page.locator("output")
                if await output.inner_text() == expected:
                    raise BrowserError("该目标已有相同回执")
            handle = await self._bound(button, expected)
            if self.site != "fixture":
                rule = self._sites[self.site]
                body = json.dumps({"action": action, "target_id": target_id, "summary": summary},
                                  ensure_ascii=False, separators=(",", ":")).encode()
                done = asyncio.get_running_loop().create_future()
                self._pending = rule["origin"] + rule["actions"][action], body, done
        self._revision = ""
        try:
            try:
                await handle.click()
            finally:
                await handle.dispose()
            if self.site == "fixture":
                success = await output.inner_text() == expected
            else:
                success = await asyncio.wait_for(done, timeout=6)
            if not success:
                raise BrowserUncertain("未取得本次目标回执，请人工核对")
        except self._errors:
            raise BrowserUncertain("提交结果未知，请人工核对") from None
        finally:
            self._pending = None
        return {"site": self.site, "action": action, "target_id": target_id,
                "summary": summary, "receipt": expected}
