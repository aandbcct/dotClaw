"""邮箱协议边界使用离线替身验证。"""

import imaplib
from unittest.mock import MagicMock

import pytest

from dotclaw.connectors import mail
from dotclaw.connectors.contracts import ConnectorError


_SETTINGS = {"address": "reader@163.com", "password": "dummy-only", "limit": "2"}
_MESSAGE = {"to": "dest@example.org", "subject": "主题", "body": "正文"}


def _row(seq, uid):
    raw = b"Subject: test\r\nFrom: a@example.org\r\nDate: Tue, 1 Dec 2026 01:00:00 +0000\r\n\r\n"
    meta = f"{seq} (UID {uid} BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {{{len(raw)}}}".encode()
    return [(meta, raw), b")"]


@pytest.fixture
def inbox(monkeypatch):
    factory = MagicMock()
    monkeypatch.setattr(mail, "_Inbox", factory)
    client = factory.return_value.__enter__.return_value
    client.capabilities = ("ID",)
    client.select.return_value = ("OK", [b"4"])
    client.response.side_effect = lambda code: (code, [b"9"] if code == "UIDVALIDITY" else [None])
    client.fetch.return_value = ("OK", _row(3, 12) + _row(4, 16))
    return client


async def test_complete_read_only_window(inbox):
    spec, = mail.SPECS
    assert spec.watch in spec.reads and spec.writes == ("send_mail",)
    assert all(not tool.input_schema["additionalProperties"] for tool in mail.tools(spec.id))
    result = await mail.call(spec.id, _SETTINGS, spec.watch, {})
    inbox.select.assert_called_once_with("INBOX", readonly=True)
    inbox.fetch.assert_called_once_with("3:4", "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
    inbox.store.assert_not_called()
    assert [item["id"] for item in result["items"]] == ["9:16", "9:12"]
    assert result["items"][0]["title"] == "test"
    assert _SETTINGS["password"] not in repr(result)
    inbox.response.side_effect = lambda code: (code, [b"10"] if code == "UIDVALIDITY" else [None])
    assert (await mail.call("imap", _SETTINGS, spec.watch, {}))["items"][0]["id"] == "10:16"


@pytest.mark.parametrize("rows", [
    _row(3, 12), _row(3, 12) + _row(4, 12), _row(3, 12) + _row(5, 14),
    _row(3, 12) + [(b"4 (UID 11 BODY[HEADER.FIELDS (SUBJECT)] {99}", b"x"), b")"],
])
async def test_no_partial_window(inbox, rows):
    inbox.fetch.return_value = ("OK", rows)
    with pytest.raises(ConnectorError):
        await mail.call("imap", _SETTINGS, "read_inbox", {})


async def test_empty_requires_uidvalidity(inbox):
    inbox.select.return_value = ("OK", [b"0"])
    assert await mail.call("imap", _SETTINGS, "read_inbox", {}) == {"items": []}
    inbox.fetch.assert_not_called()
    inbox.response.side_effect = lambda code: (code, [None])
    with pytest.raises(ConnectorError):
        await mail.call("imap", _SETTINGS, "read_inbox", {})


async def test_remote_error_redacted_and_scope_fixed(inbox):
    with pytest.raises(ConnectorError):
        await mail.call("imap", _SETTINGS, "read_inbox", {"limit": 100})
    inbox.login.assert_not_called()
    inbox.login.side_effect = imaplib.IMAP4.error("dummy-only")
    with pytest.raises(ConnectorError) as exc:
        await mail.call("imap", _SETTINGS, "read_inbox", {})
    assert "dummy-only" not in str(exc.value)


@pytest.mark.parametrize("host", ["127.0.0.1", "ssl://mail.example.org", "a.example:993", "a.example\nNOOP"])
def test_custom_domain_only(host):
    with pytest.raises(ConnectorError):
        mail.validate("imap", {**_SETTINGS, "imap_host": host})


async def test_smtp_is_separate_and_fixed(monkeypatch):
    factory = MagicMock()
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", factory)
    smtp = factory.return_value.__enter__.return_value
    smtp.send_message.return_value = {}
    for patch in ({"to": "a@example.org,b@example.org"}, {"subject": "x\r\nBcc: x@example.org"},
                  {"smtp_host": "other.example.org"}):
        with pytest.raises(ConnectorError):
            await mail.call("imap", _SETTINGS, "send_mail", {**_MESSAGE, **patch})
    factory.assert_not_called()
    values = {**_SETTINGS, "imap_host": "in.example.org", "smtp_host": "out.example.org"}
    assert await mail.call("imap", values, "send_mail", _MESSAGE) == {"sent": True}
    assert factory.call_args.args == ("out.example.org", 465)
    assert factory.call_args.kwargs["context"].check_hostname
    message, = smtp.send_message.call_args.args
    assert message["From"] == _SETTINGS["address"]
    assert message["To"] == _MESSAGE["to"]
    assert "dummy-only" not in str(message)


def test_presets_and_literal_limit():
    assert mail._host(_SETTINGS, "imap") == "imap.163.com"
    assert mail._host({"address": "test@qq.com"}, "smtp") == "smtp.qq.com"
    with pytest.raises(ConnectorError):
        mail._Inbox.read(object(), 65537)
