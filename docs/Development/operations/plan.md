# J · 运行维护开发计划

**状态**　`feat/operations` 进入已授权实施与隔离验证。原规划阶段只交付计划、[行为规格与验收](spec.md)及独立复审记录。下文保留规划时的版本、分工和验收条件。G 负责 v11 → v12，J 仅从真实 v12 迁移到 v13。W 负责同库锁和本机认证，E 负责投递，J 只维护本机站内告警。正式合流以目标主线为准。

逐场景结果、独立复审意见及正式交付前置见[运行维护验收记录](audit.md)。

## 1. 要交付的结果

用户打开运行维护就能判断哪些工作还在正常推进。发生持续故障时，从站内通知进入诊断，查到受影响的工作和原处理入口。费用可追到实际调用及计价依据。升级或数据出错时，能在停写后创建完整备份，先验证副本，再决定是否切换。

**基线与取舍**　沿用本线对话确认的四项范围及告警规则，原话与状态见规格 §1。入口、告警时间、存储结构、计价精度、离线命令与交付顺序是 J 的技术选择。没有另行确认的产品阻塞项。共享接口未就绪只能阻止相应集成，不能改写需求。

**不做**　H 负责评测、分数、基准与门禁。W 负责 Windows 客户端、进程、安装升级、桌面鉴权与系统通知，宿主退出后的监测归 W 或基础设施。J 不部署监控平台，不接管调度、路由、执行恢复、审批或外部服务，不新增 Agent 工具、付费探测、费用限额、远程备份或自动清理。旧 Journal 保留原状。

## 2. 开工依据和依赖

规划时静态核对本树 `aed750e930efc0005698d5577250b4304e39cdc8` 与 GitHub `master` 的 `404557f28e8616382926e7bf107ded47c73731bd`。当时后者已合并连接器、浏览器，本树尚无。下列路径以仓库为根。行号指规划时的本树，标注主线者除外。

