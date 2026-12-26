"""无需联网。真实 Playwright 用例只在显式开启后运行。"""

import asyncio
import os
from unittest.mock import AsyncMock, Mock

import pytest

from dotclaw.browser.session import BrowserError, BrowserSession, BrowserUncertain, validate_sites


RULE = {"origin": "https://catalog.example.org", "paths": ["/", "/index.html", "/assets/main.js"]}


@pytest.mark.parametrize("bad", [
    {"fixture": RULE}, {"a": RULE, "b": RULE}, {"a": {**RULE, "actions": {"click": "delete"}}},
    {"a": {**RULE, "controls": {"#submit": "click"}}}, {"a": {**RULE, "controls": {"x": "submit"}}},
    *[{"a": {**RULE, "origin": url}} for url in (
        "https://localhost", "https://127.0.0.1", "https://[::1]", "http://example.org",
        "https://a.local", "https://a.example.org:443", "https://user@a.example.org",
    )],
    *[{"a": {**RULE, "paths": [path]}} for path in ("/../x", "//x", "/x?token", "/%2e", "/x#y", "/*")],
])
def test_invalid_rules(bad):
    with pytest.raises(ValueError):
        validate_sites(bad)


async def test_exact_access_only():
    session = BrowserSession({"catalog": RULE})
    for url in ("file:///index.html", "https://catalog.example.org/admin",
                "https://catalog.example.org/?key=x", "https://catalog.example.org.evil.org/"):
        with pytest.raises(BrowserError):
            await session.open(url)
    with pytest.raises(BrowserError):
        await session.observe()
    session.site = "catalog"
    with pytest.raises(BrowserError):
        session.is_high_impact("favorite")


@pytest.mark.parametrize("method,url,status", [
    ("POST", RULE["origin"] + "/", 200), ("GET", "https://other.example.org/", 200),
    ("GET", RULE["origin"] + "/", 302), ("GET", RULE["origin"] + "/", 200),
])
async def test_route_does_not_follow_redirects(method, url, status):
    session = BrowserSession()
    session._allowed = {RULE["origin"] + "/"}
    route = Mock(abort=AsyncMock(), fulfill=AsyncMock(), fetch=AsyncMock())
    route.request.method = method
    route.request.url = url
    route.request.resource_type = "script"
    route.request.is_navigation_request.return_value = False
    route.fetch.return_value = Mock(ok=status == 200, headers={})
    await session._route(route)
    if method != "GET" or url not in session._allowed:
        route.fetch.assert_not_awaited()
    else:
        route.fetch.assert_awaited_once_with(max_redirects=0, timeout=8000)
    if method == "GET" and url in session._allowed and status == 200:
        route.fulfill.assert_awaited_once()
    else:
        route.abort.assert_awaited_once()
        route.fulfill.assert_not_awaited()


async def test_missing_receipt_invalidates_revision_and_never_retries():
    session = BrowserSession()
    session.site = "fixture"
    session._revision = "r"
    session._data = {"busy": False, "nodes": {"favorite:intro": "a"},
                     "targets": [{"target_id": "intro", "summary": "入门", "actions": ["favorite"]}]}
    session._read = AsyncMock(return_value=session._data)
    session._page = Mock()
    row, output = Mock(), Mock(inner_text=AsyncMock(return_value="delete:other"))
    session._page.locator.side_effect = [row, output]
    button = Mock(click=AsyncMock(), is_enabled=AsyncMock(return_value=True))
    button.element_handle = AsyncMock(return_value=Mock(
        evaluate=AsyncMock(return_value="a"), click=button.click, dispose=AsyncMock(),
    ))
    row.locator.side_effect = [button, Mock(inner_text=AsyncMock(return_value="入门"))]
    with pytest.raises(BrowserUncertain):
        await session.submit("r", "favorite", "intro", "入门")
    with pytest.raises(BrowserError):
        await session.submit("r", "favorite", "intro", "入门")
    button.click.assert_awaited_once()


real_browser = pytest.mark.skipif(
    os.environ.get("DOTCLAW_RUN_BROWSER_TESTS") != "1",
    reason="仅显式开启后启动离线浏览器",
)


async def perform(session, snapshot, key, value=""):
    item = next(e for e in snapshot["elements"] if e["id"] == key)
    return await session.act(snapshot["revision"], item["ref"], item["action"], value)


