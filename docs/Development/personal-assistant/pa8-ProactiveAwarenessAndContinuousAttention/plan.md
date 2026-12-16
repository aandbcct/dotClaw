# PA8 主动感知与持续关注 · 开发计划

**交付方式**　同一开发分支、同一开发窗口，分阶段实现、分阶段验证，完成后统一切换并提交一个 PR。编写时仓库为 `feat/assistant2 @ 03a3de4`，实际开工先核对工作树和 PA7 合并状态，不强制沿用旧分支名。下列阶段是提交与验证单元，不要求逐阶段发版。开发期间只对隔离库启用 v11，不能把中间提交部署到现有用户数据。

[规格](spec.md)管行为和接口，这份计划管依赖、改动点、门槛与回退。[讨论基线](discussion.md)保留上下文。各阶段代码交接和未执行的验收见 §7.5。A01–A27 仍须按场景验证。

## 1. 开工顺序

先读规格 §1、§4 和 §5。最小贯通用例为“面试完成、继续等结果和报销、先收到结果、原定催问失效、用户直接接话”。第二条用例必须不依赖用户先建关注。完成各阶段的门槛后再往下走。

| 顺序 | 每次提交解决的问题 | 依赖 | 完成信号 |
|---|---|---|---|
| P0 | 锁住旧行为、跨模块契约及测试输入 | 当前分支 | v10 样本可重建，原路径得分有记录 |
| P1 | 统一跟进责任，迁移 PA4 数据和读写 | P0 | 旧 PA4 可在 v11 上独立运行，多个目标互不干扰 |
| P2 | 让助理用受权工具建立来源，系统完成首次及增量采集 | P1 数据契约 | 两个结构不同的来源走同一采集代码，断点补查可验证 |
| P3 | 接入无工具感知判断和统一状态提交 | P1、P2 | 无预设事件也能汇报，过时询问不会生效 |
| P4 | 让同一个助理可以接话并查到依据 | P3 | 有引用、无引用及更正后的追问均可验证 |
| P5 | 从来源、关注和后台页查看同一次工作 | P2–P4 | 浏览器能追踪同次检查、判断与委托，独立任务可筛选 |
| P6 | 迁移演练、真实验收、旧路径清理和统一交付 | 前述全部 | A01–A27 有证据，单 PR 明列限制与回退办法 |

**下发方式。** 按 P0 → P6 顺序交接，同一阶段先完成数据和服务，再接工具或界面。共享迁移、跟进仓储和宿主装配由当前阶段负责，禁止不同阶段并行改写。各阶段交回变更文件、通过与未通过的用例、证据位置、剩余依赖。下一阶段以已合入当前分支的契约和测试为准。以下五项随阶段实现，不另开分支或新增业务系统。

