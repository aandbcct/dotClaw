# PA4 / #65 事务持续跟进技术规格

日期：2026-11-27。状态：已按分阶段方案实施，完成静态检查与核心动态验收并修复发现的问题；实际覆盖、旧回归失败及未验证范围见 [verification.md](verification.md)。

产品决定以 [scope.md](scope.md) 为准；开发任务以 [plan.md](plan.md) 为准。本文明确实现选择，不把候选分支留给开发者自行决定。若实测否定某项技术前提，应回到本文修改相应契约，不另建平行方案。

## 1. 目标、范围与现状

目标：围绕已授权事务，按关键节点主动检查、联系用户、接收反馈并调整安排；关闭网页后仍能通过 Windows 系统通知触达，点击回到同一助理继续处理。

业务链路固定为：接下交代、主动检查、接住反馈、同步变化。日常主动提点发生在当前助理对话内，不后台扫描任意历史会话。

规划时已核对的代码事实（以下描述实现前基线）：

- 事务、提醒、通知与助理操作回执使用同一个个人事务 SQLite 文件，当前 `PRAGMA user_version=4`。
- `personal_tasks/models.py` 有事务状态、截止和计划时间；没有专门的进展、等待原因及后台检查记录。
- `scheduler/reminder_scheduler.py` 扫描提醒；数据库扫描内提交提醒执行记录与通知。
- `assistant/context.py` 读取未结请求与最近结果集，当前不提供跟进业务快照。
- 固定助理会话由 `assistant/entry_service.py` 管理；`bootstrap/session_interaction.py` 经共享运行协调器提交。
- Runtime 创建入口要求 USER 输入；成功投影写入普通“用户问—助理答”。后台检查不能直接伪装成普通用户提交。
- 前端通知目前依赖网页轮询；Windows 原生投递尚未实现。

本期不做：执行委派、外部操作、复杂调查、长期记忆推断、每日汇总、新事务视图、通用连接器平台、桌面安装器/托盘/开机自启、容器宿主通知桥。原生后端进程关闭或机器休眠时不承诺实时触达。

交付按七个阶段组织，在用户指定的 `feat/assistant` 基线上逐块提交；本轮不创建 PR。

## 2. 组件职责与依赖

### 2.1 新增组件

| 组件 | 文件 | 唯一职责 | 允许依赖 / 禁止职责 |
| --- | --- | --- | --- |
| `FollowupService（事务跟进业务服务）` | `personal_tasks/followup_service.py` | 保存约定、反馈，生成节点，提交检查决定，联动事务变化 | 依赖业务模型、仓储、时钟；禁止调用 LLM、Runtime、Windows API |
| `SqliteFollowupRepository（跟进仓储）` | `personal_tasks/followup_repository.py` | 同一 SQLite 文件内读写三张跟进表、复用通知表 | 与现有借用连接方式一致；禁止网络调用和模型判断 |
| `FollowupCoordinator（主动检查协调器）` | `assistant/followup_coordinator.py` | 扫描、领取、准备受限运行、提交结果与恢复检查 | 依赖业务服务、受限运行端口；禁止直接 SQL、直接发送通知 |
| `RuntimeFollowupRunner（主动检查运行适配器）` | `assistant/followup_runner.py` | 使用现有运行时执行一次无工具判断，转换为结构化决定 | 不另建 Agent 引擎；不调用前端 SSE 提交路径 |
| `WindowsNotificationDelivery（Windows 通知适配器）` | `channel/windows_notifications.py` | 同进程调用 Windows-Toasts 包显示通知 | 不读取事务或决定联系时机 |
| `NativeNotificationDispatcher（原生通知派发器）` | `personal_tasks/native_notification_dispatcher.py` | 认领待投递通知、调用适配器、保存结果 | 不解释业务；跨系统无法保证用户实际看到 |

上表是三个业务职责组件及其必要存储/适配器，不是六个独立服务。Host 统一装配与关闭；协调器属于 assistant 大模块，启动装配文件不承载业务规则。

### 2.2 扩展现有组件

- `AssistantService（助理应用服务）`、工具注册和入参模型：增加跟进查询、设置、反馈、停止、联系偏好修改；沿用一次操作一次幂等回执。
- `PersonalTaskService（个人事务服务）` 及其仓储：完成、取消、删除、计划时间和截止变动时，同事务联动跟进。
- `AssistantContextReader（助理上下文读取器）`：前台增加被引用通知与相关跟进摘要；后台输入由专用快照构建，不加载整个聊天历史。
- `ReminderScheduler（提醒调度器）`：保留原提醒 job；增加轻量 followup 唤醒和 native delivery 唤醒。业务组件不拥有第二个 APScheduler。
- `NotificationService（通知服务）`：支持 followup 通知、原生渠道能力与投递认领。
- `SessionRunCoordinator（会话运行协调器）`：增加不排队的后台准备入口；用户运行与后台检查继续共用固定助理会话的租约。
- 助理页面与 Web API：主动消息展示、引用回复、跟进详情和原生通知深链接。

```mermaid
flowchart TD
    UI[助理页面 / 事务页面] --> AS[现有助理与事务服务]
    AS --> FS[跟进业务服务]
    S[现有调度器] --> FC[主动检查协调器]
    FC --> FS
    FC --> RR[受限运行适配器]
    RR --> RT[现有运行时]
    FS --> DB[(同一个 SQLite)]
    S --> ND[原生通知派发器]
    ND --> NS[现有通知服务]
    NS --> DB
    ND --> WIN[进程内 Windows 通知包]
    WIN --> UI
```

## 3. 数据结构、所有权与持久化

### 3.1 通用类型

新增 `personal_tasks/followup_models.py`。业务不可变对象使用 dataclass，枚举使用 StrEnum；模型/HTTP 入参在边界使用严格 Pydantic 模型，禁止任意动作字符串和无类型 payload。

- ID 为服务端生成的 UUID 字符串；时间持久化使用 UTC 带偏移 ISO 格式；日历计算使用事务配置时区。
- `FollowupSource（事实来源引用）`：`kind=assistant_input|web_input|task_change`、`session_id?`、`input_message_id?`、`run_id?`、`request_id?`、`task_version?`、`recorded_at`。会话标识由执行上下文注入，web_input 的 request_id 来自已校验 HTTP 请求；模型只提供本轮用户原文摘录，不能自己编造来源 ID。
- `FollowupCheckpoint（跟进节点）`：`id`、`kind=progress|planned_result|deadline_risk|deadline_result|user_time`、`at`、`purpose`、`basis_ref`、`explicit_time: bool`。`basis_ref` 指向事实记录或事务的已知计划/截止版本；purpose 上限 200 字。节点由服务生成 ID。
- 节点是业务计划，不是每个节点单独注册一个 APScheduler job；一个事务最多保存八个未消费节点，超过则明确要求缩小当前安排，禁止静默丢失。
- `FollowupDecision（检查决定）`：`action=contact|wait`、`reason`、`evidence_refs[]`、`message?`、`node_results[]`。每个到期节点恰好一个结果 `{node_id, outcome:contact|wait|defer, reason, next_at?}`；defer 必须给未来 next_at，其他结果禁止给 next_at。至少一个 contact 时总 action=contact 且必须给 message，否则 action=wait 且不含 message。停止由真实事务变更处理，不让模型输出不可达的 stop。逐节点规则见 §4.4。

