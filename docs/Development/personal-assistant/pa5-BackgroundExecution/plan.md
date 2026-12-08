# 运行归属与后台执行开发计划

更新：2026-12-08。状态：阶段 0—7 实现完成，追加动态复验结果见 §14。依据 [scope.md](scope.md) 与 [spec.md](spec.md)。同一开发窗口、同一分支完成一个 PR；内部按以下依赖阶段提交与验收。当前分支为 `feat/assistant2`，实施前重新核对工作区，不能覆盖他人修改。

## 1. 执行约束与交付责任

**当前验收方式（2026-12-08 用户追加授权）**：重新对照三份基线审查并修复，执行动态回归与隔离数据端到端验收。此前阶段 1—7 的静态验收记录仅表示当时证据，不能代替运行通过。保留 T01—T30 契约，按实际结果更新最终验收；修复使用中文 commit，不操作正式用户数据。

- spec 是接口、模型、状态、时间与故障行为的唯一技术契约；本计划不重复定义第二套字段。工程师不得以“更方便”改为会话伪装、内存定时任务、全历史注入或自动重跑中断任务。
- 先实现可测契约与适配器，再切真实调用方。每阶段门槛通过才进入依赖它的下一阶段；允许同一阶段内独立文件并行，但不因此省略整合验证。
- 新增代码注释用中文；严格类型，不能通过宽泛 dict/Any 绕过模型。外部输入校验在边界，内部不堆叠无依据检查；错误有明确记录和出口。
- 当前已进入实施，由主代理按实际验收更新本文件。协作契约、任务、checkpoint、交接及验证日志统一保存到已忽略的 `.agent-work/pa5-background/`，不得提交 Git；正式 scope/spec/plan 继续作为可提交设计基线，不能将计划用例标为已运行通过。

## 2. 阶段 0：冻结当前行为与迁移样本

**目标**：确认真实调用面与旧数据格式，建立后续回归依据，不先改运行代码。

- [x] 阅读当前 AGENTS.md 与变更状态；记录 git commit、分支、运行目录、SQLite user_version、启用身份和工具名单，只记配置结构，不输出密钥。
- [x] 核对 spec 涉及的现有路径：runtime/application、runtime/domain、runtime/adapters、context、bootstrap、orchestration、session、tools、assistant、personal_tasks、channel/web、trace/eval、frontend。
- [x] 建立测试 fixture：普通会话成功/失败/挂起/取消、固定助理聊天、跟进 pending/running/成功/重试、父子委派、成功提交中断、取消提交中断、工具账本未决。静态迁移样本与现有故障测试构造点共同覆盖，详见 verification；使用脱敏临时数据，不复制用户真实隐私。
- [x] 盘点每个 session_id 的职责，标成运行定位、真实聊天业务、来源引用或历史证据。禁止全仓替换 session_id。
- [x] 运行必要基线测试，记录现有失败；新失败归本次修复，既有失败需有证据说明，不能以增加 skip/xfail 消除。

**验证**：原有 runtime_v2、assistant、orchestration、context、personal_tasks、tools、channel/web 核心测试；前端现有 assistant/task/notification 流程。进入阶段 1 前必须有可加载的旧样本与调用方清单。

## 3. 阶段 1：归属模型、端口与运行文件兼容

依赖阶段 0。实现 spec §2、§9，暂不接新后台任务业务。

**新增**：`runtime/domain/scope.py`、`runtime/adapters/legacy_codec.py`、`runtime/migrate_storage.py`；`tests/runtime_v2/test_run_scope.py`、`test_legacy_codec.py`。

**修改**：domain/facts.py、context.py、events.py、cancellation.py、tool_recovery.py；application/dto.py、ports.py、execution.py；文件/内存运行仓储、检查点/审批仓储、_file_support.py；config/settings.py。

