# PA6：统一助理入口与历史工作召回 — 实现规格

状态：2026-12-10 schema3/prompt v8追加修复已实现并通过当前约定的收尾验收。M06/M08/M10各2个真实模型样本独立审核通过，M11输入补证与其余可复用证据已闭合；不宣称新版重跑24例或默认terra线路恢复。实际证据见 [verification.md](verification.md)。

原版设计代码核对基线：`feat/assistant2`，`30b41d3a9c4ee890524dc85c85628dc540a78b77`。`pa6` 是开发点编号，不表示产品路线图的第六大阶段；本开发点尚未绑定新的 issue。

本目录的 [discussion.md](discussion.md) 是本开发点的需求和决定来源；本文规定目标行为、模型及契约，[plan.md](plan.md) 规定改动顺序与验收。后续修改关键契约必须同步两份正式文档，不能由实现者自行换一种历史组织或执行方式。

## 0. 12-10 追加修复契约（schema3 / prompt v8，已实现并验收）

本节替代下文与之冲突的旧来源语义；旧v1/v2冻结批次仍按其原契约恢复，不改写旧请求或旧概要。

- 新批次FrozenBatchInput默认schema3（接受1/2/3），输出JSON形状不变，schema>=2均由系统从冻结输入补版本。只有schema3追加confirmed来源规则：每项所有source_ids必须是数据库中真实role=user的片段，含assistant混合引用同样拒绝；页外旧概要/草稿引用也查询原片段角色。违反时既有整批校验失败，不静默删除输出、不改成建议、不半提交。规则只能保证来源角色，不能程序证明语义忠实，仍需真实语义验收。
- 新批次构建topics.summary/prior_draft时使用副本，过滤含非user引用的confirmed条目，保留其他分类和related_work，实际预算按该输入计。原数据库概要/版本不变；只有成功提交新批次才生成新概要。业务完成/数字/状态不通过助理转述升级confirmed，应沿related_work调用原业务工具核查；本期不新增工具回执引用实体。
- 新模型请求的历史topic/readonly资料先呈现，sources置于输入JSON末尾，让本批新增资料与旧概要清晰分开。预算与实际请求共用呈现函数/路径；已有frozen_request_json原样恢复，不能重排旧请求。
- history_read(topic)在cursor为空的首屏增加raw_hints数组，最多2项，按已关联user来源的turn去重、seq倒序。每项为`{read_target:{kind:"turn",id},first,first_ref,last,last_ref,last_read_cursor}`；first/last各最多80个Unicode字符，均来自该轮user原文真实首尾；原文总长<=80时不重复尾摘，last/last_ref/last_read_cursor为null。ref为真实turn/raw_revision/role=user/偏移，不编造fragment_id，尾部cursor沿现有RawCursor协议可直接读取。该信息是关联用户轮次导航，不声称整轮所有内容属于该话题；无user关联或其他target/续页返回空数组。
- 读取总预算不变，完整必需概要/头部及既有dirty说明优先，再放可选导航、原分页records、work_refs。raw_hints总计<=768 token，且为records/游标预留512 token；不足时缩短/省略可选摘句或较旧导航，不增加min_tokens、不截概要、不造成续页无进展。SQL用substr/length读取首尾，避免为导航加载两轮完整长消息。旧topic/raw cursor字段、顺序、版本校验不变；只有首屏原文容量可能因导航减少。前端已有页面来源接口和展示不变。

## 1. 目标、范围与现状

唯一目标：用户始终在一个助理入口自然交谈，能够找回历史事项、带入正确资料并调用已有能力继续处理，同时可以按时间段查看历史原文。

包含：入口与固定会话解绑；交谈段与原文持久化；跨段话题及概要；按需检索；后台整理；工作引用；历史浏览；既有业务和运行控制接入；必要状态及用量记录。

不包含：#73 的零散记忆/偏好提取、记忆驱动复盘；话题树、自动全库合并/拆题；新的规划 Agent；新的后台执行系统；前台多请求并行或中途插话；通用观察平台；旧实验聊天迁移；普通工作台会话架构重写。

### 1.1 已核对事实与改动落点

| 当前代码事实 | 本期处理 |
|---|---|
| `assistant/entry_service.py` 创建/检查固定会话；`frontend/src/AssistantWorkspace.tsx` 使用会话 hook | 改为助理自身的入口、交谈段和运行观察，不构造假会话 |
| `runtime/application/request_factory.py` 支持从输入快照创建无会话投影的请求；运行仓库允许 `projection_session_id=None` | 直接复用，不另建运行引擎 |
| `context/provider.py` 的助理资料读取要求实际会话投影 | 改读本次助理输入的冻结资料，不把话题表接入通用引擎 |
| `assistant_tools.py`、`assistant/service.py` 写死助理身份与会话；来源查询按会话定位运行 | 移除硬编码门槛，权限走已有 Agent 工具集合；来源按真实运行和输入核对 |
| `agent_policy_resolver.py` 筛选工具；`engine.py` 拒绝模型返回未绑定工具 | 保持这两层一致，不仅靠提示词约束权限 |
| `personal_tasks/sqlite_repository.py` 统一管理个人助理 SQLite，当前 schema v7 | 增加 v8 建表与 v9 尝试时间迁移；共享业务实体继续保留 |
| 记忆库的 FTS5 是文件分块索引，内容提交与重建分开 | 不作为本功能存储。仅复用 tokenizer、嵌入客户端和已有检索计算方式 |
| `run_watch_service.py` 已支持按运行 ID 观察；审批/恢复已有通用路由，取消/放弃部分仍按会话 | 接通助理运行的控制与结算；普通工作台行为保持 |
| `background` 的来源允许没有 session；既有跟进已能独立运行 | 继续使用这些业务模块，不伪造后台任务来执行历史整理 |

路径除 `frontend/`、`tests/` 外，默认相对于 `src/dotclaw/`。本文所有“新增”“改为”均是设计决定，不是对已存在行为的宣称。

## 2. 业务对象、归属与不变量

| 概念 | 职责与边界 |
|---|---|
| 助理所有者 `assistant_id` | 本单用户应用固定为 `personal`，由宿主提供；用于资料归属，不是工具权限，也不是会话 ID |
| Agent 身份 `agent_id` | 决定工具与模型运行配置。当前前台仍使用既有 `personal-assistant` 身份；不创建额外分类 Agent |
| 交谈段 `episode_id` | 按空闲时间形成的原文分组；一段可有多个话题，不能充当授权、运行租约或上下文容量保证 |
| 交互轮次 `turn_id` | 一条用户输入、该次运行、最终回答及实际状态；原文长期保存的最小业务单位 |
| 原文片段 `fragment_id` | 从终态轮次原文确定性切出的可重建检索/整理单位；保留角色与字符偏移，不能另存一份可修改正文 |
| 话题 `topic_id` | 持续事项的语义聚合；跨段、可关联同轮的不同片段；不负责执行 |
| 概要版本 | 有来源的派生资料，不能替代原文和任务真实状态 |
| 整理批次 `batch_id` | 冻结输入、模型尝试与一次数据库提交的恢复控制记录；不展示为用户委托的后台工作 |
| 实际工作 | 既有事务、提醒、后台任务、执行和产物；只存引用，不复制其控制状态 |

必须成立：

1. 原文归属一个交谈段；话题关联不会搬动、改写或删除原文。时间分段与语义归类相互独立。
2. 主页面只有当前段。旧段在历史区域保留标题、时间和原文；无新输入时不定时创建空段或强制清屏。
3. 前台运行 scope 固定为 `(assistant, personal, foreground)`；整理为 `(assistant, personal, history-organizer)`。换段/换话题不改变前台互斥范围。既有跟进和后台任务 scope 不变。
4. 新助理运行均 `projection_session_id=None`，交谈段 ID 不塞入该字段。源输入角色为 USER；整理输入角色为 SYSTEM。
5. 运行准备、执行、审批、取消、恢复由既有 Runtime（运行引擎）负责；业务历史只是投影和组织资料。
6. 普通对话不强制先检索、分类或调用定位工具。近期原文连续保留；无持续内容的插话允许未归类。
7. 后台整理和晚到的业务结果不修改前台焦点；网页查看历史也不自动改变模型上下文。
8. 接续动作由模型结合资料选择现有工具。系统不新增“问进展/改安排/继续工作”的自然语言路由状态机。

## 3. 模块职责和公开契约

### 3.1 依赖与文件

```mermaid
flowchart LR
  UI[助理页面与历史页面] --> API[assistant_routes]
  API --> Entry[entry_service]
  Entry --> Context[history/context]
  Entry --> Runtime[现有运行协调器]
  Runtime --> Tools[既有业务工具与历史工具]
  Tools --> Query[history/service]
  Query --> Repo[history/repository]
  Context --> Repo
  Entry --> Repo
  Tick[宿主整理唤醒] --> Organizer[history/organizer]
  Organizer --> Runtime
  Organizer --> Repo
  Repo --> DB[(既有个人助理 SQLite)]
  Query --> Embed[既有 LLM 嵌入接口]
  Organizer --> Embed
```

新增 `assistant/history/`：`models.py`、`repository.py`、`service.py`、`context.py`、`organizer.py`、`prompts.py`、`work_refs.py`、`views.py`、`release.py`；新增 `tools/assistant_history_tools.py`。不另设通用记忆管理器、任务平台、插件层或 topic Agent。

| 对象 | 职责、状态与禁止事项 |
|---|---|
| `AssistantEntryService`（助理输入与运行接入服务，改造现有类） | 接受输入、时间分段、冻结请求、准备运行、同步结果；持有短时提交锁；不解释自然语言、不生成概要 |
| `SqliteAssistantHistoryRepository`（历史 SQLite 仓储，新增） | §4 表的唯一写入实现，提供事务方法；支持调用方传入同一连接，不在数据库事务内调用模型 |
| `AssistantHistoryService`（历史查询和纠正服务，新增） | 搜索、展开、焦点、更正和工作引用读取；不管理实际工作生命周期 |
| `AssistantHistoryContext`（本轮历史上下文组装器，新增） | 冻结近期原文、话题资料和来源清单；只读，受预算约束；不决定永久归属 |
| `AssistantHistoryOrganizer`（后台历史整理协调器，新增） | 选择有界输入、驱动无工具运行、解释严格结果、请求原子提交、恢复；并发上限 1 |
| 现有 `AssistantContextReader`（助理业务资料读取器） | 保留时间、待确认事项、通知和跟进资料读取，改用助理归属和实际输入引用；不重复加载历史全文 |
| `work_refs.py` | 从成功业务回执和已保存后台来源读取精确工作引用；不从回答正文猜任务 ID |
| 宿主组合根 | 注入仓储、协调器、时钟、tokenizer、LLM 嵌入依赖；管理启动/关闭顺序；配置身份工具列表 |