@real_browser
async def test_pages_first_source_empty_and_stale_refs():
    session = BrowserSession()
    try:
        first = await session.open("fixture")
        current = await session.observe()
        with pytest.raises(BrowserError):
            await perform(session, first, "filter")
        with pytest.raises(BrowserError):
            await session.act(current["revision"], first["elements"][0]["ref"], "fill", "x")
        current = await perform(session, current, "keyword", "检索")
        one = await perform(session, current, "filter")
        assert len((await session.extract(one["revision"]))["results"]) == 3
        two = await perform(session, one, "next")
        results = (await session.extract(two["revision"]))["results"]
        assert [item["page"] for item in results] == [1, 1, 1, 2, 2]
        assert results[2]["title"] == "检索示例"
        assert results[2]["source"] == "fixture"
        three = await perform(session, two, "next")
        with pytest.raises(BrowserError):
            await perform(session, three, "next")
        empty = await perform(session, three, "keyword", "零匹配")
        with pytest.raises(BrowserError):
            await session.extract(empty["revision"])
        empty = await perform(session, empty, "filter")
        result = await session.extract(empty["revision"])
        assert result["current_count"] == 0 and result["results"] == []
    finally:
        await session.close()


@real_browser
async def test_isolation_targets_and_receipts():
    left, right = BrowserSession(), BrowserSession()
    try:
        a, b = await left.open("fixture"), await right.open("fixture")
        with pytest.raises(BrowserError):
            await perform(right, a, "filter")
        a = await perform(left, a, "order", "reverse")
        a = await perform(left, a, "filter")
        assert a["targets"][0]["target_id"] == "appendix"
        assert not left.is_high_impact("favorite")
        assert left.is_high_impact("delete")
        with pytest.raises(BrowserError):
            await left.act(a["revision"], "delete-appendix", "click", "")
        with pytest.raises(BrowserError):
            await left.submit(a["revision"], "favorite", "appendix", "错误摘要")
        for action in ("favorite", "delete"):
            receipt = await left.submit(a["revision"], action, "appendix", "检索附录")
            assert receipt["receipt"] == action + ":appendix"
            a = await left.observe()
        assert all(t["target_id"] != "appendix" for t in a["targets"])
        assert (await perform(right, b, "filter"))["targets"][0]["target_id"] == "index"
    finally:
        await left.close()
        await right.close()


@pytest.mark.parametrize("actions", [
    {"delete": "/"}, {"favorite": "https://other.example/"}, {"submit": "/submit"},
    {"delete": "/write", "favorite": "/write"}, {"favorite": "/write?x"}, {"favorite": None},
])
def test_write_policy_excludes_read_paths_and_unknown_actions(actions):
    with pytest.raises(ValueError):
        validate_sites({"catalog": {**RULE, "actions": actions}})


@pytest.mark.parametrize("outcome", ["ok", "wrong_receipt", "timeout", "cancel"])
async def test_site_allows_one_exact_submit_and_closes_window(outcome):
    rule = {**RULE, "actions": {"favorite": "/save", "delete": "/remove"}}
    session = BrowserSession({"catalog": rule})
    session.site = "catalog"
    assert not session.is_high_impact("favorite")
    assert session.is_high_impact("delete")
    session._revision = "r"
    session._allowed = {RULE["origin"] + "/"}
    source = RULE["origin"] + "/"
    session._data = {"busy": False, "source": source, "nodes": {"favorite:123": "a"}, "targets": [
        {"target_id": "123", "summary": "入门", "actions": ["favorite"]},
    ]}
    session._read = AsyncMock(return_value=session._data)
    page = session._page = Mock()
    page.main_frame.url = source
    body = '{"action":"favorite","target_id":"123","summary":"入门"}'.encode()
    url = RULE["origin"] + "/save"
    response = Mock(status=200, body=AsyncMock(return_value=b"ok:" + body if outcome == "ok" else b"ok:other"))
    post = page.context.request.post = AsyncMock(return_value=response)
    if outcome == "timeout":
        post.side_effect = TimeoutError

    async def intercept(destination, payload):
        route = Mock(abort=AsyncMock(), fulfill=AsyncMock())
        route.request = Mock(method="POST", resource_type="fetch", url=destination,
                             frame=page.main_frame, post_data_buffer=payload)
        await session._route(route)
        return route

    async def click():
        if outcome == "cancel":
            raise asyncio.CancelledError
        (await intercept(RULE["origin"] + "/remove", body)).abort.assert_awaited_once()
        (await intercept(url, body + b" ")).abort.assert_awaited_once()
        post.assert_not_awaited()
        first = await intercept(url, body)
        if outcome == "ok":
            first.fulfill.assert_awaited_once()
        else:
            first.abort.assert_awaited_once()
        (await intercept(url, body)).abort.assert_awaited_once()

    row = page.locator.return_value
    button = Mock(is_enabled=AsyncMock(return_value=True), click=AsyncMock(side_effect=click))
    button.element_handle = AsyncMock(return_value=Mock(
        evaluate=AsyncMock(return_value="a"), click=button.click, dispose=AsyncMock(),
    ))
    row.locator.side_effect = [button, Mock(inner_text=AsyncMock(return_value="入门"))]
    (await intercept(url, body)).abort.assert_awaited_once()
    if outcome == "ok":
        result = await session.submit("r", "favorite", "123", "入门")
        assert result["receipt"] == "favorite:123"
    else:
        with pytest.raises(asyncio.CancelledError if outcome == "cancel" else BrowserUncertain):
            await session.submit("r", "favorite", "123", "入门")
    (await intercept(url, body)).abort.assert_awaited_once()
    if outcome == "cancel":
        post.assert_not_awaited()
    else:
        post.assert_awaited_once_with(url, data=body, headers={"Content-Type": "application/json"},
                                     max_redirects=0, max_retries=0, timeout=5000)


