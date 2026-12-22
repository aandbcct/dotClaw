"""配置旧工具名 → 新规范名迁移测试（Tool v1 阶段二）。

验证 disabled_tools / approval_commands 的旧名被迁移并产生弃用警告；
冲突（旧名与新名同时出现）以新名为准。所有新增注释使用中文。
"""

from __future__ import annotations

from dotclaw.config.settings import _migrate_tool_names, _raw_to_config


def test_migrate_single_old_name() -> None:
    assert _migrate_tool_names(["exec"]) == ["builtin.process.execute"]


def test_migrate_mixed_keeps_unmapped() -> None:
    # 'python' 不是 builtin，原样保留。
    assert _migrate_tool_names(["exec", "python"]) == [
        "builtin.process.execute",
        "python",
    ]


def test_removed_memory_aliases_do_not_grant_shared_tools() -> None:
    old = [
        "read_file",
        "write_file",
        "list_dir",
        "exec",
        "memory_read",
        "memory_write",
        "system_info",
        "get_time",
    ]
    new = _migrate_tool_names(old)
    assert new == [
        "builtin.files.read_text",
        "builtin.files.write_text",
        "builtin.files.list_directory",
        "builtin.process.execute",
        "memory_read",
        "memory_write",
        "builtin.system.get_info",
        "builtin.system.get_time",
    ]


def test_conflict_new_name_wins() -> None:
    # 旧名与新名同时出现 → 以新名为准，旧名丢弃。
    assert _migrate_tool_names(["exec", "builtin.process.execute"]) == [
        "builtin.process.execute"
    ]


def test_raw_to_config_migrates_tools_section() -> None:
    cfg = _raw_to_config(
        {
            "tools": {
                "approval_commands": ["exec"],
                "disabled_tools": ["exec", "python"],
            }
        }
    )
    assert cfg.tools.approval_commands == ["builtin.process.execute"]
    assert cfg.tools.disabled_tools == ["builtin.process.execute", "python"]


def test_old_nested_format_no_longer_read() -> None:
    # 阶段五删除条件：旧嵌套格式 tools.exec.* / tools.python.* 的读取逻辑已移除。
    cfg = _raw_to_config(
        {
            "tools": {
                "exec": {"needs_approval": True, "enabled": False},
                "python": {"needs_approval": True, "timeout": 30},
            }
        }
    )
    # 旧嵌套格式不再被读取：不应出现旧名。
    assert cfg.tools.approval_commands == []
    assert cfg.tools.disabled_tools == []
    # exec_timeout 不再从 python.timeout 回退（保留新格式默认 60.0）。
    assert cfg.tools.exec_timeout == 60.0


def test_deprecated_tools_web_search_warns_and_is_ignored(caplog) -> None:
    # 开发计划 §2.3 / §5.1：旧 tools.web_search 出现时输出一次明确弃用告警并忽略，
    # 不应影响新网络服务配置（tools.network.*.enabled）。旧字段无任何生产读取路径。
    import logging

    with caplog.at_level(logging.WARNING):
        cfg = _raw_to_config(
            {
                "tools": {
                    "web_search": {"enabled": True},
                    "network": {"tavily": {"enabled": False}},
                }
            }
        )

    assert any("tools.web_search" in rec.message for rec in caplog.records), (
        "出现旧 tools.web_search 时应输出一次弃用告警"
    )
    # web_search 不污染新网络配置：tavily 仍按显式配置为关闭。
    assert cfg.tools.network.tavily.enabled is False
    assert cfg.tools.network.open_meteo.enabled is False
