# 第一大阶段：个人秘书收尾验收

日期：2026-12-03。实施分支 `feat/assistant`，本轮基线 `fc8faa7`。

## 交付范围

第一阶段解决“能够记事、提醒，并通过对话管理事务”的行动闭环。PA1 提供独立事务持久化、API和页面；PA2 提供一次性/周期提醒、持久执行与通知；PA3 提供固定助理入口、澄清、计划草案、可信操作回执；PA4 提供持续跟进及近期事件基础关注、反馈与后续安排。长期记忆、跨话题召回和完整个人领域模型属于后续阶段。

原始 #65 的快捷录入、今日/逾期专门视图和快捷延期，与后续 PA4 scope/spec 的最终核心范围不同。本次不宣称原始 Issue 全部清单已完成：现有事务与助理入口承载录入和状态修改，新增快捷入口/专门视图/每日汇总作为后续需求。#57、#65 的最终范围需随正式交付说明收敛；#56 总路线保持开放。本轮不自动关闭 Issue 或合并 PR。

## 本轮验收原则

- 按当前正式接口维护测试，保留业务意图；旧接口失败与真实产品缺陷分别记录，不通过跳过或放宽断言制造通过。
- 业务写入使用临时 SQLite 和隔离会话；真实数据库只做一致性备份，演练在副本执行。
- 确定性测试验证规则与数据；既有真实模型和 Windows 人工证据只按原版本与场景引用，不冒充本轮新测。
- 不引入第二阶段功能或无关 Runtime 重构。

## 数据与分支演练

当前 Docker 服务健康，数据目录挂载到仓库 `data/`。通过 SQLite 在线备份 API 生成一致性副本，再用当前仓储初始化副本：模式仍为 v6，16 张业务表全部逐行及结构相同，`integrity_check=ok`、外键检查为空。演练前后 68 个会话文件哈希一致；未启动第二个 Host 或调度器写原目录。该结果是当前数据的备份/重开验证，不能代替旧版本升级；旧模式升级由迁移用例单独证明。

远端核对时 `origin/master=0c6dfa7`，比本轮基线多的三个提交均为 PR #74、#75、#76 的合并提交。`git merge-tree --write-tree` 返回 0，生成的合并树与本轮基线完全相同；没有切换分支、合并或改写历史。领先28/落后3是提交图关系，不能当作28个未交付功能。后续PR应审阅剩余实际差异。

## 历史证据及运行限制

原 PA4 和主动关注增量的真实模型、通知人工验收见 [PA4 验收](pa4-TaskFollowup/verification.md) 与 [主动关注增量验收](pa4-TaskFollowup/proactive-attention-verification.md)。引用UI与侧栏提交 `876651f`、`e00fc7d`、`fc8faa7` 曾经使用真实隔离模型链路与宽窄屏浏览器验证；本轮若不改变这些产品路径，沿用原证据，不另向真实用户事务发送测试消息。

提醒/主动扫描依赖后台进程及调度开关；浏览器弹窗依赖网页和授权；Windows原生通知依赖当前Windows用户环境中的原生进程。无托盘、开机自启、云端高可用和多节点调度。投递渠道接受不等于用户看到；未知投递不自动重发。数据库回滚应恢复升级前备份，不执行降级转换。

详细协作记录、数据库副本及完整日志位于已忽略的 `.agent-work/pa4-task-followup/phase-one-closing/`，不纳入Git。以下记录最终测试结果及历史31项归因。

## 当前版本回归结果

本轮唯一产品修复为 `e0736a3`：旧委派恢复无法确认子运行时，保存未知的委派结果快照，父运行以 `TOOL_OUTCOME_UNCERTAIN` 原子失败并删除检查点；不查询/重放不可信子任务、不生成 `DELEGATION_COMPLETED`，重复恢复幂等。普通工具未知结果仍按现有规格封禁该工具后回到模型决策。

