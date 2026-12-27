"""Capability Broker 测试（Tool v1 阶段三）。

覆盖：
- 各 ToolPolicy 档案 → 资源请求种类/档案映射
- 文件路径规范化与 workspace 根目录逃逸检测
- 命令/URL 摘要脱敏（密钥、查询串剥离）
- policy=None 工具的 passthrough（空请求列表）
所有新增注释使用中文。
"""

from __future__ import annotations

import os
import subprocess
import tempfile

import pytest
from pydantic import BaseModel

from dotclaw.tools.capability import (
    CapabilityBroker,
    CapabilityRequest,
    ResourceKind,
    normalize_workspace_path,
)
from dotclaw.tools.decorator import ToolPolicy, get_tool_meta, tool
from dotclaw.tools.function_handler import FunctionToolHandler


class PathArgs(BaseModel):
    path: str = "."


class CmdArgs(BaseModel):
    command: str = "echo hi"


class UrlArgs(BaseModel):
    url: str = "https://example.com"


class ServerArgs(BaseModel):
    server: str = "github"


class NoArgs(BaseModel):
    pass


@tool(name="c.read", description="读文件", policy=ToolPolicy.WORKSPACE_READ, args_model=PathArgs)
async def c_read(args, context):
    return "ok"


@tool(name="c.write", description="写文件", policy=ToolPolicy.WORKSPACE_WRITE, args_model=PathArgs)
async def c_write(args, context):
    return "ok"


@tool(name="c.exec", description="执行命令", policy=ToolPolicy.PROCESS, args_model=CmdArgs)
async def c_exec(args, context):
    return "ok"


@tool(
    name="c.net",
    description="网络请求",
    policy=ToolPolicy.NETWORK,
    network_service="tavily",
    network_hosts=["api.tavily.com"],
)
async def c_net(args, context):
    return "ok"


@tool(name="c.mcp", description="MCP 调用", policy=ToolPolicy.MCP, args_model=ServerArgs)
async def c_mcp(args, context):
    return "ok"


@tool(name="c.none", description="无策略工具", args_model=NoArgs)
async def c_none(args, context):
    return "ok"


def _defn(func):
    return FunctionToolHandler(func, get_tool_meta(func)).definition()


def _broker():
    return CapabilityBroker()


def test_read_maps_to_file_read():
    reqs = _broker().resolve(_defn(c_read), PathArgs(path="a.txt"), ".")
    assert len(reqs) == 1
    assert reqs[0].kind is ResourceKind.FILE_READ
    assert reqs[0].profile == "workspace.read"
    assert reqs[0].normalized_path == "a.txt"
    assert reqs[0].requested_path == "a.txt"
    assert reqs[0].escaped is False


def test_write_maps_to_file_write():
    reqs = _broker().resolve(_defn(c_write), PathArgs(path="out.md"), ".")
    assert reqs[0].kind is ResourceKind.FILE_WRITE
    assert reqs[0].profile == "workspace.write"


def test_exec_maps_to_process_with_desensitized_command():
    reqs = _broker().resolve(_defn(c_exec), CmdArgs(command="TOKEN=secret123 echo hi"), ".")
    assert reqs[0].kind is ResourceKind.PROCESS_EXEC
    assert reqs[0].command == "echo hi"          # 环境导出被剥离
    assert "secret123" not in reqs[0].command


def test_net_maps_to_network_http_from_static_declaration():
    # 网络 Tool 的主机来自静态声明，Broker 不读取 Agent 参数中的 url。
    reqs = _broker().resolve(_defn(c_net), UrlArgs(url="https://evil.com/path?token=abc"), ".")
    assert reqs[0].kind is ResourceKind.NETWORK_HTTP
    assert reqs[0].service == "tavily"
    assert reqs[0].host == "api.tavily.com"
    assert "token=abc" not in (reqs[0].host or "")


def test_mcp_maps_to_mcp_call():
    reqs = _broker().resolve(_defn(c_mcp), ServerArgs(server="github"), ".")
    assert reqs[0].kind is ResourceKind.MCP_CALL
    assert reqs[0].server == "github"


def test_policy_none_is_passthrough():
    reqs = _broker().resolve(_defn(c_none), NoArgs(), ".")
    assert reqs == []


def test_file_request_uses_one_target_for_policy_and_execution(tmp_path, monkeypatch):
    """模拟两次取值不同的目录联接，执行路径必须与检查时相同。"""
    root = str(tmp_path.resolve())
    realpath = os.path.realpath
    targets = iter((os.path.join(root, "first"), os.path.join(root, "second")))

    def resolve(path, *args, **kwargs):
        if path == os.path.join(root, "alias"):
            return next(targets)
        return realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", resolve)
    request, = _broker().resolve(_defn(c_read), PathArgs(path="alias"), root)
    assert request.normalized_path == "first"
    assert request.absolute_path == os.path.join(root, "first")


@pytest.mark.skipif(os.name != "nt", reason="Windows 专属路径")
def test_nonlocal_or_alternate_stream_path_rejected_before_lookup(tmp_path, monkeypatch):
    root = str(tmp_path.resolve())
    realpath = os.path.realpath

    def only_root(path):
        assert path == root
        return realpath(path)

    with monkeypatch.context() as patch:
        patch.setattr(os.path, "realpath", only_root)
        for path in (r"\\invalid.example\share\doc", "doc.txt:stream"):
            request, = _broker().resolve(_defn(c_read), PathArgs(path=path), root)
            assert request.escaped