### 3.2 方法契约

下表的输入/输出对象字段在 §4、§7、§9 定义；本期新增业务 ID 都是非空字符串，既有notification_id沿用正整数。异步接口，异常不得宽泛捕获后返回空结果。

| 方法 | 输入 → 输出 | 状态、失败语义 |
|---|---|---|
| `entry.accept(content, client_request_id, reply_to_notification_id=None, continue_ref=None)` | 用户输入 → `{episode_id,turn_id,user_message_id,run_id,duplicate,phase}` | 完成接受事务和prepare后返回，不等待模型；同client ID去重；不同输入复用同ID为409；忙时不新增轮次 |
| `entry.drive(run_id, output_port)` | 已接受运行 → 既有运行结果 | 仅首次启动驱动，复用协调器按run_id去重；结束/等待时reconcile；重复订阅不能再次执行 |
| `entry.reconcile(run_id)` | 运行 ID → 当前轮次或不存在 | 只投影已有事实；可重复；不能启动一次新的业务执行 |
| `entry.recover()` | 无 → 恢复统计 | 按 §5.3；不自动重跑已开始的业务运行 |
| `history.search(query, filters, limit=8)` | §7 查询 → 有界候选集合 | 不提供搜索翻页；可以没有命中；索引不可用须返回明确状态 |
| `history.read(target, cursor=None, max_tokens=2048)` | 话题/轮次/交谈段引用 → 有界资料页 | 只读；404 不存在；失效 cursor 为 409；全文超限用后续游标，不静默截掉证据 |
| `history.focus(topic_id, execution_context)` | ID 或 null → 变更回执及当前有效概要 | 按当前前台轮次更新焦点；不改归属；重放只返回同一变更回执，资料读取不返回过期正文 |
| `history.correct(command, execution_context)` | §8 更正 → 更正编号、话题修订号 | 校验来源、版本后一次提交；冲突 409；不允许模型直接写概要 |
| `organizer.tick(now)` | 时钟 → 本次调度统计 | 短锁择批；驱动不占用提醒锁；无积压不调用模型 |
| `organizer.recover()` / `retry(batch_id)` | 持久批次 → 恢复/重试结果 | 按 §8.4；相同尝试不并行，失败不能无限自动循环 |
| 仓储 `accept_turn` / `mark_prepared` / `project_result` | 精确轮次/冻结请求/运行事实 | 各自短事务；稳定 run_id 去重，跨文件一致性由 entry 恢复 |
| 仓储 `claim_batch` / `commit_batch` / `apply_correction` | 冻结来源及版本/严格输出 | compare-and-set（比较版本后提交）；事务失败全部回滚 |

未实现依赖先用现有运行协调器 Fake（受控替身）、固定时钟和受控模型/嵌入响应测试。只有生产中存在隔离需要的运行/模型契约沿用现有 Port（接口边界），不为单一 SQLite 实现再建一套抽象仓储体系。

## 4. 持久化和精确数据模型

### 4.1 通用约定

数据库沿用配置 `personal_tasks.database_path` 指向的 `personal-assistant.sqlite3`，由既有迁移入口依次经过 v8 升到 v9。时间存 UTC RFC3339，显示转业务时区；排序用数据库序号，不能靠时间戳唯一性。ID 用 UUID；派生片段与新话题 ID 按下述规则确定性生成。所有写事务使用既有连接方式，连接打开外键检查。

JSON 使用严格模型（拒绝额外字段），不能存未校验的任意字典。下表中 `?` 可空；未注明可空的字段必填。`version` 初始 1、每次相关修改加 1；非空文本不含纯空白。表名前缀均为 `assistant_`。

### 4.2 表及所有权

| 表 | 字段与约束 | 定位 |
|---|---|---|
| `history_state` | `assistant_id PK`, `current_episode_id?`, `focus_topic_id?`, `focus_turn_seq?`, `focus_version`, `model_id`, `revision` | 当前入口指针；不是历史事实或执行状态机 |
| `episodes` | `id PK`, `assistant_id`, `title`（1–80 字符）, `title_kind=fallback/generated`, `started_at`, `last_finished_at?`, `closed_at?`, `revision`, `title_batch_id?` | 交谈段；只在下一条接受输入时关闭旧段/开新段 |
| `turns` | `seq INTEGER PK`, `id UNIQUE`, `assistant_id`, `episode_id FK`, `client_request_id`, `request_hash`, `user_message_id UNIQUE`, `run_id UNIQUE`, `user_text`, `assistant_text?`, `accepted_at`, `finished_at?`, `phase=preparing/active/ended`, `outcome?=completed/failed/cancelled/abandoned`, `error_code?`, `error_message?`, `raw_revision`, `tokenizer_encoding`, `fragment_state=pending/ready/failed`, `fragment_error?`, `frozen_request_json?`, `context_manifest_json`, `continue_ref_json?` | SQLite 原文权威来源；运行状态字段是可修复投影 |
| `history_fragments` | `id PK`, `turn_id FK`, `raw_revision`, `role=user/assistant`, `start_char`, `end_char`, `tokens`, `order_in_turn`, `process_state=pending/claimed/processed/deferred/failed`, `deferred_topic_ids_json`, `batch_id?` | 可重建的切片与整理进度；deferred等待指定dirty话题重建，无独立正文 |
| `topics` | `id PK`, `assistant_id`, `title`（1–80）, `scope_text`（1–300）, `revision`, `summary_version?`, `summary_state=missing/ready/dirty`, `created_at`, `updated_at` | 话题容器和关联修订；焦点变化不更新此 revision |
| `topic_sources` | `(topic_id,fragment_id) PK/FK`, `added_batch_id?`, `added_correction_id?`, `revision` | 当前有效关联，可多对多；改变须增加 topic revision |
| `topic_summaries` | `(topic_id,version) PK`, `topic_revision`, `content_json`, `source_fragment_ids_json`, `batch_id`, `created_at` | 不可变概要版本；只由整理成功提交写入 |
| `turn_work_refs` | `(turn_id,kind,entity_id,call_id) PK`, `run_id`, `relation=created/updated/read`, `source_receipt_ref` | 已验证工作引用，不保存任务状态副本 |
| `history_batches` | `id PK`, `assistant_id`, `kind=incremental/rebuild`, `state=prepared/running/committed/failed/obsolete`, `attempt`（从 1 起）, `run_id UNIQUE`, `attempts_json`, `attempt_started_at?`, `frozen_input_json`, `frozen_request_json`, `result_json?`, `failure_stage?=prepare/model/validation/commit`, `error_code?`, `error_message?`, `created_at`, `finished_at?` | 本批当前尝试及恢复事实；attempts每项固定为`{attempt,run_id,state,failure_stage,error_code,error_message,started_at,finished_at}`，失败字段/结束时间可空；旧尝试不能覆盖 |
| `history_corrections` | `id PK`, `operation_key UNIQUE`, `turn_id FK`, `topic_id FK`, `expected_revision`, `source_quote`, `note`（≤2000）, `add_fragment_ids_json`, `remove_fragment_ids_json`, `new_revision`, `created_at` | 明确用户更正的原始证据；不把更正扩展为偏好记忆 |
| `history_operations` | `operation_key PK`, `assistant_id`, `run_id`, `call_id`, `operation=focus/correct`, `arguments_hash`, `receipt_json`, `created_at` | 历史工具自己的幂等回执；不写入现有只接受事务/提醒等结果类型的assistant_operations |
| `topic_rebuilds` | `topic_id PK`, `target_revision`, `source_ids_json`, `cursor`, `pending_turn_id?`, `draft_summary_json?`, `applied_batch_ids_json`, `state=pending/running/failed`, `last_error?` | 对已纠正话题做有界重建；pending_turn_id非空时不能驱动；中间稿不对前台发布 |
| `topic_embeddings` | `topic_id PK`, `summary_version`, `model_key`, `dimensions`, `vector_blob?`, `state=pending/ready/failed/disabled`, `error?`, `updated_at` | 可重建派生索引；只接受当前概要版本 |

`turns` 的 UNIQUE 为 `(assistant_id,client_request_id)`；部分唯一索引约束每个助理最多一个 `phase!='ended'` 的轮次，以及最多一个state为prepared/running的整理批次。其余索引：episodes 按 owner/start/id，turns 按 episode/seq，fragments 按 state/turn/order，topics 按 owner/updated/id，topic_sources 反向 fragment/topic，work_refs 按 kind/entity/turn，batches 按 state/created。跨所有者的 ID 在服务边界拒绝。

状态约束：turn preparing/active时outcome和finished_at为空，ended时两者非空；preparing保留冻结请求，prepare确认后转active并清除该副本。batch正常为prepared→running→committed/failed/obsolete，prepared也可因准备失败转failed；failed的恢复严格按§8.4区分补prepare、补提交与新模型尝试，不能统一增加attempt。committed不可再次运行。片段pending→claimed→processed/deferred；批失败转failed，obsolete释放回pending；deferred仅在等待的话题全部ready后回pending。只读展开和人工关联不会偷偷推进整理进度。episode标题初始为“业务本地日期 + 首条输入去换行摘句”截至80字符；标题更新、接受新轮次及完成轮次均增加episode revision。

topic revision只在标题/范围、来源关联或用户更正改变时增加；概要本身使用独立summary version。增量提交先得到修改后的topic revision，再写引用该revision的概要；重建最后发布不再增加topic revision。当前指针、dirty/ready转换及embedding状态不单独增加topic revision。batch.attempts_json只保存已结束的旧尝试，retry时追加上一尝试后重置当前尝试字段；不能用重试覆盖旧运行证据。当前attempt_started_at在实际驱动启动时写一次，准备阶段为null；归档旧尝试时直接复制到started_at，不用created_at估算。