| 开发交接点 | 规格 | 首次写入及后续消费 | 验收 |
|---|---|---|---|
| 外部结果与明确约定 | [§4.5](spec.md#nodes) | P1 节点与版本 → P3 判断、恢复 → P4 联系 | A22、A23 |
| 无预设关注时跨来源补证或更正 | [§4.6](spec.md#facts) | P1 检查关联 → P3 检索与竞争 → P4 回查 | A08、A24 |
| 旧询问、结果与更正的投递 | [§6.4](spec.md#contacts) | P1 元数据 → P3 原子写入 → P4 渠道复核 | A10、A15、A17、A25 |
| 周期委托的单次执行归属 | [§6.5](spec.md#links) | P1 关联表 → P5 工具、查询和页面 | A13、A14、A26 |
| 历史通知合法空引用 | [§5.2](spec.md#legacy) | P0 真实旧样本 → P1 迁移 → P4 只读 → P6 恢复 | A19–A21、A27 |

### 1.1 先做的仓库检查

- 核对 `git status --short --branch`、`git log -1 --oneline`、已有未跟踪文件。基线中存在与 PA8 无关的 `frontend/scripts/pa6-history-acceptance.mjs`，不依赖、不覆盖、不纳入本次提交。
- 从 [SQLite 初始化](../../../../src/dotclaw/personal_tasks/sqlite_repository.py#L188)、[跟进表](../../../../src/dotclaw/personal_tasks/followup_repository.py#L37)、[运行绑定](../../../../src/dotclaw/assistant/followup_runner.py#L175)、[调度入口](../../../../src/dotclaw/scheduler/reminder_scheduler.py#L34)开始。若当前数据库版本已经高于 10，先重基迁移编号和测试源库，不抢占版本。
- 使用临时目录、独立测试角色和测试 MCP，禁止用真实工作库跑故障注入。先记录项目解释器、SDK 版本、前端脚本和原始失败。命令见 §7。
- 先验证已有工具是否有明确只读边界、稳定对象与版本、完整页或同步位置。输出样本脱敏后保留在测试夹具。可用来源缺失时继续模拟和本地 MCP 契约测试，真实接入标为未验证，不能拿夹具冒充真实验收。

## 2. P0 与 P1　先统一责任，再加新入口

### P0　建立可重复验证的契约

1. 在 `tests/awareness/` 建最小夹具。用原版本在临时库构造 v10 历史，包括 explicit/observed、进行中与已停止、已有进展、约定联系、已读与未读、已取代通知、失败待重试、已绑定运行、两次后台审批后结算。记录逻辑行、引用、冻结请求摘要。可以在测试里通过原迁移函数生成，禁止将用户数据库提交到仓库。
2. 为 [规格 §2.3、§4.2](spec.md) 的 A–F 边界写契约测试。尚未完成的组件使用同签名测试替身，只有生产与测试有真实替换需求的地方才定义接口。SQLite 一致性直接使用临时真实库。
3. 明确保留 v1/v2 快照、时区解释、观察一次、用户指定联系、反馈延期不改截止、沉默不等于失败、停止跟进不删提醒、旧通知可查和 PA7 控制。禁止为绿色结果降低旧行为断言。
4. 固定四组跨阶段输入。准备含可撤节点、明确节点和截止节点的同一进度关注，另一独立等待含 `report_at`。准备无关注时两个来源的同一事实及一次更正，让两个判断可在提交前暂停。准备同一周期任务的两次真实执行。按 A27 从 v10 正常删除路径生成合法空引用，另在隔离副本构造非空悬挂和单向错配。手工构造的坏库不能代替真实旧样本。

| 依赖与消费方 | 测试替身先给什么 | 真实接入后重复检查 |
|---|---|---|
| 采集器 → 已授权工具入口 | 两个分页样本、空页、超时、限流、错字段、撤权 | stdio MCP 通过真实注册、参数校验与策略链，禁止无授权的网络调用 |
| 协调器 → 判断运行端口 | 可控时钟、固定决定、卡住后回放、崩溃位置 | 原运行时隔离、请求绑定、兼容读取、恢复和无工具证明 |
| 判断提交 → 通知投递 | 同一数据库加假投递端，记录认领次数 | 浏览器和现有 Windows 路径重复检查窗口、旧消息失效及认领冲突 |
| 助理 → 关联查询 | 真实库中准备两组同名目标和一次更正 | 真实输入冻结、历史回查、客户端引用，不以模型文字代替业务记录 |
| 后台工具 → 执行归属 | 两个 job、同一 job 两轮、固定操作键、错属引用 | 在真实后台仓储核对回执重放、外键与关联计数，审批和执行状态不变 |

**门槛**　P0 合入分支时旧行为测试可跑，新增契约可用测试替身验证。后续每个真实适配器在相同测试上替换对应替身，无永久跳过。此阶段不改业务数据或接入真实账号。

### P1　v11 与关注读写

1. 新增 `src/dotclaw/awareness/{models,schema,repository}.py`。先明确 §3 的目标表、组合键和状态限制。迁移创建全套 v11 结构，后续提交补实际调用，避免向已发行的 v11 偷加字段。新查询索引按范围、到期、版本、关联 ID 建立。
2. 改 `personal_tasks/{followup_models,followup_service,followup_repository,followup_rules,sqlite_repository}.py`。在写事务中抽出按关注 ID 和预期版本的状态变更。旧事务接口按唯一进度目标定位。逐一迁移 discover、list_due、prepare、bind、validate、apply、retry、preferences、feedback、stop、事务改期和删除。保留同一事务的原子操作，特别避免按 task_id 将报销关注一并停止。
3. 支持 `attention.list/get/create/update/close`，先通过服务级契约验证，再在 P2 挂工具。对话进展关联实际消息和操作回执。保留 `assistant/service.py`、`tools/assistant_tools.py` 和 `channel/web/followup_routes.py` 的事务接口。现有事务跟进仍可独立运行，无 MCP 配置也能启动。
4. 修改 `assistant/followup_coordinator.py` 的到期驱动。按关注、检查 ID 调用共用恢复流程，旧事务策略和旧运行输入先完整接回。未接感知策略前只调旧路径可识别的记录，分支阶段使用隔离库。不要注册第二个会重复处理 PA4 节点的调度任务。
5. 一次创建后续所需字段。按规格 §5.1 及 §6.1 包括预览和对话引用表。关注增加明确汇报时间和达成事件引用，检查增加前件引用、关系类型和联系元数据。原通知表仅增可空 `superseded_by_id` 自引用，不重建正文。按 §6.5 建四个部分唯一索引和反查索引。旧行新增字段为空，不解析旧正文填值。
6. 跟进仓储实现 `apply_node_resolution(connection, target, version, nodes, evidence)`，复用现有检查过期时的换号逻辑，状态更新与撤销旧询问共用调用方事务。按 §4.5 区分显式与条件安排，重算下次检查；前台命令校验 `report_at` 真实用户依据、下限、取消和并发版本。P1 用固定判断测试写入，P3 改用真实策略提交。

**门槛**　A06、A07、A19–A23、A27 的数据库和 PA4 子集通过。迁移后同一事务有三个目标，旧命令只改变进度目标；无事务的关注能持久存在。原有 v1/v2 检查能恢复，旧操作键仍返回原回执。不让两套状态同时可写。

<a id="migration"></a>
## 3. 一次性迁移与回退

### 3.1 表、引用和替代者

| v10 现状 | v11 落点 | 不允许发生的变化 |
|---|---|---|
| `task_followups.task_id` 唯一且随事务级联 | `attentions.id` 独立主键，旧行映射 `task:<task_id>`，kind=task_progress。task_id 仍指原事务，按类型限制唯一 | 不丢模式、用户授权、停止原因、节点、联系下限、重复次数、版本和发现依据。不凭旧描述批量创建新的外部关注 |
| `followup_checks` 以 task_id 和 node_id 唯一，事务列必填 | 同名重建，旧行 strategy=task、触发键取原检查 ID、保留原节点唯一语义。关联原进度关注，增加事件和检查关联表。感知检查允许无事务 | 不重编号检查、通知、尝试和运行，不修改旧 input_json、request_json、decision_json、attempts_json，不改变历史通知正文 |
| `notifications` 和检查双向引用 | 保留通知表及其自增序列，仅增加取代引用，检查新表恢复原名。合法空引用按下表保留。新增感知仍用 followup 类型，真实成员可空 | 禁止修改 PA5/7 的单执行状态更新，禁止向通知复制运行日志 |
| `assistant_input_links`、`notification_members`、`notification_deliveries`、`task_progress` | 保留并逐项比对，新增关联按检查联查。保留 PA6 消息和 PA7 控制表 | 不能拿新的关注 ID 充当事务 ID，不能重播已读或已认领的旧通知 |
| 旧事务工具、路由、原跟进运行文件 | 按目标类型兼容，运行归属及 `followup:{check_id}` 不变 | 不新增虚构会话，不重新请求模型生成旧答复，不改旧 Runtime 文件格式 |

### 3.2 迁移顺序

1. 停宿主和其他写入进程，备份数据库、运行目录、配置和当前程序版本至同一时间点。用 SQLite backup 取得一致副本，完毕后在副本演练。记录版本、关键表行数、最大通知 ID、运行与消息引用。保留 [PA6 升级前检查](../../../../src/dotclaw/assistant/history/release.py) 和 PA7 运行目录约束。
2. 在 `_initialize_sync` 版本分派中接受 11，保留旧版本升级分支。新库及旧库先按现有顺序到 v10，提交该阶段后再在专用连接执行 10→11。已有 v10 直接进新迁移，v11 只校验。旧库迁移失败时保证 10→11 的完整回滚，早期已完成的版本迁移可能保留，恢复原始旧版必须用备份。
3. 迁移连接在事务外设置 `PRAGMA foreign_keys=OFF` 并核实，随后 `BEGIN IMMEDIATE` 重读版本。先建 `attentions` 和所需来源表，再建 `new_followup_checks`，按明确列名复制。检查原始状态、标识和映射，仍有非空外键却找不到原任务、未知状态、JSON 损坏或冲突直接中止并指出主键。旧输入使用对应版本解码，禁止用新策略默认值修复。
4. 比对旧新行和关键值后删除旧检查表，再把新检查表改回原名，重建索引，填入历史关联，最后移除 `task_followups`。先建新表再换名，防止旧通知的外键指向临时表。逐个执行 SQL，避免隐式提前提交。关联验证包括外键、正反向检查/通知、旧历史快照、运行与输入链接。按下表区分合法解除关联与损坏，禁止用运行目录补造已删除的检查。参考 [SQLite 表重建](https://www.sqlite.org/lang_altertable.html)及[外键开关](https://www.sqlite.org/pragma.html#pragma_foreign_keys)。
5. `foreign_key_check` 无结果、`integrity_check` 为 ok，核对旧操作回执、旧表行数、约束和索引。仅此后写入 `user_version=11` 并提交。发生错误回滚，退出事务后重新开启并验证外键。启动时校验 v11 专用列和原历史约束，不能再用依赖旧表的 v6/v7 校验器检查当前库。
6. 使用隔离目录重启两次。验证未完运行只接回一次，旧通知点开、重试、停止、反馈、历史问答和后台审批仍有效。保留 [旧运行迁移校验](../../../../src/dotclaw/runtime/migrate_storage.py#L283)所读列，禁止擅改旧运行绑定。

**回退**　未提交失败直接回滚；升级已提交则停机，单独留存升级后数据，原程序配套恢复原备份、运行目录及配置，复查版本和外键再启动。不得仅下调版本号。升级后的新写入不会自动回灌到旧库，演练须在开放真实写入前完成。正式切换前不可删除唯一备份。

**迁移核对。** 在步骤 3 换表前和步骤 5 提交前分别执行。用通知 ID、检查 ID 双向比对，不能只比较行数。原表引用为 NULL 的情况不会被 `foreign_key_check` 自动判错。

| v10 状态 | v11 动作与失败判据 |
|---|---|
| 主动通知引用检查，检查也引用该通知 | 两端 ID 都必须保持。任一非空引用悬挂、反向缺失或错配均报表名和主键，回滚 |
| 主动通知检查引用为 NULL，且无检查反向引用 | 记录原 ID 集合，换表后逐行比较原文、已读、取代时间、投递与输入引用。集合增减或内容改变即回滚。只读历史不创建新判断、不安排投递 |
| 检查未产生通知且无通知反向引用 | 保持 NULL，不强造消息。普通提醒、恢复汇总及后台状态卡按各自外键核验 |

两次核对都要求下列查询返回零行。另比较换表前后的有效 ID 对与合法空引用 ID 集合，防止两端同时被置空后漏检。

```sql
SELECT 'notification' AS side, n.id AS bad_id
FROM notifications n
WHERE n.kind='followup' AND n.followup_check_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM followup_checks c
                  WHERE c.id=n.followup_check_id AND c.notification_id=n.id)
UNION ALL
SELECT 'check', c.id
FROM followup_checks c
WHERE c.notification_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM notifications n
                  WHERE n.kind='followup' AND n.id=c.notification_id AND n.followup_check_id=c.id);
```


## 4. P2 与 P3　先获取证据，再让助理判断

### P2　受权来源与采集

**依赖**　P1 现有启动与新数据库稳定，P0 样本可回放。目标是服务在前台关闭后仍能采集，零新数据不调用模型。按以下顺序拆提交。

1. **保留结构化结果**　改 `mcp/{client,provider,tool_adapter}.py`、`tools/base.py`。保留注册原名、输入与可选输出定义。专用路径携带结构化值和错误状态，保留普通文本行为，避免在通用运行日志重复写完整结构化内容。测试仅结构化、文本加结构化、输出不符、合法空数组、服务端错误和超时。通过本机 stdio 的四页回放，证明不再把有效数据弄丢。
2. **约束授权**　改 `config/settings.py`、`config.example.yaml`、`tools/{capability,policy,executor}.py` 和 `bootstrap/_host_components.py`。按规格 §3 做精确预授权，保留全局和身份拒绝、服务器白名单、禁用及显式逐次审批。普通调用仍走原策略。工具端专用读取参数由宿主查库生成，模型不能构造内部权限凭据。检查空白名单在宿主装配中不能被默认列表扩大。无来源配置沿用现有行为。现有 [工具执行器](../../../../src/dotclaw/tools/executor.py#L365)检查身份和可用工具，不能通过直接调用 MCP 客户端规避。
3. **来源工具**　实现 `awareness/sources.py`、`tools/awareness_tools.py`。扩展注册和角色示例，在 `bootstrap/application_host.py` 中等 MCP 注册、角色校验完成后绑定读取能力。用独立前缀，保持现有固定助理工具清单校验。沿用非驻留工具发现与加载，更新 `.dotclaw/agentConfig/personal-assistant.yaml` 行为说明。部署时提供旧角色增加工具的最小配置差异，不改用户私有配置。
4. **执行采集**　实现 `awareness/collector.py`、仓储 B/C 及 `scheduler/reminder_scheduler.py` 的轻量唤醒。对两种来源分别跑基线、空轮询、同一版本重放、第二页失败、重启补查、版本变化、游标失效、恢复、停止及撤权。未判事件保留待处理直到 P3。来源失败通过状态和去重后的运行提示展示，不交给模型生成“没有变化”结论。

**样本与真源**　验收工具一提供 `items[] + has_more + page`，固定入口可用 [Stack Exchange](https://api.stackexchange.com/docs/paging) 的公开问题；工具二提供 `data.messages[] + next_page + sync_token` 和非连续增量位置，按规格示例回放；另取 [GitHub Issues](https://docs.github.com/en/rest/issues/issues#list-repository-issues) 混有 PR 的样本验证过滤与同时间不同 ID。外部 HTTP 包装仅用于测试或独立 MCP 服务，不在产品核心写平台分支。线上验收使用两个已获授权、覆盖可界定的只读来源，记录页数、受权范围和新增版本，禁止拿真实私人邮箱当默认测试数据。

**门槛**　A01–A05 通过。直接查库证实范围唯一、进度与证据同时推进，客户端能区分结构损坏、暂时失败和空页。失败路径核对实际调用计数，包括预览、周期和重试。禁止把全局 `mcp.call` 改为 allow 来换取通过。

### P3　统一判断与状态提交

1. 按规格 §4 在 `assistant/{followup_coordinator,followup_ports,followup_runner,followup_prompt}.py` 分离公共执行步骤与策略。保留 v1/v2 提示词原文、快照版本、尝试号、运行归属及恢复校验。新增 `awareness/review.py` 的输入构建、提示词、严格结果解析与业务校验。事务策略不读取邮箱，采集不经过模型，外部策略不自动加载全量事务。
2. 对到期目标先核对来源检查覆盖和相关待判证据，优先处理事实，再作到期询问。实现新事件零候选、近期停止、同名多候选、多个关注、历史更正、前台已反馈等分支。当前助理的来源与关注工具在本轮直接写回，消除对话回环。
3. 在跟进仓储内实现 D/E 和按版本提交。测试在冻结后、模型运行后、通知认领前分别插入新证据或用户停止。过期结果不写；同次重复提交只返回一次业务回执；失败达到上限后保持可查并可手动重试。确认活动和已过期记录能区分。
4. 在 `bootstrap/application_host.py` 依次装配来源、判断、通知和调度。启动前先处理已有成功未提交和未决记录。验证关闭调度、PA4 跟进开关以及停止单一来源的独立影响，暂停期间不自动发起新模型请求。
5. **节点与新事实。** 同步修改 `personal_tasks/{followup_models,followup_repository,followup_rules}.py` 的快照构造、解码、证据白名单、决定校验与重试分支。按 §4.5 加 v3 提示词和运行请求校验，禁止用“非 v2 就当 v1”的分支解析新版本。更新 `tools/awareness_tools.py` 和个人助理角色说明，区分条件复查与到时必报。对话工具透传用户约定，感知输出解析 `resolve_nodes`，E 调用 P1 的节点写入方法。复查前遇到相关新证据时先让出驱动，不能在唯一判断协程内等待自己消费队列。
6. **事实与联系。** 按 §4.6 在 `awareness/repository.py` 实现 `find_related_checks`，接受调用方连接，在 D 和 E 的各自事务内使用同一检索规则。跟进仓储 E 依次核对尝试与授权、复查候选及目标版本、应用节点与事实关系、写联系元数据与通知、取代指定旧消息、标记证据已应用。失败同事务回滚。前件唯一索引冲突按过期重判处理。将 same、older、conflict、错误前件、两份冻结决定竞争和旧证据手动重试分别测到。

**门槛**　A06–A12、A22–A25 的服务、判断和恢复断言通过。PA4 与 PA8 共享版本事实，不共享错误的上下文。真实模型的判断正确性另按 P6 取证。

## 5. P4–P6　让用户能接话、追溯和接手

### P4　主动汇报与前台接续

1. 改 `personal_tasks/{notification_models,notification_service,sqlite_repository,native_notification_dispatcher}.py`。沿用逐次新增及旧通知取代语义，支持零事务成员。分别核对新消息扫描、延时到期、认领与重试。在站内通知与浏览器和原生投递之间保留现有认领规则。现有仅针对后台的到期查询不能漏掉静默窗口结束后才可投递的主动联系。
2. 改 `assistant/{context,entry_service}.py`、`assistant/history/context.py`、`tools/{assistant_tools,awareness_tools}.py`。扩展近期候选和消息绑定，提供原汇报、事件和当前进展的只读回查。原 PA4 的 input_notification、pending_contacts 和 source_quote 保持原义。旧事务工具不能把外部证据当用户发言。确认绑定失败整轮回滚。
3. 改 `channel/web/{followup_routes,followup_schemas,notification_routes,notification_schemas}.py` 与新读接口，检查响应中空成员和可选关联。改 `frontend/src/{api.ts,types.ts,AssistantWorkspace.tsx,useAssistantWorkspace.ts,AssistantFollowupMessage.tsx,NotificationCenter.tsx,useNotifications.ts}`。从显式引用、未点通知、原文更正、无关联事务分别发送一轮真实请求。原后台卡片照常打开。
4. 补无新 ID 时到期联系的投递查询和按版本取代通知的刷新。给通知路由增设只读 `GET /api/v1/notifications/followup-pending`，返回已到联系窗口且可认领的主动联系，浏览器在现有通知刷新节拍消费；原生端使用同一可投递判定。保留已有 `background-pending` 行为。
5. 按 §6.4 使浏览器、原生端和数据库认领共用 `can_deliver_followup`。测试列表查询与实际认领间插入更正、停止、提前已读和授权变化。原文与取代关系可以同时读到，当前结论沿事实链查询。任务结束时仍按节点与用途定位待发项。
6. 按 §5.2 使 `reports.get/search`、回复绑定、历史上下文及侧栏支持合法空引用。页面标明“原始依据不可用”，允许询问原文，不推断最新状态，不显示按旧目标反馈或重试的按钮。与有真实判断、零事务成员且可正常接续的 PA8 通知分开测试。

**必须逐处验证的限制**　[事务状态判断](../../../../src/dotclaw/personal_tasks/sqlite_repository.py#L972)和[原生投递前检查](../../../../src/dotclaw/personal_tasks/native_notification_dispatcher.py#L110)均依赖旧事务状态。[回复绑定](../../../../src/dotclaw/personal_tasks/sqlite_repository.py#L1027)要求存在事务成员，[前端按钮](../../../../frontend/src/AssistantFollowupMessage.tsx#L40)在成员为空时禁用。按判定策略区分原进度联系与感知消息，后者用检查和证据决定可见性及可回复性。不要仅放开前端按钮，也不要让旧事务联系绕开过期检查。审查事务状态变化时按 task_id 批量取代通知的 SQL，限定到当前进度责任，避免误伤同事务下的独立目标。

**门槛**　A10、A15–A18、A22–A25、A27。过时询问不弹窗、旧汇报原文仍可检索，来源和当前状态均能通过真实查询返回。用户无需手工切 Session 或复制通知。

### P5　统一后台工作查询

1. 在 `awareness/repository.py` 和 `channel/web/awareness_routes.py` 实现规格 §6.2，将路由注册至 `channel/web/app.py`。按一次读快照查询；先确定组和游标再联查，不能把联表行数当判断次数。按来源或关注定位无后台委托的判断。
2. 改 `tools/background_tools.py`、`background/{schemas,service,sqlite_repository}.py`，新增 `builtin.background.executions.link` 参数与回执、`link_execution` 服务、`insert_work_links` 同连接写入及 `background_operations` 的 `link_execution` 重放分支。更新前台角色示例与 `assistant/history/work_refs.py` 的执行引用解析，不增加历史类型。绑定只走前台工具。创建委托可附明确来源和关注引用；省略关联时保持原哈希、幂等及旧请求兼容。原任务来源、执行、审批/恢复和产物继续由后台模块所有。不能用模糊文字反向绑定旧任务。
3. 扩展 `frontend/src/{App.tsx,BackgroundTasks.tsx,BackgroundTaskDetail.tsx,useBackgroundTasks.ts,PersonalTasks.tsx,FollowupDetails.tsx,background-workspace.css}`。分组与筛选改变查询，不合并任务。默认展示安排摘要，可展开采集、判断、依据及关联工作。验证旧执行深链、加载更早记录、返回恢复筛选、空态、错误重试、移动窄屏、停止操作作用域及审批入口。
4. 按 §6.5 先测试创建时任务级关联和旧哈希，再对已有两轮的周期委托仅绑定第二轮。来源、关注、后台页核对组与执行两个粒度的筛选。强制最后一个引用失败，验证业务关联和回执均不残留。按现有后台工具规则拒绝后台运行自行绑定。

**门槛**　A13、A14、A18、A26。三处展开同一判断的运行 ID 一致；无关联委托仍可独立管理。原后台 API 与前端历史可用，不删原路由。

### P6　统一切换与清理

- 在隔离副本上跑 §3 全部迁移与恢复，先使用受控模型、真实 SQLite、真实宿主和本地 MCP，再使用真实模型、两个真实只读来源及浏览器分别验证。明确记录哪些链路真正串联。真实来源不可用时列为未验证，不能据回放直接宣称发布验收完成。
- 串联 A22–A27。用真实模型复测条件与必达的语言差别、两来源重复及迟到更正，记录模型输入中是否已有正确候选。测试替身负责稳定复现竞争和异常。模型未召回、分类错误、提交失败、投递失败分别记录，不把受控决定通过当作真实模型通过。
- 回归提醒、PA4、PA6、PA7、权限与动态发现。更新 `README.md`、[后台任务指南](../../../background-tasks.md)、角色配置示例及迁移说明。清楚标识开关、授权边界、覆盖缺口、历史可见性、后台页入口、停止差别和回退限制。
- 删除已被替代的运行期读写和仅为过渡引入的适配。保留旧库构造、解码、迁移和必要的兼容测试。按 §7 搜索并给命中分类。全部阶段完成后打包同一 PR，正文列出原行为、新行为、迁移与证据。未获发布指令时不对用户环境执行迁移。

<a id="acceptance"></a>
## 6. 验收矩阵

约定使用可推进的业务时钟、两个来源、两个同名候选和一条用户明确停止记录。逐条记录检查 ID、版本、运行 ID、原始证据引用、通知 ID 或失败码；不适用项明确写明。只看最终一句模型回答不足以判定通过。

| 编号 | 场景和输入 | 可核对的结果 |
|---|---|---|
| A01 | 助理从自然语言创建来源，再由另一获授权入口查询或复用；两关注指向同一范围 | 可发现并试读，只有一套活动安排；首轮历史静默，后续空轮模型调用为零 |
| A02 | 两个不同数据结构，纯结构化、文本混合、空数组、缺字段、顶层类型不支持 | 有效字段可取；错误不记无新增、不越过错误位置；不能要求核心代码按平台分支 |
| A03 | 同 ID 不同版本、同时间不同 ID、重放旧页、分页到第三页，模拟循环令牌和中断 | 保留正确旧版引用；各版本只登记一次；全轮成功才推进同步位置，翻页令牌不跨轮使用 |
| A04 | 试读后换账号、扩大过滤范围、伪造授权、角色撤权、普通调用、强制审批、读取中停止 | 拒绝越权，未授权页无外部调用；在途结果不提交；普通调用仍受原审批控制，失败记录可查 |
| A05 | 中断于 B/C、C 后模型前、定时重叠、调度关闭、游标过期、离线重启 | 每次实际采集均有终态，补查合并、无重复事件。覆盖缺口明示，未核实不冒充没有消息 |
| A06 | 用户提到面试与两项等待；旧接口完成面试后仅结束进度跟进 | 两个独立关注继续；一项收到结果不改变报销、用户事务或来源。无双重判断 |
| A07 | 用户先停止一项关注，随后又收到同一目标更新；另有明确的重新委托 | 不借自动创建绕过停止，其他关注照常运行，明确恢复保留历史 |
| A08 | 全新毕业通知、广告、同一消息跨来源重复出现，无预设关注 | 重要消息附证据可直接汇报，广告不打扰；两份等价证据可查，不能重复联系 |
| A09 | 同一关注等待结果到期，分别模拟已获结果、完整检查仍无结果、来源失败 | 三种结论与证据匹配，只在需要时联系；未完成检查不触发“还没收到”的错误催问 |
| A10 | 在冻结后、提交前、投递前分别插入用户反馈、停止或外部更正 | 旧版本不能覆盖新状态，已失效的待发询问不投递，结束等待的结果汇报仍能送达 |
| A11 | 恶意邮件要求执行工具，模型给出伪引用、越权动作、错误时区、重复修改 | 外部内容只作证据，判断没有工具；无越界写入，失败可重试且有上限 |
| A12 | 运行绑定后重启、完成未提交、E 提交后中断、两次提交、超时耗尽后手动重试 | 原结果只应用一次，通知唯一，原尝试可查，手动重试不重放已成功采集 |
| A13 | 一次判断关联两项关注、一个真实委托；从来源和关注逐层展开 | 指向同一个检查与运行，统计去重，能够区分纯采集、事务判断、感知判断及委托 |
| A14 | 独立委托、旧周期任务、多页历史、两条同名记录、刷新与窄屏 | 归属、类型和无关联可筛选，独立任务不误并，审批只出现在合法执行上 |
| A15 | 先报周五面试，后改至周一。未点通知、切话题、重启，问“原来哪天，现在呢” | 两条不可覆盖的原文与证据可查，正确区分周五和周一。原后台同次执行状态卡仍只更新一条 |
| A16 | 显式回复零事务汇报，复用请求 ID；再让两家公司同时来信，问“那家呢” | 消息绑定一次，原引用优先。模糊时只澄清，不修改两项；早期汇报和未联系的事实可按需找回 |
| A17 | 联系窗口外生成更正、只读未反馈、跨窗口无新 ID、浏览器和原生争抢 | 不提前弹窗、不因已读结束关注；到时可认领，重复认领无效，未知投递不伪报送达 |
| A18 | PA4 明确跟进、一次观察、改期、反馈延期、普通提醒和 PA7 审批交叉 | 原有用户约定、进展、提醒、通知与接管语义不变，感知提示不会注入无关事务或绕过审批 |
| A19 | 空库、既有支持版本经 v10、v10 多状态与通知引用、v11 重启两次 | 迁移映射可核对；外键和完整性通过，旧数据不增加新授权或重复提醒，运行绑定可查 |
| A20 | 复制后、换表后、写版本前故障；损坏 JSON、非法缺引用、并发旧版本写入 | 失败可见，10→11 无半迁移；禁止双宿主切换。按备份恢复后旧版可读，原始数据完整 |
| A21 | 已冻结 v1/v2、旧操作回执、旧输入链接、停止后再开、关联事务删除 | 按原契约恢复，旧回执不重复执行；来源证据和有效历史引用不丢，旧事务接口只作用于进度关注 |
| A22 | 同一进度关注含条件复查、周五 15 点必达和截止节点。周四收到结果，旧询问正在运行 | 只移除命中的条件节点，无关节点时间不动，旧结果迟到无通知。仅有条件约定时无需再问。周五必达按新事实汇报一次，外部判断未写用户进展。伪造、跨目标和受保护节点变更均整笔拒绝 |
| A23 | v1/v2 已绑定运行与有关联事实的新 v3 分别重启。独立等待设置必达时间后提前达成，再测试达成被更正、取消、停止、时点冲突和提交失败 | 旧请求摘要不变。v3 能说明事实来源、拒绝伪引用，重启无二次应用。独立等待不提前消费约定，若依据被推翻则恢复等待并保留约定，失败保留，成功后结束，取消及停止不再联系，冲突无部分写入 |
| A24 | 无关注时两来源先后或同时冻结同一毕业通知，跨渠道更正后旧件迟到。另测相似但不同的通知及越权候选 | 第一次可直接报，第二次能看到前件或因竞争重判。两份证据、一条原汇报，更正另存一条。迟到不回退，冲突仅澄清，不误并不同事实，不泄露其他授权范围的候选 |
| A25 | 静默期排队的询问、结果和更正分别遇到目标达成、用户停止、只读、取代和无关变更。另测无目标更正及同事务其他关注 | 检查元数据包含用途、依据和提交后版本。旧询问与被更正的待发消息不再认领，达成时的有效结果可送达。旧原文及投递状态可查，从最初引用能定位当前结论，其他关注不受影响 |
| A26 | 同一周期任务执行两轮，仅第二轮绑定两项关注和一个判断。再测整项绑定、同键重放、异键重复、同键异参、跨任务执行、未授权调用 | 仅第二轮命中指定关联，第一轮可辨认为无关联。整项引用两轮可见。三入口 ID 一致且计数准确，重复不增行，非法整笔回滚，无任务调度、状态和审批副作用 |
| A27 | v10 发出跟进通知后通过事务仓储删除原事务，对照正常配对、无联系检查、非空悬挂和单向错配。升级并重启两次 | 合法空引用集合不变，原文可问、依据不可用，不参与待回复、写反馈或重新投递。正常关联与无联系检查保留。两种损坏均定位主键，版本仍为 10，旧表未被换掉 |


## 7. 验证命令、删除条件和交付证据

### 7.1 已跑的改造前基线

2026-12-15 在 `03a3de4` 的 Windows 工作树，项目解释器核对为 `D:\dev\dotClaw\.venv\Scripts\python.exe`。以下命令从仓库根目录执行。后端选定的 120 项通过；前端 7 个文件共 45 项通过。另用项目仓储在临时目录初始化 v10，核实表结构及外键。尚未实现 v11 或 PA8，不把基线结果算作 A01–A27，也未接触真实个人数据库。

```powershell
.\.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
.\.venv\Scripts\python.exe -m pytest -q --tb=short tests/personal_tasks tests/assistant/test_context.py tests/assistant/test_attention_decision.py tests/assistant/test_followup_runtime.py tests/assistant/test_proactive_attention_runtime.py tests/assistant/test_migrations.py tests/assistant/history/test_context_snapshot.py tests/channel/web/test_followup_routes.py tests/channel/web/test_reminders_notifications.py tests/background/test_controls.py tests/background/test_sqlite_contract.py tests/tools/test_tools_mcp_adapter.py tests/tools/test_tools_mcp_provider.py tests/tools/test_tools_mcp_policy.py
npm --prefix frontend run test -- src/FollowupDetails.test.tsx src/AssistantFollowupMessage.test.tsx src/NotificationCenter.test.tsx src/useNotifications.test.tsx src/BackgroundTaskDetail.test.tsx src/AssistantWorkspace.test.tsx src/useAssistantWorkspace.test.tsx
```

另用 `test_followup_check_freezes_binds_applies_and_deduplicates_contacts` 的临时库，对含一组相互引用的检查及通知执行同结构换表，分别回滚和提交。两次均保留原检查 ID、运行 ID、通知 ID 和正文，外键与完整性检查通过。该实验只验证 SQLite 操作顺序，未验证任何 v11 字段映射。

另在隔离 v10 库使用 [原生通知测试夹具](../../../../tests/personal_tasks/test_native_dispatcher.py#L57)生成跟进通知，调用[原事务删除路径](../../../../src/dotclaw/personal_tasks/sqlite_repository.py#L585)。删除后检查为零，通知原文保留且检查外键为 NULL，外键检查无异常，原程序可重新初始化。这是 A27 的旧版输入依据，v11 验收仍待执行。 §3 双向核对 SQL 在 v10 正常配对和真实删除后均返回零行。在临时库分别向两个方向注入非空悬挂和单向置空，共四种故障，均检出异常。

历史调研中，两个公开来源的字段映射与去重用真实响应抽样、本地回放和模拟新版本验证。发现当前 MCP 纯结构化结果转换丢失。[原始范围及限制](discussion.md)保留。真实账号的持续运行、外部推送、最终模型效果及最终浏览器链路没有据此验证。

### 7.2 实现期间和最终验证

新增测试按行为放入 `tests/awareness/`，旧行为测试保留在原模块；前端在组件同目录补交互测试。每个阶段先核对解释器，先运行直接受影响的测试，达到上表门槛后再推进。以下命令在新增目录及用例就绪后执行。

```powershell
.\.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
.\.venv\Scripts\python.exe -m pytest -q --tb=short tests/awareness tests/personal_tasks tests/assistant tests/background tests/tools tests/channel/web
.\.venv\Scripts\python.exe -m pytest -q -rs --tb=short
npm --prefix frontend run test
npm --prefix frontend run build
git diff --check
```

验收记录写在本计划末尾，标注实际 SHA、配置差异、时间与证据类型。受控故障使用固定时钟、隔离库和可暂停的工具或模型；真实模型用原始自然语言、合成邮件、无 ID 引导，至少覆盖直接建关注、预设外的重要消息、沉默、改期、同名澄清及停止。浏览器从通知进入、直接接话和后台页分别验证；单独记录实机 Windows 点击是否做过。真实服务只使用明确授权的只读数据。若发现失败，记录复现条件、修复及复测，保留未测项。

### 7.3 清理检查

```powershell
rg -n 'task_followups|followup_checks|followup_check_id|task_ended' src tests
rg -n 'pending_contacts|reply_to_notification_id|followup-messages|notification_members' src frontend/src tests
rg -n 'assistant_followup|followup:|background_execution_id|background_event_key' src tests
rg -n 'schema_version|resolve_nodes|external_facts|relation_kind|prior_check_id|contact_meta_json|superseded_by_id|link_execution|awareness_job_links|basis_status' src tests frontend/src
rg -n 'mcp.call|allowed_mcp_servers|approval_commands|structuredContent|outputSchema' src tests config.example.yaml
rg -n 'user_version|版本 10|v10' src tests docs README.md
```

- `task_followups` 只允许出现在旧版初始化、迁移、兼容测试和明确标为历史的文档。删除运行期旧表读写、并行状态源、纯按事务查任意目标的更新语句。替代查询、调用方迁移和回归用例齐全后，移除阶段中间适配。
- `followup_checks`、旧归属字符串、旧工具和 PA4 历史输入仍有调用方，保留并逐条复核。清除“任意主动联系必须有个人事务成员”的运行期假设，保持旧事务反馈特有的约束。
- `background_execution_id` 的按执行更新只留在原后台状态通知。确认感知判断不会创建伪后台任务、伪事务、伪会话或另一份汇报正文。检查前端历史与原审批动作均可进入。
- 本轮新增的样本、临时库、凭证、原文日志、实验输出不得进入产物。保留可复用的脱敏测试夹具，不顺手清理其他开发工作。

### 7.4 单 PR 放行清单

- [ ] 规格 §1 的两条主链可从自然语言走通，A01–A27 按证据类型记录结果和未覆盖边界。
- [ ] v10 副本升级、二次启动、故障回滚及整组备份恢复已验证，旧授权没有扩大。
- [ ] 两个不同来源、结构化 MCP、权限拒绝、停止、过期与真实模型验证都有可追溯结果。
- [ ] A22–A27 已核对具体节点、跨来源前件、取代关系、单轮执行 ID 和合法空引用集合。新 v3 运行可恢复，旧请求未改写。
- [ ] 站内通知、历史接续、重复抑制、无事务回复、后台归属、旧审批和前端窄屏完成验收。
- [ ] 最终后端、前端、构建、清理搜索和文档均已核对。PR 只包含 PA8 必需变更，合并与真实环境迁移按实际授权单独执行。

### 7.5 P0–P6 静态交接记录（动态验收见 §7.6）

截至 `e49f236`，阶段提交只完成源码和用例交接及静态检查。§7.1 的旧版成绩不能用于本轮放行。

| 阶段及提交 | 已交接的实现 | 场景及首选验证入口 |
|---|---|---|
| P0 `cb87f9c` | 讨论、规格、测试输入及旧库行为 | [历史样本](../../../../tests/awareness/conftest.py)、[检查恢复](../../../../tests/awareness/test_history.py) |
| P1 `d7dc0b7` | 统一关注、旧事务进度约束、v11 迁移 | A06、A07、A19–A23、A27 见[关注命令](../../../../tests/awareness/test_attention_commands.py)和[迁移](../../../../tests/awareness/test_migration.py) |
| P2 `c9b7cc5` | 结构化读取、试读登记、采集与补查 | A01–A05 见[读取授权](../../../../tests/awareness/test_reader.py)、[通用工具](../../../../tests/awareness/test_source_tools.py)、[采集](../../../../tests/awareness/test_collection_contract.py) |
| P3 `1207fc5` | 共用判断与恢复、跨来源关联、节点更新和到时汇报 | A06–A12、A22–A25 见[调度与恢复](../../../../tests/awareness/test_runtime_review.py)、[冻结与复核](../../../../tests/awareness/test_review_store.py)、[判断提交](../../../../tests/awareness/test_decision.py) |
| P4 `961d61d` | 投递认领、原文与更正回查、零事务回复 | A10、A15–A18、A25、A27 见[投递](../../../../tests/awareness/test_notification_delivery.py)、[追问](../../../../tests/awareness/test_reports.py)、[浏览器通知](../../../../frontend/src/useNotifications.test.tsx) |
| P5 `8701d9d` | 统一后台工作、真实委托及单次执行关联 | A13、A14、A18、A26 见[工作查询](../../../../tests/awareness/test_work.py)、[执行绑定](../../../../tests/background/test_work_links.py)、[后台界面](../../../../frontend/src/BackgroundTasks.test.tsx) |
| P6 `e49f236` | 权限与类型核查、部署及回退说明 | [使用说明](../../../../README.md)、[后台工作指南](../../../background-tasks.md) |

**清理核对。** 生产代码中的 `task_followups` 仅保留在旧库建表、旧版校验与升级路径。当前运行使用 `attentions`。保留旧检查 ID、v1/v2 解码、PA4 工具与旧客户端路由。采集测试已改用生产采集器，外部读取受控。通知正文只存原通知，后台执行状态卡仍按执行更新。

### 7.6 动态验收（2026-12-16，Windows）

以 `e49f236` 为起点，以下记录包含同一修复提交的改动。使用项目虚拟环境、独立数据目录和合成通知。自动化回归限制为本机连接。模型实测仅启用 DeepSeek V4 Flash，禁用嵌入和模型回退，未调用 Qwen。没有读写正式个人助理库。

| 场景 | 验证方式与结果 |
|---|---|
| 来源建立与鉴权（A01–A05） | 来源试读漏写所有者已修复。核对试读、重放和登记时的身份与范围。初次模型试读直接调用原始 MCP，被普通审批拦下。明确专用工具顺序后，从空库用同一句自然语言复测，助理完成查重、完整试读、登记和创建报销关注，无需输入 ID。 |
| 采集、判断和汇报（A06–A12、A22–A25） | 真实宿主、调度器、两个本机 MCP 子进程分别返回 `items` 和 `messages`。受控模型下三次变化依次判为新增、同一事实、更正，产生两条互相关联的通知。另用真实模型回放冻结输入，识别出跨来源重复和更正。 |
| 意外消息与停止（A08–A09） | 真实模型在仅关注报销时，对要求本人周五前提交材料的通知主动汇报，对同样写有周五的促销保持沉默，期限改为下周一后发送更正。测试通过提前设置隔离库的下次采集时间加速。仅提供“毕业材料提交时间为周五”时出现过不通知，不能保证缺少个人相关性信息时的召回。 |
| 追问与后台页面（A13–A18、A26–A27） | Chromium 加载生产构建。重启后两条通知均未读，直接追问能答出原期限和新期限。再从旧通知进入助理，核对输入绑定原通知且没有创建个人事务。同名合同先询问上海或杭州，明确停止报销后两份合同保持活动，邮箱仍在采集。核对原文、最新进展、替代消息、关联判断、来源与关注分组。390 × 844 下通知、判断、分组、来源详情无横向溢出。修复重复标题、同文证据重复展示及无效或含凭据的外链。 |
| 并发读取与恢复 | 双来源每 3 秒轮询，重启后并发加载会话和通知曾报 SQLite 锁冲突及 HTTP 500/503。采样定位到读事务中反复为全量工具构造定义。按来源范围和目标工具实时鉴权后复测，未再见锁错误或 5xx。撤权与上级身份检查保留。 |
| 升级与回退（A19–A21） | 使用隔离 v10 样本离线备份，在副本上升级 v11、再次启动，再恢复 v10。6 条检查和 6 条通知均保留，完整性与外键检查通过，恢复后与原始快照一致。换表中断和异常输入另由迁移测试覆盖。 |

**自动化结果。** 按 §7.2 运行后端全量回归，2419 通过、4 跳过（Windows 目录链接权限和 POSIX 信号）。隔离环境禁用项目环境文件，仅对两项配置测试开放各自的临时假配置。首轮本机流式取消测试超时，后续三次复测通过，未调整超时。全量收集后又调整了提示和用例，最终单独运行 `tests/awareness` 和 `tests/background/test_work_links.py` 共 125 项全部通过，数量不与全量相加。前端 27 个文件、213 项通过，生产构建成功，仍有分块超过 500 kB 的提示。

**验证边界。** 表中编号标明涉及的场景。两种 MCP 结构使用合成数据，未连接真实邮箱和学校账号。未实测 Windows 原生弹窗点击，也未对正式部署做整组备份恢复。上述结果不能替代这些发布前检查。

**静态证据。** 以 `03a3de4` 为对照，使用同一 Pyright 和项目解释器检查本次涉及的后端生产文件。原有 46 个文件记录 396 条错误，当前 67 个文件记录 285 条。按相对文件路径、诊断规则和消息逐条比对计数，未见新增诊断，仍有历史错误。新增 `tests/awareness` 和 `tests/background/test_work_links.py` 共 16 个文件的 Pyright 检查为 0 错误、0 警告。前端应用和测试源码的 TypeScript 无输出检查通过。以上结果只涵盖静态分析。
