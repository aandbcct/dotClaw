# G · 时间与日程管理开发计划

以下保留独审通过时的计划和静态基线。该版本已在 `fc12009` 归档。其后已授权在 `feat/calendar` 开发、隔离验证和提交正式 PR，未授权生产升级或部署。产品规则和 G01–G33 见 [spec.md](spec.md)，实际验证与未验范围见 [verification.md](verification.md)。

## 1. 目标和决定来源

用户能在个人助理里查到连续空闲时间，说“那就安排进去”后得到真实、可回查的日程。改期时能看到冲突、受影响的准备任务和提醒，换到事务页仍是同一份安排。

**已确认**　用户认可“明确要求代为安排时直接保存”，原话为“我也认可第二种，助理就要有足够的自主性”。用户授权负责人按目标决定常规取舍。只有查询或推荐意图时不写正式安排。用户对具体冲突的选择、对另一项既有承诺的处置不能从这条授权推导出来。外部连接归 B，投递渠道归 E。

**负责人选择**　沿用个人事务和助理请求，补齐时间区间、可排窗口、冲突校验及日／周视图。明确委托的首次排入或用户逐项指定时间可直接办。让助理重新分配已排时段须先展示差异，即使最后只动一项。只为新委托的可估时任务估时，向用户标明估计。撤销通过原业务动作反向处理。上述选择均接受本轮文档评审，不表示用户已逐项决定。

**待拍板**　当前没有阻塞产品分歧。B 若尚无完整忙闲读取契约，本地日程独立交付，外部范围明确标为未核对。版本号、前端组件兼容性由开发前实查决定，无需用户先选库。