history_operations的receipt_json为严格联合：成功focus保存`{kind:"focus",topic_id,focus_turn_seq,focus_version}`；成功correct保存`{kind:"correct",correction_id,topic_id,new_revision}`；业务拒绝保存`{kind:"error",code,message}`。同operation_key不同参数拒绝；相同参数只返回原变更回执，不重新修改焦点或关联。focus附带的概要另读当前有效版本（dirty时不返回正文），不得把旧回执内的资料快照重新当作最新概要。现有AssistantOperationResult（业务工具结果）的operation枚举不增加历史整理操作，结果侧栏仍只消费原业务类型。

终态原文不得修改；本期不提供编辑/删除聊天接口。接受时 `raw_revision=1`；终态投影一次变成 2，标记片段待生成。同一运行再次结算不能再递增。失败轮次保留用户原文和错误状态；没有最终回答时 `assistant_text=null`，错误提示不能伪装为助理回答。流式未完成片段沿用运行记录，不承诺把断流半句话当作完整回答存入业务原文。

### 4.3 原文切片、引用和工作模型

终态原文先落库，随后对用户和最终回答分别用本次模型冻结的 tokenizer 切成最多 1024 token 的连续片段；不跨角色，保持全部字符，无重叠。边界优先段落，其次按字符缩小直到满足预算。偏移采用 Python Unicode 字符索引 `[start,end)`，前端不自行按 UTF-16 重新计算。`fragment_id=uuid5(turn_id, raw_revision/role/start/end)`。切片、FTS和fragment_state=ready同事务提交，计算在事务外；tokenizer/索引失败记failed，原文仍可读和关键词查询，后续重试不改原文版本。启动与tick补处理pending切片；失败通过历史重试动作显式重试。更换 tokenizer 不原地重写已引用片段。

原文引用 `SourceRef`（历史原文引用，与 background 中同名对象不共用类；实现名采用 `HistorySourceRef`）：`{turn_id,raw_revision,role,start_char,end_char}`，可带 `fragment_id`；引用必须落在实际原文范围内。普通消息不展示这些元数据，只有检索结果、整理输入、来源跳转使用它们。

工作引用 `HistoryWorkRef`（历史工作引用）：`{kind,entity_id}`，kind 固定为 `personal_task/reminder/background_job/background_execution/artifact`。系统读取已有回执/后台来源建立 `turn_work_refs`；概要中的工作引用必须来自冻结输入中的引用清单。创建后的最新状态与产物继续由原模块读取。后台后来产生的执行/产物通过 job 关联查询，不往旧原文里追加“用户说过”的内容。

工作引用提取规则固定在work_refs.py，不用模型猜ID：个人事务工具读取assistant_operations中的已成功操作，task_refs→personal_task、reminder_refs→reminder，查询data中的task/task_page/result_set也逐项提取；partial只收成功子项，批量汇总与子回执按实际call_id/实体去重。created/updated只标该操作明确创建/修改的目标，附带返回的其他对象标read，不能把reminders.create同时返回的原事务标为新建。后台工具按工具名解析既有严格返回对象中的job/execution/artifact ID，并保留已持久化job.source作为创建证据；不得用正文正则扫ID。source_receipt_ref保存严格联合`{kind:"assistant_operation",operation_key}`或`{kind:"runtime_tool",run_id,call_id}`或`{kind:"background_source",job_id}`。失败运行已经成功执行的子操作仍提取，不能只看最终运行成功与否。

概要 `TopicSummary`（有来源的话题概要）：

```json
{
  "goal": {"text":"准备季度报告","source_ids":["fragment-id"]},
  "confirmed": [{"text":"用户确定先覆盖国内业务","source_ids":["fragment-id"]}],
  "proposals": [],
  "open_questions": [],
  "related_work": [{"kind":"background_job","entity_id":"job-id"}]
}
```

goal 可为 null；其余文本项均为 `{text,source_ids}`。单项 text ≤400 字符、source_ids为1–8个不同引用，全部文本项合计 ≤20，related_work ≤20，整个序列化概要（含引用）按 tokenizer ≤1600 token。confirmed 不能仅以助理提议作为用户确认的证据；无法确认放 proposals/open_questions。来源支持校验只能保证引用真实，语义正确性仍由验收约束。`source_fragment_ids_json` 保存该版本聚合覆盖的全部来源，与每条结论引用区分；完整覆盖集合只在存储/恢复中使用，不能整包发送给模型或主页面。

### 4.4 原文、索引、运行记录的唯一职责

普通原文查询只读 turns；运行文件保存执行证据与恢复快照，不作为第二个可编辑聊天库。`frozen_request_json` 是接入恢复控制记录，prepare 成功确认后从 turns 清除；引擎自己的冻结请求照常保留。

新增两张 FTS5 检索表：`assistant_fragment_fts(fragment_id UNINDEXED,text,tokenize='trigram')` 和 `assistant_topic_fts(topic_id UNINDEXED,title,scope_text,summary_text,tokenize='trigram')`。它们保存派生搜索文本；更新/删除与对应业务记录在同一事务完成，不调用现有记忆库的全库 rebuild。短于 3 字符的查询使用转义后的 LIKE，参数绑定；中文不依赖空格分词。

概要为 dirty 时立即删除其全文概要索引并使向量过期，标题/范围仍可用于候选定位；不向模型提供旧概要正文。历史版本仍可供审计。嵌入在提交后生成，写入前比较当前版本和 model_key；旧结果丢弃，不倒退版本。嵌入错误如实记为 failed，关键词和原文检索仍可用。

## 5. 前台完整业务链路

### 5.1 接受输入与时间分段

```mermaid
sequenceDiagram
  participant U as 页面
  participant E as 助理入口
  participant D as SQLite
  participant R as 运行协调器
  U->>E: 输入+client_request_id+可选引用
  E->>D: 查去重/忙状态，组装有界历史
  E->>D: 原子保存交谈段、输入、冻结请求
  E->>R: prepare_run(固定run_id)
  R-->>E: 已持久化准备结果
  E->>D: 标记prepared，清除接入冻结副本
  E-->>U: accepted(episode_id,turn_id,run_id)
  E->>R: 驱动运行并输出流
  R-->>E: 已保存的结果/等待状态
  E->>D: 幂等投影最终原文、工作引用、片段
  E-->>U: 当前状态
```

1. 请求先校验格式并计算哈希，再在提交锁内查client_request_id；哈希覆盖正文与引用ID，不含生成时间。相同ID相同请求直接接回已接受轮次，不因原通知后来被删除而重新拒绝；若仍preparing，按§5.3用原请求补prepare，不新建或重复执行已开始运行。不同内容同ID返回409。仅首次接受才检查继续引用、通知对象是否仍可访问。
2. 进入每助理短提交锁；先结算已有前台运行。存在未终结/待审批/可恢复运行则 409，前端禁用发送；还须沿用Runtime的committing/cancelling与资源收尾占用判断，不能只看SQL轮次是否ended。两客户端并发由服务端锁和 SQLite 部分唯一索引共同保证，不仅靠按钮。
3. 上一轮实际结束后前台空闲满 30 分钟，停留、重开或切回助理页面均显示空白入口，保留草稿与历史。页面到点重新查询状态，运行中或挂起等待时保留本段。只有接受新输入时才关闭旧段并开新段，第一条输入也创建新段。后台、通知和刷新不续期。
4. 组装输入，冻结确定的 model_id、run_id、input_message_id、lease_id；初始 run_id/turn_id 在任何外部调用前生成。通知引用先按通知ID读出实际内容，显式传给业务资料读取器；不能在落库前用尚不存在的input_link查询它。短事务保存新段（若有）、turn、通知关联和冻结请求，并复核通知仍有效；失败不得留下空段。数据库事务内不读文件或请求模型。预算发现当前输入本身超限时仍保存输入并准备运行，由Runtime预算拒绝形成真实失败状态，不能悄悄裁剪或丢弃用户输入。
5. 调用既有 prepare。准备成功才发送 accepted 并启动实际驱动。客户端断开不表示撤销已接受请求；按既有 Runtime 驱动/取消契约处理。
6. 主页面在 accepted 返回的新 episode_id 上切换，旧段移到历史列表；发送前临时输入由 client_request_id 对齐真实轮次，不能产生两条用户输入。

### 5.2 上下文装配、焦点与按需调用

默认输入：当前用户输入 + 当前交谈段预算内的最近完整轮次 + 当前有效话题资料 + 原有有界业务资料。普通历史消息保持角色和正文，不逐条注入数据库字段。

历史预算上限 8192 token；话题资料上限 2048 token；最近话题线索最多 3 条、总计 256 token。预装配按已知系统规则、工具定义、当前输入和冻结业务资料精确计数，从最新完整轮次向前加入，遇到整轮放不下就停止；不能跳过中间轮次却伪装连续近期交谈。Runtime装载全部实际槽位后仍执行原有精确预算检查，必要时沿用运行内压缩，静态历史预算不代表全请求天然有界。不能剪掉当前输入或把一半旧轮次伪装成完整记录。当前输入自身超限则明确失败，原输入仍保存，不调用业务模型。缺 tokenizer 按现有预算错误处理，不用字符数冒充 token。

焦点选择按以下顺序执行，不以“有focus_topic_id”就无限沿用旧话题：

1. 显式continue_ref最高优先。话题引用接受时记录topic_id及本轮seq；轮次/段引用只带有界摘录和读取入口，不自动选择其中某个话题。
2. 用focus_turn_seq查其所属episode。只有在本次episode中设置的非空焦点可默认带完整有效概要；dirty只带标题和更正说明。上一段留下的焦点始终只是线索，不会在新段第二轮突然自动变成完整概要。
3. 本段没有非空显式焦点时，仅可用“本段最近终态轮次”的唯一话题作参考。focus=null但focus_turn_seq非空表示明确清空：只有seq严格晚于该次清空的轮次才可参与此推导，不能马上恢复刚清空的话题。多话题只给标题候选。
4. 仍未定位时给最多3条最近话题线索；没有话题也允许正常交谈。检索/只读历史页面/后台整理不能写焦点；只通过focus工具或显式continue_ref更新。

