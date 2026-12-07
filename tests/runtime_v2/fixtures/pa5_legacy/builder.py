"""将冻结的脱敏 v4 样本复制到临时迁移目录。"""

from __future__ import annotations

from pathlib import Path
from shutil import copytree


def generate_pa5_legacy_fixtures(root: Path) -> dict[str, tuple[str, str]]:
    """复制静态旧格式字节，并返回样本的会话与运行标识。"""
    fixture_data = Path(__file__).with_name("data")
    copytree(fixture_data, root, dirs_exist_ok=True)
    return {
        "ordinary": ("session-ordinary", "run-ordinary"),
        "assistant_followup": ("personal-assistant", "run-followup"),
        "assistant_chat": ("personal-assistant", "run-assistant-chat"),
        "parent": ("session-parent", "run-parent"),
        "child": ("session-child", "run-child"),
        "success_commit": ("session-success", "run-success"),
        "cancellation_commit": ("session-cancel", "run-cancel"),
        "unresolved_tool_ledger": ("session-ledger", "run-ledger"),
    }