- [x] 实现 RunScope（运行归属描述）、InputSnapshot（冻结输入）、RunProfile（执行策略）、ExecutionBinding（工具绑定）及严格序列化，scope 三元组 key 无碰撞。
- [x] 所有运行事实与控制端口按 spec 从 session_id 迁移到 scope；保留真实会话投影字段，测试内存与文件适配器共享契约。
- [x] 新根目录按 run_id 寻址；不存在返回 None，归属不符拒绝，损坏失败，不能扫描旧目录静默兜底。
- [x] 实现离线 --check/--apply、备份清单、staging 发布、重复运行校验；旧 JSON 字节和哈希不做全文替换。
- [x] 实现唯一 legacy 解码入口；旧成功/取消/工具意图与跟进冻结请求全部覆盖；新增运行文件按 spec §9 的 v5 容器/存储标记写入，保留工具账本独立语义版本。
- [x] 保持成功提交原有提交权和顺序，只将真实会话投影改为可选；后台业务数据库尚不接入此协议。

**门槛**：T01 的序列化/存储部分、T03 的提交协议单测、T22—T23 的离线迁移 fixture；旧运行文件迁移前后可读事实一致。运行锁、真实入口与兼容 API 在阶段 2 验证；阶段 1—2 为同一次不可独立发布的运行切换，不要求此时通过依赖后续协调器的整体验收。

## 4. 阶段 2：通用协调、入口与既有跟进/委派迁移

依赖阶段 1。实现 spec §2.3，保持既有产品行为。

**新增/替换**：`runtime/application/run_coordinator.py` 替代 session_run_coordinator.py；必要受信 profile 构建放在各业务适配器，不新增通用插件注册层。

**修改**：engine.py、request_factory.py、approval_service.py、cancellation_service.py、run_watch_service.py、agent_policy_resolver.py、session_conversation_projector.py；context/provider.py、defaults.py、contracts.py、slots.py、slot_manager.py、plan_configuration.py；bootstrap/runtime_factory.py、session_interaction.py、application_host.py；assistant/service.py、followup_runner.py、followup_coordinator.py；orchestration/runtime_delegation_adapter.py、dispatcher.py 及相关任务模型；会话 Web/CLI、trace/eval 与测试调用方。

- [x] 按 scope.key 互斥；同会话 FIFO 保持，跟进检查与助理聊天分离，取消不等待长时间的运行锁。
- [x] 引擎中的助理来源输入约束移至受信跟进适配器；通用输入 role 与来源追溯仍有精确类型，不接受随意伪造请求。
- [x] 跟进提示词、无工具策略、单轮限制、时限与结果解释归跟进业务；通用策略/上下文核心不 import 助理模块。
- [x] ContextOwner/缓存按 scope 定位；后台禁止隐式 memory/user_info/history 载入，聊天原有上下文不减少。
- [x] 新子运行不创建 Session；父子 scope、parent/root、稳定子 run_id、权限交集和结果回灌保持。原有子会话可回看，新子运行通过 spec §7 的通用 run events 入口从父步骤进入，不伪造 session URL。
- [x] 更新观察/取消/审批定位与会话删除；保留旧会话 HTTP 响应适配，不把后台或来源关联当作会话子文件删除。
- [x] 迁移完真实调用方后删除旧协调器与导出；历史格式兼容仅保留在 legacy_codec，不留下新代码调用旧入口。

**门槛**：T01—T06、T22—T23、T24 的旧入口兼容/子运行观察部分，以及 T20 的原工作台行为基线；后台权限部分留阶段 5、后台 Web 控制限制留阶段 6。原工作台聊天/审批/父子取消/恢复、助理对话/跟进均通过，必须有“固定助理会话不存在仍能提交跟进”的受控测试。

## 5. 阶段 3：后台模型、SQLite 与两入口委托

依赖阶段 1—2。实现 spec §3、§6，调度启动开关暂关闭。

**新增**：background/models.py、schemas.py、repository.py、sqlite_repository.py、service.py；tools/background_tools.py；scheduler/calendar_rules.py 的规则校验/首个时点计算；测试目录 `tests/background/`（纳入 pyproject testpaths）。

**修改**：personal_tasks/sqlite_repository.py 的 v7 迁移入口及事务删除关联；reminder_rules.py 抽取已有日历纯函数并保持提醒回归；tools/discovery.py/注册装配、默认工作台与助理身份工具清单；bootstrap/_host_components.py、application_host.py；前端工具回执引用类型。

