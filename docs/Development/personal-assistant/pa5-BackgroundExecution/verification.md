# PA5 分阶段实施与验收记录

## 基线

- 分支：`feat/assistant2`；提交：`381e99438fc15864748729af8c65ee2f82309698`。
- 启动时工作区仅有本阶段未跟踪的方案目录，保留其内容；尚未提交或推送。
- 已核验解释器：`D:\dev\dotClaw\.venv\Scripts\python.exe`。
- 会话目录配置为 `./data/sessions`；本地 `data/personal-assistant.sqlite3` 只读核验 user_version=6，未修改正式数据。
- 默认工作台身份 allowed_tools 为空（现有语义为全部注册工具）；助理身份显式列出事务/提醒/请求/规划/跟进工具，本期需增量注册后台业务工具，不能覆盖原名单。
- 用户授权当前主代理继续负责设计与集成，Luna 负责实现，Sol 负责范围明确的分析。
- 协作记录保存在忽略目录 `.agent-work/pa5-background/`；正式技术基线仍为 scope/spec/plan。

## 阶段 0：已验收

- 前端基线：`frontend` 下 `npm test -- --run`，21 个文件、159 项测试通过。
- 后端基线：项目解释器执行 `pytest tests/runtime_v2 tests/assistant tests/orchestration tests/context tests/personal_tasks tests/tools tests/channel/web -q --tb=short`，958 passed、3 skipped，用时 164.12 秒；默认排除 legacy，不宣称历史测试全部通过。
- 迁移调用方盘点已审阅，见 `.agent-work/pa5-background/s0-map.md`；区分运行定位、真实聊天业务、来源和历史证据，不全仓替换 session_id。
- 静态旧格式样本位于 `tests/runtime_v2/fixtures/pa5_legacy/data/`，包含普通、独立助理聊天与无投影跟进、真实分离子会话、成功/取消未决提交和工具账本；其余故障构造点复用盘点列出的现有测试。
- 新增 `tests/runtime_v2/test_pa5_legacy_fixtures.py`，项目解释器运行结果 1 passed。审查修正了动态生成未来格式、缺会话元数据及跟进误投影问题；最终样本冻结当前 v4 原始字节。
- 提交前将合成 JSON 样本统一为 LF，暂存差异空白检查通过；在暂存树导出的独立目录 `.agent-work/pa5-background/s0-check/` 重验新增测试：1 passed（5.66 秒），避免阶段 1 在途修改污染阶段 0 验证。

## 后续阶段

阶段 1 开始实现，阶段 1—7 尚未通过验收。不得将计划验收编号或子代理交付标记为测试通过。

## 实施前修正

- 现有运行容器为 version=4、工具账本独立 schema_version=1/2，纠正规格原有统一 v2 写入表述；新归属容器按 spec §9 的 v5 标记区分，旧证据不重写。
- 跟进存在已冻结请求但尚未创建 Run 的正常断点，明确由可信检查记录构建迁移映射，不制造空运行目录；保留既有 lease_id 尝试关联与校验。
- 阶段 2 调用方清单补入 assistant/service.py。
