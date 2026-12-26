"""仅用临时目录、合成导出文件和模拟的 ES 进程。"""

import json
import subprocess
from unittest.mock import Mock

import pytest

from dotclaw.connectors import desktop
from dotclaw.connectors.contracts import ConnectorError


@pytest.mark.parametrize("spec", desktop.SPECS)
async def test_read_only_contract(spec):
    tool, = desktop.tools(spec.id)
    assert spec.reads == (tool.name,)
    assert not spec.writes and not spec.watch
    assert tool.input_schema["additionalProperties"] is False
    with pytest.raises(ConnectorError, match="参数无效"):
        await desktop.call(spec.id, {}, tool.name, {"path": "unauthorized"})
    with pytest.raises(ConnectorError, match="参数无效"):
        await desktop.call(spec.id, {}, "unknown", {})


@pytest.fixture
def es(tmp_path, monkeypatch):
    executable = tmp_path / "es.exe"
    executable.touch()
    monkeypatch.setattr(desktop, "_es", lambda: executable)
    run = Mock()
    monkeypatch.setattr(desktop.subprocess, "run", run)
    return run


async def test_search_limited_to_authorized_directory(tmp_path, es):
    root = tmp_path / "授权 目录"
    root.mkdir()
    hit = root / "周报.txt"
    hit.touch()
    es.return_value.stdout = f"{tmp_path / '周报.txt'}\r\n{hit}\r\n{root / '..' / '周报.txt'}".encode()
    result = await desktop.call("everything", {"root": str(root)}, "search_files", {"query": "周报"})
    assert result == {"items": ["周报.txt"]}
    command, = es.call_args.args
    assert command[-4:] == ["-path", str(root), "-search", "周报"]
    assert command[1:3] == ["-n", "30"]
    assert not es.call_args.kwargs.get("shell")


@pytest.mark.parametrize("query", ["-exit", "abc -export-csv file", "file:foo", "/ad", "a|b", "*", "..\\", " "])
async def test_reject_es_syntax(tmp_path, es, query):
    with pytest.raises(ConnectorError):
        await desktop.call("everything", {"root": str(tmp_path)}, "search_files", {"query": query})
    es.assert_not_called()


async def test_es_failure_redacted(tmp_path, es):
    es.side_effect = subprocess.TimeoutExpired("private-details", 8)
    with pytest.raises(ConnectorError, match="检索失败") as error:
        await desktop.call("everything", {"root": str(tmp_path)}, "search_files", {"query": "report"})
    assert "private-details" not in str(error.value)


@pytest.mark.parametrize(("service", "folder"), [("edge_bookmarks", "Microsoft/Edge"),
                                                ("chrome_bookmarks", "Google/Chrome")])
async def test_bookmarks_profile_only(tmp_path, monkeypatch, service, folder):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    parent = tmp_path / folder / "User Data" / "Profile 1"
    parent.mkdir(parents=True)
    nodes = [{"type": "url", "name": "Dot", "url": url} for url in
             ("https://example.org/doc?secret=1#x", "file:///private", "https://user:x@example.org/")]
    (parent / "Bookmarks").write_text(json.dumps({"roots": {"other": {"type": "folder", "children": nodes}}}),
                                     encoding="utf-8")
    result = await desktop.call(service, {"profile": "Profile 1"}, "search_bookmarks", {"query": "dot"})
    assert result == {"items": [{"title": "Dot", "url": "https://example.org/doc"}]}
    with pytest.raises(ConnectorError):
        desktop.validate(service, {"profile": "../Default"})


@pytest.mark.parametrize(("service", "status", "encoding"), [("wechat_bill", "当前状态", "utf-8-sig"),
                                                             ("alipay_bill", "交易状态", "gb18030")])
async def test_bill_csv_summary(tmp_path, service, status, encoding):
    path = tmp_path / "export.csv"
    data = (f"测试账单\n交易时间,收/支,金额（元）,{status},交易对方\n"
            "2026-01-01,支出,￥1.01,支付成功,甲\n2026-01-02,收入,2.00,交易成功,乙\n"
            "2026-01-03,不计收支,8,交易成功,丙\n2026-01-04,支出,0.09,交易成功,丁\n")
    path.write_bytes(data.encode(encoding))
    assert await desktop.call(service, {"file": str(path)}, "bill_summary", {}) == {
        "income_yuan": "2.00", "expense_yuan": "1.10", "counted": 3, "excluded": 1}
    assert path.read_bytes() == data.encode(encoding)
    path.write_bytes(data.replace("1.01", "NaN").encode(encoding))
    with pytest.raises(ConnectorError, match="文件格式"):
        await desktop.call(service, {"file": str(path)}, "bill_summary", {})


@pytest.mark.parametrize("path", ["relative.csv", "C:/data/History", "//server/share/export.csv"])
def test_bill_rejects_unapproved_paths(path):
    with pytest.raises(ConnectorError):
        desktop.validate("wechat_bill", {"file": path})


@pytest.mark.parametrize(("day", "status", "working"), [("02-23", "春节放假", False), ("02-28", "补班", True),
                                                     ("09-20", "补班", True), ("10-07", "国庆节放假", False),
                                                     ("10-08", "工作日", True), ("10-11", "周末", False)])
async def test_2026_calendar(day, status, working):
    result = await desktop.call("cn_holidays", {}, "check_date", {"date": "2026-" + day})
    assert result["status"] == status and result["workday"] is working


@pytest.mark.parametrize("day", ["2027-01-01", "2026-02-29", "20260101"])
async def test_unsupported_calendar_date(day):
    with pytest.raises(ConnectorError):
        await desktop.call("cn_holidays", {}, "check_date", {"date": day})
