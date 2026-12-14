# 测试迁移清单

## 默认测试集

`pyproject.toml` 从整个 `tests/` 目录收集用例。根目录的日志、命令行、记忆和技能测试与各模块测试使用相同的默认命令，无需指定历史标记。Windows 下先确认解释器，再执行回归。

```powershell
.\.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
.\.venv\Scripts\python.exe -m pytest
```

## 接口迁移对照

| 原测试位置 | 当前覆盖 |
| --- | --- |
| `tests/test_phase1_acceptance.py` | `tests/runtime_v2/test_runtime_engine.py` 验证运行、工具调用与持久化。审批、取消、委派和恢复分别由运行时模块的相关测试覆盖。 |
| `tests/test_phase2_acceptance.py` | `tests/llm/test_model_router_contract.py` 使用本地替身验证路由、流式响应、限流、熔断和降级。 |
| `tests/test_phase3_acceptance.py` | `tests/agent/` 和 `tests/context/` 验证身份、上下文、槽位隔离与消息校验。 |
| `tests/test_phase4_acceptance.py` | 原地迁移到异步记忆检索和上下文提供器，验证分块、无向量检索、空记忆与命中内容。 |
| `tests/test_phase7_acceptance.py` | 原地验证技能注册表、技能依赖缺失或为空时的行为及实际注入的名称、说明、路径。 |
| `tests/test_logging_setup.py`、`tests/test_main_cli_options.py` | 用运行归属和会话投影标识验证并发日志隔离，同时纳入已有的命令行参数测试。 |
| `tests/metrics/` | 原地改用 `dotclaw.journal` 的事件和快照。覆盖跨会话隔离、输出失败告警、批量记录、指标汇总、序列化及旧数据读取。记忆写入失败使用当前的 `status`，旧事件仍可读取 `success`。 |
| `frontend/scripts/` | 五份浏览器验收脚本共用启动接口夹具，覆盖助理、通知、运行观察流、审批后的状态复查与折叠工具结果。脚本单独运行，不计入 pytest 或 Vitest 的用例数。 |

旧指标采集器已移除。事件清空、实例隔离等仍有效的行为由 `tests/journal/` 覆盖。独立采集开关、事件副本接口、旧的专用耗时阈值不再适用。技能说明随提示注入，脚本执行耗时计入工具指标。

运行时旧接口的替代方向见[运行时重构迁移清单](runtime/runtime重构迁移清单.md)。