| 范围 | 实际命令 | 结果 |
| --- | --- | --- |
| PA1–PA4业务、助理与Web | `.venv\Scripts\python.exe -m pytest tests/personal_tasks tests/assistant tests/channel/web -q --tb=short` | 193 passed，30.94s；基于e0736a3 |
| Runtime v2 | `.venv\Scripts\python.exe -m pytest tests/runtime_v2 -q --tb=short` | 453 passed，53.88s |
| 受影响身份、模型流及工具schema | `.venv\Scripts\python.exe -m pytest tests/agent/test_identity.py tests/llm/test_openai_chat_completions_stream.py tests/tools/test_tools_schema.py -q --tb=short` | 59 passed；之后的委派恢复修改不涉及这些接口 |
| 前端 | `npm test` | 21文件、159项通过；本轮未改前端产品或测试代码 |
| 前端构建 | `npm run build` | 通过；保留既有大于500kB产物提示 |

所有Python测试前打印并核对解释器为仓库 `.venv\Scripts\python.exe`。这覆盖第一阶段及相关底座，不是全仓库、全平台、长时运行或模型任意措辞测试。

最终仅将单次使用的v4静态DDL内联到迁移测试，相关 `test_reminder_runtime.py` 补验3项通过；未重新累加到193项统计。分支整体的 `git diff --check origin/master...HEAD` 曾发现两份旧文档的行尾空白及一个测试文件的末尾空行，已仅清理这些空白后复核。

### 完整业务链及升级证据

新增 `tests/channel/web/test_followup_routes.py::test_isolated_business_closure_survives_restart_and_matches_tool_and_page`，使用临时库验证创建事务和提醒、改期联动、重复扫描去重、领取并绑定后台检查、应用决定生成持久通知、重复应用同一通知、投递accepted回执、重建仓储和服务后读回、输入引用和source_quote校验、保存进展及下一联系、过期版本冲突、工具与Web读取一致、完成后取消未来提醒并停止后续跟进。

该用例由确定性的决定代替模型输出，由accepted回执代替真实桌面弹窗；它不证明新增真实模型或桌面交互成功。调度初始化恢复和周期tick继续由 `test_reminder_runtime.py` 的现有测试覆盖；模型和用户实际点击证据见前述历史验收。它们共同覆盖业务链的不同边界，不能互相冒充。

v1–v3沿用既有手工旧模式迁移用例；v4依据 `a1fd38e`、v5依据 `0c9f82d`（v6引入提交 `f2b4e3f` 的父版本）构造自包含静态旧模式，运行时不依赖Git、不调用当前初始化再降级。覆盖事务、停止状态、通知与投递回执、助理请求及操作回执、旧v1输入/请求原文、恢复和重试。v5迁移故意制造DDL冲突，核对失败时升级和DDL整体回滚。

### 原31项失败归因及处理

历史六文件当前为115项通过。31个历史失败节点中，29个属于当前接口/行为契约迁移；另外2个节点共同暴露同一委派未知恢复产品缺陷，已按既有规格修复，没有新增skip或xfail。

| 文件 | 历史失败数 | 处理 |
| --- | ---: | --- |
| `test_delegation_port.py` | 1 | 修复未知委派结果类别与父运行收尾，保留无重放及幂等断言 |
| `test_e4_runtime_safety.py` | 1 | 审批替身按approved放行，不重复要求审批 |
| `test_recovery_boundary.py` | 1 | 按当前规格验证未知工具被封禁、无重放且模型可继续 |
| `test_runtime_engine.py` | 13 | 审批替身、拒绝/普通失败回灌、冻结tokenizer预算；其中委派节点验证同一真实缺陷修复 |
| `test_tool_projection_recovery.py` | 14 | 事件协议版本按当前v2；保留投影、恢复、审批和调用次数断言 |
| `test_tool_recovery_models.py` | 1 | v2合法，未知模式样本改为v3并继续要求拒绝 |

原PA4报告保留当时失败结果作为历史记录；本报告更新当前状态，不删除旧失败日志，也不再将已处理的31项笼统登记为未解决技术债。