### 3.2 事务事实：继续使用 personal_tasks

截止、计划执行时间、状态的唯一写入者仍是事务业务。跟进表不复制这些事实。

### 3.3 task_progress：追加式进展快照

| 列 | 类型 / 约束 | 语义 |
| --- | --- | --- |
| id | TEXT PK | 记录 ID |
| task_id | TEXT FK personal_tasks，删除级联 | 所属事务 |
| sequence | INTEGER >0，UNIQUE(task_id,sequence) | 同事务递增序号 |
| summary | TEXT，最多 2000 字 | 当前已知进展完整摘要，不是新增片段 |
| blocker | TEXT NULL，最多 1000 字 | 当前阻碍；NULL 明确表示本轮确认无已知阻碍 |
| report | TEXT CHECK(updated,not_done,completed,cancelled) | 反馈性质；沉默不新增 not_done |
| source_json | TEXT，严格 FollowupSource | 事实来源 |
| quote | TEXT，最多 1000 字 | 本轮反馈依据的原文摘录 |
| operation_key | TEXT UNIQUE | 重放防重复，前台用现有工具幂等键 |
| created_at | TEXT | 事实记录时间 |

读取当前进展取最大 sequence，读取历史按 sequence 降序。反馈接口允许 summary/blocker 部分更新，业务合并旧值后写完整新快照；未提供 blocker 不清空，显式 null 才清空。当前事实和历史由同一表表达，不再另建摘要缓存表。

本期只允许前台真实反馈或确定性事务变更写入；后台检查无写进展权限。大模型能否正确理解原文属于真实模型验收，不伪称来源引用能程序化证明全部语义。

### 3.4 task_followups：每件事务一条当前安排

| 列 | 类型 / 约束 | 语义 |
| --- | --- | --- |
| task_id | TEXT PK/FK，删除级联 | 一件事务一份约定 |
| status | active / stopped | 跟进责任是否仍有效 |
| stop_reason | NULL / user_stopped / task_ended | 不提供 silence 原因 |
| agreement | TEXT ≤2000 字 | 用户授权和处理约定 |
| source_json | TEXT | 本次授权或修改的真实来源 |
| waiting | checkpoint / user / none | 等待原因，不表示一个悬挂 Runtime |
| checkpoints_json | 严格节点列表 | 当前未消费节点，按 at,id 排序 |
| next_check_at | TEXT NULL，索引(status,next_check_at) | 节点最小时间的查询投影；只能随节点列表同事务更新 |
| contact_after | TEXT NULL | “明天再问”等暂缓下限 |
| min_contact_interval_minutes | INTEGER NULL >0 | 用户明确的联系频率限制；NULL 不设固定一天一次上限 |
| consecutive_not_done | INTEGER >=0 | 连续确认未完成次数；无回复不累加 |
| version | INTEGER >0 | 所有安排修改递增，用于并发提交 |
| created_at / updated_at | TEXT | 时间 |

约束：stopped 必须 waiting=none、节点空、next_check_at=NULL；active 无节点必须 waiting=user；active 有节点可 waiting=user 或 checkpoint（已经问过但仍有独立风险节点）。不新增 waiting_execution 状态，本期无调用方。

用户明确修改计划或反馈会更新 version；模型检查结果消费节点、增加下一节点同样递增。UI 只显示约定、当前进展和下一联系/检查安排，不展示内部版本号。

### 3.5 followup_checks：一次检查的业务事实

| 列 | 类型 / 约束 | 语义 |
| --- | --- | --- |
| id | TEXT PK | 检查 ID |
| task_id | TEXT FK，删除级联 | 事务 |
| node_id | TEXT | 当前节点；UNIQUE(task_id,node_id) |
| due_node_ids_json | TEXT 严格 ID 列表 | 本次候选到期节点，含主 node_id；不是已消费事实 |
| scheduled_at | TEXT | 原计划检查时间 |
| task_version / followup_version | INTEGER | 读取基线版本 |
| progress_sequence | INTEGER，0 表示无进展记录 | 快照中的进展位置 |
| state | pending/running/applied/failed/stale | 技术处理状态 |
| attempt | INTEGER 1..3 | 本次检查的技术尝试次数 |
| run_id | TEXT NULL | 当前 Runtime；不跨文件建 FK |
| input_json | TEXT NULL | 本次被冻结的有界 FollowupCheckContext（检查上下文） |
| request_json | TEXT NULL | 完整 RunRequest.to_dict() 快照，字段和冻结时点见 §6.5；不保存部分身份字段后猜测恢复 |
| attempts_json | TEXT，最多三项 | 技术尝试的 run_id、结果和错误索引 |
| decision_json | TEXT NULL | 严格检查决定；不是任意运行日志 |
| notification_id | INTEGER NULL UNIQUE | contact 结果的既有通知 ID |
| retry_at | TEXT NULL | 技术失败重试时刻；不等同于下一次联系时间 |
| error_code / error_message | TEXT NULL | 可见失败，消息最多 1000 字 |
| created_at / updated_at | TEXT | 时间 |

每次 attempt 的旧 run_id 保存在 `input_json` 之外的 `attempts_json` 列：最多三项 `{attempt,run_id,outcome,error_code}`，禁止保存完整模型事件。当前 run_id 与最后一项一致。重复扫描只读取/推进同一节点的检查记录，不再创建一条检查。

状态：pending→running→applied；running→failed；版本变化→stale。failed 到达 retry_at 且未耗尽时进入下一 attempt 的 pending，attempt+1、清空当前 request_json 后再绑定请求；Busy 不再次增加 attempt。applied/stale 不重新执行。新事实需要新节点。

### 3.6 用户联系偏好

在同一 SQLite 新增 `assistant_contact_preferences` 单行表：`id=1`、`window_start='09:00'`、`window_end='20:00'`、`version=1`、`updated_at`。使用应用事务时区，不另存第二份时区。

窗口为当地时间 [start,end)，本期仅支持 start<end 的同日窗口，非法范围明确返回输入错误。跟进计划有用户明确指定时刻时，允许该节点越过默认窗口；普通提醒维持原有规则，不受此偏好影响。

偏好修改递增版本；检查上下文包含 preference_version，提交时一起核对。迁移后的既有事务没有跟进行，不自动替用户开启。

### 3.7 通知扩展与消息关联

继续使用 notifications、notification_members、notification_deliveries：