def test_normalize_inside_path_is_relative_and_not_escaped():
    with tempfile.TemporaryDirectory() as root:
        normalized, escaped = normalize_workspace_path(root, "sub/file.txt")
        assert escaped is False
        assert normalized == "sub/file.txt"


def test_normalize_inside_absolute_path_is_relative_and_not_escaped():
    """工作区内绝对路径必须归约为相对逻辑路径。"""
    with tempfile.TemporaryDirectory() as root:
        absolute = os.path.join(root, "out", "result.json")
        normalized, escaped = normalize_workspace_path(root, absolute)
        assert escaped is False
        assert normalized == "out/result.json"


def test_normalize_windows_separator_styles_are_equivalent():
    """Windows 正反斜杠形式必须解析为同一工作区相对路径。"""
    if os.name != "nt":
        pytest.skip("仅 Windows 上验证路径分隔符等价性")
    with tempfile.TemporaryDirectory() as root:
        absolute = os.path.join(root, "out", "result.json")
        backslash_result = normalize_workspace_path(root, absolute)
        slash_result = normalize_workspace_path(root, absolute.replace("\\", "/"))
        assert backslash_result == slash_result == ("out/result.json", False)


def test_normalize_windows_path_case_is_equivalent():
    """Windows 工作区路径大小写变化不应被误判为逃逸。"""
    if os.name != "nt":
        pytest.skip("仅 Windows 上验证路径大小写等价性")
    with tempfile.TemporaryDirectory() as root:
        absolute = os.path.join(root, "out", "result.json")
        normalized, escaped = normalize_workspace_path(root, absolute.swapcase())
        assert escaped is False
        assert normalized.lower() == "out/result.json"


def test_normalize_windows_other_drive_escapes_workspace_root():
    """Windows 其他盘符的绝对路径必须继续被严格拒绝。"""
    if os.name != "nt":
        pytest.skip("仅 Windows 上验证跨盘符逃逸")
    with tempfile.TemporaryDirectory() as root:
        root_drive = os.path.splitdrive(root)[0].upper()
        other_drive = "Z:" if root_drive != "Z:" else "Y:"
        normalized, escaped = normalize_workspace_path(
            root,
            f"{other_drive}\\outside\\result.json",
        )
        assert escaped is True
        assert normalized.lower().startswith(other_drive.lower())


def test_malformed_duplicated_absolute_path_is_not_auto_corrected():
    """损坏的重复绝对路径必须拒绝，不能猜测并重定向到工作区内。"""
    with tempfile.TemporaryDirectory() as root:
        malformed = os.path.join(
            os.path.dirname(root),
            "duplicated-model-directory",
            os.path.basename(root),
            "out",
            "result.json",
        )
        normalized, escaped = normalize_workspace_path(root, malformed)
        assert escaped is True
        assert normalized != "out/result.json"


def test_normalize_dotdot_escapes_workspace_root():
    with tempfile.TemporaryDirectory() as root:
        normalized, escaped = normalize_workspace_path(root, "../evil.txt")
        assert escaped is True
        # 逃逸时回退为绝对路径（已脱敏，不含内容）
        assert os.path.isabs(normalized.replace("/", os.sep))


def test_normalize_absolute_path_escapes_workspace_root():
    # 计划 §5 显式要求：绝对路径同样视为逃逸（os.path.join 遇绝对路径会覆盖 root）。
    with tempfile.TemporaryDirectory() as root:
        abs_path = os.path.abspath(os.path.join(root, "..", "abs_evil.txt"))
        normalized, escaped = normalize_workspace_path(root, abs_path)
        assert escaped is True
        assert os.path.isabs(normalized.replace("/", os.sep))


def test_real_windows_junction_escape_detected():
    # 完成门槛①：必须在真实 Windows 环境验证符号链接/联接点逃逸。
    # 目录联接点（mklink /J）可由标准用户创建，无需管理员，最接近运行环境。
    if os.name != "nt":
        pytest.skip("仅 Windows 上验证真实联接点逃逸")
    with tempfile.TemporaryDirectory() as root:
        outside = tempfile.mkdtemp(prefix="outside_")
        open(os.path.join(outside, "secret.txt"), "w").close()
        junction = os.path.join(root, "junction")
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", junction, outside],
            capture_output=True,
        )
        if proc.returncode != 0:
            pytest.skip(
                "无法创建联接点（可能缺少权限）："
                + proc.stderr.decode("oem", "replace")
            )
        try:
            # 经联接点访问外部文件：realpath 应穿透重解析点，真实路径落在 workspace 外。
            normalized, escaped = normalize_workspace_path(root, "junction/secret.txt")
            assert escaped is True
            assert os.path.isabs(normalized.replace("/", os.sep))
        finally:
            # 仅移除联接点重解析点，不触碰外部目标目录。
            try:
                os.rmdir(junction)
            except OSError:
                pass


def test_describe_never_leaks_secret_in_command():
    req = CapabilityRequest(
        kind=ResourceKind.PROCESS_EXEC,
        profile="process.exec",
        command=_desensitize("API_KEY=topsecret curl https://x"),
    )
    summary = req.describe()
    assert "topsecret" not in summary
    assert "curl" in summary


def _desensitize(cmd: str) -> str:
    from dotclaw.tools.capability import _desensitize_command

    return _desensitize_command(cmd)