**已有路线**　[#71](https://github.com/aandbcct/dotClaw/issues/71) 要求可审阅草案、预计耗时和优先级，说明未排原因。[#72](https://github.com/aandbcct/dotClaw/issues/72) 要求确认后落地、重排展示差异且保护锁定项。保留草案和重排的确认边界，本轮认可的直接安排只覆盖用户明确授权的范围。这两项需求记录不等于已完成或授权自动移动旧安排。

## 2. 基线与边界

核对时间为 2026-12-27（上海）。工作树 `aed750e`，GitHub `master` 与本地 `origin/master` 核对时均为 `404557f`，已合入连接器和浏览器。以下为静态证据，不代表运行通过。以开发时实际集成基线重新核对共享文件，不将旧工作树整文件覆盖到主线。

| 现状和问题 | 证据入口（相对仓库根目录） | 处理 |
|---|---|---|
| 事务已有事件／任务、日期／时刻、关联关系，列表日期条件只查截止 | `src/dotclaw/personal_tasks/models.py:53–87`、`service.py:113–169`，本目录上级 [PA3 增量](../pa3-NaturalLanguageAssistant/planning-extension.md) 和 [验收记录](../pa3-NaturalLanguageAssistant/verification.md#L134) | 保留列表，日程按区间相交读取，结束时间进入结构化安排 |
| 页面、工具、跟进反馈均能改时间 | `frontend/src/PersonalTaskEditor.tsx:52`、`src/dotclaw/channel/web/personal_task_routes.py:20–72`、`assistant/service.py:695–789`、`personal_tasks/followup_repository.py:1017–1036` | 校验落到共用写事务内，覆盖新建、带提醒新建、替换、重开和反馈 |
| 规划整单创建，普通批量按项保存进度 | `assistant/service.py:1160–1261,1542–1775`、`tests/assistant/test_plans.py:84`、`tests/assistant/test_batch.py:9` | 保持原独立批量语义，关联改期按最终集合原子提交 |
| 事件前提醒能联动，扫描的一次性列表漏掉它。精确计划的结果检查按开始加一小时生成 | `personal_tasks/sqlite_repository.py:256,571–616,722–745`、`followup_rules.py:27–36`、`followup_repository.py:155–182,1187–1283` | 先复现到期风险，统一一次性规则。长事件、跨日及只改结束时间均需联动 |
| 共享库收尾为 v11，安排 JSON 严格比较键集合 | `personal_tasks/sqlite_repository.py:188–225,370–405`、`awareness/schema.py:279–299` | 扩展旧格式读取，协调下一个库版本，避免旧程序误写 |
| 主线有 Google 日历工具目录与独立授权，未找到可保证完整覆盖的统一忙闲接口 | `404557f:src/dotclaw/connectors/catalog.py:33–35`、`connectors/access.py:12–34`、`docs/Development/connectors/spec.md` | 不把 `suggest_time` 当全量占用，不从 G 直连上游 |

**不包含**　外部账号、同步和外部日程写入，邀请参会者、资源协商，新通知渠道，独立调度器，整周持续自动重排，全局优化求解器，周期事件系列和例外编辑，从聊天历史自动导入占用。现有周期提醒、后台委托、跟进和历史记录继续可用。保留 PA1–PA8 原文，不另设第二套任务表或通用审批流程。

## 3. 分步交付与验证

下列后端模块相对 `src/dotclaw/`，客户端模块相对 `frontend/src/`，配置示例和测试路径相对仓库根目录。新增文件为建议落点。每步须有可单独核对的结果，整体入口在写入保护和联动具备后开放。

### ① 固定契约和回归样本

- 依赖上述基线。先比对集成分支的库版本、启动检查、工具注册与角色、Web 路由、B 授权和 E 通知接口。记录真实差异，禁止预占其他线已使用的版本或工具名。
- 在 `tests/personal_tasks/`、`tests/assistant/`、`tests/channel/web/` 准备固定时钟、跨日占用、旧库副本、待确认草案、扫描时钟和两条独立 SQLite 连接。先用现有入口验证截止筛选、相对提醒、旧批量部分成功、已停止跟进。单测复现事件前提醒正常到期与离线补扫，核对状态和下一时刻的数据库约束。
- 对 B 的完整／缺页／失权／仅忙闲样本和 E 的未投递／已接收样本先写契约断言，使用替身，不用真实账号。门槛为能区分既有失败、缺失能力和本次引入的回归，形成 G01、G11、G14–G18、G21–G23 的可复查起点。

### ② 时间模型、偏好和只读查询

- 依赖①。扩展 `personal_tasks/models.py`、`repository.py`、`sqlite_repository.py` 的安排读写和快照。新增 `personal_tasks/calendar.py` 承担区间裁剪、合并、约束、冲突和候选排序。保留 `scheduler/calendar_rules.py` 的触发点职责。
- 按规格升级同库时间偏好，兼容旧安排、未结请求、回执和快照。同步 `assistant/models.py`、`schemas.py`、`channel/web/personal_task_schemas.py` 的时间转换，防止完整替换时丢失新增字段。旧格式不批量补时长。
- 先验证 G01–G07、G19、G21–G22。与分钟枚举的小范围独立基准比对，再测非整分钟边界。用大于一页的输入验证结果与分页无关。升级失败、重复启动及恢复旧备份均应可复现。 覆盖 G25 的优先级和锁定窗口，以及 G30 的失效关联。

### ③ 同一提交内的冲突检查、确认及重放

- 依赖②。在 `personal_tasks/service.py`、`sqlite_repository.py` 及 `followup_repository.py` 共用现有连接。校验修改后的最终占用，串联版本、关联事件、准备时限和提醒／跟进副作用。任何旧入口都不能绕过。
- 在 `assistant/service.py`、`models.py`、`schemas.py`、`sqlite_repository.py` 复用请求、保存点与操作回执，加入待决范围、当前输入来源、单次消费和过期重算。规划复用 `plans.save/apply`。相互依赖的修改走原子分支，保留普通批量的旧结果及恢复逻辑。
- 同步 `tools/executor.py` 已有的权限预检、`assistant/service.py` 的原始输入验证与跨轮审批恢复。将展示回执、授权范围、原反馈证据与新决定分开。沿用请求状态允许的转移，批量冲突退到等待输入。核对 16 KiB、20 来源、Web 重开、纯释放与旧提案恢复。对照 G25–G33 验证待决、重排、撤销及失败路径。 覆盖单项预览、多项缩为一项、整组撤销原子性和标题编辑后继续保留报告风险。
- 对照 G08–G13、G18–G20、G23，双连接竞争相同空档、提交前插入新占用、同键重放、换键重复确认、中途失败、原子交换、跟进反馈和旧客户端直写。门槛为未确认不改变正式记录，失败不留下半份安排，重启不重复执行。

### ④ 提醒与跟进联动

- 依赖②③。同步 `personal_tasks/reminder_models.py`、`reminder_rules.py`、`reminder_service.py`、`service.py`、`sqlite_repository.py` 和 Web／工具提醒联合类型。修正一次性规则的解码、创建、改期及扫描，增加任务执行前提醒。沿用通知发生记录及恢复摘要。
- 同步 `personal_tasks/followup_models.py`、`followup_rules.py`、`followup_service.py`、`followup_repository.py`。覆盖新启用时从详情重建安排、近期事件发现、改期重算、检查快照和旧未投递消息。核对 `assistant/followup_prompt.py` 使用的时间依据，保留联系限制。 校验反馈重放采用原摘录和两份独立证据，不能把确认句写成进展。 带初始跟进的创建按预分配 ID 预检，复核原约定与首节点，过期或失权时整组不写（G32）。
- G14–G18、G23 须核对实际发生次数、下次触发时间、检查依据、旧消息和恢复后状态。检查扫描与改期两种提交顺序，确认没有生成重复通知，没有提前询问长事件结果。

### ⑤ 接入个人助理与事务页面

- 依赖③④。改 `tools/assistant_tools.py`、`assistant/service.py`、`context.py`、`history/work_refs.py`、`bootstrap/application_host.py`、`config.example.yaml`、`.dotclaw/agentConfig/personal-assistant.yaml`，同步操作名、严格输入、工具发现、角色与来源。新增 `channel/web/calendar_routes.py` 和对应结构，在 `channel/web/app.py` 注册，保留原事务及跟进路由。同步实际运行账本的审批关联和恢复，明确区分发布展示与确认，缺少当前业务范围的明确授权则不直写。
- 复用 `PersonalTasks.tsx`、`PersonalTaskEditor.tsx`、`ReminderEditor.tsx`、`usePersonalTasks.ts`、`api.ts`、`types.ts` 与回执展示。新增 `CalendarView.tsx`。优先核对 FullCalendar 标准日／周组件与现有 React 19、时区和构建的兼容性。只使用必要视图与交互，禁用组件自猜时长和独立保存。若不兼容，先用按天分栏的日程列表和同一编辑器验证业务闭环，再处理日／周网格，不以列表替代最终验收。
- 同步 `channel/web/followup_routes.py`、`followup_schemas.py`、`assistant_routes.py` 及前端 `AssistantWorkspace.tsx`、`AssistantResults.tsx`、`AssistantBatchPreview.tsx`、`FollowupDetails.tsx`、`reminderTime.ts`。对照 G26–G33 检查完整待决展示、断流补显、HTTP 409 详情、回拨二选一和旧值无损。
- G02、G05–G13、G19–G33 须从网页及实际工具处理器双向核对。验证未授权工具无法发现或执行，已有角色未获暗授，拒绝审批不会继续。核对移动端、重载和失败后的显示。

### ⑥ 集成验收与交付判断

- 依赖前五步。只在获授权的开发环境使用隔离库。Windows 先核对 `.venv\Scripts\python.exe -c "import sys; print(sys.executable)"`，再以同一解释器执行 `-m pytest`。覆盖上述测试目录以及 `tests/background/test_calendar_rules.py`、`tests/awareness/`、`tests/assistant/history/` 和受影响的角色、工具注册、启动与迁移测试。前端在 `frontend/` 用项目现有 Vitest 脚本和构建脚本检查。此处均为未来验证办法。
- 使用同一份匿名样本走真实助理对话与网页，按 G24 逐项比对源输入、工具、请求版本、事务 ID、提醒、跟进、回执及重启后结果。确定性测试与真实模型结果分列。没有真实模型授权时仅报告静态／离线覆盖，不宣称自然语言验收通过。
- 逐项留存 G01–G33 的输入、预期、实际结果和未覆盖项。检查旧文档中的历史结论未被改写、用户说明准确标明本地覆盖范围。搜索 `planning_json`、`scheduled_time`、`before_event`、`user_version`、`_replace_sync`、`plans.apply`、`batch.apply` 及工具注册表，排除漏接入口。没有业务系统或旧数据的删除任务。

## 4. 发布与恢复边界

本线以本地能力作为可独立验收的最小整体。B 提供的真实适配须另过 G21，E 的真实送达须有渠道回执。未接通时分别标出未覆盖来源、未经验证的投递，不影响本地事实核对。

升级演练先停写并用 SQLite 一致备份保留原库、关联运行记录与原程序版本，记录原始版本和关键 ID。失败不开放入口。升级提交前回滚本次事务，若前序升级已提交，按实际库版本恢复。需要降级时停机，另存新数据，恢复配套原备份，复查外键、请求和发生记录。不能仅降低版本号，也不能声称升级后的写入会自动回灌。恢复演练通过后才具备开放写入条件。