- [x] 按 spec 建表、约束、索引与严格 JSON 模型，业务 ID 与原事务 ID 分离，task_id 可空。
- [x] 写入幂等回执与操作在同一 SQLite 事务完成；模型和网页不能提供伪造 source。
- [x] create/update/stop/archive/list/get 共享服务，模型仅提交所支持的结构；不把“目标够不够好”编写为关键词规则。
- [x] 默认值、字段限制、时间校验、epoch 重置、可选事务删除行为确定执行，不留给每个入口自行决定。
- [x] 实现 tool get/list 与明确 ID 修改；重名不自动选择，无支持能力不谎报“已开始”。
- [x] 独立默认身份不持有创建后台任务的工具，杜绝递归注册任务。

**门槛**：T07、T10 的服务/工具契约，T08 的时间输入校验，T21 的外键行为，T25 的迁移/SQL 约束；HTTP 路由在阶段 6 验证，共用服务命令以 fixture 核对。重放写请求不生成第二任务；全新、v6 与更早版本升级 fixture 均可升级。真实调度 T08—T09 留阶段 4。

## 6. 阶段 4：调度、执行适配与交付一致性

依赖阶段 3。实现 spec §4，使用受控 Runtime adapter 先覆盖全部状态，再接真实运行协调器。

**新增**：background/coordinator.py、runtime_adapter.py、prompt.py；tests/background/test_scheduler.py、test_execution_protocol.py、test_continuity.py。补齐阶段 3 的 scheduler/calendar_rules.py 反向定位与 due_range。

**修改**：scheduler/reminder_scheduler.py 或 Host 同一调度器装配新的独立 tick 回调，不改提醒离线行为；background 仓储事务；CancellationOrigin（取消来源枚举）与控制适配。

- [x] 扫描、合并 queued、推进 next_fire_at 同事务；不增加重复扫描水位。单实例 tick 锁，默认 2 个根执行；不新增每任务常驻协程或内存 job store 事实源。
- [x] 领取冻结任务版本、epoch、前次进展引用；prepare/dispatched/start 按 spec 顺序，不在事务里执行模型。
- [x] 加入逐边界 fault injection，覆盖 request 保存前后、prepare 前后、dispatched 前后、运行终态与业务结算前后。
- [x] 独立模式不读旧进展；延续模式只读同 epoch 有效记录；失败不覆盖，任务实质修改后不沿用旧目标摘要。
- [x] 最终消息解析为规定结果；非法格式如实失败不自动重跑；artifact 引用校验，partial/blocked 不显示为完整成功。
- [x] 完成/停止/有效期/超时竞争使用通用控制事实裁定；取消意图保存后崩溃能重新交付。明确区分元数据、内容、时间变更对 queued 的影响，停止安排不取消 preparing，单次结算不覆盖 stopped/expired。
- [x] 启动恢复区分未开始领取与已提交执行；派发后不明状态绝不自动再跑；历史跟进原有恢复不受此新业务规则覆盖。

**门槛**：T08—T16；产物引用先用仓储 fixture，T19 真实文件补交付留阶段 5。不真实调用外部工具即可确定性验证时间、重启、合并与结果幂等。调度不得在测试中靠真实 sleep 等待数分钟，使用注入时钟和显式 tick。

验收记录：阶段 4 已完成静态契约审查与修正；AST 和差异空白检查通过。T08—T16 的动态行为未执行，勾选表示实现及静态核对完成。

## 7. 阶段 5：权限、文件冲突与产物

依赖阶段 2、4。实现 spec §5。文件能力必须通过工具链，不允许后台协调直接替模型任意读写文件。

**新增**：`tools/file_access_guard.py`（本应用文件版本检查与短路径锁）、后台产物工具（可放 background_tools.py 的独立受限注册集合）；tests/tools/test_background_file_guard.py、tests/background/test_artifacts.py。

**修改**：tools/base.py、executor.py、policy.py、builtin/file_tool.py、runtime/adapters/tool_executor_adapter.py；身份配置与配置校验；委派 binding 传播。