- notifications.kind 增加 `followup`；新增 `followup_check_id TEXT UNIQUE NULL REFERENCES followup_checks(id) ON DELETE SET NULL`、`contact_keys_json TEXT NULL`、`superseded_at TEXT NULL`。
- 普通提醒保留 occurrence_id；followup 创建时 occurrence_id 必须为空、check_id 必须非空；SQL CHECK 允许删除事务后 check_id 被 SET NULL，创建服务保证活跃记录引用完整。成员仍关联 task_id。followup 的 contact_keys_json 是非空、去重、按 kind/basis_ref 排序的 `{kind,basis_ref}` 列表，其他通知为空；精确记录这一条消息实际覆盖的全部联系依据。
- 不把 followup check ID 塞进现有 reminder occurrence 外键。
- 同一检查的通知与检查结果、下一安排必须同事务提交。
- 主动消息的唯一来源就是 followup 通知，不再另写一份聊天消息事实。消息 ID 为 `followup:<notification_id>`。
- 单独保存 `assistant_input_links`：`input_message_id TEXT PK`、`session_id`、`notification_id INTEGER REFERENCES notifications ON DELETE SET NULL`、`created_at`。由受信 Web/会话入口在已分配 input ID 后绑定，用来跨运行恢复引用，不让模型提供此关联。
- 已读只修改 read_at。用户反馈通过业务工具改变事务/进展，不能在 mark_read 中完成事务。
- notification_deliveries 增加 attempt_count INTEGER NOT NULL DEFAULT 1；status 增加 skipped，error 保存 skipped 的原因码（startup_expired/read/superseded）。原 attempted/accepted/failed 含义不变。native 人工重试递增 attempt_count、更换 claim_id；不扩展浏览器重试行为。
- 删除事务按现有通知成员清理约定扩展到 followup；前端已持有的旧引用返回明确“已删除或不可用”，不按标题搜索替代目标。

这次新增三张核心业务表、一个偏好表和一个输入引用表；后两者分别支撑可修改联系窗口和可靠回复归属，没有新增消息总线或事件溯源框架。

## 4. 节点生成与联系规则

### 4.1 生成检查节点

`followup_rules.py` 保存纯函数；输入是事务、当前安排、来源、now 和偏好，输出严格节点列表。模型不能伪造已发生的执行结果。

1. 在已启用跟进的约定内明确“某时再问”：生成 user_time，原时刻已过去则要求澄清，不静默改成未来。单纯提醒需求走既有提醒业务，不因此创建跟进。
2. 首次要求跟进：业务按已有计划/截止生成节点；用户另给检查时刻时增加 progress 或 user_time，并简短告知。没有截止、处理安排或明确检查时间则复用未结请求先问何时推进，不建立无依据时间，不额外制造重复的首次节点。
3. 对已启用跟进的事务：存在计划时刻 T 时，默认 planned_result 在 T+1 小时；只有计划日期时在当天联系窗口结束前 1 小时检查。该偏移只是询问默认值，不断言已完成；用户明确结果时间优先。
4. 截止 D：精确时刻直接使用；仅日期按应用时区次日 00:00 作为逾期边界。生成 deadline_risk 在 D-24 小时、deadline_result 在 D；过期的风险节点合并为一次现在检查，不补发历史全部节点。
5. 开启时已经逾期：只生成一个当前 deadline_result；不得同时发出“临近截止”和“已逾期”。
6. 默认节点若不在窗口，移至下一个允许时刻；明确时刻不移动。用户明确的更早风险检查可以覆盖 D-24 小时默认节点。
7. 仅改期生成新的时间依据标识；标题修改不能生成新的“同一风险”联系理由。basis_ref 使用 `task:<id>:deadline:<值>` / `task:<id>:scheduled:<值>` 或 progress ID，不直接使用总 task version。
8. 模型可延后本次普通 progress 检查，必须引用本次已知事实；仅允许 §4.4 的 defer。新计划、截止和用户指定节点由前台反馈及业务规则生成，后台不能创建新责任或删除未来节点。

第 3、4 条是技术设计中的默认计算值，不是新增用户义务；写入约定时应让用户看到相关安排。测试固定这些值，后续若产品调整只修订此处和对应测试。

### 4.2 联系判定与去重

- 同一天可出现不同目的的联系；不设默认每日一次限制。
- 同一 `(task_id,kind,basis_ref)` 没有新反馈时只联系一次。kind 使用节点枚举，purpose 只是展示文案，改写措辞不产生新目的。去重查全部相关通知的 contact_keys_json，不限于上下文中最近十条；已读、投递失败、superseded 均不抹除已经生成的联系事实。
- 同一时刻多个节点到期，协调器合并为一次检查，输入包含全部到期节点；check 使用按 at,id 排序的首个节点为主 node_id，保存 `due_node_ids_json`。逐节点消费或延后，禁止“生成一条通知就把所有节点都算已联系”。
- 与普通提醒去重仅覆盖截止相关的相同目的：同事务的 before_deadline/before_date 提醒在风险节点前后 30 分钟且已经生成通知时，可代替该风险通知；不能吞掉阻碍询问或处理结果询问。未来尚未生成的提醒不能当作已送达。
- 为消除扫描顺序竞争：同一 tick 先完成原提醒扫描，再扫描跟进；应用决定时在同一 SQLite 事务重读相邻提醒通知。只认通知生成事实，不声称用户已看到。
- 普通对话中的主动提点就地展示；未授权时不创建后台跟进行。确实需要跨轮澄清时扩展现有未结请求 kind=followup，不新增候选事项管理平台。

### 4.3 无回复与结束

- contact 后 waiting=user；只保留独立的未来关键节点。不能自动为“再次问同一句”生成第二天节点。
- 用户确认 not_done 后 consecutive_not_done+1；没有明确计划、期限要求时，下一次 progress 检查默认按 1、2、4、7 天（上限 7 天）拉长。新的具体进展重置计数；有更早截止风险节点仍保留。
- 无回复不增加 not_done，不自动停止。没有节点的 active 行等待真实反馈，不进行空转模型轮询。
- 完成/取消立即 stopped，原因 task_ended；用户只停止跟进则 user_stopped，保留普通提醒。重新打开事务不自动重新启用跟进，需要新授权。
- 删除事务清理其跟进和进展；运行中的无工具检查不必强行同步取消，提交时读取不到事务则 stale，不产生消息。

### 4.4 合并检查的逐节点处理契约

1. `prepare_check` 在同一事务读取所有到期节点，先按联系下限重排尚不能联系的节点；用户明确时刻仅覆盖默认窗口，不自动突破明确频率及 contact_after。频率以最后一条生成的联系时间计算，不以 OS 接受时间计算。无可检查节点则返回 Skip，不运行模型。
2. 对可检查节点查询完整通知历史中的联系键及普通提醒覆盖；已覆盖节点直接消费，不放入模型输入。只剩未覆盖节点时冻结 due_node_ids_json。最近十条历史只供模型理解，不承担去重正确性。
3. 模型必须返回全部输入节点的处理结果。contact 消费节点并记录联系键；wait 消费节点但不记录联系键，必须说明基于何事实无需联系；defer 只允许非明确用户时间的 progress 节点，next_at 必须晚于快照 now，按窗口/联系下限归一化后生成新节点 ID，kind/purpose/basis_ref 不变。模型不能 defer 截止、计划结果或明确用户时间节点。
4. user_time 是用户明确约定，未覆盖且允许联系时必须 contact；不允许模型 wait 或 defer 撤销。其他节点允许基于事实 wait；未来尚未到期节点不在本次输出中，原样保留。
5. 一个决定中所有 contact 节点合成一条消息，业务生成完整联系键列表；message 必须只讨论 contact 节点，不能把 wait 节点说成已联系。字段关系由程序校验，措辞符合事实由真实模型场景验收，不能声称 JSON 校验能证明语义正确。
6. 提交时版本、时间门槛或覆盖情况改变，整条生成文本作废；不得删除消息中的一句再发送。将仍有效的候选节点换新 ID（保留依据），旧 check 标 stale，重新快照判断；全部已覆盖则仅消费，提交 applied/covered。同一事务内完成这些变化。
7. 只有 contact 产生待用户反馈：有 contact 则 waiting=user；无 contact 时保留原来的等待反馈状态，否则有未来节点为 checkpoint、没有为 user。最后联系时间查询 notifications，不增设第二份可漂移缓存。

