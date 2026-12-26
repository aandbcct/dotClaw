"""仅替换传输和远端回复，沿用 SDK 的现代版本协商。"""

from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock, patch

from mcp import ClientSession
import pytest

from dotclaw.config.settings import McpGlobalConfig, McpServerConfig
from dotclaw.mcp import McpClient


@pytest.mark.parametrize(("server", "version", "connected"), [
    ("github_issues", "2026-07-28", True),
    ("github_issues", "2025-11-25", False),
    ("other", "2025-11-25", True),
])
async def test_only_github_issues_uses_modern_discovery(server, version, connected):
    client = McpClient(McpServerConfig(name=server, command="offline"), McpGlobalConfig())
    session = ClientSession(Mock(), Mock())
    reply = {"supportedVersions": [version], "capabilities": {}}
    with patch("mcp.client.stdio.stdio_client", return_value=nullcontext((Mock(), Mock()))), \
            patch("mcp.ClientSession", return_value=nullcontext(session)), \
            patch.object(session, "send_discover", AsyncMock(return_value=reply)) as discover, \
            patch.object(session, "initialize", AsyncMock()) as initialize, \
            patch.object(client, "_discover", AsyncMock()) as inventory:
        try:
            assert await client.connect() is connected
            if server == "github_issues":
                discover.assert_awaited_once_with("2026-07-28")
                initialize.assert_not_awaited()
                if connected:
                    assert session.protocol_version == version
            else:
                initialize.assert_awaited_once_with()
                discover.assert_not_awaited()
            assert inventory.await_count == int(connected)
        finally:
            await client.shutdown()