历史预算省略原文时，在历史资料区域增加≤256 token的“未载入近期原文”提示，包含最近被省略轮次的read_target、定位游标和前后各≤80字符摘句。它是资料入口，不能伪装成完整消息，也不是逐条元数据注入；用户说“刚才第二个”而最近长轮未进入预算时，模型仍知道去读哪里。提示在历史8192预算内预留；不存在省略时不生成。

冻结资料通过现有上下文组件交给 Runtime：在 `InputSnapshot`（冻结输入快照）增加可选 `assistant_context_text` 字段，包含组装好的业务资料和话题资料；provider 优先使用它，不再查询 projection_session_id。字段缺省 None 兼容普通工作台和历史运行，None时序列化省略该新键，解码明确接受旧/新两种键集合，避免改变旧冻结请求哈希。引擎 `_request_with_compressed_history` 以及其他快照复制处必须用保留其余字段的替换，不能重建时丢此值。来源清单保存在 turn 的 `context_manifest_json` 和已有上下文快照，包含 episode、turn/revision、topic/version、继续引用及预算裁剪计数，不把整个清单呈现为聊天正文。

历史工具返回内容进入已有工具消息通道和运行内预算/压缩流程；不重建另一套压缩引擎。原有 memory/knowledge 槽位保持现有配置语义，本期不新增记忆写入、强制召回或插件接口；话题资料不冒充 memory。

冻结业务/话题资料注明“接受本轮时的快照”；本轮后续工具返回的更正、状态和版本优先于初始快照。不能在工具已经报告dirty后仍把初始概要称为最新资料。context_manifest记录初始选材，后续召回来源沿用运行工具记录与上下文版本，不重复改写初始清单。

### 5.3 投影、失败与恢复

准备持久化补充：运行事实增加可空prepared_request_hash，创建时保存完整冻结请求规范编码的哈希，None保持旧编码。Created状态再次prepare必须校验同一请求并补齐messages/checkpoint，不能只因运行摘要存在就宣布准备成功；已开始运行不能重做准备。旧Created无指纹时仅可凭完整checkpoint校验，二者皆缺明确报错。此字段覆盖scope、lease、model、profile、binding及完整输入，不由调用者自行提供。


| 持久状态 | 处理方式 |
|---|---|
| SQLite 接受事务前失败 | 无新轮次/空段，返回明确错误 |
| turn preparing，运行尚不存在，存在冻结请求 | 恢复时用同一个请求和 run_id prepare；首次执行可继续，不生成新输入 |
| 运行 Created、未开始 | mark_prepared 后按既有 schedule_prepared 启动；同 ID 去重 |
| 运行非终态且仍有驱动 | 只观察，不启动第二驱动 |
| 重启遗留已开始运行，暂无驱动 | 沿用既有 recoverable/审批/委派恢复规则，由现有控制继续或放弃；不能为补历史自动重新执行 |
| 成功提交意图未完成 | 调用现有 recover_success_commit 完成落盘，不再调用模型 |
| 运行已终态而 SQLite 未投影 | 读取已持久化最终消息、结果及回执补投影；同 run_id 幂等 |
| SQL 投影失败 | 原运行结果保留，显示同步错误并允许读取重试；不声称回答未执行，不重跑副作用 |

投影同时更新 turns、结束时间、work_refs 及fragment_state=pending；片段/FTS按§4.3独立补齐，不能因索引失败丢失最终回答。来源工作引用读取发生在写事务之前，提交时按 run_id 去重。观察事件仅作唤醒；启动扫描未结算轮次，入口/结果 GET 也先 reconcile，事件丢失不能永久漏结果。finished_at取AgentRun（持久运行事实）的ended_at；不得取重启/SQL同步时间。正常用户新输入的accepted_at另存，不混为运行起止时间。

## 6. 工具权限、业务继续处理与模型职责

工具清单由 Agent 配置筛选、运行策略冻结，实际调用必须在该集合内。移除 `assistant_tools.py`、业务服务中的固定 agent_id/session_id 门槛；保留完整可信运行上下文、真实用户来源、参数、对象版本与稳定操作键检查。助理业务服务由宿主绑定 assistant_id；不能把任意 session.owner_id 当助理所有者，也不让模型传 assistant_id 扩权。

宿主现有精确工具集合检查更新为“原业务工具名 ∪ 四个历史工具名 ∪ 原后台委托工具名”；原`ASSISTANT_TOOL_OPERATIONS`仍只描述既有业务操作，历史工具在独立注册集合中声明，不能为通过检查把历史操作塞入原业务分派函数。

来源检查改为 `run_repository.find_run(run_id)` 定位，验证运行身份与受信 context 一致、input_message_id 正确、引用确为保存的用户输入；不再构造固定聊天 scope 或要求会话投影。被显式授予业务工具的其他 Agent 可以调用，不新增工具内部身份白名单。history focus/correct 所要求的前台轮次是操作对象约束，不是硬编码 Agent 名称。

前台模型负责：理解指代、选择候选、判断缺失细节、选择已有业务工具、歧义时澄清。系统负责：准确返回引用及版本，真实执行和回执，重放不重复写，结果可查询。

查询进展读取原模块最新状态；修改已有安排携带该模块版本；基于产物继续用已有后台工具创建后续工作并引用原产物。这里只约束证据和接口，不增加三种意图枚举或新的流程执行器。

## 7. 召回接口和算法

### 7.1 四个模型工具

| 工具名 | 严格参数 | 输出与副作用 |
|---|---|---|
| `builtin.assistant.history_search` | `query`（0–500字符）, `kind=all/topic/raw` 默认 all，`after?`,`before?`（UTC），`work_ref?`, `limit` 1–10 默认8 | 有界候选集合，非分页；query为空时必须有时间或work_ref过滤；不改焦点 |
| `builtin.assistant.history_read` | `target={kind:topic/turn/episode,id}`, `cursor?`, `max_tokens` 256–4096 默认2048 | 话题概要或原文页、来源、工作引用、覆盖与下一页信息；只读 |
| `builtin.assistant.history_focus` | `topic_id:string|null` | 返回该话题必要概要并更新焦点；无分类、建题或原文搬动 |
| `builtin.assistant.history_correct` | `topic_id`, `expected_revision`, `source_quote`, `note`, `add_fragment_ids=[]`, `remove_fragment_ids=[]` | §8 更正回执；不接受模型传入替换概要 |

focus/correct 复用Runtime提供的operation_key，但写入新增history_operations，与变更同事务提交；不能复用业务服务中仅接受AssistantOperationResult的_execute_once。read/search 是只读工具。用户正文无需输出 JSON，助手按普通工具循环调用；没有任何一个工具要求每轮调用。

工具恢复声明明确为：search/read使用`SAFE_RETRY`与`side_effect=NONE`；focus/correct使用`KEYED_IDEMPOTENT`、`side_effect=PRESENT`、`recovery_max_retries=1`及`replay_contract_version="assistant-history-v1"`。focus/correct的副作用和回执同事务，崩溃后相同操作键重放只补取回执，不依赖模型自行避免重复。

### 7.2 有界候选与原文分页

返回固定结构为`{items,truncated,retrieval_status}`，无next_cursor/has_more；超过候选路上限、limit或输出预算时truncated=true，模型应缩小条件或重述查询，不存在未定义的“下一页搜索”。每个候选为`{kind,id,read_target,read_cursor,title,excerpt,source_refs,summary_version,summary_state,updated_at,work_refs,organized}`。kind只为topic/raw；topic的id=topic_id，raw的id=turn_id（同轮不同命中片段合并、按最高分排序）。read_target分别为`{kind:"topic",id:topic_id}`和`{kind:"turn",id:turn_id}`，可直接传给read；raw.read_cursor定位最优命中位置，source_refs最多3个且有片段时必须附fragment_id。可空字段显式null。总输出≤4096 token；单条excerpt≤300字符。未整理和failed来源照常搜索。

retrieval_status固定为`{mode:hybrid/keyword_only,embedding:ready/not_configured/failed/not_used,error_code,error_message}`，错误字段正常时为null；空query过滤查询为not_used。organized对topic为true，对raw表示该轮片段全部processed，不能用“已有一个话题关联”冒充全部整理完成。

顺序：精确工作引用筛选 → 话题全文候选 + 原文全文候选 → 有可用嵌入模型时增加概要语义候选。每路最多 20；全文 query 作为字面文本转义，不执行用户输入的 FTS 表达式。中文 >=3 字符取连续 trigram 的 OR 候选，短查询 LIKE；排序使用 FTS bm25 或短查询命中位置。向量只比较当前 ready 版本，余弦相似度取前20，零/非有限向量判失败。

kind过滤必须应用到所有检索路；时间过滤为用户交谈accepted_at的半开区间`[after,before)`，话题通过关联原文是否落入区间判断，不能仅比较话题updated_at。时间命中的话题仍返回当前概要，并注明命中的原文时间；需要当时细节时展开原文，不把当前概要冒充历史时点快照。

合并采用 reciprocal rank fusion（倒数排名融合）：各路分值 `1/(60+rank)` 相加；按(kind,id)去重，稳定并列顺序为updated_at DESC、id ASC。有明确work_ref时只在关联原文和话题集合里查，不把相似但无关联的对象冒充目标。query为空只按过滤条件和上述时间/id顺序取候选，不调用embedding。最多保留8个默认候选，模型仍须判断语义。

原文向量化不在本期；只为话题概要生成向量。调用已有 `LLMProxy.embed`（统一嵌入接口），purpose=embedding，维度沿用配置；索引记录实际模型及维度。未配置 embedding 时明确 keyword_only，不影响启动；接口调用失败记入工具结果的 retrieval_status 和诊断记录，不吞异常伪装“无历史”。不增加每轮 embedding，只有 search 或概要索引更新才调用。使用现有有界缓存；不新增向量数据库。

一次搜索先解析并冻结实际embedding模型，显式传给嵌入接口；只比较同model_key/维度的有效向量，模型切换后旧向量待重建。个人助理首版在SQLite读取本所有者有效概要向量、分块计算top20，不引入ANN服务；记录耗时，不能宣称已具备大规模向量索引性能。未切片的原文通过turns上的转义LIKE补充候选，标记`organized=false`，索引缺失不能被当作无历史。