- [x] 全局、身份、运行绑定权限取交集，不能通过 workspace 提示词或工具参数扩权；后台 shell/MCP 写入不作为绕过文件保护的入口。
- [x] 启动时加载配置、领取时冻结身份模型与工具名单，网页和模型不自选特权身份；显式开放受限 delegate，子 profile 不重新引入隐藏记忆。凭据仅引用既有配置，不将密钥加入请求或日志。
- [x] 默认产物按执行隔离；后台覆盖已有文件需本次成功读取的版本证据，版本比较与写入同路径锁；不同任务读旧版本后写入产生明确 file_changed。
- [x] 普通工作台写工具进入相同短路径锁但不强加后台读取流程，回归原行为；外部进程不在保证范围内，文档不声称全文件系统锁。
- [x] 未批准写操作保持既有 ask/deny；等待审批可查可停止，不自动批准；不新增后台复杂审批界面。
- [x] 产物保存、账本证据、索引补交付与下载服务可用，HTTP 下载阶段 6 接入；子运行产物归根执行，已结算产物不能被后续后台写入覆盖。文件不存在/hash 改变拒绝冒充旧产物；JSON/CSV/HTML 仅按安全文本下载。

**门槛**：T17—T20；真实临时目录验证文件内容、版本和权限，包含父子调用；不以 mocked write 代替关键冲突验收。

验收记录：阶段 5 完成静态契约审查与修正；AST、差异空白检查通过。文件竞态、实际权限调用与补索引的动态行为未执行。

## 8. 阶段 6：Web、后台页面与通知

依赖阶段 3—5。实现 spec §7—§8。

**新增**：channel/web/background_routes.py、background_schemas.py；frontend/src/BackgroundTasks.tsx、BackgroundTaskDetail.tsx、useBackgroundTasks.ts 及测试。

**修改**：Web app router；frontend App、工具结果引用、通知类型/中心/投递、事务详情相关链接；notification_models.py、notification_service.py、sqlite_repository.py、native_notification_dispatcher.py、Web 通知 schemas。

- [x] 任务列表/详情完整，不强制 task_id；两个聊天入口回执均能跳转。
- [x] 当前执行停止与停止未来安排分别操作；202 显示“正在停止”，从运行事实确认终态，重复点击和迟到响应不倒退状态。既有通用恢复/审批入口拒绝后台 scope 的本期不支持控制，不能绕过后台业务。
- [x] 动态轮询随页面生命周期停止；页面关闭不取消后台任务；错误和部分产物可查。
- [x] 后台通知没有事务成员也能列出、计数和投递；去重由 execution_id 保证，不依赖标题或时间比较。
- [x] 联系时段与 silent/each 生效，Windows 深链进入正确后台执行；旧提醒/跟进点击不回归。
- [x] 查询接口不具副作用，下载不能拼任意路径；删来源会话或事务后任务仍可查可执行。

**门槛**：T21、T24 的后台 Web 控制限制、T25—T28；前端单元测试、TypeScript build 与真实浏览器路径通过。记录通知生成/渠道接受/实际系统弹窗三种证据，不能混为一谈。

验收记录：阶段 6 已完成接口、页面和通知链静态审查，AST、TypeScript noEmit 与差异检查通过；浏览器、API运行、原生弹窗均未动态验证。

## 9. 阶段 7：整体验收、清理与交付

依赖所有阶段。一个 PR 最终统一切换，无新旧后台双跑。

- [x] 静态核对旧数据迁移、中断、重复执行及备份恢复路径；保留必要测试场景，不执行迁移演练，不操作用户正式数据。
- [x] 按 T29、T30 静态贯通两入口、调度、结果与页面调用链，明确实际模型质量和端到端运行未验证。
- [x] 核对运行时核心无 assistant/background 业务导入，无假会话创建；后端及前端调用方全部切换。
- [x] 完成必要静态检查；实现后更新 README/Wiki 的运行存储、后台任务和权限配置使用说明，提供不含凭据的示例。
- [x] `.agent-work/pa5-background/verification.md` 记录 commit、环境、实际静态验证命令、结果及未执行的动态验收，不提交此日志。
- [x] 对照 scope/spec 逐项验收，未通过项不得以“后续优化”关闭。本期外事项只在 followups 的指向基线中记录，不混入实现。

