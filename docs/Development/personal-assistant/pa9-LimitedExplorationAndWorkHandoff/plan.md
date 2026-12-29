# PA9 有限探索与单项工作接管 · 开发计划

**待审阅**　由 dotclaw团队 群发起。依据 Orca 第 39 项只读核查、规划草案和群内后续定案。首版面向 Windows 桌面上的一个个人助理。本文安排两份 PR，[行为规格](spec.md)定义数据、权限、状态和验收。本次只写规划，开发另行授权。

## 1. 用户目标与交付顺序

- **P1 自主探索 → 主动交流 → 上下文接续。** 用户预先允许后，助理可以围绕近期明确意向查一次指定公开页面。有新价值才说，用户隔天直接追问仍能知道当时说了什么、根据什么、现在还适不适用。
- **P2 多任务协作 → 工作管理与接管 → 交互与状态恢复。** 用户可以直接交代几项工作，也可以从分享接着委托。从原对话看进度，拿回其中一项，其余继续。交还时从双方已完成的部分往下做。

先交付 P1，验证原话引用、权限和汇报回查后再接 P2。P2 复用这些引用及可见性规则，运行时允许探索始终关闭、没有任何发现。用话题组织讨论，用现有委托承载执行，沿用关注和取消机制。无需用户先建事务。

<a id="baseline"></a>
## 2. 已核主线与六个模块的改动位置