固定示例：09:00 同时到期 progress(P7) 与 deadline_risk(D1)，两项 contact → 一条通知含两个键；再次扫描两项均被去重。若风险已被普通提醒覆盖 → 模型只收到 progress，只保存 progress 键。若 progress=defer 至 11:00、risk=contact → 09:00 仅保存 risk 键，11:00 的新 progress 节点保留 P7 依据；风险不会重发。若生成文本期间风险提醒抢先提交 → 整条文本作废，重新只判断未覆盖的 progress。

## 5. 业务接口与事务契约

所有 async 方法使用明确模型；以下省略的时间由服务 clock 注入。`expected_task_version`、`expected_followup_version` 来自实际读取，不能由服务偷偷覆盖冲突。

| 接口 | 输入 | 输出与写入 |
| --- | --- | --- |
| `FollowupService.get(task_id)` | 事务 ID | FollowupDetail（跟进详情）：事务、当前进展、当前安排、最近 10 条联系、最近错误；只读 |
| `set(input,source,operation_key)` | task_id、expected_task_version、expected_followup_version（新建为 null）、agreement、首节点、可选明确频率 | 保存/恢复安排、生成必要时间节点，返回真实详情 |
| `record_feedback(input,source,operation_key)` | task_id、两个版本、report、summary/blocker 部分字段、可选计划时间/新截止、可选 contact_after | 追加进展；必要时通过原事务服务修改事实；更新安排；同事务 |
| `stop(task_id,versions,source,operation_key)` | 版本与来源 | 只停止跟进，作废未提交检查和未投递 followup 通知 |
| `prepare_check(task_id,now)` | 到期事务 ID | 原子领取并返回 CheckContext 或明确 SkipReason（已结束/不再到期/已有检查）；不调用模型 |
| `apply_check(check_id,decision)` | 结构化决定 | AppliedCheck（提交结果），或 StaleCheck（过时结果）；版本、偏好和最近联系重检后提交 |
| `fail_check(check_id,error)` | 可分类错误 | 保存可见失败及 retry_at，不消费业务节点 |
| `apply_task_change(connection,before,after,source)` | 原事务写入连接及前后值 | 同事务重建节点/停止；不单独提交、不调用模型 |
| `update_preferences(input)` | 窗口、expected_version | 持久化偏好，重排所有非明确时刻的未消费节点，旧检查自然失效 |

领域错误：not_found→404、version_conflict→409、invalid_input/invalid_time/invalid_transition→422；存储错误传播为 500，不转成空数据或成功回执。

前台跟进工具统一放入既有 `_execute_once` 外层事务，业务仓储借用连接；事务写入、进展、安排、assistant_operations 回执一起提交。新建事务且要求跟进：扩展 tasks.create 可选 followup 入参，在原创建事务内一并写入，不先成功创建再伪称跟进成功。

服务装配固定为 `FollowupService(repository, timezone, clock)`，仓储构造 `SqliteFollowupRepository(db_path, *, connection=None)`。前台已有外层连接时临时构造借用连接服务，禁止 BEGIN/COMMIT/close；后台领取和应用由自有连接开启短事务。业务 service 不把数据库连接挂到全局共享对象上。Web 结构化写操作由 AssistantService 的非模型入口复用 `_execute_once`，不直接伪造工具执行上下文；新增 `execute_web_followup(operation,request_id,payload)`，使用固定助理归属及独立 web 幂等命名空间。

为准确区分模型工具与非模型 Web 操作，v5 同步扩展 `assistant_operations`：新增 `origin=tool|web`，保留既有可空 `request_id`，`run_id/call_id` 改为可空。旧回执保持 origin=tool 与原运行/调用标识；tool 必须保留这两个标识，request_id 沿用既有未结请求关联语义，web 必须保存 request_id 且 run_id/call_id 为空，以 CHECK 约束两分支。Web 沿用独立幂等键，不构造虚假的 Runtime 运行或工具执行上下文。

原事务仓储 `replace_with_effects` 的提交前调用确定性 followup 联动；这样前台助理、事务页面、其他业务入口行为一致。只改 description/title 时不重算节点，但任务版本冲突会使旧判断失效。

新增工具前缀仍为 `builtin.assistant.`：`followups.get/set/feedback/stop`、`followups.preferences.get/update`；输入模型分别为对应 `*Input（操作入参）`，extra=forbid。工具不能直接指定 check 状态、来源 ID、notification ID 或 run ID。

### 5.1 边界入参固定形态

新建 `FollowupSetInput（设置跟进入参）`：task_id、expected_task_version、expected_followup_version（可空）、agreement、first_checkpoint（kind/at/purpose/explicit_time，不接收服务生成 ID）、remove_checkpoint_ids（默认空）、min_contact_interval_minutes（可空）、source_quote。使用 §5.3 的增量修改契约，不再把本接口解释成完整替换。首次启用且无 first_checkpoint 时，仅在已有明确截止/计划足以生成节点时接受；否则 invalid_time，回到前台澄清。

`FollowupFeedbackInput（进展反馈入参）`：task_id、expected_task_version、expected_followup_version、report、source_quote，及可选 summary、blocker、scheduled_time、deadline、contact_after。Pydantic model_fields_set 区分未提供与清空；非空字段采用前文上限和既有时间模型。report=completed/cancelled 时调用原状态迁移；其他 report 不自行改变事务状态。一次 feedback 只写一条完整进展快照，事务联动不再重复插入相同进展。

`FollowupStopInput（停止跟进入参）`：task_id、expected_task_version、expected_followup_version、source_quote。`ContactPreferencesInput（联系偏好入参）`：window_start、window_end、expected_version。Web 写接口额外要求 request_id；模型工具不接收它，沿用运行幂等键。

原生服务的停止/偏好修改不需要额外模型运行。前台助理自然语言使用工具；页面确定性按钮直接调用同一业务服务。

动态验收确认部分模型调用会把未修改的可选字段填为 null，因此仅模型工具边界增加必填 `update_fields`：set 可列出 first_checkpoint、remove_checkpoint_ids、min_contact_interval_minutes；feedback 可列出 summary、blocker、scheduled_time、deadline、contact_after。清单不得重复，列出的字段必须显式提供；服务只把清单内的可选字段交给领域输入。空清单保留所有可选事实，清单内的 null 仍按原清空或不可空约束处理，summary 不支持清空。必需字段及请求关联不受此掩码影响。Web/领域接口仍保持原有“缺省保持、显式 null 清空”的契约，不接受模型工具的掩码字段。

### 5.2 apply_check 的固定顺序