验收记录：159 个变更 Python 文件 AST 解析通过；复用阶段6最终 TypeScript noEmit 通过证据；基线至HEAD差异检查通过，协作目录未追踪。真实模型、API端到端、浏览器与原生弹窗、实际迁移未验证；未操作用户正式数据。

## 10. 验收矩阵

| ID | 验证行为 / 必须观测到的结果 |
| --- | --- |
| T01 | 三种 scope 序列化、缓存/锁隔离；不同 kind 或 context 不串用，错误归属拒绝 |
| T02 | 无 session.json 的真实非会话 prepare/start/result；消息、事件、检查点、取消可查 |
| T03 | 成功提交各故障点补偿；有/无会话投影都不重复事件或消息 |
| T04 | 同上下文串行、不同上下文并发；cancel 不被长运行锁阻塞 |
| T05 | 助理聊天与跟进同时执行；跟进提示/权限/重试保持原行为且不借固定会话配置 |
| T06 | 子运行独立 context、父结果回灌、父子取消；无伪造子会话，子权限不能扩大 |
| T07 | 两入口创建相同契约；task_id 为空；无会话来源不伪造 session；幂等先于版本校验，重复 operation_key 返回原回执，换目标/操作冲突 409 |
| T08 | immediate/at/daily/weekly/monthly/yearly；时区回拨、跳时、月底、闰日；无忙等或大量补跑 |
| T09 | 同 job 活动一条+queued 一条；重叠多轮合并区间、原周期锚点不漂移 |
| T10 | 更新 version 冲突；元数据保留 queued，内容更新 queued/epoch，时间变更才作废重排；当前快照不变，已领取单次不隐式增加执行 |
| T11 | 所有 §4.3 提交边界崩溃：未开始可继续、派发后不自动重跑、终态仅补交付 |
| T12 | 有效期/单轮 TTL/超时、排队过期；到期与成功竞争不能改写成功终态；禁用后台拒绝登记与领取但保留停止/交付，启用后按原游标补触发 |
| T13 | 取消当前不停止周期，停止周期只取消 queued、不取消 preparing/dispatched；取消意图交付崩溃恢复，重复停止幂等，最终生命周期不倒退 |
| T14 | independent 不带进展；continue 精确带同 epoch 最近有效进展，失败/无进展不覆盖 |
| T15 | completed/partial/blocked/非法 JSON 分别呈现；未登记产物 ID 拒绝 |
| T16 | 父子未清理完禁止该 job 新轮次；已退出驱动的历史不确定效果仅阻塞本 job，不永久占全局槽；等待审批可停止且不自动恢复 |
| T17 | allow/ask/deny 与全局上限生效；secret 引用不含值，子身份不能绕过范围 |
| T18 | 两任务读取同一文件后分别写：第一成功、第二 file_changed；新建竞争不静默覆盖 |
| T19 | 文件写入后回执/索引中断：核验与补索引，不重发写入；子产物正确归根执行，后续后台执行不覆盖已结算产物，取消不宣称回滚 |
| T20 | 普通工作台文件写/审批/委派回归；后台原始工具和子工具都经过文件保护 |
| T21 | 任务/来源会话删除关联变化，不级联删除独立 job/产物；查询没有启动副作用 |
| T22 | 旧普通/助理/跟进/父子样本迁移，ID 和历史哈希保持，可恢复旧未决投影 |
| T23 | 迁移重复、损坏、重复 run_id、staging 中断与回滚，不能启动半迁移状态 |
| T24 | Trace/Eval、Web 旧会话 API、取消/审批/恢复测试兼容；新接口只接受合法 scope；无会话子运行可观察，后台不能经通用入口恢复/审批 |
| T25 | v6→v7 与全新数据库；通知没有 task 成员仍可查询，重复 settle 不重复通知 |
| T26 | 页面停止按钮显示真实进度，列表/详情/下载/来源深链，断网恢复不重发业务 |
| T27 | each/silent、联系时段、原生点击和重复投递，旧提醒/跟进行为不变 |
| T28 | 前端 TypeScript build、路由与轮询清理；HTML 产物不在应用源下执行 |
| T29 | 从助理交代“整理指定本地资料并生成 Markdown 报告”，不关联事务；关闭网页，后台产物完成后重新进入可查，原文件未越权修改 |
| T30 | 从工作台登记近期单次/周期汇总，使用可控时钟或短测试周期完成多轮，验证延续、重叠、停止、过期；另以真实模型至少完成一轮，记录外部读取证据 |