async def test_semantics_and_follow_allowlisted_link_without_dom_click():
    session = BrowserSession({"catalog": RULE})
    source, detail = RULE["origin"] + "/", RULE["origin"] + "/index.html"
    session.site, session._controls, session._allowed = "catalog", {}, {source, detail}
    page = session._page = Mock(url=source)
    page.locator.return_value.aria_snapshot = AsyncMock(return_value=(
        '- heading "商品" [level=1]\n- textbox "密码": private\n- link "token=private"\n'
        '  - /url: https://example.org/?token=private\n' + "- article\n" * 100
    ))

    async def evaluate(*args):
        return {"documentTime": 0, "elements": [], "version": "", "busy": False,
                "nodes": {}, "resultUrls": [detail], "targets": [],
                "page": None, "truncated": True, "links": [
                    {"url": detail, "title": "详情"}, {"url": "https://other.example.org/", "title": "外站"},
                ]}

    page.evaluate = AsyncMock(side_effect=evaluate)
    page.goto = AsyncMock(side_effect=lambda url, **kwargs: setattr(page, "url", url))
    page.go_back = AsyncMock(side_effect=lambda **kwargs: setattr(page, "url", source))
    first = await session.observe()
    assert "商品" in first["accessibility"] and "private" not in first["accessibility"]
    assert len(first["accessibility"].splitlines()) == 60
    assert (await session.extract(first["revision"]))["truncated"]
    link, = first["elements"]
    second = await session.act(first["revision"], link["ref"], "click", "")
    page.goto.assert_awaited_once_with(detail, wait_until="domcontentloaded")
    page.locator.return_value.click.assert_not_called()
    back = await session.act(second["revision"], "", "back", "")
    assert back["source"] == source


async def test_same_page_waits_for_completed_version():
    session = BrowserSession({"catalog": RULE})
    session._controls = {"next": "click"}
    session._page = Mock()
    session._page.locator.return_value.element_handle = AsyncMock(return_value=Mock(
        evaluate=AsyncMock(return_value="a"), click=AsyncMock(), dispose=AsyncMock(),
    ))
    data = {"source": RULE["origin"] + "/", "busy": False, "version": "1", "documentTime": 0,
            "nodes": {"control:next": "a"}, "resultUrls": [], "targets": [],
            "elements": [{"id": "next", "action": "click", "disabled": False}]}
    session._read = AsyncMock(side_effect=[
        data, {**data, "text": ["loading"]}, {**data, "busy": True, "version": "2"},
        {**data, "version": "2", "text": ["完成"]},
    ])
    result = await perform(session, session._snapshot(data), "next")
    assert result["text"] == ["完成"]