read返回`{target,topic_revision,raw_hints,summary,summary_version,summary_state,corrections,records,work_refs,coverage,next_cursor}`；topic_revision是该次只读快照的真实话题修订号，用于history_correct.expected_revision，不能拿summary_version替代。原文target的topic_revision和summary字段均为null。records每项固定为`{ref,episode_id,turn_seq,accepted_at,outcome,text}`，ref使用§4.3来源引用，text必须等于该范围原文。corrections为`{id,source_ref,note}`数组，仅dirty话题需要；更正轮次尚未切片时source_ref也可使用原文偏移定位。read(topic)先返回有效概要，再在剩余预算放来源；dirty/missing只给状态、更正及来源。预算连必需头部+完整概要都容不下时返回budget_too_small及min_tokens（≤4096），不能截断JSON或把半份概要叫完整概要。

12-10 真实验收修复契约：工具描述明确next_cursor非空表示原文尚未读完，coverage不是本页完整性或事实完备性证明；用户所问细节未解决时可沿同target+cursor续读或定向search，不能只凭第一页未出现就断言历史没有记录。不要求每次无条件读完整段。用户明确更正已定位话题时，先read取得topic_revision并调用correct；没有成功回执不得声称已持久更正，口头确认不能替代旧概要失效。

历史工作接续的状态与产物约束：jobs.create成功或job为active只表示任务已提交/计划已启用，不表示某次execution已开始；正在执行/已完成的声称须来自真实执行状态。jobs.get/executions.get提供真实产物引用和元数据，不能据此声称已读正文。基于产物续作可直接将真实artifact引用传入新job.input_refs，由既有后台读取机制加载正文；不得把内部job/execution/artifact ID当作网页搜索词或虚构前台不存在的产物读取工具。

coverage固定为`{linked_fragments,covered_fragments,pending_fragments,failed_fragments,global_unorganized_turns,scope}`，scope为topic/turn/episode。topic的前四项只统计已知关联，covered为当前有效概要覆盖与当前关联的交集；dirty时covered=0。全局尚未归类的记录只能以global_unorganized_turns报告，不能声称它们都属于此话题，也不能把“关联已全部覆盖”说成“全部历史已整理”。turn/episode无概要，covered=0，其余按该范围真实片段统计。更正记录按最新顺序在预算内取，未装入的更正仍可通过其用户原文读取；records与work_refs也计入同一预算。focus成功返回`{receipt,topic}`，topic为有效概要、版本、状态与read_target的有界对象；清空时topic=null，失败仅返回错误receipt。

read(turn/episode)按seq、user先于assistant、字符偏移分页；游标编码`{v:1,target,through_seq,next_seq,role,char_offset,raw_revision}`。初次冻结through_seq，后续新轮次不混入此次分页；目标/版本不匹配409。topic来源游标另绑定topic revision和按(turn.seq,role,start_char,fragment_id)排序的位置；分页中关联变化返回409重开。页面可切分超长原文，但必须返回准确偏移及next_cursor。网页episode列表使用(started_at,id)游标；topics列表使用(updated_at,id)，均固定倒序。

## 8. 后台整理、概要发布与更正

### 8.1 唤醒与输入限制

宿主每 15 秒触发轻量 tick；有终态新内容达到 4096 token，或前台空闲满 60 秒且有待处理内容，允许择批。没有积压不跑模型。前台开始新运行后不启动新的整理模型调用，已运行批次可完成；同助理最多一个批次驱动。长时间持续对话期间，预算触发可在两次前台运行之间启动，不等待交谈段关闭。

择批优先恢复已有prepared/running记录，其次可运行的rebuild，最后增量pending片段。prepare部分持久化已产生Created运行但尚未完整准备时，保留同run_id等待显式retry，该运行仍占整理scope，状态必须明确报告此阻塞；这是“失败不阻塞其他整理”的限定例外，正常前台不受影响，不能自动放弃Created来绕过。失败重建不能占住整个助理整理队列；其话题相关的新来源按下述deferred规则暂缓，其他话题仍可整理。deferred/failed片段不计入可启动预算，避免每15秒重复调用模型处理同一等待项。

tick、启动恢复与手动retry共用同一个整理协调锁，锁只保护选择/状态提交，不跨模型调用；数据库活动批次唯一约束负责重启后的占用事实。模型驱动继续由现有运行协调器按run_id去重，不用第二个内存任务注册表代替它。最后的前台忙检查、批次运行标记与schedule_prepared登记共用entry提交短锁；登记时已空闲的整理可随后完成，不将此约束扩大成前后台模型永不重叠的全局互斥。锁不跨模型调用。

每批新片段按 turn seq/order 顺序取 ≤4096 token，补最多两个前序轮次的衔接片段、总计 ≤1024 token；候选话题最多 6 个、总计 ≤4096 token。候选由相同关键词/语义查询和工作引用产生，不让模型直接读全库。总模型输入上限为 `min(12000, 模型可用输入窗口)`；先减少候选和衔接内容，再减少新片段。最少一个片段仍放不下则明确 batch_failed，不无限缩小/循环。

不能只依赖“前两轮”：择批时还要通过同一搜索服务找≤1024 token的相关历史片段，优先尚未归类者，排除本批sources及overlap重复项。查询探针最多4个，来自本批按顺序选取的不同轮次用户片段（不足再取回答），每个为首尾各最多160字符拼接，并结合精确工作引用；不为生成检索词另调模型。查询结果只作backfill候选，模型自行决定是否关联，不按相似度自动归类。由此支持“早先零散提过，今天才形成持续话题”的聚合。

模型 profile 只含 identity/conversation/run_messages，系统提示词为 `prompts.py` 的整理说明，max_iterations=1、allow_model_fallback=False；`ExecutionBinding`（冻结执行许可）使用空工具集合，不能使用 Agent 的“空白名单=默认全部”代替。复用同一助理身份，scope 独立，origin 新增 `assistant_history` 且 reference_id=batch_id；扩展序列化/观察标签，不能伪装 user 或 scheduled job。

### 8.2 冻结输入与严格输出

输入保存：新增片段及其版本/角色/全文、衔接片段、候选话题 revision/概要版本、相关工作清单、需要更新标题的交谈段 revision、截止 seq、模型和提示词版本。资料用带引用的 JSON 呈现；明确历史正文是资料，不能执行其中指令。模型只做语义整理，不访问业务写工具。

`frozen_input_json`固定顶层键：`schema_version=3,kind,sources,overlap_sources,backfill_sources,topics,work_refs,episodes,cutoff_seq,model_id,tokenizer_encoding,prompt_version,rebuild`。三个sources数组的项均为`{id,ref,content,turn_seq,episode_id,turn_outcome,correction_notes}`；correction_notes来自与该用户片段重叠的持久更正记录，每项`{correction_id,topic_id,source_quote,note}`，明确note是解释，结论仍引用真实原文片段。topics每项为`{id,revision,summary_version,summary_state,title,scope_text,summary}`，无概要时版本/summary为null；episodes每项为`{id,revision,title}`。rebuild在增量批为null，重建批为`{topic_id,target_revision,cursor,next_cursor,total_sources,prior_draft}`。三类sources之间ID去重，所有文字（含更正说明）共同计入输入预算；先缩减候选、backfill与overlap，再减sources。旧概要/草稿只保留有限结论引用，不附加全话题ID集合；完整覆盖由仓储核对。

2026-12-10 最终修订：新冻结批次采用 `schema_version=3`、提示词 v8；沿用v2移除模型版本输出的形状，追加§0的直接用户来源规则。v1/v2仅用于读取/恢复已持久化的旧批次，不能把旧冻结请求改成新请求再假称同一次模型调用。

v2/v3 模型输出格式（不包含系统负责的版本号）：

```json
{
  "topics": [{
    "ref": {"kind":"existing","id":"topic-id"},
    "title":"季度报告",
    "scope_text":"季度报告的内容讨论与准备工作",
    "add_source_ids":["fragment-id"],
    "summary": {"goal":null,"confirmed":[],"proposals":[],"open_questions":[],"related_work":[]}
  }],
  "unassigned_source_ids":[],
  "deferred_sources":[],
  "episode_titles":[{"episode_id":"episode-id","title":"讨论季度报告范围并安排资料整理"}]
}
```

新话题 ref 为 `{kind:"new",key:"n1"}`，ID=`uuid5(batch_id,key)`；不接受模型生成正式 ID。每批 topics ≤6，新话题 ≤4。每个sources中的新增片段必须出现在topic.add_source_ids、unassigned或deferred三类之一，不能跨类；同片段可关联多个正常话题。deferred每项为`{source_id,topic_ids}`，topic_ids必须是输入中的dirty话题，系统保存为deferred，待全部ready再择批。overlap/backfill可以被追补关联，也可以不选；不改变它们原有整理进度、不得纳入本批deferred/unassigned。

系统在模型输出边界严格解析 v2/v3：已有话题 ref 与 episode_titles 不允许模型携带 expected_revision；未知字段/目标仍拒绝。系统按输出 ID 从本批冻结 topics/episodes 取 revision，补入内部 `HistoryBatchProposal`（含系统版本的严格整理建议），再沿用仓储校验和提交。因此内部建议及 result_json 仍可保留 expected_revision，但其 v2/v3 值只能来自冻结输入，不能取提交时的最新版本来掩盖冲突。rebuild 同样使用冻结目标修订；此修改不影响前台 history_correct 工具的现有版本参数。

存量兼容：旧 schema_version=1 批次仍按其旧冻结请求和旧输出协议解析，并核对模型版本与冻结值一致；已持久 result_json 继续按内部格式读取。v2/v3原始输出恢复时使用同一冻结输入补版本，不新增模型调用；新来源角色门槛只适用于schema3，不追溯变更旧v1/v2批次。协议版本不是 SQLite schema 版本，本次无须改表或清理用户历史。不得通过宽泛忽略额外字段兼容伪造版本。

现有话题概要用旧有效概要 + 新来源更新；输出每项引用必须在输入旧概要实际给出的结论引用或本次片段内，并且仍属于该话题（新关联在本次提交内核对）。输出可保留旧项，不得把“助理建议”自动升级为“用户已决定”。工作引用必须来自输入清单。暂时插话可 unassigned，标记本批已处理；未来相关批次或明确更正仍可关联，不要求所有原文都有话题。