1. BEGIN IMMEDIATE；读取 check。已经 applied 返回原结果；stale 返回过时；只有当前 attempt 的 completed Runtime 结果可进入业务应用。
2. 读取当前事务、跟进、最新进展序号和偏好。事务删除/结束、跟进停止或任一基线版本改变，标 stale；不生成通知。
3. 校验决定 schema、逐节点覆盖关系、evidence_refs 均属于冻结快照；未知节点、遗漏节点、重复节点或非法 defer 均为 invalid_decision，整次回滚，不部分接受。
4. 对 contact 计算允许联系时间：同时满足 contact_after、用户 min_contact_interval、默认窗口（明确时间按约定覆盖窗口）。当前不允许则把节点重排到最早允许时间，不消费为已联系，不保存过时消息等待发送，届时重新判断。
5. 重查 §4.4 联系资格。若模型消息覆盖的任一节点现已被其他通知覆盖，不裁剪原文后发送；整次标 stale，重新准备剩余节点的检查。若全部覆盖则消费并记录 wait/covered，不建通知。
6. 按逐节点结果消费、延后；接受 contact 时只创建一条通知和成员，contact_keys_json 由 contact 节点计算，禁止模型自行提供。保留所有未参与检查的未来节点；重算 next_check_at、waiting，version+1。
7. 写 decision_json、notification_id、applied 状态并 COMMIT。后续投递只读已提交通知。

决定解析错误和业务输入非法不吞掉；协调器在事务回滚后通过 fail_check 保存可见错误。模型无权决定技术重试间隔。

### 5.3 修改约定、节点及联系下限

此节是工具、HTTP 和业务服务共同契约；页面不得自行实现另一套节点合并。

| 输入/操作 | 精确结果 |
| --- | --- |
| 首次 set | expected_followup_version 必须为空；创建 active、version=1，生成 first_checkpoint 及既有计划/截止节点。没有有效时间依据则不创建，返回 invalid_time |
| 已存在 set | expected_followup_version 必须匹配；agreement 更新说明，不靠自然语言说明推断删除节点；其他字段按是否显式提供决定修改。成功一次 version+1 |
| 未提供 first_checkpoint | 不增加、不删除用户节点；修改文字说明或频率不得复活已经消费的默认节点 |
| 提供 first_checkpoint | 只允许 progress 或 user_time；新增一个节点，依据为该次操作的受信来源标识。与现存节点 kind/at/purpose/explicit_time 完全相同则沿用旧节点，不重复新增。不能冒充 deadline_* 或 planned_result |
| remove_checkpoint_ids | 只允许删除当前未消费的 progress/user_time；ID 不存在、重复或属于派生截止/计划节点均返回 invalid_checkpoint，整个操作回滚。取消派生节点必须通过修改其事务事实或停止跟进 |
| min_contact_interval_minutes 缺省/整数/null | 分别为保持现值/设定明确频率/清除限制；首次缺省为 null。显式时间不能暗中清除频率 |
| contact_after 缺省/未来时间/null | feedback 中分别为保持/设置联系下限/明确取消暂缓；不修改事务截止。新的 user_time 仍受已有下限约束，前台说明实际时间；若用户明确改变暂缓，必须在同次 feedback 清除或修改下限 |
| 停止后重新 set | 必须匹配 stopped 行版本；清空旧节点、contact_after 和连续未完成次数，按新授权初始化。原频率保留，除非显式修改；历史通知和检查不删除 |
| 事务计划或截止变更 | 仅撤销对应旧值生成的派生节点，按新值生成该类节点；独立 user_time/progress 保留。未改动的其他事实不生成新依据 |
| 新进展反馈 | 写一次进展快照；撤销基于旧进展的普通 progress 节点，按新安排或退避规则生成下一 progress；用户明确节点和未改变的计划/截止节点保留 |

节点来源规则：计划/截止键采用 §4.1 的事实值；progress 使用新进展 ID，无进展时使用授权来源的 input_message_id 或 request_id；user_time 使用明确安排来源的相应 ID。同一事实值采用规范化时间表示。任意文字改写、标题修改、技术重试都不能替换依据键。

修改顺序固定：幂等回执查询 → BEGIN/借用事务 → 校验版本和输入 → 应用事务事实与进展 → 删除明确撤销及失效派生节点 → 添加新节点 → 校验最多八个节点 → 重算投影及版本 → 写回执 → COMMIT。任何校验失败整次回滚，包括事务修改和进展；同幂等键重放返回原结果，不再生成来源或节点 ID。更新规则放业务服务，回执事务沿用现有助理服务。

例：现存周四 18:00 的 U1、周五截止的 R1/D1。只改频率 → U1/R1/D1 ID 均保留；把询问改到周四 19:00 → remove=[U1] 加新 U2，R1/D1 不变；截止改下周五 → 仅替换 R1/D1；“明天再问” → 修改 contact_after，截止事实不动，受限节点顺延。用户明确停止后，再启用不会恢复旧 U1。

### 5.4 错误和完成条件

- expected_task_version、expected_followup_version 或偏好版本冲突：HTTP 409/工具 conflict，返回最新版本供重读；不自动以旧意图覆盖。不存在对象为 404/not_found；非法节点/时间为 422/invalid_input，携带具体 error_code；同幂等键不同参数为 409/idempotency_conflict。
- 内部已提交结果重读必须返回原 notification ID 和节点 ID。事务中故障完整回滚；事务外模型故障记录 failed；不把两者合并为“跟进成功”。
- 开发者不得以省略 source、版本核对、同事务提交或逐节点结果校验换取“主流程跑通”。对应验收见 A21–A26。

## 6. 主动检查与运行时接入

### 6.1 最小运行契约

新增 `assistant/followup_ports.py`：`FollowupRunPort（后台判断运行端口）`：

```python
async def run(check: FollowupCheckContext, run_id: str) -> FollowupRunResult: ...
async def inspect(run_id: str) -> FollowupRunResult | None: ...
async def abandon_interrupted(run_id: str) -> None: ...
```

FollowupRunResult（检查运行结果）区分 busy/running/completed/failed/cancelled/recoverable，必须匹配固定助理 session、agent 和 check ID；completed 提供原始最终文本供严格 JSON 验证。准备和启动由 run 内部在同一会话租约内连续完成，不暴露可被前台插入的 prepare/start 间隙；繁忙不能返回旧运行结果冒充本次成功。

Fake 实现可控地返回繁忙、完成、失败、可恢复；真实适配器必须通过同一组契约测试。禁止通过公开 Web 路由提交伪造用户消息。

### 6.2 有界上下文

FollowupCheckContext（检查上下文）包含：check ID、全部本次到期节点、now/timezone、事务及版本、当前进展及来源、最多最近五条进展、跟进安排及版本、联系偏好及版本、最近十条相关联系、同目的已联系标志、窗口内普通提醒覆盖信息。

快照最多 32 KiB；超过限制明确失败，不静默截断事实或假装无阻碍。历史只按上述条数截取；当前摘要超长在写入边界拒绝。后台不加载全量会话、记忆或未结请求；它不能扩展任务范围。

### 6.3 Runtime 的必要改动

