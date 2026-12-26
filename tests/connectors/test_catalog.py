"""只检查内置目录，不连接服务或启动子进程。"""

import re
from string import Formatter
from urllib.parse import urlsplit

import pytest

from dotclaw.connectors.catalog import SPECS


_BY_ID = {spec.id: spec for spec in SPECS}


def test_unique_services_and_separate_google_grants():
    assert len(_BY_ID) == len(SPECS)
    services = {"gmail", "calendar", "drive", "docs", "sheets", "slides", "tasks", "chat", "people"}
    google = {spec.id: spec for spec in SPECS if spec.id.startswith("google_")}
    assert google.keys() == {f"google_{name}" for name in services}
    for name in services:
        spec = google[f"google_{name}"]
        hostname = "people" if name == "people" else f"{name}mcp"
        assert spec.url == f"https://{hostname}.googleapis.com/mcp/v1"
        assert spec.headers == (("Authorization", "Bearer {access_token}"),)


@pytest.mark.parametrize("spec", SPECS, ids=lambda spec: spec.id)
def test_exact_tool_names_and_bounded_transport(spec):
    names = spec.reads + spec.writes
    assert spec.reads and len(names) == len(set(names))
    assert all(re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in names)
    assert not spec.watch
    assert spec.help_url.startswith("https://")
    if spec.kind == "remote":
        url = urlsplit(spec.url)
        assert url.scheme == "https" and url.hostname and url.netloc == url.hostname
        assert not (url.query or url.fragment or spec.args or spec.env or spec.package or spec.command)
        assert "{" not in spec.url and "}" not in spec.url
    else:
        assert not (spec.url or spec.headers)
        assert re.fullmatch(r"[a-z0-9-]+", spec.command)
        package_pattern = {"npm": r"(?:@[a-z0-9-]+/)?[a-z0-9-]+@", "uv": r"[a-z0-9-]+=="}[spec.kind]
        assert re.fullmatch(package_pattern + r"\d+\.\d+\.\d+", spec.package)
        assert all("{" not in arg and "}" not in arg for arg in spec.args)
    placeholders = {
        key for _, value in spec.headers + spec.env
        for _, key, _, _ in Formatter().parse(value) if key is not None
    }
    assert placeholders == {field.key for field in spec.fields}
    assert all(field.secret for field in spec.fields if field.key != "app_id")


def test_provider_specific_auth_and_permissions():
    assert _BY_ID["tencent_docs"].headers == (("Authorization", "{token}"),)
    assert _BY_ID["dida365"].headers == (("Authorization", "Bearer {token}"),)
    assert _BY_ID["variflight"].headers == (("X-API-Key", "{api_key}"),)
    assert _BY_ID["zotero"].env == (("ZOTERO_LOCAL", "true"),)
    assert dict(_BY_ID["obsidian"].env)["OBSIDIAN_HOST"] == "127.0.0.1"
    assert _BY_ID["microsoft365"].reads == ("retrieve",)
    assert _BY_ID["tuniu"].reads == ("tuniuHotelSearch", "tuniuHotelDetail")
    for service in ("amap", "kuaidi100", "rail12306", "variflight", "tuniu", "arxiv", "zotero", "microsoft365"):
        assert not _BY_ID[service].writes
    for service, tool in (("google_gmail", "send_message"), ("notion", "API-post-page"),
                          ("dida365", "complete_task"), ("todoist", "add-tasks"),
                          ("obsidian", "obsidian_append_content"), ("yuque", "yuque_update_doc")):
        assert tool in _BY_ID[service].writes