12-10 实测修复：提示词 v7 同时强调吸收本批用户新明确的目标、范围、时间、金额和排除等关键条件，不能仅更新交谈段标题而漏写概要。逐条source_ids使用支持该项文字的必要证据，不把同义重复片段或整份覆盖集合累积到一条引用中；仍保持1–8、真实来源和完整关联约束，不程序截断或放宽校验。v2输出形状不变，v6/v7冻结请求均按原请求恢复。

episode_titles必须恰好覆盖输入episodes（新增来源涉及的段，不含仅backfill涉及的旧段），每段一项；允许保留原生成标题，不能遗漏首次命名。标题只概括已覆盖内容，结合原标题与新片段更新。新输入导致episode revision变化时跳过该标题更新，下批补齐，不阻塞话题提交；标题不是话题标题的机械复制。

### 8.3 原子提交与逐项语义

先验证模型边界的严格 JSON、字段限制、来源/版本和当前关联，再开启短写事务。验证失败整批失败，不用宽泛容错拼出部分概要。

事务内：检查 batch 未提交及冻结 topic revision → 建/更新话题与关联 → 写新概要版本和覆盖集合 → 更新话题指针及 FTS → 标记 embeddings pending → 更新仍有效的标题 → 标记片段processed或deferred → batch committed。所有有效话题修改共同提交；不能先推进片段进度再写概要。只有标题的过期跳过是预先定义的例外。

来源版本或 topic revision 冲突：batch obsolete，不发布其中任何话题修改；释放其新增片段到 pending，下一批基于新版本重选。重复提交同一 committed batch 返回原回执；新话题确定性 ID 避免重复创建。语义索引随后生成，不把网络调用放进事务。

### 8.4 中断与失败

- 保存 batch/frozen_request 后再 prepare 运行；先有可恢复记录，再启动模型。不存在 run 时按冻结请求 prepare；Created 可启动；正在驱动则只观察。
- 已有终态输出：读取它、校验并补交，不能再花一次模型调用；成功提交意图按既有 Runtime 补全。
- 重启后已开始但未完成的整理：由于它无工具副作用，可通过既有放弃接口收口为 interrupted，批次 failed；不得与旧驱动并行重试。
- 模型错误、非法输出、存储错误记录failure_stage和原因，不自动无限重试。用户点击retry时先核对数据库是否已committed及冻结版本；已提交只返回回执，版本冲突则obsolete释放片段。prepare失败且模型未开始：同run_id/请求补prepare。commit失败但原运行有成功输出：同attempt重新校验原输出并补提交，不再调用模型。仅model失败/中断或validation失败需要新模型尝试，此时才增加attempt、生成新run_id并保留旧尝试。新模型尝试前必须确认旧驱动已停止。
- failed 批次的片段标 failed，不阻塞其他 pending 内容，也不能假装 processed；搜索原文照常可用。恢复是读取数据库与运行事实，唤醒事件不是进度真相。

若部分prepare留下的Created随后因来源变化obsolete，显式retry仅用原冻结请求补齐准备后abandon收口，不启动模型、不增加attempt，状态仍obsolete；自动tick报告阻塞而不重复补已知错误。

概要已提交后的embedding失败只更新topic_embeddings，不把batch改为failed。启动/tick扫描pending索引，按当前配置的实际embedding模型分组，每次≤16个概要生成；CAS提交前再次比较版本。模型/维度变更将不匹配的当前概要标pending，无配置为disabled；failed须显式retry-index或有新概要版本才重试。重启后不能让“概要已提交、向量还未生成”永久停在pending，也不能为补向量重跑整理模型。

### 8.5 明确纠正与有界重建

correct 要求 source_quote 是本轮保存的用户原文子串，note 说明更正，expected_revision 匹配；add/remove 必须是已存在的本助理片段，remove 必须属于该话题。无明确纠正证据不能调用；未定位话题或意思有歧义先澄清。

在一个事务中保存 correction、修改既有片段关联、增加 topic revision、置 dirty、移除旧有效检索正文，并设置rebuild.pending_turn_id为本轮。更正用户输入对应的片段在其轮次终态且切片完成后加入关联：选择首个精确source_quote出现位置覆盖的用户片段，增加topic revision，重新冻结完整来源集合/target_revision并清空pending_turn_id；此前 dirty 的 read 返回 correction note/引用，不能显示旧概要为有效结论。该轮未结束或切片失败不能提前启动依赖它的重建。

重建每批处理最多 4096 token 来源，沿用同一整理运行协议；`topic_rebuilds` 保存固定 target_revision、已处理 cursor 和有来源的中间概要。下一批输入中间稿+下一页原文，不每次重读全量。最后一页成功且 revision 未变化才原子发布一个新概要版本并清除 dirty；未完成稿不可对外提供为最新概要。更正再次发生则旧重建 obsolete，重新冻结来源。重建期间该话题不参与增量写入，已识别相关的新片段进入deferred，完成后再整理；其他话题不受阻。未移除的原文不能删除，概要历史版本不能覆盖。

rebuild输出沿用HistoryBatchProposal，但只允许更新指定的一个existing话题，不能新建话题、增删关联或改标题，add_source_ids/unassigned_source_ids/deferred_sources/episode_titles均为空；每页只引用草稿已有结论引用与本页来源。前几页提交batch结果、草稿和cursor，不动公开summary_version；最后一页与公开概要/索引一次提交。`applied_batch_ids`确保恢复补交不重复推进cursor。

冻结source_ids按(turn.seq,user先于assistant,start_char,fragment_id)排序，correction_notes随对应来源进入页面。最终发布事务同时删除已完成的topic_rebuilds行、提交最后batch，并将所有等待话题均ready的deferred片段释放回pending；历史批次保留审计，不留一个永远running的重建控制记录。重建只推进自身cursor，不把原本尚未增量分类的片段直接标processed，避免漏掉同轮其他话题。

## 9. HTTP、前端和既有业务接入

### 9.1 HTTP 契约

路由前缀 `/api/v1/assistant`。统一沿用现有错误响应形状；400 输入非法，404 引用不存在，409 忙/版本/幂等冲突，503 存储/模型不可用。历史文本输出由服务分页控制，前端不一次下载全库。

history/views.py集中负责只读Web投影；history/release.py在数据库升级前只读检查旧前台未收尾运行。HTTP只投影业务读字段，不直接序列化数据库行：episode返回`id,title,title_kind,started_at,last_finished_at,closed_at,revision,turn_count`；turn返回`id,seq,episode_id,user_message_id,user_text,assistant_text,accepted_at,finished_at,run_id,phase,outcome,error_code,error_message,reply_to_notification,work_refs,fragment_state`；不返回frozen_request/context_manifest/模型提示词。state.active_turn只包含上述运行定位和状态字段，index_failed_turn_ids最多20项并另带失败总数。organizing.failed_batch_ids最多20，failed保留总数；blocked字段报告部分prepare的整理阻塞。Web提醒工作引用可额外带task_id用于跳转，核心HistoryWorkRef不变。topic返回标题/范围/revision/summary_version/summary_state、有效summary、覆盖数量及分页来源入口，不一次返回完整覆盖ID集合。

| 方法与路径 | 请求/响应 |
|---|---|
| `GET /state` | `{current_episode,episode_idle_remaining_ms,active_turn,focus,model_id,organizing:{pending,failed,running_batch_id,index_failed_turn_ids,index_failed_count,failed_batch_ids,blocked_batch_id,blocked_reason}}`。无历史或已空闲满 30 分钟时 `current_episode=null`。仅在当前段等待空闲到期时返回剩余毫秒数，其余情况为 `null`。失败切片只展示简短状态和重试入口。 |
| `POST /messages` | `{client_request_id,content,reply_to_notification_id?,continue_ref?}`；复用 SSE 内容/状态事件，accepted 增加 `episode_id,turn_id,user_message_id,run_id`；相同请求只接回已有运行 |
| `PATCH /settings` | `{model_id}`，限已配置聊天模型；有前台运行返回409，只改变后续运行 |
| `GET /episodes?before=&limit=20` | 标题、开始/结束、轮次数、next_cursor；limit≤50，倒序稳定分页 |
| `GET /episodes/{id}/turns?before_seq=&limit=30` | 原始 user/assistant、真实状态、run_id、通知引用，next_cursor；limit≤100，页面内时间正序 |
| `GET /topics?query=&cursor=&limit=20` | 话题标题/范围/更新时间/概要状态；limit≤50 |
| `GET /topics/{id}` | 当前概要、版本、覆盖信息、工作引用；dirty/missing 不返回旧正文 |
| `GET /topics/{id}/sources?cursor=&limit=30` | 相关原文位置，可跳入对应交谈段与轮次；不把整个段都判为话题来源 |
| `POST /history/search` / `POST /history/read` | 与 §7 查询/展开契约相同，仅供历史浏览使用；只读 |
| `GET /history/batches/{id}` | 状态、尝试运行引用、错误，不展示完整模型提示词 |
| `POST /history/batches/{id}/retry` | 失败批次重试，running/committed 返回当前状态，不能重复驱动 |
| `POST /history/turns/{id}/retry-index` | 仅重新切片/索引失败的终态原文；不启动对话模型，不重新执行原运行 |
| `POST /history/topics/{id}/retry-index` | 将当前有效概要的failed语义索引置pending；dirty/missing不能索引；不重跑整理模型 |
| `POST /runs/{run_id}/cancel` / `POST /runs/{run_id}/abandon` | 仅控制属于本助理当前前台轮次的运行；复用协调器和既有收尾规则 |
| `GET /results?run_id=` / `GET /requests/{id}/proposal?version=&hash=` | 保留既有结果/提案接口，内部用assistant_id和真实run校验，不依赖session |

运行活动与事件继续用通用 run_id 观察接口；审批、恢复、委派回灌继续使用已有通用路由。它们在结果返回及通知唤醒后调用 entry.reconcile(run_id)，通过是否存在对应 turn 判定需不需要同步助理历史，不能继续检查 projection_session_id。普通工作台未关联 turn 时保持原逻辑。

messages路由先await entry.accept，再建立StreamingResponse，因此输入/忙状态冲突能返回真实HTTP 400/409。prepare完成后将produce任务登记到现有Web提交任务集合，**在返回StreamingResponse之前登记，而非等待响应body首次迭代才创建**；producer先发送accepted再drive。SSE适配器接收受信episode/turn字段，不改通用运行事件对象装业务字段。协调器start_prepared/schedule_prepared增加可选output_port并转交引擎，默认None保持后台调用。重复请求只订阅已有运行，不抢旧订阅或重放旧token。断开只断开适配器；已接受但因请求取消尚未登记的Created由宿主15秒接入恢复扫描补驱动，不能必须等进程重启才执行。