1. RunRequest（冻结运行请求）和 AgentRun（运行事实）新增 `origin`，严格值对象 `{kind: user|assistant_followup, reference_id: str|null}`，旧记录缺失默认 user。assistant_followup 只由受信适配器创建，reference_id=check ID；公开 submit body 不接受 origin。
2. 后台仍使用固定助理 agent/session、该会话选择的模型，但 conversation.messages=空、compressed_history=null，conversation.version 取创建时固定会话实际版本。创建输入 role=SYSTEM、新增 RunMessageKind.SYSTEM_INPUT（系统触发输入类型）；user origin 保持 USER/USER_INPUT。更新 prepare、恢复构造、成功输入校验等所有入口，不修改普通消息角色。
3. `agent_policy_resolver.py` 对后台 origin 冻结 `tools=[]`、max_iterations=1、专用检查提示词与 JSON schema 文本。恢复沿用冻结策略，不重新取得正常助理写工具。测试伪造 tool call 也不能执行任何工具。
4. `context/provider.py` 对后台 origin 提供专用 SYSTEM prompt、SYSTEM 冻结检查快照和固定 ASSISTANT 执行标记，不调用普通 AssistantContextReader；保留 Runtime 上下文预算和运行记录，不创建另一套 LLM 客户端。固定标记仅用于兼容拒绝纯 SYSTEM 消息的模型网关，不表示用户输入或新增事务事实，不投影到普通会话。真实模型已验证这条角色序列可调用，不能以纯 SYSTEM 请求的语法正确代替供应商兼容性验证。
5. 成功投影对后台 origin 跳过 SessionConversationProjector（会话成功投影器）及 standalone conversation 追加，但仍完成 Runtime 的成功提交、事件和 checkpoint 清理。后台 JSON 不进入聊天、搜索、压缩输入。
6. 修改 request.to_dict/from_dict、run 序列化、prepared checkpoint 严格键校验、tool_recovery 的运行重建、恢复输入 role、所有重新构造 AgentRun 的位置；旧 user 数据可读，未知 origin 失败，不静默改为 user。
7. 前台 submit 增加可选 reply_to_notification_id；在服务端查询通知与成员、分配 input ID 后写 assistant_input_links；正常上下文 reader 据 input ID 读取引用和最新事实。失败重试不得把引用串到另一次输入。

### 6.4 租约、时序与恢复

- 扫描间隔 5 秒，后台同时最多一个模型检查；每轮只领取一件事务。先处理现有失败恢复，再处理新到期事务。调度 tick 只唤醒协调器，不等待模型完成占住提醒扫描。
- 新增 `SessionRunCoordinator.try_submit_background(session_id,factory)`：发现锁已占用或有前台排队则立即 Busy；锁内重查持久 active run，再构建请求并在同一租约内调用现有 `_execute_owned` 完成准备和执行。不得把 `_prepare_new_request` 返回的旧 active run 当成本次后台结果；不放弃旧用户运行。
- 同一协调器记录前台等待计数，普通 submit/submit_prepared 在等待租约前加一、finally 减一。后台不加入前台 FIFO 队列。已经开始的后台不抢占中断，模型检查超时 60 秒走现有取消机制并等待实际收尾；不承诺取消收尾也在 60 秒内完成，不许为响应前台而并行写同一会话。
- SQLite prepare_check 先分配 check ID 和确定 run ID（包含 check ID 和 attempt），保存 pending + input_json；拿到会话租约后按 §6.5 保存完整请求并置 running，再准备 Runtime。禁止跨模型调用持有 SQLite 写锁。
- 已存在该 run 时：先 inspect，不能用同 ID 不同参数重建。Runtime 未创建时恢复完整 request_json；不从 input_json 和当前配置拼装一个看似相同的新请求。
- Runtime 完成但业务尚未提交：启动后读取已完成最终文本，严格解析并再次 apply_check。业务唯一键保证通知只创建一次。
- 发现非终态 run：进程内有 driver 则等待；启动后未恢复的纯判断 run 通过现有 abandon/cancel 收尾后再尝试。没有确认旧 run 已终态，不启动下一次 attempt。
- 技术失败最多三次（首次+两次重试），间隔 60 秒、300 秒；JSON 非法、超时、模型网络失败均可按此重试，记录各次错误。第三次失败保留 failed 并在详情展示“跟进检查失败”，提供人工重试；不停止跟进、不伪造联系成功。
- list_due 排除已有 running 检查、未到 retry_at 的失败节点，以及三次已耗尽的失败节点，避免每 tick 重开。人工 retry 将旧 failed 标为 stale，复制仍有效节点为新 node_id 后建立新检查，保留原 basis_ref 和旧失败记录，重新获得最多三次技术尝试；不能改写旧 applied 或清空历史。
- Busy 不算失败，不消耗 attempt。版本失效标 stale，重读当前节点决定是否重新生成；不以相同旧快照循环重试。
- 若版本变化只因标题等字段而节点仍有效，业务将该未消费节点换新 ID、保持原 purpose/basis_ref，再允许重新检查；相同依据已联系的去重仍有效。不存在可用节点时回到 waiting=user，不空转。
- 关机停止新领取，等待/取消当前后台运行，按现有 Runtime 收尾再关数据库。启动先 reconcile，再开始定时扫描。

### 6.5 冻结请求和恢复提交点

`RunRequest（冻结运行请求）` 当前字段已核对 application/dto.py；持久化完整 to_dict()，包括 session_id、lease_id、agent_id、user_message 的 id/role/content/created_at、conversation 的 session_id/messages/version/compressed_history、parent_run_id、root_run_id、run_id、model_id、delegation_task_id，以及本期新增 origin。后台 parent/root/delegation 固定 null，messages 空、compressed_history=null；不省略这些键。采用现有严格请求编解码逻辑，必要时抽出共享解析函数供 checkpoint 与 runner 使用，不再维护手写的部分字段恢复器。

固定时序：

1. 业务 prepare_check 建 pending、冻结业务快照和 run ID。Busy 时维持 pending，不写 request_json、不占用一次实际模型尝试；再次获得租约前重查版本，过期走 stale。
2. `try_submit_background` 持有同一会话锁，确认没有持久 active run；构建完整请求，将 request_json 与 state=running 同事务提交，然后调用 Runtime.prepare/execute。业务服务提供 `bind_request(check_id, attempt, request_json)`，仅允许匹配的 pending 且 request_json 为空；已绑定时只接受结构完全相同的重放。
3. Runtime 尚未落盘便崩溃：启动 inspect 返回不存在，重新获取同一会话租约，重查业务版本及固定助理身份；仍有效则反序列化原请求提交。请求中的 lease_id 为冻结运行关联值，锁仍必须由协调器实际重新取得，不把旧字符串当锁。不能以当前 conversation.version/model_id/时间替换冻结字段。
4. Run 已存在：以 Runtime 持久化的策略与请求为准，校验 check/run/attempt 关联，禁止再次 prepare 覆盖。completed 读取原结果再 apply；非终态按 §6.4 等待或收尾；failed/cancelled 记录错误后按技术次数进入下一 attempt。
5. 进入下一 attempt 才生成新的 run/input/lease ID 与完整请求，旧 run 必须终态；重新读取业务版本。版本变化走 stale，不用重试掩盖过时决定。attempts_json 保留旧 ID 及终态；当前 request_json 只代表当前 attempt。
6. 原请求未创建 Run 时，模型驱动配置可能已改变：保留冻结 model_id，模型不存在则明确 failed，不切换模型。后台策略冻结 `allow_model_fallback=false`，LLM 代理实际调用只保留该模型候选；失败不能在冻结策略仍声称原模型时静默使用别的模型。运行策略在 Runtime 首次 prepare 时冻结；此之前不承诺恢复旧配置中的所有生成参数。无工具、固定后台提示词和受限上下文属于强制 origin 契约，任何时候都不能恢复为普通助理策略。

