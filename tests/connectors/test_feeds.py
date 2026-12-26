"""不发起真实请求，核对公开网络边界与完整快照。"""

from email.message import Message
import socket
from unittest.mock import MagicMock

import pytest

from dotclaw.connectors import feeds
from dotclaw.connectors.contracts import ConnectorError

_SETTINGS = {"url": "https://example.org/news"}
_RSS = b"<rss><channel><item><guid>1</guid><title>A</title><description>B</description></item></channel></rss>"
_ATOM = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>1</id><title>A</title><summary>B</summary></entry></feed>'


@pytest.mark.parametrize("document", [_RSS, _ATOM])
async def test_fixed_feed(monkeypatch, document):
    download = MagicMock(return_value=(document, "application/xml", "utf-8"))
    monkeypatch.setattr(feeds, "_download", download)
    result = await feeds.call("rss", _SETTINGS, "read_feed", {})
    download.assert_called_once_with(_SETTINGS["url"])
    item, = result["items"]
    assert (item["id"], item["title"], item["text"]) == ("1", "A", "B")
    assert feeds._feed(document.replace(b">B<", b">C<"))["items"][0]["revision"] != item["revision"]


@pytest.mark.parametrize("spec", feeds.SPECS)
async def test_no_model_url(monkeypatch, spec):
    download = MagicMock()
    monkeypatch.setattr(feeds, "_download", download)
    tool, = feeds.tools(spec.id)
    assert tool.name == spec.watch and not tool.input_schema["additionalProperties"]
    with pytest.raises(ConnectorError):
        await feeds.call(spec.id, _SETTINGS, spec.watch, {"url": "https://example.com/"})
    download.assert_not_called()


@pytest.mark.parametrize("url", ["http://example.org", "https://user@example.org", "https://example.org:8443",
                                 "https://example.org\\@localhost", "https://[::1", "https://foo%20bar"])
def test_reject_bad_url(url):
    with pytest.raises(ConnectorError):
        feeds.validate("webpage", {"url": url})


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.2", "169.254.169.254", "::1", "::ffff:127.0.0.1",
                                "fc00::1", "224.0.0.1", "64:ff9b::7f00:1"])
def test_reject_mixed_resolution(monkeypatch, ip):
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, 443)) for addr in ("8.8.8.8", ip)]
    monkeypatch.setattr(feeds.socket, "getaddrinfo", MagicMock(return_value=answers))
    factory = MagicMock()
    monkeypatch.setattr(feeds.socket, "socket", factory)
    with pytest.raises(ConnectorError):
        feeds._connect(("example.org", 443), 15, None)
    factory.assert_not_called()


def test_pinned_socket(monkeypatch):
    answer = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
    resolve = MagicMock(return_value=[answer])
    monkeypatch.setattr(feeds.socket, "getaddrinfo", resolve)
    factory = MagicMock()
    monkeypatch.setattr(feeds.socket, "socket", factory)
    sock = feeds._connect(("example.org", 443), 15, None)
    resolve.assert_called_once()
    sock.connect.assert_called_once_with(("8.8.8.8", 443))


@pytest.mark.parametrize(("status", "headers", "data"), [
    (302, {"Location": "https://127.0.0.1/"}, b""),
    (206, {"Content-Length": "1"}, b"x"),
    (200, {"Content-Length": "9"}, b"x"),
    (200, {}, b"x"),
    (200, {"Content-Length": "1", "Link": '<https://example.org/2>; rel="next"'}, b"x"),
    # Windows 的 PYTEST_CURRENT_TEST 不允许把整个超限样本写入环境变量。
    pytest.param(200, {"Transfer-Encoding": "chunked"}, b"x" * (feeds._LIMIT + 1), id="oversized-chunked"),
    (200, {"Content-Length": "1", "Transfer-Encoding": "chunked"}, b"x"),
])
def test_no_redirect_or_partial_success(monkeypatch, status, headers, data):
    factory = MagicMock()
    monkeypatch.setattr(feeds, "HTTPSConnection", factory)
    response = factory.return_value.getresponse.return_value.__enter__.return_value
    response.status = status
    response.headers = Message()
    for key, value in headers.items():
        response.headers[key] = value
    response.read.return_value = data
    with pytest.raises(ConnectorError):
        feeds._download(_SETTINGS["url"])
    factory.assert_called_once()
    assert factory.return_value._create_connection is feeds._connect


@pytest.mark.parametrize("data", [
    b'<!DOCTYPE rss [<!ENTITY x "bad">]>' + _RSS,
    ('<!DOCTYPE rss>' + _RSS.decode()).encode("utf-16"),
    _RSS[:-5], b"<html/>", _RSS.replace(b"<guid>1</guid>", b""),
    _RSS.replace(b"</channel>", b"<item><guid>1</guid><title>C</title></item></channel>"),
    _ATOM.replace(b"</feed>", b'<link rel="next" href="https://example.org/2"/></feed>'),
    b"<rss><channel>" + b"<x>" * 60 + b"</x>" * 60 + b"</channel></rss>",
    _RSS.replace(b"</channel>", b'<x xmlns:p="urn:' + b"a" * 2048 + b'">' + b"<p:n/>" * 600 + b"</x></channel>"),
    b"<rss><channel>" + b"".join(
        f"<item><guid>{i}</guid><title>x</title></item>".encode() for i in range(501)
    ) + b"</channel></rss>",
])
async def test_invalid_feed_does_not_advance(monkeypatch, data):
    monkeypatch.setattr(feeds, "_download", lambda url: (data, "application/xml", "utf-8"))
    with pytest.raises(ConnectorError):
        await feeds.call("rss", _SETTINGS, "read_feed", {})


async def test_page_revision_uses_visible_text(monkeypatch):
    page = b"<title>News</title><script>private</script><p>First</p>"
    download = MagicMock(side_effect=[(value, "text/html", "utf-8") for value in (
        page, page.replace(b"private", b"ignored"), page.replace(b"First", b"Second"))])
    monkeypatch.setattr(feeds, "_download", download)
    a, b, c = [(await feeds.call("webpage", _SETTINGS, "read_page", {}))["items"][0] for _ in range(3)]
    assert a == b
    assert a["id"] == c["id"] and a["revision"] != c["revision"]
    assert a["title"] == "News" and a["text"] == "First"