T29/T30 是本阶段选定的中性验收工作，不绑定 GitHub 或用户个人档案。受控测试使用合成资料；真实工具验收只能使用授权可读资料。真实结果未达目标时修提示词/输入契约并回归，不靠改测试期望宣称成功。

## 11. 动态复验与验证边界

按当前授权执行必要静态检查、pytest/Vitest、构建、隔离宿主/API/浏览器链路及真实模型验收。先核对项目解释器，不升级依赖、不操作用户正式数据。保留原有行为断言，旧测试适配新接口，不通过 skip/xfail 或降低断言消除失败。

日志与协作记录仅存已忽略的 .agent-work/pa5-background/；真实模型或外部服务不可用时记录具体失败，不能将受控模型通过冒充真实模型通过。

## 12. 删除与兼容清单

| 项目 | 删除条件 / 搜索验收 |
| --- | --- |
| session_run_coordinator.py 及旧导出 | 全部真实调用方使用通用协调器，T04—T06/T24 通过；rg SessionRunCoordinator 仅允许历史文档 |
| runtime 核心的跟进特判/导入 | profile 与适配器承担原行为，T05 通过；rg assistant_followup/followup_system_prompt 检查核心，不允许业务分支 |
| 通用运行 DTO/仓储 session_id 必需参数 | scope 替代且 T01—T04/T22 通过；真实会话适配、来源和 legacy codec 可保留字段 |
| 新委派创建伪会话路径 | 新父子运行可观察可取消，T06/T24 通过；rg SessionManager.create 检查 delegation 链路 |
| 旧运行目录作为活动写入源 | 完整迁移 manifest 与读取校验通过；不在本 PR 自动删除用户备份或原始目录 |
| 历史 codec | 本 PR 保留，有真实存量读取者；只有以后全部数据转换且验证完成才删除 |
| 重复后台状态/隐式重试分支 | SQLite 只持交付阶段，实际控制取 Runtime；T11/T16 证明不重复执行 |

## 13. 推荐提交与最终门槛

推荐顺序：基线 fixture → scope/存储/迁移 → 协调与跟进/委派迁移 → 后台数据与业务工具 → 调度与一致性 → 权限/文件/产物 → 页面/通知 → 整体验收及文档。提交可细拆，但不能合并掉阶段验证。

交付必须同时具备：spec 所有模型与 API 实现、两入口调用链贯通、旧数据迁移路径完整、后台查询/停止及文件权限/冲突契约实现、故障分支完整、scope/spec/plan 一致和必要静态验收证据。动态运行及真实场景效果按 §1 的追加授权复验，分别记录通过与外部阻塞。没有“由实现者自行决定”的关键分支；发现新事实由负责人更新唯一规格后再继续。

## 14. 2026-12-08 整体审查与动态复验

本轮修复：首次持久化写入顺序、成功/取消提交事件版本恢复、审批与检查点适配遗漏、工作台上下文隔离、会话编辑租约、委派来源与权限上限、后台输入产物解析、清理失败后的并发释放、重复迁移对可变业务库的误判，以及详情状态、停止按钮和部分完成通知。历史事件可省略字段只在 legacy codec 补齐，新格式仍严格校验。Trace 保留审批前的工具开始点及恢复阻塞原因；Eval 审批适配统一 scope，批准后的预检不再次要求审批。

已运行证据（日志均在忽略目录 `.agent-work/pa5-background/audit/`）：