禁止持锁调用前端 SSE 入口、拿另一个 active run 当返回值、恢复时生成新 input ID 却沿用旧 run ID。测试逐字段比较恢复前后 request.to_dict()；配置变化场景同时断言不获得正常助理工具。

## 7. 通知、Windows 与前端契约

### 7.1 原生部署与包

目标 Windows 10/11 当前登录用户内原生 Python 后端。同一后端进程内通知，不提供桥接服务，不改现有 Docker 部署形态。

新增可选依赖 `windows = ["Windows-Toasts==1.4.0; sys_platform == 'win32'"]`。导入必须在 Windows 通知适配器初始化时发生，Linux 运行和测试不得 import winrt。

使用 `InteractableWindowsToaster（可交互系统通知发送器）`、`Toast（通知内容对象）` 和 `register_hkey（用户级应用标识注册函数）`；应用标识固定 `dotClaw.PersonalAssistant`，显示名 dotClaw。启用时在 HKCU 注册标识，失败显示明确配置错误，不借用 PowerShell/命令提示符身份。

toast.launch_action 使用固定可信本机 Web origin 拼接 `/?workspace=assistant&notification=<数字ID>`，走协议打开默认浏览器；URL 由服务器配置构造，绝不使用模型提供 URL。包文档/源码须在阶段一验证点击本体和通知中心历史项均能打开。无需原生回复按钮或额外 COM 激活进程；若协议启动实测不满足要求，应修订此节，不转为用户未授权的宿主桥接。

Windows API 调用集中在一个单线程执行器，初始化发送器和发送均在该线程；对应 WinRT apartment 初始化依包实际要求在阶段一验证。不得在异步事件循环里阻塞显示通知。

### 7.2 配置与投递语义

配置新增 `personal_tasks.followup_enabled=true`、`personal_tasks.native_notifications_enabled=false`、`personal_tasks.web_origin='http://127.0.0.1:8765'`。前者仍受 scheduler.enabled 总开关限制；后者显式开启后初始化包，非 Windows 开启时明确报错，不回退成浏览器通知。

- 默认 native 关闭避免未安装可选包时破坏普通后端启动；原生验收配置必须显式开启。
- 增加 `GET /api/v1/notifications/capabilities` 返回 `system_channel=windows|browser`、native_enabled、native_error；native 开启时浏览器停止申请/认领系统弹窗，只更新站内通知。
- 派发器每秒处理未投递记录，最多十条，使用现有 deliveries 表，channel=windows。公开浏览器 claim 接口仍只允许 browser；原生投递走内部服务。
- 认领先保存 attempted，再调用系统包，成功回报 accepted，失败回报 failed。accepted 仅表示 API 接受，不表示用户看到。
- 跨系统调用无法原子提交。进程在调用后、回报前崩溃会留下 attempted；不自动重发这种不确定记录，站内保留并显示“投递结果未知”。明确 failed 可以由用户点击重试，增加 retry endpoint 在原 claim 上分配新 claim_id 并保存尝试次数；旧 claim 回报不得覆盖新结果。
- 启动只主动弹出最近五分钟且未读、未作废的待发送通知；更旧通知仍可在站内阅读，标记为跳过外部弹窗，不逐条补发。这是投递恢复窗口，不改变事务责任。
- 派发前重读事务状态及 superseded_at；已结束或被反馈替代的未投递 followup 不显示。普通提醒历史语义不随本次重写。
- 后端停止不负责唤起自己；窗口关闭但后端仍运行属于本期验收范围。

### 7.3 主动消息与回复

- 新增 `GET /api/v1/assistant/followup-messages?after_id=0&limit=50`，只返回 followup 通知，包含 id、created_at、body、task_refs、read_at、superseded_at、delivery_summary、next_after_id。初始读取最近 50 条，历史用 before_id 游标互斥分页；排序为 created_at,id。
- 前端把 followup 消息与既有对话按时间显示在同一助理页面，使用独立列表项类型 `followup`，不制造 user 气泡；仅明确联系进入页面，内部检查不出现。
- submit body 增加 `reply_to_notification_id?: int`。引用条显示事务标题，可清除；同一发送只绑定一个引用。普通自由回复依现有上下文查询，歧义时澄清，不默认操作最后通知的事务。
- 点击深链接后 GET 通知详情，切助理 workspace，定位或加载该消息并设置回复引用；清理 URL 查询参数。GET/点击不修改业务状态，不触发执行。
- 通知已过时仍可查看，读取最新事务；已删除明确显示不可用，输入框不悄悄引用其他对象。
- 现有事务详情增加紧凑跟进区域：启停、约定、当前进展/阻碍、下一节点、最近错误和重试；不新建事务视图。

### 7.4 HTTP 与错误

新增 `followup_routes.py` / `followup_schemas.py`：

| 路由 | 行为 |
| --- | --- |
| GET /api/v1/personal-tasks/{id}/followup | 当前详情；事务存在但无跟进时返回 followup=null |
| PUT /api/v1/personal-tasks/{id}/followup | 保存约定与安排；版本及幂等 request_id 必填 |
| POST /api/v1/personal-tasks/{id}/followup/feedback | 结构化反馈；与助理工具调用同一业务服务 |
| POST /api/v1/personal-tasks/{id}/followup/stop | 停止跟进 |
| POST /api/v1/personal-tasks/{id}/followup/retry | 仅重试最新 failed 检查，版本重检；不重复 applied |
| GET/PUT /api/v1/assistant/contact-preferences | 查询/修改窗口，PUT 带 expected_version |
| POST /api/v1/notifications/{id}/retry-native | 仅显式 failed 可重试；attempted 未知不自动重发 |

页面写入 request_id 生成 UUID，同一提交重试复用；服务采用 `web-followup:<request_id>` 幂等键。与助理操作回执共用既有事务机制，参数 hash 不同报冲突。

## 8. 四条调用链与提交点

### 8.1 接下交代

1. 前台输入→原助理 Runtime；识别单次提醒、持续跟进或不支持的执行委托。
2. 现有 tasks.query/get 取真实对象；信息缺失用 kind=followup 的未结请求，不写虚构时间。
3. 新建事务+跟进调用扩展 create；已有事务调用 followups.set。
4. 同一 SQLite 事务提交真实事务/约定/节点/操作回执；COMMIT 后才简短告知首次检查安排。
5. 日常提点没有得到跟进授权时，只在当前对话询问；不触发后台计划。

### 8.2 主动检查

```mermaid
sequenceDiagram
    participant S as 调度器
    participant C as 检查协调器
    participant B as 跟进业务
    participant R as Runtime
    participant N as 原生投递
    S->>C: 唤醒
    C->>B: 领取到期节点并冻结快照
    B-->>C: 检查ID、版本、预分配运行ID
    C->>R: 空闲时准备并执行无工具判断
    R-->>C: 终态与JSON决定
    C->>B: 校验决定并提交
    Note over B: 重检版本/联系限制；结果、通知、下一安排同事务
    B-->>C: applied 或 stale
    S->>N: 扫描已提交通知
    N->>N: 认领、调用Windows包、记录结果
```