@pytest.mark.parametrize("action", ["click", "back"])
async def test_timed_out_action_blocks_old_results_until_stable_update(action):
    session = BrowserSession()
    session._controls = {"next": "click"}
    page = session._page = Mock(go_back=AsyncMock(side_effect=TimeoutError))
    page.locator.return_value.element_handle = AsyncMock(return_value=Mock(
        evaluate=AsyncMock(return_value="a"), click=AsyncMock(side_effect=TimeoutError), dispose=AsyncMock(),
    ))
    old = {"source": RULE["origin"] + "/", "busy": False, "version": "", "documentTime": 0,
           "nodes": {"control:next": "a"}, "resultUrls": ["old"],
           "links": [{"url": "old", "title": "旧页"}], "truncated": False, "page": None,
           "targets": [{"target_id": "t", "summary": "目标", "actions": ["favorite"]}],
           "elements": [{"id": "next", "action": "click", "disabled": False}]}
    session._read = AsyncMock(return_value=old)
    first = await session.observe()
    with pytest.raises(BrowserError):
        await session.act(first["revision"], first["elements"][0]["ref"] if action == "click" else "", action, "")
    stale = await session.observe()
    assert stale["pending_update"] and stale["targets"][0]["actions"] == []
    with pytest.raises(BrowserError):
        await session.extract(stale["revision"])

    new = {**old, "resultUrls": ["new"], "links": [{"url": "new", "title": "新页"}]}
    session._read.side_effect = [
        {**old, "links": [], "resultUrls": []}, {**new, "busy": True},
        new, old, new, new, new,
    ]
    for _ in range(3):
        assert (await session.observe())["pending_update"]
    updated = await session.observe()
    assert not updated["pending_update"]
    assert (await session.extract(updated["revision"]))["results"][0]["url"] == "new"


async def test_replaced_control_is_not_clicked():
    session = BrowserSession()
    session._controls = {"next": "click"}
    handle = Mock(evaluate=AsyncMock(return_value="replacement"), click=AsyncMock(), dispose=AsyncMock())
    session._page = Mock()
    session._page.locator.return_value.element_handle = AsyncMock(return_value=handle)
    old = {"source": RULE["origin"] + "/", "busy": False, "version": "", "documentTime": 0,
           "nodes": {"control:next": "a"}, "resultUrls": ["common"], "targets": [],
           "elements": [{"id": "next", "action": "click", "disabled": False}]}
    session._read = AsyncMock(return_value=old)
    with pytest.raises(BrowserError, match="节点已替换"):
        await perform(session, await session.observe(), "next")
    handle.click.assert_not_awaited()
    handle.dispose.assert_awaited_once()


@pytest.mark.parametrize("results", [["common", "page2"], ["common"], ["common", "page1"], []])
async def test_page_marker_alone_cannot_confirm_same_or_empty_results(results):
    session = BrowserSession()
    old = {"source": RULE["origin"] + "/", "busy": False, "version": "", "documentTime": 0,
           "nodes": {}, "elements": [], "targets": [], "page": None, "truncated": False,
           "links": [{"url": url, "title": url} for url in ("common", "page1", "page2")],
           "resultUrls": ["common", "page2"], "accessibility": "当前页 1"}
    session._before_update = old
    # 页标先移动，原先被 aria-current 排除的地址也可能重新进入候选。
    interim = {**old, "accessibility": "当前页 2", "resultUrls": results,
               "links": old["links"] if results else []}
    session._read = AsyncMock(return_value=interim)
    for _ in range(2):
        snapshot = await session.observe()
        assert snapshot["pending_update"]
        with pytest.raises(BrowserError, match="尚未确认新结果"):
            await session.extract(snapshot["revision"])
    session._read.return_value = {**interim, "version": "2"}
    completed = await session.observe()
    assert not completed["pending_update"]
    assert (await session.extract(completed["revision"]))["current_count"] == len(interim["links"])


@real_browser
async def test_cloned_control_and_business_button_invalidate_revision():
    session = BrowserSession()
    try:
        first = await session.open("fixture")
        await session._page.locator("#filter").evaluate("node => node.replaceWith(node.cloneNode(true))")
        with pytest.raises(BrowserError, match="引用已失效"):
            await perform(session, first, "filter")
        await session._page.evaluate("""() => {
            for (let i = 0; i < 41; i++) {
                const row = document.createElement("div");
                row.dataset.dotclawId = String(i);
                row.innerHTML = '<span data-dotclaw-summary>摘要</span>' +
                    '<button type="button" data-dotclaw-action="favorite">收藏</button>';
                document.body.append(row);
            }
        }""")
        current = await session.observe()
        assert current["truncated"] and len(current["targets"]) == 40
        button = session._page.locator('[data-dotclaw-id="0"] button')
        await button.evaluate("node => node.replaceWith(node.cloneNode(true))")
        with pytest.raises(BrowserError, match="引用已失效"):
            await session.submit(current["revision"], "favorite", "0", "摘要")
        await button.evaluate("node => node.remove()")
        assert (await session.observe())["targets"][0]["actions"] == []
    finally:
        await session.close()