2026-12-29 只读核对本地 `HEAD`、`master` 和远端 `refs/heads/master`，均为 `40e6d44`。下表中现状来自该提交的代码和测试定义，右列是拟改动。目录基于 [后端](../../../../src/dotclaw/) 与 [前端](../../../../frontend/src/)。既有约定见 [PA8](../pa8-ProactiveAwarenessAndContinuousAttention/spec.md)、[后台任务](../../../background-tasks.md) 与 [待发内容时效的既有边界](../../../shared-memory/spec.md#L197)。

| 模块 | 已有能力和缺口 | 拟改动及规格 |
|---|---|---|
| P1 自主探索 | [固定公开页](../../../../src/dotclaw/connectors/feeds.py#L219)支持空参读取，拒绝跳转。[连接管理](../../../../src/dotclaw/connectors/manager.py#L290)区分试读和持续授权。[采集](../../../../src/dotclaw/awareness/collector.py#L242)首批建基线，[冻结判断](../../../../src/dotclaw/awareness/review_queries.py#L174)要求活跃来源，无法直接把首读当发现。 | [M1](spec.md#m1) 在 `connectors/store.py`、`manager.py`、`access.py`、`channel/web/connectors.py` 和 `ConnectorsPanel.tsx` 增加独立许可。由 `assistant/history` 提供原话，`scheduler/reminder_scheduler.py` 唤醒，`awareness` 记录单次请求和证据。 |
| P1 主动交流 | [现有判断](../../../../src/dotclaw/awareness/decision.py#L113)可无目标汇报，也允许更改关注。[提交](../../../../src/dotclaw/awareness/review.py#L136)关联更正与通知。[投递复核](../../../../src/dotclaw/personal_tasks/notification_access.py#L89)和[站内正文](../../../../src/dotclaw/personal_tasks/sqlite_repository.py#L131)条件不同，未读状态不能证明从未展示。 | [M2](spec.md#m2) 在 `awareness/schema.py`、`repository.py`、`review_store.py`、`review_queries.py`、`review_input.py`、`decision.py`、`review.py` 和 `assistant/followup_runner.py` 接单次证据并约束动作。在通知访问与读模型统一复核，接到 `channel/mobile/inbox.py`、`native_notification_dispatcher.py`、`useNotifications.ts` 和 `ConversationPanel.tsx`。 |
| P1 上下文接续 | [汇报回查](../../../../src/dotclaw/awareness/reports.py#L205)支持显式引用和最近七天选三条，[助理上下文](../../../../src/dotclaw/assistant/context.py#L59)已消费。近期排序无法保证找对省略主语的追问，缺原话到发现的稳定关联。 | [M3](spec.md#m3) 扩展 `awareness/reports.py`、`awareness/work.py`、`assistant/context.py`、`assistant/history/views.py`、`background/work_links.py` 及 `tools/awareness_tools.py`，先按引用和对话定位，再取有权查看的当时依据与最新结论。 |
| P2 多任务协作 | [前台入口](../../../../src/dotclaw/assistant/entry_service.py#L120)一次受理一轮。[历史引用](../../../../src/dotclaw/assistant/history/models.py#L45)和[工作关联](../../../../src/dotclaw/background/work_links.py#L65)已有轮次、回执、关注和判断链接。[后台调度](../../../../src/dotclaw/background/coordinator.py#L90)支持按额度并发。缺少将多段对话和多项委托合看、分别授权的入口。 | [M4](spec.md#m4) 在 `assistant/history/repository.py`、`work_refs.py`、`background/work_links.py`、`tools/background_tools.py`、`awareness/repository.py`、`awareness/work_service.py` 及 `channel/web/assistant_routes.py` 补原轮次关联、工作聚合、持续跟进确认。沿用前台单轮。 |
| P2 工作管理与接管 | [停止安排](../../../../src/dotclaw/background/sqlite_repository.py#L376)会取消排队项，[取消执行](../../../../src/dotclaw/background/sqlite_repository.py#L421)对在途只登记请求。[驱动审批与恢复](../../../../src/dotclaw/background/coordinator.py#L342)会再次核对状态。缺少跨调度、工具、审批和恢复的单项归属约束。 | [M5](spec.md#m5) 在 `awareness/review_store.py`、`background/service.py`、`sqlite_repository.py`、`coordinator.py`、`runtime_adapter.py`、`tools/executor.py` 和 `channel/web/background_routes.py` 落实冻结、核实和交还。工具、自然语言与按钮共用服务。 |
| P2 交互与状态恢复 | [话题详情](../../../../frontend/src/AssistantTopicDetail.tsx#L46)可续聊看原文，[后台详情](../../../../frontend/src/BackgroundTaskDetail.tsx#L232)能操作执行。[桌面导航](../../../../frontend/src/App.tsx#L93)和[助理草稿](../../../../frontend/src/AssistantWorkspace.tsx#L31)未按连接与话题一起恢复。 | [M6](spec.md#m6) 在 `desktop/DesktopRoot.tsx`、`App.tsx`、`AssistantWorkspace.tsx`、`AssistantTopicDetail.tsx`、`BackgroundTaskDetail.tsx`、`BackgroundExecutionControls.tsx`、`useDraft.ts` 接原对话进度、详情、返回定位和引用重验。 |

## 3. 实施依赖与停止条件

### PR 1 · 从一句原话到有出处的分享（P1）

1. **先验证首读。** 用计次连接器和隔离库跑 [A01–A04](spec.md#p1-cases)。持续读取关闭，明确意向只触发一个获准页面的一次读取，第一份材料就能进入无工具判断。若必须先试读、建持续来源或改游标才能判断，先修正入口。
2. **再验证可恢复性。** 在现有 [v11 迁移](../../../../src/dotclaw/awareness/schema.py#L279) 之后按开工时版本递增，扩展检查触发约束和原话关联。验证双调度、撤权、断电、证据已存但判断未完成、通知提交后重启。读取次数、判断次数、通知条数分别计数。
3. **贯通首展与追问。** 从同一条证据走静默、分享、更正三条路径。逐入口查返回的标题、正文和引用，检查缓存、勿扰解除和不点击直接续聊。保留旧关注判断、历史空引用与持续采集行为。
4. **放行门槛。** A01–A10 受控验证与 R01–R03 真实验收分别通过，提交单次授权、实际请求、判断、展示和追问的脱敏证据。独立复核权限与重复请求风险，未解决越权、重发或过时建议不得放行。

### PR 2 · 从明确委托到可接管、可交还的多项工作（P2）

1. **先跑直接委托。** 复用 P1 原话锚点，扩展既有工作链接和后台存储。关探索，跨两段讨论建立两个独立委托，检验追问不写入、持续跟进有范围和终点。再跑从发现转委托。
2. **先落实后端冻结，再开放接管操作。** 按 [M5](spec.md#m5) 从排队、执行、子运行、审批、在途未知分别接管，检查所有执行入口。重启后只核对事实，再验证部分交还和旧回执。若仅页面显示暂停或只停未来排程，不能进入桌面验收。
3. **接桌面并核对恢复。** 由原对话展开到单项，再返回、换话题、切连接、重启。核对旧结果保留、另一项继续、新版只执行剩余动作。回归 P1 直接追问与撤权。
4. **放行门槛。** [B01–B11](spec.md#p2-cases) 受控验证与 R04–R06 真实验收分别通过。提交两项时间线、接管前后调用与审批记录、重启前后状态、交还差异、桌面恢复证据。独立复核竞争条件与副作用，存在旧版越权执行、状态误报、跨连接串数据或重放时不得放行。

## 4. 回归与证据要求

| 阶段 | 现有测试起点，实施时在对应目录补缺口 | 需保留的行为 |
|---|---|---|
| P1 | [公开页](../../../../tests/connectors/test_feeds.py)、[持续采集](../../../../tests/awareness/test_collection_contract.py)、[判断恢复](../../../../tests/awareness/test_review_store.py)、[汇报](../../../../tests/awareness/test_reports.py)、[通知](../../../../tests/awareness/test_notification_delivery.py)、[迁移](../../../../tests/awareness/test_migration.py) | 固定地址、首批基线、旧判断恢复、静默更正、通知失权过滤、旧数据可读 |
| P2 | [前台受理](../../../../tests/assistant/history/test_entry_protocol.py)、[关联](../../../../tests/background/test_work_links.py)、[控制](../../../../tests/background/test_controls.py)、[审批重启](../../../../tests/background/test_pa7_takeover_e2e.py)、[运行取消](../../../../tests/background/test_host_e2e.py)、[详情](../../../../frontend/src/BackgroundTaskDetail.test.tsx)、[桌面](../../../../frontend/src/desktop/Workspace.test.tsx)、[草稿](../../../../frontend/src/useDraft.test.tsx) | 幂等受理、按次关联、审批归属、未知写入不重放、停止两种语义、撤权后不泄露、草稿保存失败可知 |

两份 PR 分别以升级前副本验证迁移、失败回滚、重开、外键和旧记录。升级前停写备份。回退先停调度、核实在途操作，再恢复匹配版本及备份，保留已消耗的查询和已发生的操作凭据，无法核清时保持冻结。禁止用旧备份重新驱动已发请求。

实施时先用 `.venv\Scripts\python.exe -c "import sys; print(sys.executable)"` 核对解释器，再按影响运行后端测试、前端测试和桌面构建。每份 PR 按[实测要求](spec.md#real)记录提交、环境、场景编号、预期、实得、证据和限制。**当前仅完成文档静态自检，以上验证均待实施。**