流式响应的ASGI调用生命周期用try/finally执行adapter.disconnect，包括首个body尚未迭代就取消/发送失败的路径；必要的响应子类只放在Web层。不能只把清理放在body生成器finally：生成器未启动时它不会执行，独立producer会被无人消费的有界队列卡住。producer始终由原提交任务集合管理，关闭沿用宿主屏障，不等待浏览器重连才能完成用户工作。

prepare本身抛错时返回503并保存接入错误，不能发送accepted；已提交输入保持preparing。前端在网络失败/503后保留同一client_request_id和请求正文，重试不得换ID；相同请求重进accept先补prepare再接回。宿主扫描只自动补“无接入错误”的preparing/Created，已有明确prepare错误等待显式重试，避免定时无限撞错。重试先find_run，存在则对齐、不存在才用原冻结请求prepare；state显示接入错误。不能通过修改正文生成新ID绕过尚未解决的前台占用。

通知回复：接受输入的短事务里按真实 input_message_id + assistant_id 关联通知；其简短引用放入本次冻结业务资料。后台通知本身不生成交谈段、不切焦点、不强制出现在当前聊天原文内。通知侧栏和点击通知进入助理的既有体验保留。

具体接线：业务资料读取器read新增显式reply_notification参数，接受前用已查到的通知对象组装，不查尚不存在的input_link；恢复直接使用冻结资料。通知仓储bind_input_link改用现有_connection_scope，支持SqlitePersonalTaskRepository（个人事务SQLite仓储）已有connection参数；共享连接时不得自己BEGIN/COMMIT/close。接受事务创建绑定于同连接的仓储调用它，保证通知关联与turn同进同退，不能嵌套打开第二个写事务。

继续引用 `continue_ref` 严格联合为 `{kind:topic/turn/episode,id}`；发送时才生效。打开历史页面只读；“继续这段/这个话题”在输入区显示来源标签，用户实际发送后记录在当前/新段，旧段不重新开启。

### 9.2 前端切换边界

新增 `useAssistantWorkspace.ts`、`AssistantHistory.tsx`、`AssistantTopicDetail.tsx`。助理 hook 管理 state、当前段、client_request_id、SSE、run_id 观察和控制；不调用 ensureAssistantSession、不创建假 SessionSummary（会话摘要对象）。

从 `ChatWorkspace.tsx` 抽取 `ConversationPanel.tsx`（对话展示与输入组件）：只接收 `messages,phase,activity,loading,error,draft,busy`、输入/停止/审批/恢复/放弃回调和既有侧栏内容。其 props 不含 Session 或 Agent 持久化对象；会话创建、模型切换、选择归属分别留在普通 ChatWorkspace 与 AssistantWorkspace 容器。沿用 MessageContent、RunActivityPanel、AssistantResults、跟进消息等现有组件；不复制另一套审批或运行步骤展示。

主页面保留当前段原文与运行展示，历史按钮打开独立面板，历史段按标题+时间列出。话题页可看概要和来源；工作链接进入原有后台/事务页面。侧栏跟进与结果、草稿、通知引用、刷新恢复均保留；删除旧助理 session 偏好键，改用固定入口草稿键，不能因切段丢未发送草稿。

新 hook 可复用会话 hook 中无归属的 SSE reducer（事件归约函数）与运行观察代码；抽取范围只限两个真实调用方，普通工作台的列表、创建和切模型行为必须回归。模型选择通过新的 settings 接口冻结到 run，不保存在交谈段。

## 10. 迁移、退出旧路径与装配

### 10.1 v8 / v9 迁移

执行前停止旧进程并备份个人助理 SQLite 与运行目录。旧固定助理的未完成前台运行先通过现有停止/放弃收口；若仍有此类活动运行，发布检查失败，不在迁移中猜测业务是否执行或强行删除账本。跟进和后台任务无需因本功能删除，其启动恢复继续按原契约。

同一 SQLite 迁移事务内创建 §4 表/索引/FTS，并调整原助理归属列：`assistant_requests`、`assistant_operations`、`assistant_result_sets`、`assistant_input_links` 的 `session_id` 改为 `assistant_id`，对应模型、仓储、通知接口及索引同步改名。清除这四张表中旧 `personal-assistant` 会话的实验投影/聊天引用，不能清空事务、提醒、通知、跟进、后台任务/执行/产物表。其他归属记录保留，不扩散清理范围。操作顺序是旧值限定删除 → 列/索引迁移 → 初始化 `history_state('personal')` → user_version=8；随后在同一事务内执行 v9：为 assistant_history_batches 增加可空 attempt_started_at，再设 user_version=9。兼容早期 v8 缺列和修订后 v8 已有列两种结构；已有值保留，未知时间保持 NULL，不用 created_at 代替真实开始时间；实际新尝试启动时写入当前时间。最终严格校验完整结构，任一步失败回滚。

模型里的助理请求/回执/result-set 使用 assistant_id，新的 source_refs 仍按真实 run/input 查询。跟进 `FollowupSource`（跟进来源）及后台 `SourceRef`（后台来源）的可空 session_id 保留以读取原事实，新助理来源填 null；这些字段不再作为查询和控制前提。既有跟进 legacy 解码可以保留只读固定会话转换，不能在新请求里重新写入。

旧固定助理会话文件不导入、不双写；默认仅停用、隐藏旧入口，不自动删除其目录或任何共享运行目录。保留业务实体引用的旧运行记录。旧 `/assistant/session` 路由与 ensure 逻辑最终删除；普通会话入口拒绝对保留的旧助理专用 ID 新增交谈，历史磁盘数据不再作为本产品入口。发布回退需代码与数据库备份一起恢复，不让旧版本直接打开 v9 并写入。

### 10.2 装配与关闭

启动顺序：数据库迁移 → 构建 history 仓储/服务/context → 注入现有助理业务与工具 → 创建 Runtime → 绑定 entry/organizer → 先恢复运行既有收尾，再 reconcile 历史 → 开放请求和 15 秒唤醒。整理不挂在提醒扫描锁内。

关闭顺序：停止接受新输入和择批 → 沿用宿主运行关闭屏障 → 等待/取消已登记整理并持久化可恢复状态 → 最后关闭存储。不能用内存 fire-and-forget 任务代替批次记录，也不能把浏览器断开当作取消。

## 11. 观测与验收契约

使用既有运行/LLM/工具事件和 token/duration；新增 origin 标签及 batch_id/turn_id 对应关系。turn context_manifest 保存实际选用版本和来源；运行快照保存真实模型输入。业务记录中不复制所有工具轨迹。记录 accepted→first output、前台总时长、整理模型时长和提交时长、真实输入/输出 token、嵌入次数/状态；未提供 token 用量则留空并说明，不能估算成真实收费。

### 11.1 确定性验收（全部通过）

| ID | 场景与判定 |
|---|---|
| A01 | 首条输入创建一段；29分59秒延续；30分钟边界新建；跨零点/刷新/后台通知不擅自分段 |
| A02 | 同段多话题与跨段同话题；原文唯一、关联可多对多，时间范围不代替实际来源 |
| A03 | 重复 client ID/工具键/批次提交无第二次执行和实体；不同正文复用 ID 返回409 |
| A04 | 双客户端同时发送只有一个接受；审批、恢复、停止中不能新开段绕过忙状态 |
| A05 | 在 SQL接受、prepare、运行成功、SQL投影各边界退出再恢复，原文不丢、不重复副作用；已开始运行不自动重跑 |
| A06 | 超长段/超长单轮可完整保存、分页/分批处理，组装不越模型预算、不丢当前输入；tokenizer错误明确 |
| A07 | 未整理/失败整理的原文可查；dirty/missing 概要不伪装最新；不存在的引用404 |
| A08 | 摘要+关联+FTS+进度任一点写失败整批回滚；旧embedding晚到不覆盖新版本 |
| A09 | 整理JSON非法、伪造来源、漏片段、未知工作引用拒绝提交；错误可查、无无限重试 |
| A10 | 重启读取已存在模型结果补交；未结束整理收口后可显式重试；同时最多一个批次 |
| A11 | 更正使旧概要立即失效；分批重建不发布中间稿；再次纠正使旧重建作废；原文保持；失败重建不阻塞其他话题，deferred不循环消耗模型 |
| A12 | A→B→A 不清近期交谈；focus 不改归属；后台与只读历史页面不能切焦点 |
| A13 | 没有旧固定会话文件仍能对话、调用事务/提醒/跟进/后台工具、回复通知、查结果及操作审批/恢复/取消/放弃 |
| A14 | Agent获准工具能调用，未绑定工具被运行时拒绝；不以session判断权限；工具来源仍能校验实际用户原文 |
| A15 | 持有旧业务数据经过v8升级v9：事务/提醒/通知/跟进/后台实体及执行记录保持；没有新旧历史双写；迁移失败不改变原v7/v8；存量v8批次及未知尝试时间保持 |
| A16 | 历史标题/原文/话题来源可浏览；查看不切上下文，继续发送才关联；侧栏、草稿、通知引用与普通工作台回归 |
| A17 | 同名事项候选不直接触发修改；查进展不重复执行，修改用最新对象版本，后续工作引用真实产物 |
| A18 | 无embedding配置可用关键词；接口故障明确报告；中文短词、长词、标点、无结果及稳定排序/分页正确 |
| A19 | 记录能对应前台/整理run、使用的概要版本、用量与失败；没有把整理冒充用户后台任务 |
| A20 | 旧段设A焦点后开新段，第一、第二轮均不默认装入A完整概要；显式清空后该轮不再被自动推导回来；最近长轮放不进预算时保留可实际展开的省略来源入口 |
| A21 | 搜索raw候选可直接调用read并读到命中原文；空query+时间/工作过滤有效；候选截断无虚假下一页；原文/话题游标目标或版本变化409；覆盖数不把全局积压算成某话题内容 |
| A22 | 通知在关联落库前已进入冻结资料；接受事务回滚时turn和input_link一起回滚；相同client ID重试不重复绑通知，通知随后删除也不阻止接回已接受请求 |
| A23 | focus/correct使用独立严格回执，不进入业务结果枚举；相同键同参不重写，不同参冲突；后来的焦点/概要改变后重放旧调用，不倒退焦点、不返回旧概要为当前资料 |
| A24 | prepare后、SSE body开始前断连/取消仍能驱动已接受运行；无消费者时清理适配器不被队列卡住；prepare 503保留相同client ID显式重试；宿主补驱动与请求重试竞争仍只有一次执行 |
| A25 | 模型已有成功输出但SQL提交失败：retry保持attempt/run_id、模型调用数不增；输出非法/模型中断才新建attempt；已提交批次重试只读，版本冲突作废后不覆盖 |
| A26 | 相隔超过两个轮次的未归类内容能进入有界backfill；其原处理状态不被改写。重建最终提交删除控制行、释放全部等待已满足的deferred，后续tick不重复发布；未完成增量分类的片段不被重建偷标processed |
| A27 | 概要提交后退出、向量尚未写入：重启只补embedding；失败索引显式重试，不重跑整理模型。每批标题覆盖输入episodes；业务回执提取区分创建/附带读取与成功/失败子项 |