| 已有事实和证据入口 | 交付时复用或补齐 |
|---|---|
| `docker/healthcheck.py:5–11` 验证 HTTP 可达。提醒已有 `channel/web/reminder_routes.py:20–22` 的扫描时间，`assistant/history/organizer.py:522–560` 提供积压与批次，`awareness/work.py:82–98` 检查可见性。后端相对路径均从 `src/dotclaw/` 起 | 各业务继续判定自己的状态。为缺少证据的独立循环补成功、失败时间及错误码，不能把配置启用当运行成功 |
| `runtime/application/run_watch_service.py:82–97` 识别未完成提交。`trace/service.py:26–36` 重建追踪。`common/logging_setup.py:29–51` 关联运行与异常 | 使用纯读快照和安全字段。避开 `runtime/adapters/run_repository.py:341–347` 的提交恢复及 `channel/web/app.py:486–501` 的助理结算 |
| `runtime/application/engine.py:1484–1485,2155–2212,2776–2784` 包含取消补事件、用量及请求模型。`llm/proxy.py:135–183,338–368` 另有多次尝试。`journal/snapshot.py:371–381` 金额为占位 | 保留运行统计和 H 口径。仅在代理与驱动补尝试、分批及实际用量，执行结果不依赖统计落盘 |
| `personal_tasks/sqlite_repository.py:215–225,370–405,469,845–858` 有版本分派、通知类型约束与递增 ID 游标。主线 `connectors/store.py:50–71` 授权按库路径隔离 | 先确认共享库下一可用版本和通知变更。不得借用提醒类型或把凭据当一般设置打包 |
| [已有离线回退说明](../../background-tasks.md#个人助理数据库升级和回退)、`runtime/migrate_storage.py:48–52,432–475`、`background/artifacts.py:34–65`、`compose.yml` | 复用数据库快照、暂存发布与产物摘要，覆盖数据卷外资源。迁移备份和桌面升级副本都要经过 J 的完整性检查才能列为有效 |

**跨线接入条件**

- W 工作树的 `docs/Development/windows-client/spec.md`、`bootstrap/storage_lock.py`、`desktop/local.py`、`desktop/gateway.py` 是并行方案和工作副本，尚非上述主线的已发布接口。复用同一数据库独占权、当前连接身份与停机窗口。W 持锁时直接传入持有证明，J 不重复获取。无互斥保证时只允许诊断和独立副本校验，不能宣称可以安全备份或切换。
- 共享入口包括 `bootstrap/application_host.py`、`channel/web/app.py`、`frontend/src/App.tsx`、通知及数据库初始化。合入前复核其最新版本，保留连接器路由、浏览器关闭顺序和现有权限。由原模块维护其公开契约，J 只接入规格 §2 的最小操作。未合入的接口先用替身验证，再用相同用例验真实接入。
- 评测夹具和独立基准不得混进个人账目。H 需要的数据来自现有运行事实或经授权的只读汇总。J 不创建第二套评分字段。

## 3. 分步交付与验证

下表顺序也是建议的提交顺序，每一步只有一个可独立检查的结果。拟新增文件位于 `src/dotclaw/operations/`，路由和界面沿用现有工程。先冻结对应规格样例，再做接入。

| 步骤及依赖 | 改动边界与用户可见结果 | 通过条件，对应规格 §8 |
|---|---|---|
| 1 · 只读健康和诊断。依赖现有运行仓储与可见性判断 | `health.py`、`diagnostics.py`、`channel/web/operations_routes.py` 接入宿主、`app.py` 和前端维护视图。先在 `llm/proxy.py` 和 `usage.py` 独立落逻辑终态，支持零出站与重启。增加 `operations/__main__.py` 的离线检查。固定时钟与替身先行 | J01–J05（J04 新通知用替身）、J08 的请求终态和 J14 的诊断部分。服务可达但扫描停滞能定位，断流和待提交不会误报终态。查看和导出不写业务数据，宿主不能启动时仍能检查 |
| 2 · 验证整套备份和回退。依赖步骤 1 的离线入口与同库独占契约 | `backup.py`、离线入口、启动前的未完成切换检查及持锁升级准入。覆盖 Web、CLI、直接初始化、W 和绕过宿主的 `runtime/migrate_storage.py` 写入口。备份 v11 与步骤 1 的逻辑终态库，沿用 SQLite 快照及产物登记 | J10 的 v11 部分、J11–J12、J13 的准入部分、J17。旧回执、W 私有快照、停写失败、版本冲突和切换中断均不得越过准入。独立迁移不得抢占空出的根，隔离首次启动验证不重放 |
| 3 · 持续异常只提醒一次。依赖步骤 1 的观察点及步骤 2 的升级前备份 | `alerts.py`、独立巡检、`personal_tasks/notification_models.py`、`personal_tasks/sqlite_repository.py`、`awareness/schema.py` 的版本衔接、通知路由。同步更新前端 `types.ts`、`useNotifications.ts`、`NotificationCenter.tsx` 和导航 | 真实通知仓储重验 J04、J06–J08、J13 的通知迁移、J14 的通知部分、J16。先验证旧库迁移与回滚，再验证同一异常跨重启只新增一条、恢复更新原条、再发产生新条及投递隔离 |
| 4 · 解释费用去向。依赖步骤 1 的归属、步骤 2 的数据清单 | `usage.py`、`llm/proxy.py`、`llm/drivers/openai_chat_completions.py`、压缩与向量调用方、维护页面。复用配置解析和宿主注入。将用量库和本地价格纳入备份 | J09、升级后的 J10、完整 J13–J15。固定账例可逐笔复算，零值与未知分开，重试、降级、分批、委派不重计。统计故障不改变模型调用结果 |
| 5 · 联合验收。依赖上述功能与真实共享接口 | 串联通知、健康、费用、故障与恢复。核对 `README.md`、`docs/background-tasks.md` 和 `docs/docker.md` 的运行入口、权限、版本与回退说明 | 全部 J01–J17。分别记录静态检查、受控测试、隔离安装演练和未验证环境。无独占、身份或版本证据的入口不得放行 |

## 4. 验证与发布边界

未来验证使用隔离配置、可控时钟、模型响应替身、临时业务库和多目录样本。Windows 先运行 `.venv\Scripts\python.exe -c "import sys; print(sys.executable)"`，确认项目解释器后才用其执行 pytest。前端按 `frontend/package.json` 的既有测试脚本。保存输入版本、预期与实际结果、写入差异和故障注入位置，证据不得带用户资料。

| 回归面 | 已有测试入口及新增断言 |
|---|---|
| 纯读与隐私 | `tests/trace/test_service.py`、`tests/trace/test_json_exporter.py`、`tests/channel/web/test_run_watch.py`、`tests/test_logging_setup.py`、`frontend/src/RunObservation.test.tsx`。对照读取前后文件摘要、表记录和外部调用计数 |
| 提醒和通知 | `tests/channel/web/test_reminders_notifications.py`、`tests/awareness/test_notification_delivery.py`、`tests/awareness/test_migration.py`。覆盖旧未读、引用、原生派发及旧客户端游标 |
| 独立迁移 | `tests/runtime_v2/test_legacy_codec.py:103` 与 `tests/runtime_v2/test_pa5_runtime_fix_regressions.py:85`。保留 `--check` 只读和重复发布核对，增加占锁、切换中断和恢复后的准入检查 |
| 模型与恢复 | `tests/runtime_v2/test_llm_response_observability.py`、`test_llm_proxy_adapter.py`、`test_llm_context_compactor.py`、`tests/llm/test_model_router_contract.py`、`tests/background/test_artifacts.py`、`tests/assistant/history/test_release_preflight.py`。新增 J 组合样本，分别复核金额、泄露和恢复后引用 |

上线前需保留配套程序、配置和整套升级前备份。任何旧库迁移写入前，启动者持锁比对当前停写基线和已验证副本。无匹配证据时拒绝升级，不能只看最近备份回执。共享库版本升级只在隔离副本验收后执行。失败则停止准入，保全新写入，按规格 §7 整套回退。旧版不得打开升级后库。既有事件、日志、Journal 和旧迁移工具不删改历史格式，本任务不涉及整库重构或替换评测接口。