检查与通知必须以已提交业务结果为源，不能一边流式模型输出一边发送系统通知。

### 8.3 接住反馈

深链接→读通知→显示引用→用户提交→受信入口保存 input link→普通助理上下文读取引用与最新详情→followups.feedback 或原事务操作→同事务保存进展、事务变化、安排、回执→旧未提交检查失效→反馈实际结果。

### 8.4 同步变化

事务页面/工具→原事务业务→仓储 replace_with_effects→followup 联动（停止或重建节点）→旧待投递 followup 标作废→同一 COMMIT。已弹出的系统通知不能承诺撤回；点击时读取最新状态，不执行旧动作。

## 9. 迁移、兼容与失败边界

- v4→v5 在原初始化 BEGIN IMMEDIATE 中执行；旧版本按现有路径先升级到 v4。新增表和字段、重建 notifications 的 kind/CHECK 约束，保留 ID、旧 occurrence 外键、成员、投递、sqlite_sequence；不能在事务中用无效的 foreign_keys=OFF 掩盖外键问题。
- 同次迁移重建 assistant_requests 的 kind CHECK 以加入 followup，其他字段和索引保持；重建 notification_deliveries 的状态约束并增加 attempt_count，旧记录补 1。所有新旧 mapper 和无列名 INSERT 一并更新。
- 重建顺序：创建新通知及依赖临时表，复制数据；移除旧依赖表再移除旧通知表；重命名新表并重建索引，验证 foreign_key_check 和旧行数/ID，再设置 user_version=5。SQLite 自动提交风险：使用逐条 execute，不用 executescript。
- v5 初始化只校验结构，不自动修补损坏数据库；新建空库也走相同最终结构。新增来源和节点 JSON 必须严格读取，未知结构明确存储错误。
- Runtime 旧记录没有 origin 按 user 兼容，新增 origin 的请求/运行/checkpoint roundtrip 测试覆盖。缺失字段兼容只在旧格式读取边界，不把未知值静默默认。
- SQLite 与 Runtime 文件不是一个原子事务。预分配 Windows 文件名安全的 run ID（`followup-<check UUID>-<attempt>`）、保存输入快照、启动 reconcile、提交幂等共同覆盖中断点，禁止宣称跨库原子。
- 出现业务版本变化只拒绝过时结果，不回滚用户最新操作。技术失败记录可见，不让异常自动关闭责任。
- 新版本回退不能直接用旧程序读 v5；部署前备份数据库，回退使用备份并明确会丢失升级后新增数据，不自动降级。

## 10. 验收矩阵

| ID | 场景 | 可观察结果 |
| --- | --- | --- |
| A01 | 当前对话提及下周面试、简历未改 | 有依据地问安排/是否跟进；未授权无跟进行 |
| A02 | 随口说想学摄影 | 正常聊天，不创建后台责任 |
| A03 | 要求跟进但无任何时间依据 | 澄清，未生成虚构期限 |
| A04 | 周五截止、周四处理 | 保存计划与跟进；周四前无新理由不催促 |
| A05 | 同天事前提醒和事后询问 | 两个不同目的可联系，未受旧一天一次限制 |
| A06 | 反馈缺证明 | 进展有来源；后续围绕证明，无虚构完成 |
| A07 | 明天再问 / 截止改明天 | 前者只延后联系，后者改截止并重算 |
| A08 | 不回复 | waiting=user；无 not_done 新事实；有新截止节点仍可检查 |
| A09 | 长期反复确认未完成 | 间隔按默认拉长，责任不结束 |
| A10 | 完成/取消/仅停止/重开/删除 | 分别符合停止规则，旧通知不指向同名事务 |
| A11 | 检查中用户改期或修改窗口 | 旧决定 stale，不发送过时消息 |
| A12 | 后台与前台同时提交 | 前台排队优先；固定会话无双活；后台无写工具 |
| A13 | Runtime 完成后、业务提交前崩溃 | 启动读取结果，同检查只生成一条通知 |
| A14 | 业务提交后重复扫描 | 无重复通知、无重复下一节点 |
| A15 | JSON 非法/超时/网络失败 | 有界重试、可见错误、不伪造成功 |
| A16 | 关闭所有网页但原生后端运行 | Windows 通知出现，点击打开助理并定位原事务 |
| A17 | 点击旧通知/刷新页面/多个页签 | 引用稳定，原生系统弹窗不被浏览器重复发送 |
| A18 | 调用系统通知后回报前崩溃 | attempted 未知可见，不自动重复弹窗 |
| A19 | 夜间默认节点与明确夜间时间 | 默认移到窗口，明确时刻按用户约定执行 |
| A20 | v4 真数据迁移与旧运行恢复 | 事务/提醒/通知/回执 ID 不变，旧普通对话行为不变 |
| A21 | 同时到期两个目的，分别 contact/wait/defer | 输出逐节点完整；通知仅包含 contact 的键；defer 新 ID 保留原依据；未来节点不丢失 |
| A22 | 普通提醒在模型判断期间抢先覆盖一个目的 | 旧文本不发送；剩余目的重新判断；不能整批吞掉或重复发送；去重不受最近十条历史限制 |
| A23 | 改说明、改频率、替换指定询问、改截止、停止后重新启用 | 按 §5.3 示例逐项比较节点 ID/依据/时间；未改的保留，失效的撤销，旧已消费节点不复活 |
| A24 | 请求绑定前、绑定后但 Run 未创建、Run 完成后各崩溃一次 | Busy 不耗次数；恢复完整请求逐字段相同；已有结果直接应用；每次检查最多一条通知 |
| A25 | 非法节点、版本冲突、同幂等键重放和中途写入异常 | 错误码明确；任务/进展/节点/回执全部回滚或全部提交；重放返回原 ID |
| A26 | 漏报节点、重复节点、伪造依据、对 user_time 输出 wait | 整个决定拒绝，通知零新增；错误可见并受最多三次技术尝试限制 |

确定性测试验证规则和状态；真实模型测试验证理解、目的选择和引用准确性。模拟模型测试通过不能替代 A01–A09 的真实助理验收；Windows Fake 通过不能替代 A16。

## 11. 参考依据与未验证范围

- [Windows-Toasts 项目](https://pypi.org/project/Windows-Toasts/)：Windows 10/11 与 Python 支持范围、现成通知封装。
- [包的自定义应用标识说明](https://windows-toasts.readthedocs.io/en/latest/custom_aumid.html)：用户级 AUMID 注册方式。
- [通知发送器源码](https://github.com/DatGuy1/Windows-Toasts/blob/main/src/windows_toasts/toasters.py)：launch_action 协议激活路径，阶段一必须在选定版本验证。
- Due、Super Productivity 等调研只用于业务模式参考，不视为 dotClaw 已验证实现。

Windows-Toasts 1.4.0 已在项目解释器安装并使用独立验证 AUMID 发送开发通知，用户确认实际看到并点击打开助理页；验证标识已清理。SYSTEM 触发、独立 SQLite 迁移及核心业务已有动态证据，实际覆盖及限制见验证记录，不扩大为生产数据和所有渠道均已验收。