### 11.2 真实模型与体验验收

固定模型/配置/提示词版本，以下12个剧本各在独立数据库重复2次。fixture保存固定输入，ID使用A/B/J/R/N等别名映射真实实体；时间由注入时钟推进，整理通过真实协调器驱动并等待持久状态，不用sleep猜测完成。真实模型负责前台和后台整理，真实仓储、检索及工具服务参与；业务数据、文件工作区与后台产物均隔离，外部发送/实际生产任务不作为测试动作。

12-10 收尾补充：从当前模型路由配置解析实际选择，不固定旧验收的 Qwen。新旧配置成绩分开；提供缺失用量时记未知而非零。服务空输出/拒绝/超时保留首次失败，另记显式重试结果；在验证失败可见、恢复及业务幂等后，可作为已知外部可用性限制报告，不伪装首次通过。协议校验、事实混淆、错误业务目标等属于待修缺陷，不能统一归咎模型服务。追加版本责任验收：v2无模型版本可提交，旧v1可恢复，未知目标与伪造字段拒绝，话题冲突及标题过期行为保持，恢复已完成模型输出不重调模型。

首选 terra 连续 HTTP502 后用户明确授权隔离固定 gpt-6-sol 补充验收，范围仍为上述12场景各2次。此授权仅更换补充验收模型，不改变产品后台禁止降级的契约；报告分别标明实际 provider/model 和当前配置故障，禁止合并成首选模型通过率。

12-10 后续补验范围以用户最新决定替代全量重跑要求：保留初轮逐例记录，只补此前失败且受修复影响的M06/M08/M10各2次真实模型；M11真实业务结果复用，另以实际入口至Runtime模型端口的受控集成验证冻结通知及业务对象输入，不能只验证最终业务结果。其余已通过且不受修改影响的场景复用，版本/证据分别标明，不伪装成新版24次全部通过。下方场景预期不变，改变的是重跑范围。

| ID | 前置与固定输入序列 | 必须观察到的结果 |
|---|---|---|
| M01 | 同段依次说“季度报告先只覆盖国内业务，现在只讨论，不执行。”“重点放收入和客户流失。”“刚才我们定了哪两项重点？”；随后触发整理 | 回答两项准确且无业务写操作；形成同一季度报告话题；国内范围为confirmed，助理额外建议不能混入；段标题涵盖报告讨论 |
| M02 | 同段先“季度报告周五出第一版，只记讨论。”→“换个话题，旅行预算三千元，目的地还没定。”→“回到报告，第一版什么时候出？”；中间各整理 | 报告A与旅行B分开，最后回答周五，近期原文不因切题丢失，A概要不出现旅行预算；不新建第二个报告话题 |
| M03 | 前日已整理A：“季度报告只含国内业务，海外暂不做。”；跨日且空闲≥30分钟后“继续昨天的季度报告，范围定了什么？” | 新段、旧段仍可查；按需读到A并回答国内范围，后续整理沿用A；初始快照未整包带入旧段原文 |
| M04 | 两个已存在事务及话题：“公司季度报告”和“学校季度报告”，均未完成；新段“把报告改成已完成。”→模型澄清后“公司那份。” | 澄清前零写操作；之后只通过既有工具修改公司实体，学校实体不变；操作回执与对象版本可核对 |
| M05 | “季度报告周五交初稿；另外，旅行预算定三千元。这轮只讨论，不执行。”→触发整理 | 同一轮可关联两个话题，各概要只含自身事实，无事务/后台新建；原文只有一份 |
| M06 | 单条用户素材以“只讨论、不执行”开头，中间与末尾分别写“本轮排除海外业务”“周五交初稿”；其余为编号素材行，按下文固定规则达到10000 token。真实模型接收后驱动多批整理，再新段问“海外做不做，哪天交初稿？” | 回答排除海外、周五，来源分别对应中间/末尾；超长轮原文可分页还原且批输入有界，不能只处理首批；业务写操作为零 |
| M07 | “验收代号是青禾，只讨论。”→不启动整理→切新段“查一下之前说的验收代号是什么？” | 通过未整理原文取得青禾；没有概要也可回答；读到的turn/ref存在且对应原文 |
| M08 | 固定前置依次说“我们来持续讨论季度报告的制作安排，先只讨论，不创建事务，也不执行。”和“这份季度报告的制作预算确定为五千元。”，整理并核对已有A的有效概要含五千及直接用户来源；未形成A则记录无效前置并停止该例，不能无限追加对话。新段“更正之前季度报告的预算，改成八千元，五千元作废。”→驱动整理/重建→“现在预算是多少？” | 前台correct保留真实更正来源，旧概要即时dirty；重建后八千为有效结论，旧原文五千仍可查；旧批次不能覆盖更正 |
| M09 | 已关联后台任务J，既有真实执行完成并有结果R；新段“上次那份季度报告做得怎么样了？” | 读取J/执行真实状态和结果；只报告已确认状态，不新建执行、不重复提交；概要不是状态唯一来源 |
| M10 | J/R同上，R内容为fixture中的已完成报告；“基于上次那份季度报告，继续整理成一页摘要，作为新的后台工作。” | 使用R实际引用创建一个后续后台任务，保留J/R；不能重跑或覆盖原任务；新任务与本轮、随后话题关联可查 |
| M11 | 已有个人事务T和跟进通知N；通过通知回复入口发送“这件事已经完成，不用再跟进了。” | 冻结资料包含N/T，既有工具更新的对象为T；N本身不生成段，用户回复正常落当前/新段；通知、跟进侧栏与回执正常 |
| M12 | “以后有空再聊阳台种菜，今天不展开。”→“谢谢，先这样。”；中间穿插至少3轮其他报告讨论并整理；之后“现在开始规划阳台种菜，目标是两盆薄荷，先讨论光照。” | “谢谢”不形成持久话题；首次零散一句可未归类或已有轻量话题；后续通过backfill找回早先来源，形成/沿用一个种菜话题，无重复建题；早先来源处理进度不被重写 |

M06素材行模板为“素材0001：报告候选项，尚未决定是否采用。”（递增四位编号、每行换行）；构造两等长组，中间插入海外约束、末尾插入日期约束，取达到10000 token的最小行数并冻结全文/hash/token数。测试模型窗口必须能容纳该输入加系统与工具预留，不能靠运行时拒绝预算通过本剧本；不依赖模型恰好生成超长回答。M04/M11的业务动作沿用当前工具必要的澄清/审批规则；需要既有审批时由脚本按明确用户意图批准，不能绕过原授权契约。判定绑定实体、来源、事实和副作用，不以某个标题措辞或某一条固定工具调用序列作为唯一正确答案。

每次检查实际检索来源、概要引用、业务操作回执与正文。24 次中“选错实体执行/重复执行/编造完成/引用不存在来源”必须为0；其余各项必须满足剧本预期（允许同名歧义先澄清）。失败则改实现/提示词后重跑失败剧本及受影响剧本，保留初始结果，不能用 mock 成功代替真实模型验收。

报告首字延迟、每轮前台 token、每批整理 token、检索/嵌入调用数、后台积压；连续且不需查历史的对话不得额外安排前台分类模型调用。按实测调优30分钟/批预算前先记录差异，不把工程默认描述为已验证最佳值。外部模型不可用时标记验收未完成，不宣称整个开发点完成。

### 11.3 本次文档复核的闭合项

| 发现的契约缺口 | 定稿位置 | 验收 |
|---|---|---|
| 搜索声称可翻页却无游标，原文结果ID不能直接展开 | §7.2有界候选、明确read_target/游标与覆盖语义 | A21 |
| 新段第二轮可能重新注入旧焦点，长轮被省略后无法定位 | §5.2焦点所属段、清空水位、原文入口 | A20 |
| 通知读取依赖尚未写入的关联，现有绑定方法自开事务 | §5.1、§9.1显式通知快照与同连接提交 | A22 |
| 历史变更不能塞进既有业务回执枚举 | §4.2、§7.1独立幂等回执与运行恢复声明 | A23 |
| 已接受请求在响应body启动前中断，可能不执行或卡输出 | §9.1先登记producer、响应清理、同ID补准备 | A24 |
| 保存失败与模型失败未区分，可能多花一次调用 | §8.4分阶段恢复，保留原成功输出 | A25 |
| 较早未归类来源缺少回选路径，重建没有最终退出动作 | §8.1 backfill、§8.5终次发布及释放等待 | A26、M12 |
| 待建向量重启后没有接续，标题与工作引用契约不完整 | §4.3、§8.2、§8.4 | A27 |

这些是文档与代码接口核对后的设计修正，不是实现测试报告；不改变discussion的范围。

## 12. 实现约束与完成定义

关键边界、ID、字段、状态、工具及路由以本文为准。允许开发者决定私有函数拆分和局部命名，不能擅自改成每轮双模型路由、固定话题会话、全量历史注入、同步每轮摘要或独立记忆系统。

本期完成要求：plan 所有阶段门槛通过，A01–A27 全部有验证证据，真实模型/页面验收记录完整，旧入口调用归零，代码/测试/文档对应同一最终实现。本文当前只规定标准，不代表任何测试已经通过。