- 后台、助理、事务、Trace、Eval、Session、Context 联合动态回归：456 passed（`business-final.log`）。
- Runtime 与委派完整整合回归：477 passed（`runtime-final.log`），包含归属、取消、审批、委派、迁移、旧格式兼容及提交恢复。
- Web API：105 passed；前端：22 文件、165 tests passed，生产构建通过。
- 工具完整回归：303 passed、3 skipped（既有平台/环境条件跳过，本轮没有新增 skip）。
- 隔离真实宿主/API：两个聊天入口登记 → 调度 → 实际工具保存产物 → 查询/下载/通知；另验证单次定时与运行中取消，3 tests passed，已包含在上述 456 项内。仅模型边界使用可控替身。
- 浏览器：后台列表、完成详情、产物链接、通知中心及通知跳转到正确执行记录通过。使用独立数据和本地服务，验收后关闭服务。
- 真实模型：`gpt-6.1-terra` 经当前配置的模型服务完成 `builtin.files.read_text` → `builtin.background.save_artifact` → 结构化结果 → completed → HTTP 下载。报告准确包含合成资料的 3 + 2 = 5 项及待办，读工具回执含源文件哈希，产物索引含报告哈希。证据：`real-terra-retry.log`、`real-terra-retry-data/result.json` 与 `report.md`。此前 `gpt-5.6-terra`、`gpt-6-luna` 均返回 403，不能算通过；测试临时切换模型，未修改项目默认配置。

原生系统通知点击、真实用户旧数据迁移未在本轮执行；隔离迁移与通知数据/API 回归不等同于这些外部场景通过。没有推送、建 PR 或修改 GitHub issue。

### 后续容器恢复（2026-12-08）

按用户要求重建开发镜像并恢复 5173 服务。实际旧数据暴露早期 run.json 缺 origin 的兼容遗漏：legacy codec 按旧语义补 user/null，原文件不变，定向回归 6 passed。Docker 配置示例和本地配置显式设置 background.workspace_root=/workspace，与工具工作区一致。

停服后执行容器内迁移 check/apply：18 条旧运行完成迁移，自动备份路径为 data/runtime.backup-b1f468695cf448bb8bbd6de00a5ab8c9。原目标目录没有迁移清单，先完整保留到带时间后缀的 runtime.pre-migration 目录，再迁移并将其中 30 条无 ID 冲突的新格式运行复制回统一运行目录；原目录及备份未删除。容器 healthy；通过 5173 检查首页、sessions、notifications、background/jobs 均 HTTP 200。此记录补充了上述审查轮次未执行的实际数据迁移，不代表已验证原生通知点击。

### 开发点收尾清理

删除通用协调器中没有消费者的前台排队计数及其 try/finally、未被协调器使用的 execute 端口声明、仓储中不再承担重试职责的单行转发。保留实际 FIFO 锁、短状态锁、子运行准备的持锁内部入口和公共引擎 execute。前端删除未使用的列表 taskId 参数及恒为 true 的页面 active 属性，事务关联查询仍保留在 API 和事务关联组件中。

删除空 tests/runtime 包及测试路径配置，更新已完成迁移但仍写“待迁移/xfail”的契约说明。模型测试显式携带运行归属，取消测试分别验证请求受理与实际收尾。基准场景迁移到 scope/input_snapshot/profile，保留场景与证据断言，不恢复废弃 DTO 别名。历史数据 codec、冻结样本及旧账本导入仍有真实消费者，继续保留。同步修正当前文档和通用运行代码中的旧会话术语。

恢复基准后发现同一运行多轮历史压缩会把候选版本递增多次，最终投影却只追加一版。现固定本次运行候选版本为进入运行时的已提交摘要版本 + 1，多轮压缩替换该候选；成功后仅提交最终摘要，失败/取消不写入会话摘要。

最终默认回归：`pytest -q --tb=short --maxfail=3`，1837 passed、3 skipped（既有平台/环境条件），400.56 秒；默认收集 1840 项。前端 165 tests passed，生产构建通过。日志：`.agent-work/pa5-background/cleanup/`。基准组包含审批拒绝不执行工具、首次摘要版本与最终快照边界/正文一致的回归。基准恢复子进程和取消浏览器 pilot 脚本完成接口迁移及静态编译，本轮没有启动这些外部实验。过程中一次 HTTP 流准备超时单独复跑通过；一次测试后写入导致的空数据集已恢复并重新执行上述最终默认回归，未使用先前结果作为交付依据。
