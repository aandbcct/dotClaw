# 运行归属与后台执行技术规格

更新：2026-12-08。状态：实现完成，追加动态复验结果见 [plan.md](plan.md) §14。产品边界以 [scope.md](scope.md) 为准。本文中的“必须”约束后续维护；测试结果按实际范围记录。常规工程选择依据用户授权在本文定案；开发者不得自行替换状态模型、隔离单位或恢复语义。

## 1. 目标、证据与分层

交付三个归属共享的运行能力，以及两个入口共用的后台任务登记、触发、执行、停止、结果与文件交付。一个应用实例、一个 PR；不引入分布式队列。后台任务独立存在，事务关联可空。

当前代码核对：运行请求、运行记录与仓储接口依赖 session_id；仓储位于会话目录；跟进适配器借用固定助理会话；委派适配器创建子会话；策略解析和上下文构建内含跟进特判。已有取消、成功提交补偿、工具账本、权限、文件工具和通知渠道可复用。个人事务数据库当前版本为 6。现有文件写工具覆盖目标，尚无后台读取版本检查。这些是本次必要迁移面。

```mermaid
flowchart TD
  UI[工作台 / 助理 / 后台任务页面] --> BS[后台业务服务]
  BS --> DB[(现有业务 SQLite)]
  Tick[应用调度 tick] --> BC[后台执行协调]
  BC --> DB
  BC --> RC[通用运行协调器]
  Session[工作台与助理交互适配] --> RC
  Followup[跟进适配] --> RC
  RC --> Engine[共享运行引擎]
  Engine --> Runs[(独立运行文件)]
  Engine --> Tools[既有工具与权限链]
  BC --> Notify[既有通知交付]
```

依赖：runtime 核心不得 import assistant/background/personal_tasks。业务服务管理安排与执行关联；运行时拥有模型、工具、运行状态及取消事实；SQLite 执行阶段是提交/交付控制记录，不复制一套模型运行状态机。只有组合根装配具体仓储和适配器。

## 2. 通用运行契约

### 2.1 标识与归属

新增 `runtime/domain/scope.py`：

- RunScopeKind（归属类别枚举）：`session | assistant | background`。
- RunScope（运行归属值对象）：`kind, owner_id, context_id`，三个字段不可空。`key` 为三元组的规范 JSON 编码，禁止字符串随意拼接造成碰撞。
- 归属用于权限定位、上下文缓存和执行互斥，不包含触发时间、工具权限或任务描述。

| 调用方 | kind / owner_id / context_id | 会话投影 |
| --- | --- | --- |
| 工作台根运行 | session / 真实 session_id / 同一 session_id | 原会话 |
| 助理交互 | assistant / `personal` / `chat:<真实助理会话ID>` | 保留当前助理交互会话及页面兼容 |
| 跟进检查 | assistant / `personal` / `followup:<check_id>` | 无，冻结检查输入仍由跟进业务持有 |
| 后台根运行 | background / job_id / execution_id | 无 |
| 新委派子运行 | 与父相同 kind、owner_id / `delegation:<child_run_id>` | 无；通过父子运行链接观察 |

子运行有独立 context_id，避免父挂起占用阻塞子运行；父子生命周期通过 parent_run_id/root_run_id 管理。
委派内存消息契约同步迁移：`TaskEndpointBinding`（委派端点绑定）使用 endpoint、identity_id、scope 及可空 projection_session_id；scope 是授权和活动端点定位依据，projection_session_id 只保留真实聊天展示关联，新子端点为 null。`TaskMessage`（委派通信事实）保存 sender_scope、sender_run_id，可空 sender_session_id 仅从端点真实投影字段取得。Dispatcher 的启动/恢复接收父子 scope 与可选真实投影；Broker 的发送、等待、活动查询、清理校验使用 identity_id + 完整 scope，不把 scope.key 放入 session_id。真实会话页面查询由会话适配器解析其 scope，来源链接取可选投影，子详情用 run_id。恢复历史委派时从已解码父子 Run 的 scope 与 projection_session_id 重建内存端点，不从客户端传入会话字符串推断权限，不新增一套持久委派迁移格式。工作台既有历史子会话仍可回看，新委派不再伪造会话。后台同一 job 的串行由业务执行唯一约束保证，不通过所有后台任务共用一把锁实现。

### 2.2 请求、结果与执行策略

修改 RunRequest（单次运行请求）：`scope: RunScope` 替代必需 session_id；保留 run_id、agent_id、model_id、user_message、parent_run_id、root_run_id、delegation_task_id、origin；增加 `input_snapshot, profile, projection_session_id: str | None, execution_binding: ExecutionBinding | None`。不在核心放 job_id/execution_id 专用字段，后台 owner/context 已能定位，业务表保存关系。

- InputSnapshot（冻结输入）：`messages: tuple[ConversationMessage,...], version: int, compressed_history: HistoryCompressionSnapshot | None`，不含会话标识。后台 version 为委托版本；跟进使用其检查版本；聊天继续使用会话版本。
- RunProfile（执行上下文策略）：`context_slots: tuple[str,...], system_instructions: str, max_iterations: int, allow_model_fallback: bool`。由受信上层适配器构造，不能直接接受模型或网页传入的任意 profile。复用身份策略解析，不能根据 origin 决定跟进提示词或工具禁用。
- ExecutionBinding（工具执行绑定）：`workspace_root, artifact_root, allowed_tool_names, credential_refs, file_guard_required, policy_ceiling`。后台在准备阶段固定，子运行继承范围且只可收窄。allowed_tool_names 空元组表示不允许任何工具，只有 binding=None 表示没有额外绑定限制，不能套用旧身份空白名单代表全部允许的语义。policy_ceiling 保存按策略档案唯一的 allow/ask/deny 上限对，缺省为空以兼容旧绑定。委派时将父身份规则与已继承上限取更严格决策，预检和实际调用共同再与全局及子身份策略取交集；这里不是授权提升通道。
- RunOrigin（运行来源）：`kind=user|assistant_followup|scheduled|delegation, reference_id: str | None`；后台根运行统一为 scheduled/reference_id=execution_id（含立即委托，实际触发方式查询执行记录），delegation 引用父工具调用标识；保留既有 user 无引用、assistant_followup 引用 check_id 的约束。来源不承担归属或权限判断。
- projection_session_id 仅为真实聊天投影目标，非会话运行必须为空。禁止后台成功提交依赖业务 SQLite 写入成功。

AgentRun（运行事实）、RunCheckpoint（检查点）、审批/取消/工具账本中的运行定位以及观察事件统一携带 scope。核心 result/事件不再强制 session_id；Web 旧会话接口在适配层从真实投影目标回填 session_id 保持外部响应兼容。所有查控接口先查运行再校验期望 scope，不能只相信 URL 中的 job 或 session 标识。

InputSnapshot 放 application/dto.py，复用同层 ConversationMessage；RunProfile/ExecutionBinding 放 domain/scope.py 作为纯值对象。领域层不得反向引用应用层。旧格式解码只由文件/业务适配边界调用 legacy_codec，核心新请求解析不得 import adapters。

ToolExecutionContext（工具执行上下文）增加受信 scope、execution_binding、root_run_id，沿用现有 agentrun_id/tool_call_id 命名，不另造同义 run_id/call_id 字段。session_id 仅为可空真实聊天关联。执行绑定随冻结请求和检查点保存，工具适配器每次从运行事实构建，模型参数不能覆盖；子身份的上下文槽也必须受父 profile 的允许范围约束。

### 2.3 协调与上下文

SessionRunCoordinator（现会话协调器）替换为 RunCoordinator（通用运行协调器），文件改为 `run_coordinator.py`：

```python
async def submit_prepared(scope: RunScope, factory: Callable[[], Awaitable[RunRequest]], output_port=None) -> RunResult: ...
async def prepare_run(request: RunRequest) -> str: ...
def schedule_prepared(run_id: str) -> None: ...
async def get_run(run_id: str) -> AgentRun | None: ...
async def get_run_result(run_id: str) -> RunResult | None: ...
async def cancel(run_id: str, reason: str, *, origin: CancellationOrigin) -> CancellationReceipt: ...
async def wait_terminal(run_id: str) -> RunResult: ...
```

以上类型中的 Callable/Awaitable 为标准类型，其余沿用既有运行类型；具体方法保留既有 output_port 类型标注。保留既有 prepare_run 方法名，本文流程中的 prepare 指该方法。锁按 scope.key；非终态或未提交完成的成功/取消意图仍占用 scope。锁只包状态与驱动提交，不跨全程等待持锁阻止 cancel；沿用现有取消入队与收尾方式。prepare 仅持久化，不能调用模型或执行工具；相同 run_id 和请求摘要一致时幂等，不一致报冲突。

prepare 必须在 scope 锁内检查占用并创建 Run，不能将检查和创建拆开。已有相同 run_id 的准备重试不被自身占用拒绝；其他非终态运行返回 scope_busy。schedule_prepared 在同一协调器内按 run_id 去重驱动，不能再次创建 Run。前台提交等待结果时释放短锁，以持久占用维持同 scope 串行；取消信号不等待该业务占用。

为保持前台 FIFO，协调器按 scope 分别维护提交顺序锁与状态短锁：submit/submit_prepared 在顺序锁内依次处理请求工厂、启动、等待本次结果；状态检查/prepare/编辑会话只持短锁。cancel、终态收尾、后台 prepare 不等待前台顺序锁。前次返回挂起/可恢复结果时释放顺序锁，但持久占用仍在，后续请求返回该占用状态，不无限等待也不创建新运行。真实会话编辑先查持久占用再在短锁内修改，不能仅以短锁当前空闲判定允许编辑。

工作台前台 FIFO 保持。跟进不再与助理聊天共享占用；跟进业务仍按既有检查协议串行与限频。删除通用协调器内跟进来源限定、60 秒专用计时和提示词逻辑；跟进原有时限和结果解析移回其适配器，保持原行为。后台时限由后台协调管理。

上下文所有者 `ContextOwner.SESSION` / 对应缓存枚举迁移为 `SCOPE`，缓存 key 使用 scope.key；领域枚举仅保留 `LEGACY_SESSION='session'` 解码历史 ContextVersion，原样序列化并按旧 canonical payload 校验 hash，不供新上下文/缓存计划使用。聊天历史由适配器提供，不在通用上下文构造器内读任意会话。后台启用槽固定为 identity、tools、conversation、run_messages、available_agents（仅存在获准委派目标时）；禁用 user_info、memory、knowledge、assistant_context、默认 skills。文件/网站引用由受控工具读取，不经隐藏召回补资料。跟进受限槽和系统提示由跟进适配器提供，普通聊天保持原有槽集合。

### 2.4 运行存储与成功投影

新增配置 `runtime.directory`，默认 `./data/runtime`。统一布局：`<root>/runs/<run_id>/`，目录中保留现有 run.json、消息、事件、上下文版本、检查点、工具账本、成功及取消提交意图的文件名。审批记录仍使用既有适配器，在 runtime root 下管理。run_id 保持全局唯一；读取按 run_id 直接寻址，再校验 scope。

RunRepository（运行仓储端口）所有 `(session_id, run_id)` 参数替换为 `(scope, run_id)`；find_run(run_id) 保留用于控制定位，list_active_runs(scope) 用于互斥。文件适配器可启动枚举重建内存索引，但文件为事实源；不引入另一套数据库运行索引事实。

成功提交顺序沿用既有意图协议：冻结意图 → 可选真实会话投影 → 完成事件 → 终态 → 清理意图/检查点。无 projection_session_id 时跳过会话投影，不跳过运行事实提交。后台业务之后独立幂等交付结果。不能把业务回写失败回滚成运行未执行。

历史摘要的候选提交版本与上下文快照版本分别表达：StagedHistoryCompression（历史压缩候选）新增 `compression_version: int | None`。新候选写入本次运行进入时已提交摘要版本 + 1，多轮压缩沿用该值；`context_version` 仅定位正文快照，不能用作会话摘要版本。成功意图重建从候选恢复该值，确保重启重放一致。旧候选缺少该字段时保留原 context_version 读取语义，不改写历史记录。

## 3. 后台业务模型与持久化

新增 `src/dotclaw/background/{models,schemas,repository,sqlite_repository,service,coordinator,runtime_adapter,prompt}.py`。Service（业务服务）仅接收精确结构；Web 和工具共享服务，不通过 assistant 固定会话路由。

### 3.1 任务定义

BackgroundJob（后台任务）：以下字段全部持久化；“?” 表示可空，列表默认空。

| 字段 | 类型 / 约束 / 含义 |
| --- | --- |
| id, version, created_at, updated_at | UUID hex；version 从 1 递增；UTC 时间 |
| title, objective, instructions | str，分别 1..200、1..4000、1..32000 字符；目的与工作说明不可空 |
| expected_output, constraints | str（0..8000）、list[str]（最多 32 项，每项最多 2000） |
| input_refs | list[InputRef]，最多 64 项，见下文 |
| source | SourceRef，系统绑定，不允许模型冒充来源 |
| task_id | str?，个人事务外键，可空；删除事务 SET NULL，不删除后台任务 |
| schedule | Schedule，见 §4 |
| valid_until, occurrence_ttl_seconds | UTC datetime?；正整数?；分别为安排硬截止和每次触发的有效时长 |
| continuity | independent / continue，默认 independent |
| context_epoch | int，初值 1；目标/说明/资料/输出要求/约束/continuity 改变时递增 |
| notification_mode | each / silent，默认 each；silent 仍保存站内记录但不发系统弹窗 |
| lifecycle | active / stopped / finished / expired / archived |
| next_fire_at | UTC datetime?，唯一业务调度游标，不使用 APScheduler job store 代替 |
| blocked_execution_id | str?，指向存在未决工具效果/清理残留的本任务执行；非空禁止领取新轮次，可继续合并 queued |

InputRef（资料引用）：`kind=url|file|artifact, value:str, label:str?`。url 只允许 HTTP(S) 且不含用户名密码；网络许可仍由现有工具网络策略执行。file 是已授权工作区内规范路径；artifact 为已保存产物 ID，读取仍经权限检查。不得从 source 会话 ID 自动读取聊天。首次冻结请求时，按显式 artifact 引用和本轮选定的 previous_execution_id 解析产物 ID、来源执行 ID 与工作区内可读规范路径，写入冻结提示词；不注入整份文件，independent 不带入上轮产物。产物缺失或哈希变化以 artifact_unavailable 结算失败，不让 preparing 永久占用；其它存储故障仍显式失败。来源引用可失效，执行时报告具体不可用资料，不扫描整个原会话。

SourceRef（交代来源）：`entry=workbench|assistant|web, session_id?, run_id?, call_id?`。工具来源必须包含实际 run_id/call_id；session_id 仅在真实会话或父链可定位真实会话时填写，跟进与无会话子运行不得伪造。entry 从受信 scope 派生；网页来源由服务固定为 web，三项引用为空。来源只是可追溯链接，删除原会话后保留文本标识并显示“来源已删除”。本期不提供自动继承全会话的参数。

本期凭据引用从已有网络服务/MCP 配置解析，任务不保存密钥；模型不能通过字符串引用注册新凭据。未配置的服务在登记/执行时返回 capability_unavailable，不新建通用秘密管理器。

### 3.2 一次执行

BackgroundExecution（执行交付记录）：

| 字段 | 含义 |
| --- | --- |
| id, job_id, job_version, context_epoch | 前两项 UUID hex，后两项正整数；绑定任务和版本 |
| created_at, updated_at | UTC datetime，调度入队创建、每次状态或合并变化更新 |
| trigger_kind | immediate / scheduled / catchup / coalesced |
| scheduled_first_at, scheduled_last_at | 本次覆盖的首末计划时点；不虚报期间轮数 |
| state | queued / preparing / dispatched / settled |
| run_id | 确定值 `uuid5(NAMESPACE_URL, 'dotclaw-background-v1:'+execution_id)` |
| request_json, request_hash | 准备完成的冻结 RunRequest；queued 时为空；不存密钥 |
| job_snapshot_json | 领取时冻结的任务定义；queued 时仅有版本关联 |
| previous_execution_id | 带入的同 epoch 有效进展来源，可空 |
| effective_deadline, timeout_at | min(valid_until, scheduled_last_at+ttl)；另一项是开始时间+全局运行时限 |
| started_at, settled_at | 提交驱动时间与交付完成时间 |
| outcome | 未 settled 时空；completed / partial / failed / cancelled / expired / interrupted / superseded / needs_attention |
| stop_reason | user / expired / timeout / host_shutdown / null；不覆盖 Runtime 权威终态 |
| result_json, error_code, error_message | 正文/进展/产物与业务错误；纯诊断堆栈不向模型和页面直接回传 |
| cancel_requested_at | 后台发起控制的时间；真实控制状态仍取运行事实 |

queued 是尚未运行的工作；preparing 表示已领取但仍可能未创建 Run；dispatched 表示跨存储启动边界已提交，不能仅凭状态推断模型已执行。settled 是业务交付完成，不代表运行一定成功。业务页面的 running/waiting/cancelling 来自关联运行及其取消记录，不新增同名权威状态。

ResultEnvelope（工作结果）：`schema_version=1, completion=completed|partial|blocked, answer:str, completed_items:list[str], remaining_items:list[str], conclusions:list[str], artifact_ids:list[str], made_progress:bool`。单个列表最多 64 项；answer 最多 64000 字符，其余单项最多 2000。结果最终消息必须是单个 JSON 对象，由提示词给定格式，正常工具循环不受影响。不新增全局模型格式框架。

格式不合法：原始最终消息保留在 Runtime 消息事实中，业务 outcome=failed/error=invalid_result、result_json=null，禁止再次调用模型只为修格式或重跑任务。BackgroundExecution.result 只接受 ResultEnvelope 或 null，不把任意字符串混入结果结构；执行详情可增加 raw_final_text:str|null，从关联 Run.final_message_id 对应消息只读取得并展示，不复制原文到 error_message 或新数据库列。completed 映射 completed，partial 映射 partial，blocked 映射 needs_attention；这是执行者报告，不是系统验证事实正确。只有 completed/partial 且 made_progress=true 且结果结构/产物引用合法时可作为后续进展。无进展、失败、取消不覆盖旧进展。结果结构验证不能代替完成质量评测。

Artifact（产物引用）：`id, execution_id, relative_path, display_name, mime_type, size_bytes, sha256, created_at`；文件是正文事实，表是查询索引。后台专用产物工具负责登记，结果只能引用当前执行（含其子运行）已登记的 ID。旧产物通过 previous_execution_id 或 input_refs 保留来源，不冒充本轮生成结果。已结算执行的产物不允许本应用后台写工具再修改；后续工作读取旧产物、在本轮目录生成新版本，避免进展延续破坏旧证据。

### 3.3 SQLite schema v7

复用 `personal_tasks.database_path`，新增表；所有写事务使用既有 BEGIN IMMEDIATE、foreign_keys=ON、synchronous=FULL。不得在数据库事务内 await 模型、网络或文件 I/O。

- `background_jobs`：§3.1 标量独立列；schedule_json/input_refs_json/constraints_json/source_json 存严格版本化 JSON；task_id REFERENCES personal_tasks(id) ON DELETE SET NULL。CHECK 枚举、version>=1、epoch>=1、ttl>0。索引 `(lifecycle,next_fire_at,id)`、`(task_id,created_at)`。
- `background_executions`：§3.2 同名列，job_id FK RESTRICT；run_id UNIQUE；索引 `(job_id,created_at,id)`、`(state,effective_deadline)`。唯一部分索引 `job_id WHERE state IN ('preparing','dispatched')` 和 `job_id WHERE state='queued'`，允许一条活动执行加一条合并待执行。
- `background_operations`：`operation_key PK, action, payload_hash, response_json, created_at`；与每次网页/工具业务修改同事务写入。hash 覆盖 action、目标 ID、expected_version 与规范化业务参数；相同 key/hash 返回原回执，不同内容 409。先查询幂等记录再检查当前版本/状态，否则原请求重放会被自身的版本递增误拒绝。工具 key=`run_id:call_id`，网页 key=`web:request_id`；规范 JSON 排序后 SHA256。网页每次用户动作生成 UUID，网络重试复用原值。
- `background_artifacts`：§3.2 产物列，execution_id FK RESTRICT，UNIQUE(execution_id,relative_path)。
- 通知表扩展见 §8。所有新 JSON decode 拒绝未知字段/版本；旧 v6 数据不自动生成后台任务。

不增加前序/后续任务字段。业务状态不用自由字符串 dict；内部 dataclass+Enum，边界 Pydantic 严格模型，JSON 只在仓储和冻结请求边界使用。

物理类型固定：时间/标识/枚举/JSON/hash 为 TEXT；version/epoch/ttl/size 为 INTEGER；列表的业务默认值为空列表，source/schedule 无默认，业务内容不得 silent default。可空列包括带 ? 字段、尚未准备的 request_json/request_hash/job_snapshot_json、previous_execution_id、无时限的 effective_deadline，以及尚未发生的 timeout_at/started_at/settled_at/cancel_requested_at/stop_reason/outcome/result_json/error_code/error_message；其余列 NOT NULL。job.blocked_execution_id FK 指向 executions，初值 NULL，禁止删除被引用执行，本期无自动清除不确定副作用的动作。execution.previous_execution_id 自引用 FK，job_id、epoch 必须在业务事务中核对一致。result_json 仅结果可用时非空；failed 等仅错误信息也合法。所有业务 JSON 带 schema_version=1 的外层（列表为 `{schema_version:1,items:[]}`），schedule/input refs 等嵌套采用封闭联合；schema 升级不能直接改变旧 JSON 含义。

新增表与字段的约束测试必须直接使用 SQL 绕过服务写入非法枚举、两个活动执行、重复 run_id，证明数据库确实拒绝；输入文本长度、跨表 job/epoch 一致性由服务/严格解码负责，不重复写全部 SQL JSON 约束。

## 4. 时间、领取与生命周期

### 4.1 Schedule（启动安排）

封闭联合：`{kind:immediate}`、`{kind:at,at:RFC3339}`、`{kind:daily,local_time:HH:MM,timezone:IANA}`、weekly（再加升序去重 weekdays=0..6）、monthly（day=1..31）、yearly（month/day）。不增加 cron 字符串、不做事务相对截止触发。无未来时间时入口明确提交 immediate；含糊时间不能通过省略字段偷偷转 immediate。

复用 reminder_rules 的日历算法，将其与 PersonalTask 无关的日历计算提取到 `scheduler/calendar_rules.py`；提醒相对规则仍在原模块。不存在的本地时刻跳过，回拨重复时刻只选 fold=0，无该月日期则跳过，必须保持提醒原行为。时间统一存 UTC，周期时区在安排创建时固定；应用时区后续改变不重解释已保存规则。

纯函数固定为 `next_after(rule, at)`、`previous_at_or_before(rule, at)`、`due_range(rule, next_fire_at, now)`；返回均为 UTC。previous 按当地日/周/月/年定位最近符合的候选，复用相同 fold/roundtrip 校验；monthly 最多向前查 12 月、yearly 最多向前查 8 年（覆盖公历世纪非闰年间隔），daily/weekly 从最近匹配日回溯有效当地时刻。due_range 返回 `(first,last,next)`，first 为持久 next_fire_at，last 由 previous 定位，next 由 next_after(now) 得出；不能对停机跨度逐次调用 next_after。月份缺失日不截成月底。

创建 at 必须晚于 now；需要现在执行用 immediate。immediate 的首个 next_fire_at 为创建事务取到的 now。valid_until 必须晚于创建时刻和首个计划时点；无可用时点拒绝登记。每轮 effective_deadline 取 valid_until 与 scheduled_last_at+ttl 中非空值的最小值；全空为 null。`now >= deadline` 不能启动。周期整体到 valid_until 变 expired；单轮 ttl 过期只结算该轮，不结束周期。

### 4.2 调度算法（每秒一次，不创建每任务定时器）

1. 应用启动先恢复运行提交意图和后台交付，随后开启 tick。tick 持进程内短锁，避免同实例重入。
2. SQLite 写事务中读取到期 active 任务，next_fire_at 是唯一持久扫描游标，不增加扫描水位表。对每个周期计算从 next_fire_at 至 now 的首末到期时点以及严格大于 now 的下一时点；按日历直接定位最近一期，不能逐日枚举多年停机区间。
3. 同任务已有 queued 则更新 scheduled_last_at/trigger_kind=coalesced；否则创建一个 queued。若存在 preparing/dispatched，仍仅允许这一个 queued，不能启动第二个。启动补偿为 catchup；保持原时间锚点，不以本次结束时间重置周期。
4. 与入队/合并同事务推进 next_fire_at；immediate/at 入队后 next_fire_at=null，仍为 active，等本次结算后按 §4.4 转换。启动首轮扫描覆盖的历史触发标 catchup，普通 tick 的单轮标 scheduled，合并多轮或既有 queued 标 coalesced；immediate 始终标 immediate，不因重启改变用户意图。事务提交前不启动运行。
5. 先处理活动运行的 deadline/timeout/终态，再按 scheduled_first_at,id 顺序领取 queued。根运行并发上限默认 2；子运行沿用现有委派限额，不把它们再次算为独立后台根槽位。
6. 领取时重读 job：stopped/expired/版本不符的 queued 结算为 cancelled/expired/superseded；过期不启动。合并轮次 ttl 按最后覆盖的计划时点计算，不给陈旧内容无限延长有效期。

单次停机错过时间仍补一次；周期补一次；如果没有有效截止，系统不能自行猜测过期。补偿需记录覆盖区间，页面显示“补执行”，不声称逐轮执行过。

### 4.3 提交与恢复协议

```mermaid
sequenceDiagram
  participant C as 后台协调
  participant D as SQLite
  participant R as 运行协调器
  C->>D: queued→preparing，冻结任务与进展引用
  C->>D: 保存完整请求及 hash
  C->>R: prepare(确定 run_id)
  R-->>C: Created 已持久化
  C->>D: preparing→dispatched，记录开始及 timeout
  C->>R: schedule_prepared(run_id)
  R-->>C: 持久终态
  C->>D: 结果+进展引用+通知同事务结算
```

准备时冻结输入、配置与资料引用，不冻结网站全部正文；本次实际工具读取结果由运行账本保存。领取是当前执行的边界：queued→preparing 后停止安排或修改安排均不撤销这次执行。prepare 前再次检查冻结的截止与该执行的取消意图，不重读新的 job 内容覆盖快照。创建/领取/修改/停止/取消共用每 job 的短锁；锁顺序为 job→短数据库事务，事务退出后才调用 Runtime 短操作，禁止持数据库事务等待 Runtime，禁止 Runtime 回调反向获取 job 锁。释放 job 锁后等待模型；不再增加一把执行锁。

冻结顺序固定：同事务领取并保存 job_snapshot_json（含当时可选事务标题）、context_epoch；continue 按 settled_at,id 倒序选择同 job、同 epoch、outcome 为 completed/partial 且 made_progress=true 的最近记录，冻结 previous_execution_id；independent 为 null。在事务外由这些持久快照构造完整请求并保存 hash。输入仅含委托、所选进展及其产物引用、同 epoch 最近一次失败的状态/安全错误说明（如有），不包含历史消息。准备期可识别的输入/配置错误结算 failed，未创建 Run 不调用 abandon；不确定的存储错误保留 preparing、记录并传播错误，下次 tick 重读事实，不能无声跳过。

跨 SQLite 与运行文件没有分布式事务。以确定 run_id、prepare 不执行工具、冻结请求 hash、启动前 dispatched 标记建立可审计边界。启动恢复规则：

| 现有记录 | 处理 |
| --- | --- |
| queued | 依当前安排与有效期正常领取 |
| preparing 且找不到 Run | 可以用已冻结且 hash 匹配的请求继续 prepare；无请求则从已冻结任务准备；不得读取新的委托版本替换 |
| preparing 且 Run 为 Created、尚无运行启动证据 | 只有已保存请求一致且不存在启动事件时允许继续提交；否则按中断处理 |
| dispatched，Run 缺失/Created/Running，且不属于下列待审批/未决提交情况 | 不自动再提交，标 interrupted 或 needs_attention 并记录证据缺口；不存在“猜测还没执行”的兜底 |
| 关联 Run 已完整终态 | 幂等补交付，不再调用模型和工具 |
| 成功/取消/工具投影意图未完成 | 先复用现有提交恢复；仅重放持久投影，不重发副作用工具；仍不确定则 needs_attention |
| 等待审批 | 保持等待、页面显示需审批，允许停止；本期不提供后台批准/拒绝恢复界面 |

进程内短暂无恢复性存储错误本轮抛出并记录，下一 tick 重读事实后继续交付。不得把任意异常吞成空结果。无效数据或请求 hash 冲突为 needs_attention，不能自动覆盖。

恢复表按“未决提交恢复→完整终态→等待审批→未开始准备→其余已派发中断”的顺序判定。同进程父运行正常等待子 Agent 时继续现有委派闭环；重启后未完成的委派树不自动续跑，检查父子运行与工具账本后按中断处理。

dispatch 后普通异常：依据 RunResult 映射业务 outcome；可恢复但尚未结束的模型故障也不在本期自动恢复，停止该次驱动并记录 interrupted。只有根及所有子运行都已退出驱动、没有未提交意图和待清理操作时，才释放同 job 后续轮次。存在残留或不确定工具状态时设 blocked_execution_id 并显示 needs_attention，不阻止其他 job；历史不确定效果但已无活跃驱动只阻塞本 job，不永久占用全局并发槽。仍在驱动/取消清理的根运行必须计入上限；不能通过先 settled 绕过并发限制。

周期 job 本身在普通单轮失败后保持 active；active+blocked_execution_id 为“需要处理”读模型，不新增 competing lifecycle。blocked 仍显示旧证据并允许停止安排/归档条件检查，自动解除留 #67/#68。已创建无副作用的旧 Run 在业务记录 interrupted 后通过现有显式 abandon 收尾（不恢复模型），避免永久占用；有副作用疑问则不自动 abandon 掩盖证据。

### 4.4 修改、停止、时限与配置

- update_job 使用 expected_version，只允许 active 且未阻塞的任务；当前已领取执行保持原快照（包括有效期）。title/notification_mode/task_id 改动保留 queued 和原 next_fire_at，只更新 queued 的版本绑定；目标/说明/资料/输出要求/约束/continuity 改动递增 context_epoch，保留原触发区间与 next_fire_at，将 queued 绑定新版本和 epoch。schedule/valid_until/ttl 改动才结算旧 queued 为 superseded、从修改时刻计算新 next_fire_at，不补跑旧规则；显式改为 immediate 为修改时刻入队。已领取的单次安排不允许修改触发或内容以创建第二轮，需新建委托；仅允许元数据修改。元数据、内容、时间变更同一 PATCH 按时间变更优先处理 queued。
- 已 finished/expired/stopped 的任务不通过 update 重新启动，需新建委托；本期没有隐含“重试”按钮。stop_schedule 令 job=stopped、next_fire_at=null，并结算 queued 为 cancelled，当前运行继续。
- cancel_execution 只取消该次运行，不停止周期；queued 直接结算 cancelled，preparing/dispatched 用稳定 run_id 请求取消。用户重复点击返回相同请求或当前终态。取消不回滚已发生的文件写入，页面明确显示已保存产物及停止原因。
- 有效截止和 max_run_seconds 默认 1800 秒均由后台 tick 检查；只有未结束且无取消请求才请求取消。timeout 使用 started_at 绝对时间，触发原因分别 expired/timeout。完成与取消竞争服从既有提交保留权：先合法提交成功则 completed，不覆盖成功为 expired；取消赢则取消结果加对应原因。
- Host 正常停止：停止扫描/领取，复用运行协调器关闭流程取消在途运行，等待既有清理宽限；用户关网页不停止后台执行。硬崩溃按上表恢复，不声称关机时仍能运行。
- 首版配置启动时加载，修改需重启；每次执行准备时冻结身份/模型/工具配置摘要。已创建尚未领取任务使用下次应用启动后的有效配置；已 dispatched 运行不得换模型/放宽权限。全局当前权限收紧优先，不能用旧冻结配置绕过撤销。

业务终态映射固定：Runtime COMPLETED 且合法 envelope 按 §3.2；Runtime 失败为 failed；用户取消为 cancelled；本次获准的过期取消为 expired；超时取消为 failed/error=execution_timeout；停服取消为 interrupted；工具效果不确定/清理受阻为 needs_attention。stop_reason 只描述原因，不凭请求本身结算终态。查询到等待审批时暂显示 needs_attention，但 execution.state 仍 dispatched，取消/到期仍可处理；仅一条待处理站内通知，终态时更新同一 execution 通知，不再追加第二条。

CancellationOrigin（取消来源枚举）新增 `EXPIRATION=expiration`，通用引擎只记录该来源，不判断有效期；超时复用 RUNTIME_TIMEOUT。取消先在 SQLite 保存首个 stop_reason/cancel_requested_at 与 operation 回执（含 execution_id/run_id，表示已登记请求），再由协调器幂等调用 Runtime 取消。tick 重试尚未在 Runtime 查到取消事实的请求；不能仅凭 cancel_requested_at 非空就永久跳过交付。preparing 且 Run 尚未创建时直接结算 cancelled/expired，禁止随后 prepare；创建/提交与取消共用上述 job 短锁。已终态返回当前事实。网络/API 回执不代表运行已停止；超时/过期/用户重复请求不覆盖 Runtime 已接受的首个取消来源。

任务生命周期转换唯一规则：创建 active；stop 将 active 改 stopped，重复 stop 返回当前状态；整体有效期到达将 active 改 expired 并清空 next_fire_at，queued 结算 expired；已领取执行仍按其冻结截止处理。单次执行 settled 时，仅当 job 仍 active 且无后续 queued 时改 finished（本轮过期则 expired），不能把 stopped/expired 覆盖为 finished。周期普通失败、无进展或 blocked 结果不结束安排；只有未决运行效果/清理残留才设置 blocked_execution_id。archive 仅接受 stopped/finished/expired 且无 queued、活动运行或 blocked_execution_id；归档后保留全部事实。version 仅在用户成功改变定义/生命周期时递增，定时入队/结算仅更新 updated_at，不制造编辑冲突；重复幂等请求不递增。

后台 disabled 时拒绝新建/修改（503 background_disabled），仍允许读取、停止与取消；停止扫描/领取但继续交付既有运行与取消事实。重新启用按原 next_fire_at 补触发。过期判断及运行收尾不依赖任务是否出现在 active 扫描中。

## 5. 权限、文件与产物

新增 `background` 配置：`enabled=true, model_id=''（装配时解析为已有默认聊天模型并显式验证）, max_concurrent=2, max_run_seconds=1800, workspace_root='./data/background-workspace'`。身份固定为 background-default，不增加未使用的身份选择配置或 job.agent_id；实际身份快照在 RunRequest 中保存。产物固定在 `<workspace_root>/jobs/<job_id>/executions/<execution_id>/artifacts/`，不可让模型提交任意产物根。

运行权限取现有全局上限、后台默认身份、执行绑定与子身份的交集。workspace_root 必须位于全局工具策略允许根内，否则启动失败并指出配置项；AgentIdentity（身份配置）的 workspace 提示词字段不能当作安全边界。

默认身份显式允许 `builtin.files.read_text`、`builtin.files.write_text`、`builtin.files.list_directory`、已启用的 `builtin.web.search`、后台结果工具及既有 `delegate` 委派能力；委派仅在存在可用受限目标时暴露。不使用空工具名单代表“全部工具”。默认不开放 shell/process、系统工具、助理修改工具、自动 memory 工具或后台任务创建工具；后台任务及其子运行都不能递归登记任务。管理员可配置附加的已注册只读工具，外部写工具仍不在本期受支持范围。附加工具在 MCP 首次发现完成后核验：未知/未注册及副作用 unknown 的工具拒绝；delegate 是已知运行时虚拟能力，不按普通 handler 查找。

默认身份路径沿用 `.dotclaw/agentConfig/background-default.yaml`；发布示例包含明确 tools/slots/迭代上限 20。不存在用户配置时使用代码内同样的受限默认身份；用户已配置但语法/类型错误时失败，不能复用现有宽泛 YAML 异常回退成空白名单身份。已有内置网络工具确认可用的是 `builtin.web.search`（Tavily 搜索摘要），并非任意 URL 正文抓取；若任务必须读取指定网页全文而未接入获准读取工具，返回能力不足或要求提供材料，不把搜索摘要当作完整网页。首版不新增通用浏览器。

子运行继承父执行绑定及输入资料范围，但不继承根任务的最终 ResultEnvelope 格式指令；context_epoch 属于后台记录，不新增到通用子运行模型。子输出沿用委派结果协议，由根运行整理最终 envelope。子 Agent 产生的产物按 root_run_id 定位根执行并登记，其 artifact_root 与父相同；子可写子目录，文件保护按各自 run_id 检查。只展示权限交集后确有工具能力的既有委派身份，子 profile 同样禁用隐式历史/记忆槽；不能只收窄工具而通过子身份提示词恢复隐藏召回。

全局 workspace.write=allow 且现有 unattended_allow_profiles 包含 workspace.write、身份也允许时，后台可无人值守写入；否则保持既有 ask/deny，展示 needs_attention，不能为了生成文件在代码中自动越权。使用显式配置示例指导用户一次性授权，无需每个任务配一次。子 Agent 获得的权限不超过父绑定；不得通过委派到另一身份获得 process 或更大目录。

文件保护采用最小乐观并发控制，不建设事务文件系统：

1. 复用现有文件工具；后台 read_text 额外返回文件原始字节 SHA256 版本，并在进程内按 `(run_id, canonical_path)` 保存观察版本。历史读取或模型自填 hash 不能当作本次观察证据。
2. 后台写入已存在文件必须先在本次运行成功读取；首次创建只接受目标仍不存在。已有受控写工具在共享规范路径锁内重读当前 hash，与观察值比较后写入；不匹配返回 file_changed，不自动重试覆盖。模型可以重新读取、重新决定修改内容。
3. 同一进程所有既有文件工具写入都使用同一短路径锁，普通工作台无需增加后台参数，其原覆盖语义保持；后台校验与写入在同一锁内。不能仅锁 write syscall 而不比较读取版本。
4. 实际落盘用同目录临时文件加原子 replace，已写版本更新本次观察值；发生不确定结果沿用工具副作用账本，不自动重发。符号链接/Windows junction 经现有真实路径策略校验，锁键大小写按平台规范化。
5. 这保证本应用受控工具之间不发生静默旧版本覆盖，不承诺跨进程编辑器的文件事务隔离；执行目录应由 dotClaw 管理。shell/MCP 写入不能绕过此保护进入首版支持集合。

新增工具 `builtin.background.save_artifact(relative_path, content, media_type)`：只在后台运行可用，首版支持 UTF-8 文本（Markdown、TXT、JSON、CSV、HTML），不宣称原生生成 DOCX/PDF。在本次 artifact_root 写入后返回 artifact_id，并持久化索引。标识由 execution_id+规范相对路径确定；同路径不同内容经版本规则处理。暂存文件不得展示为完成产物。

文件与 SQLite 无共同事务：工具账本记录已写路径/hash 后写索引；补偿仅核验文件 hash 并补索引，文件缺失/不匹配报 artifact_unavailable，不重写未知内容。结果下载按 artifact_id 查询并验证路径归属，不能接受任意绝对路径；若文件后来改变，返回 409 并显示“产物已变化”，不伪称原始版本。不同执行默认路径隔离，保留源引用；长期产物清理由后续管理能力实现，本期不自动删文件。

save_artifact 使用与普通写工具相同的 workspace.write 策略，不新增“结果工具可绕过审批”的例外。正文最大 10 MiB（UTF-8 编码后），相对路径不得越界；首次调用按执行+路径返回稳定 artifact_id，工具回执重放不能重复写。文件写保护记录原始字节版本，不使用 read_text 的解码替换结果计算版本。外部编辑器不在原子比较保证内，必须在使用说明中明确该边界。

## 6. 业务接口与工具契约

BackgroundService（后台业务服务）公开接口：

```python
async def create_job(command: CreateJobInput, source: SourceRef, operation_key: str) -> JobReceipt: ...
async def update_job(job_id: str, command: UpdateJobInput, expected_version: int, operation_key: str) -> JobReceipt: ...
async def stop_schedule(job_id: str, expected_version: int, operation_key: str) -> JobReceipt: ...
async def cancel_execution(execution_id: str, operation_key: str) -> CancelExecutionReceipt: ...
async def archive_job(job_id: str, expected_version: int, operation_key: str) -> JobReceipt: ...
async def get_job(job_id: str) -> JobDetail: ...
async def list_jobs(query: JobQuery) -> JobPage: ...
async def list_executions(job_id: str, before_id: str | None, limit: int) -> ExecutionPage: ...
async def get_execution(execution_id: str) -> ExecutionDetail: ...
```

CreateJob/UpdateJob（创建/修改命令）只接受 title/objective/instructions/expected_output/constraints/input_refs/task_id/schedule/valid_until/occurrence_ttl_seconds/continuity/notification_mode。创建必填 title/objective/instructions/schedule；其余字符串/列表默认空、可空字段默认 null、枚举默认值见 §3.1。PATCH 未提供字段保留，仅可空字段接受显式 null；空 PATCH 拒绝。JobReceipt（写入回执）返回 id/version/lifecycle/next_fire_at/链接，不说“执行成功”。CancelExecutionReceipt（后台停止回执）与 Runtime 的 CancellationReceipt 区分：`execution_id,run_id,status=requested|already_terminal,outcome?`，requested 仅表示持久化取消意图。

JobDetail/ExecutionDetail（任务/执行详情）为只读聚合；JobQuery/JobPage/ExecutionPage（查询与分页）采用 created_at,id 倒序稳定游标，limit 默认 30 最大 100；before_id 在同查询集合解析为时间/ID 二元组，不以 UUID 大小冒充时间。任务查询只提供 lifecycle（可空，缺省排除 archived）、task_id（可空，不过滤）、before_id、limit；响应统一 items/next_before_id。详情返回完整定义、关联信息、最新执行摘要；执行详情返回 §3.2、运行事实投影、已登记产物（即使没有合法最终结果），不向网页返回 request_json 或内部 profile。archive 按 §4.4 条件隐藏，不物理删除历史。

BackgroundRepository（业务持久端口）提供上述 CRUD 对应事务，以及 `list_due_job_ids(now)`、`enqueue_due_job(job_id,now,startup)`、`claim_execution(job_id,now)`、`save_execution_request(execution_id,request_json,request_hash)`、`mark_execution_dispatched(execution_id,started_at,timeout_at)`、`settle_execution(...)`（完整参数见阶段4接口补充）；每个写入含预期状态条件。仓储不调用 Runtime。BackgroundRuntimeAdapter（后台运行适配器）提供 `prepare/schedule_prepared/inspect/cancel`，封装通用运行请求构建、结果解析和策略，不持有第二份运行状态。BackgroundCoordinator（后台协调器）负责 tick、领取和结算；使用 Runtime 的受跟踪驱动，不另启无限 while 模型循环。

新增 `tools/background_tools.py`：公开 create/list/get/update/stop_schedule/cancel_execution，参数与业务命令一致；source 和 operation_key 从 ToolExecutionContext（工具执行上下文）注入。工作台默认身份和助理均显式获得这些业务工具，后台默认身份及其子运行不得获得任务管理写工具。此能力不要求统一入口跨主题识别；修改已有工作时必须提供明确 job_id，关联事务时提供明确 task_id，创建新任务不要求预先存在这些 ID；名称匹配存在多个候选时追问。

新增只读 `list_executions/get_execution` 工具；任务写工具的 JSON Schema 必须完整暴露时间/连续模式/通知含义，无依赖字段。工具调用保存回执后返回成功；响应丢失重复调用用 operation_key 返回原回执。读取不创建执行、不启动运行。

## 7. Web 与页面

新增 `channel/web/background_routes.py, background_schemas.py`，复用现有本地应用认证/请求边界，不新增账户体系。

| HTTP | 路径 | 行为 |
| --- | --- | --- |
| GET/POST | /api/v1/background/jobs | 分页查询/创建，POST 带 request_id |
| GET/PATCH | /api/v1/background/jobs/{id} | 详情/局部修改，PATCH 带 expected_version、request_id |
| POST | /api/v1/background/jobs/{id}/stop | 停止未来安排，带 expected_version、request_id |
| POST | /api/v1/background/jobs/{id}/archive | 归档，带 expected_version、request_id，禁止删除执行事实 |
| GET | /api/v1/background/jobs/{id}/executions | 历次执行 |
| GET | /api/v1/background/executions/{id} | 状态、结果、部分产物、错误及 run 引用 |
| POST | /api/v1/background/executions/{id}/cancel | 带 request_id；202 为已受理而非停止完成，已终态返回 200 |
| GET | /api/v1/background/artifacts/{id}/download | 受控产物下载，Content-Disposition: attachment，nosniff |

统一错误：404 not_found；409 version_conflict/key_conflict/invalid_transition/file_changed；422 invalid_arguments/invalid_time/unsupported_schedule；503 capability_unavailable。持久化损坏返回 500 与安全错误码并记录诊断，不返回“无记录”。查询 scope/job 不匹配拒绝，不能用别的 execution_id 控制运行。

新增 `frontend/src/BackgroundTasks.tsx, BackgroundTaskDetail.tsx, useBackgroundTasks.ts` 及对应 tests；App 的 ActiveWorkspace 增加 background，菜单“后台任务”。深链 `?workspace=background&job=<id>&execution=<id>`。列表显示标题、安排状态、下次时间、最近执行；详情显示目标/资料/来源/可选事务、执行时间线、结果、文件、停止安排和停止当前两个明确按钮。结果支持现有 Markdown 渲染，不执行 HTML。缺失来源仅提示“来源已删除”。

首版不加复杂任务编辑器：详情提供通知切换、停止安排、停止当前与归档；时间和完整目标编辑统一通过自然语言工具/API，避免再实现一套日历表单。创建由两个聊天入口及 API 完成。页面首次/窗口聚焦刷新，详情有 queued/preparing/dispatched 时每 2 秒轮询；列表打开期间每 5 秒刷新（未来定时任务可能自行启动），离开页面停止轮询。不新增后台步骤流接口或 WebSocket，本期展示执行级状态与产物即可。

移除子运行伪会话后，工作台已有的父子步骤观察不能失效：复用现有 RunWatchService（运行观察服务）与 SSE，增加 `/api/v1/runs/{run_id}/events` 的只读入口，服务端读取 scope/父链核对当前本地应用访问条件，不接受客户端自报 scope 授权。既有 session events URL 保留适配；前端委派链接改用子 run_id。后台 scope 的 resume/approval/abandon 必须在现有通用 Web 控制入口拒绝 `unsupported_background_control`，本期只允许后台 cancel 接口，避免用户绕过 #67 边界；内部提交补偿与正常同进程子运行唤醒不受此限制。

## 8. 通知与事务关联

普通任务完成/partial/failed/expired/interrupted/needs_attention 各次结算只生成一条站内通知；用户主动 cancelled 不弹系统通知，但保留站内记录；superseded 只留执行历史，不生成通知。周期 each 每次结果通知，silent 只保存站内记录。queued 不通知。已领取执行按冻结 notification_mode 交付，修改仅影响后续；消息明确区分部分完成与失败，不把模型完整性当事实准确性。

v7 在 notifications 增加 kind=`background`、`background_execution_id`（唯一可空外键）、`deliver_after`；扩大现有 kind CHECK，迁移时保留所有旧 ID/成员/投递记录与约束。后台通知不要求 notification_members 中存在事务成员；关联事务仅用于跳转。产物索引先按成功账本回执幂等补齐；业务执行 settle、结果保存和通知插入同一 SQLite 事务，结算时再次核对产物归属，唯一 execution_id 保证补交付不重复通知。

站内立即可查；Windows 系统通知复用既有 dispatcher、渠道接受状态及失败处理。按现有用户联系时段计算 deliver_after，沿用应用时区；已配置用户时段优先，无设置默认 09:00—20:00。silent 不创建系统投递。后台通知点击深链进入后台执行详情，不固定进入助理。现有提醒/跟进通知不改变语义。

联系窗口读取 `assistant_contact_preferences` 并复用 `earliest_contact_at` 的窗口计算，后台完成不是“用户明确要求此时联系”，不能凭执行时间绕过窗口。待投递时重新校验当前窗口，偏好变化只推迟系统投递，不隐藏站内结果。

v7 通知重建须保留 `notification_members`、`notification_deliveries`、`followup_checks.notification_id` 和 `assistant_input_links.notification_id`。采用独占迁移连接，开始事务前关闭该连接 foreign_keys，BEGIN IMMEDIATE 内复制旧 notifications 到 notifications_v7、原名 DROP 后 RENAME（不先重命名旧 notifications，避免引用被改指向临时表）；保留所有旧列、CHECK 与索引，补 background 目标约束，foreign_key_check 无违规后设 user_version=7 并 COMMIT，再启用 foreign_keys。任何失败 rollback 并恢复连接设置；禁止在事务中执行无效的 foreign_keys=OFF 或忽略外键检查。

具体修改现有 `SqlitePersonalTaskRepository._initialize_sync` 的外层事务入口：先读取版本并在需要迁移时关闭连接外键，再开始迁移事务；不能在它已执行 BEGIN 后调用内部 helper 关闭外键。正常业务连接仍始终开启外键。等待审批通知通过 `record_execution_attention(execution_id,title,body,now)` 独立短事务幂等插入；最终 settle 更新同一通知内容并保留投递记录，已经弹过待处理通知的不再追加完成弹窗，详情展示最终结果。

删除事务只清空 job.task_id，既有执行快照保留当时标题与关联标识；停止/完成事务不自动停止独立后台工作，界面提示还有关联安排并提供入口。这个选择保持“关联不是所有权”，不引入隐式级联执行取消。删原会话同样不删除后台工作或产物。

## 9. 迁移与兼容（必须随本 PR 完成）

### 9.1 运行文件迁移

新增离线命令模块 `dotclaw.runtime.migrate_storage`，使用项目解释器运行，参数 `--config <path> --check | --apply`。应用迁移期间必须停止；正常启动若检测旧目录尚未迁移且存在旧运行，明确拒绝开启新调度并提示命令，不双写运行存储。

1. 校验旧 Session 根、目标 Runtime 根不嵌套，扫描合法 session.json 与 agent_runs，枚举全部 run_id/父子关系/审批；重复 run_id 或损坏文件直接失败。备份旧目录和业务 SQLite，输出 manifest 与计数/hash。
2. 向目标同卷 staging 目录复制运行目录，不先删除旧文件。旧原始 JSON/JSONL 和 ContextVersion 字节保留，避免破坏历史 hash 和工具证据。每个 run 旁写 `legacy_binding.json={schema_version:1,session_id,scope,projection_session_id,profile,execution_binding,profile_source}`；后三项补齐规则见下文，profile_source 只允许 run_policy/configured_legacy_plan/null，profile 为空时来源也为空。真实历史子会话保留其投影关联。
3. scope 映射：普通会话 session；固定助理聊天 assistant；origin=assistant_followup 的根运行映射 assistant/followup:check_id；已有委派关系保留 parent/root，历史上下文各自映射，绝不把父子锁归并为同一个 context_id。跟进 check_id 必须来自合法 origin，缺失不猜测。
4. 将审批及运行级控制文件复制到对应新存储布局；索引以 run_id/审批 id 重建，保持 ID 不变。校验旧→新每个运行的消息、事件序列、账本、父子和检查点引用均可解码。
5. 写迁移完成 manifest，原子发布 staging 为 runtime 根；若已有完成 manifest，重复 apply 仅校验不覆盖。失败保留 staging 诊断，应用不接收半完成目录。

新归属格式按文件契约区分：run/checkpoint/messages 等现有 `version=4` 容器升级为 `version=5`；原先没有统一容器版本的审批、取消、提交意图、事件、冻结请求和工具账本增加顶层 `storage_version=5`，只由存储编解码层处理。工具账本已有 schema_version=1/2 表达工具记录语义，保持独立，不能拿该数字识别运行存储版本。旧已哈希 ContextVersion 及历史事件字节不重写。新归属载荷必须含 scope；旧容器只经 adapters/legacy_codec.py 与有效迁移映射读取，不以缺少 scope 自动猜测归属。

唯一 legacy decoder 利用 legacy_binding 将旧 session 字段映射为 scope；历史冻结请求（包括跟进 SQLite 中 request_json）走同一解码入口。跟进可能已冻结请求但尚未创建 Run，此时从受信 check 记录的 check_id、请求 origin 和真实 run_id 交叉核验，传入 assistant/personal/followup:check_id 映射，不要求不存在的 per-run binding，也不为此创建空运行目录。保留既有 lease_id（请求尝试关联标识）的值与跟进校验，不能把它当作运行锁或归属；本期不做无关删除。不得全文替换用户内容、来源 URL 或已哈希上下文 payload。旧 ContextVersion 证据可保留旧术语，运行时 owner_key 从映射重建，不用旧 session 标识执行权限判断。

旧请求缺少 profile，兼容解码必须由可信调用方显式提供 RunProfile 和可空 ExecutionBinding，codec 不自行选身份或补默认策略。已有 Run 的旧 prepared_request：迁移组合根读取旧 run.policy 中 system_prompt、max_iterations、allow_model_fallback（旧普通策略省略该值明确表示 true），保留原策略/工具快照；context_slots 取已持久化活动上下文的槽清单，无活动上下文才按迁移配置的同身份槽计划确定，记录来源为 configured_legacy_plan，不声称旧文件已经冻结该值。把补齐的 profile 写进 legacy_binding，不修改旧请求字节，文件适配器用它解码旧 prepared_request。缺少必要策略或配置身份时明确拒绝该恢复请求，不使用空 profile；只有回看终态且没有旧 prepared_request 的记录无需补齐 profile。

尚未创建 Run 的旧跟进请求，由跟进适配器按冻结检查的 schema_version 调用既有 followup_system_prompt，显式构造无工具、单轮、禁止 fallback 的 profile，仍核对原 lease_id/check/run 身份。旧工作台执行绑定为 None，沿用已有策略与当前全局权限校验；旧跟进绑定显式零工具。上述兼容转换在适配边界完成，新请求始终提供完整 profile。

迁移配置的槽来源是既有 `.dotclaw/agentConfig/<agent_id>.yaml` 中 context_slot_ids 与 `build_context_plan_from_registry` 合并的默认 Owner 计划，应用旧 provider 的助理/普通槽筛选后保存结果。不新增 owner_configurations 配置或迁移插件，也不执行槽内容提供器。无该身份配置且无可用冻结槽时才拒绝恢复，不能把“没有活动 ContextVersion”本身视为不支持迁移。

迁移期间不升级原 JSON 容器，仅原样复制并生成映射。后续正常追加消息或更新控制文件时可用标准 JSON 序列化写新格式，保持既有 ContextVersion 内容、规范化序列化与 hash 不变，不重新计算历史 hash；原文件的精确字节保存在迁移备份中。不建立 JSON token 替换或保留缩进的专用编辑器。

已有完整成功/取消提交意图且没有 prepared_request 的运行只需补交付，不再调用模型，即使摘要尚未写成终态也不要求补齐 profile；必须先严格核验提交意图，不能仅凭文件名存在跳过损坏校验。重复 apply 校验正常运行后的目标时，允许保留旧事件字节前缀后追加新格式事件；检查点/提交意图仅在运行已终态且无未提交引用时允许按既有清理协议消失，运行与消息事实不能因此忽略缺失。

混合历史文件读取由上述文件级版本契约判别；首次更新某份控制文件时写新归属格式，不能强制重写所有历史载荷。旧成功/取消意图必须按对应 legacy_binding 解码并在新目录补提交，保持真实会话投影幂等。旧非终态工作台运行保留手动恢复能力；旧跟进检查按既有恢复策略，经新 scope 适配继续处理，不改其业务重试承诺。

回滚：新应用尚未写入前可还原备份并使用旧版；新应用写入后不能直接启动旧版读取新目录，必须停服恢复整套备份，明确丢失备份后新增数据。无逆向迁移承诺，不能静默切回旧目录。

### 9.2 数据库与入口兼容

v6→v7 同一事务创建表、通知约束迁移和索引校验；版本 0..5 沿用已有升级到 6 再到 7。迁移失败 rollback；标记 v7 但缺表/约束拒绝启动，不自动补洞。旧 assistant_requests/session_id 等对话业务列保留，因为其仍是交互记录，不是运行归属；固定助理对话本期继续存在，不等于后台仍依赖它。

旧会话 HTTP 请求/响应保持 session_id 契约，在 bootstrap/session_interaction 和 Web 适配 scope。会话删除：仅清理投影明确属于该真实会话的运行，不能按 source 链接删除后台任务；后台运行及通知使用新 API。Trace/Eval 读取改为 run_id+scope，旧导出 fixture 保留显式兼容解码，不复活历史废弃模块。

## 10. 完成条件与已知边界

实施与验收方式遵从 plan §1 的最新用户授权：执行动态回归和隔离端到端验证。下述行为与前述测试要求均为验收契约；实际结果与未验证项分别记录，相关日志只存已忽略的 `.agent-work/pa5-background/`。

必须覆盖：两入口、三归属、三时间模式、两进展模式、可空事务、原会话删除、关闭网页、失败/过期/停止、子运行权限、文件冲突与产物、跨存储故障注入、旧运行迁移和已有工作台恢复。具体用例编号与阶段门槛在 plan。

本期不承诺跨进程安全、任意工具副作用 exactly-once、崩溃自动续跑、模型结论正确性、任意文档格式或自动事件依赖。单实例业务去重与运行提交恢复必须验证，不可用这些限制规避已确认功能。没有待开发者自行选择的关键模型；若实际代码与本文契约冲突，提交具体证据并原地修订文档后实施。

### 运行结果的不存在边界

RunResult（运行结果）始终表示一个具备确定 scope 的运行，不允许为了返回错误制造空 run_id 或虚构 scope。resolve_approval 找不到审批记录时抛 LookupError（查找失败），Web 在开始 SSE 前预查并返回 404 not_found；协调层仍保留该检查，其他调用方显式处理查找失败。审批存在但关联运行缺失属于存储不一致，抛现有 RunPersistenceError（运行存储错误），不得降为404。对其他运行入口同样区分不存在与已有运行失败，不将 scope 改成可空。

会话删除的仓储接口固定为 RunRepository.delete_projected_run(session_id, run_id)：不存在幂等返回；核对真实projection_session_id及完整终态（无成功/取消提交意图）后删除该运行目录，内存实现同步删除事实。应用层持该会话scope编辑锁，按projection_session_id枚举全部运行并先检查全部可删除，再删除对应审批、逐个运行、最后会话目录与缓存；中途失败允许重试，不因会话目录不存在跳过统一运行根清理，不级联无投影子运行或来源关联后台任务。

运行观察响应保留child_run_id表示当前等待目标，新增child_run_ids按持久delegation_submitted事件去重列出全部已提交子运行；前端父步骤内可展开各子运行，调用通用run events并在折叠/卸载时中止观察，终态父运行也可回看已完成子运行。

### 阶段4持久交付与运行观察接口补充

- `BackgroundJobSnapshot`（领取任务快照）固定为 `job: BackgroundJob, task_title: str | None`；JSON为 `{schema_version:1,job:{完整任务定义},task_title:...}`。`BackgroundExecution.job_snapshot` 改为该值对象或 null；严格拒绝未知字段，恢复只能解码持久快照，不能查当前任务补缺字段。
- 用户详情 `get_execution` 仍返回 `ExecutionDetail | None`；新增内部 `load_execution_record(execution_id)->BackgroundExecution|None`、`list_unsettled_executions()->tuple[BackgroundExecution,...]`、`list_due_job_ids(now)->tuple[str,...]`。后两者仅供协调扫描，读取无副作用。
- `enqueue_due_job(job_id, now, startup)->BackgroundExecution|None` 在一事务重读安排、过期/停止状态，合并queued并推进游标；`claim_execution(job_id, now)->BackgroundExecution|None` 只领取该job唯一queued，冻结任务/标题/epoch/前次进展引用和截止。全局容量由唯一tick持锁计算；SQL唯一约束守住job并发。
- `save_execution_request(execution_id, request_json, request_hash)->BackgroundExecution` 只接受preparing，已保存相同请求幂等返回，不同hash拒绝；`mark_execution_dispatched(execution_id, started_at, timeout_at)->BackgroundExecution` 只接受preparing且有请求，再次相同提交返回现有事实。所有操作以预期状态条件更新，不覆盖已settled。
- `request_execution_cancel(execution_id, reason:StopReason, now)->BackgroundExecution` 供tick持久化首因，复用用户取消相同事务规则但不伪造用户operation回执；既有record_cancel用户入口仍保留幂等回执。
- `settle_execution(execution_id, outcome, result:ResultEnvelope|None, error_code:str|None, error_message:str|None, now, blocked:bool)->BackgroundExecution` 同事务保存结果、校验当前执行产物ID、更新job生命周期/阻塞引用及执行通知。通知在该仓储连接中直接写既有表，不调用另开事务的NotificationService。重复同一终态仅返回，不覆盖已有结果；不同结算拒绝。等待审批以 `record_execution_attention(execution_id, title, body, now)->None` 创建/更新同execution唯一通知，终态沿用同条。
- 每job短锁由既有 `BackgroundService.job_lock(job_id)->asyncio.Lock` 持有缓存，服务的create/update/stop/archive/cancel和协调器共同使用；协调器注入同一service，不另建锁管理器。调用关系禁止重入：持锁协调器只调用仓储/Runtime适配器，不调用会再次取锁的公开service写方法。create已生成ID后在写入前取得该锁。取消先从持久执行取得job_id，再持对应锁重读操作。
- 复用既有 `BackgroundRuntimeAdapter`，不再增加RecoveryPort或恢复服务。适配器的 `inspect(run_id)` 返回单运行事实，`children(run_id)` 读取持久子运行；后台协调器的 `_inspect_tree` 组合根及持久子树，根不存在返回空。`RunInspection`（单运行事实快照）字段固定为 `run:AgentRun, messages:tuple[RunMessage,...], cancellation:CancellationRecord|None, events:tuple[RunEvent,...], ledger:ToolCallLedger|None, has_driver:bool, pending_operation_count:int, pending_success:bool, pending_cancel:bool, active_operation_count:int`。这是只读观测，不是第二份可写运行状态。
- Runtime适配器从组合根注入现有RunRepository、RunCoordinator、CancellationService和ToolRecoveryService；必要时在RuntimeServices公开后两项，禁止取协调器私有_engine。每个单运行观察持该run既有取消gate；不跨树持多把gate，也不在gate内等待模型。`recover_commits(run_id)->None` 仅按原协议恢复已保存工具投影/成功/取消提交意图；无持久意图不做恢复，禁止调用resume或发工具。恢复后重新inspect再决定，不凭调用成功推断清理完成。

- 后台根运行来源使用 RunOriginKind.SCHEDULED='scheduled'，reference_id必填且等于execution_id；immediate/scheduled/catchup/coalesced仍由后台执行trigger_kind区分，不强塞进Runtime枚举。旧user/assistant_followup序列化语义保持，旧文件不补scheduled。
- RunCoordinator新增is_run_driving(run_id)->bool纯读查询，统一驱动登记以真实run_id为键（包括submit/start_prepared/resume），仅返回存在且未done的Task。RunInspection.has_driver取该查询与CancellationService.has_driver的或，覆盖已经登记调度但尚未进入引擎的窗口；active_operation_count 只计未结束的操作任务，用于并发槽与等待；pending_operation_count 保留已退出但清理失败的句柄证据，结算 needs_attention 并只阻塞本安排，不永久占全局槽。

- 新增只读latest_failure_execution(job_id, context_epoch)->ExecutionDetail|None，按settled_at,id倒序选同job/epoch已settled且outcome为failed/interrupted/needs_attention的最近记录；只把该记录ID、状态、安全error_code/error_message加入请求，不带历史正文。单job唯一活动执行使preparing期间不会新增其它活动轮次的失败；查询在构造首次冻结请求前、同job锁内进行，request保存后禁止重查替换该输入。无需增加快照字段或分页遍历。

- artifact_exists_for_execution(execution_id,artifact_id)->bool供结果解析只读核对产物归属；settle_execution同事务还需对result.artifact_ids核对background_artifacts.execution_id精确等于本次执行，不能仅信预查。子产物在阶段5按根execution登记，不把其他轮次artifact_id冒充本轮结果。

- background通知deliver_after=null表示silent（仍可站内读取），非空表示最早系统投递时间；native候选/领取/手动重试均核对非空且<=now。其他通知kind原有null语义不变，不能用全通知统一非空条件误屏蔽提醒或跟进。

### 阶段 5 最小产物交付接口补充

不扩展通用工具账本格式或新增工具恢复框架。save_artifact 以 NO_AUTO_RETRY/PRESENT 执行写入，返回严格 JSON 产物回执；Runtime 按既有流程将 output 保存为成功工具结果。后台协调在运行树退出驱动且完成未决提交补偿后、业务结算前读取这些可信账本结果，核验文件并幂等补 SQLite 索引。索引不在 handler 内抢先写入。落盘后、结果入账前崩溃仍为未知效果，不自动重写；不声称覆盖这一不可原子化窗口。

回执版本1固定包含 schema_version、artifact_id、execution_id、relative_path、display_name、mime_type、size_bytes、sha256；身份由工具上下文定位根运行及其执行，不接受模型指定 execution_id。仅消费工具名 builtin.background.save_artifact、成功账本状态及匹配根执行的回执；同一 artifact_id 多次成功写入按 observed_at、run_id、call_id 选择最后回执，旧版本不重复补交付。产物记录 created_at 取该持久结果 observed_at，重试不取当前时刻。文件缺失/变化返回 artifact_unavailable，不能重写；仍有活跃驱动时不凭暂态文件差异提前结算失败。合法部分产物可保留。

新增 BackgroundArtifactService（产物验证与索引交付服务），位于 background/artifacts.py，负责按根运行定位执行、构造/验证回执、核验与登记、按 artifact_id 安全读取下载内容。共享 FileAccessGuard（文件观察版本与短路径锁）在工具组合根仅创建一次，经 ToolExecutionContext 注入全部文件工具；普通工作台与后台共用路径锁。业务产物索引接口固定为 find_execution_by_run_id(root_run_id)、get_artifact(artifact_id)、register_artifact(artifact)，分别返回可空 BackgroundExecution、可空 BackgroundArtifact、BackgroundArtifact；登记相同版本幂等，活跃执行可按较新的持久证据更新，已结算执行禁止变更版本。不额外创建产物数据库或证据文件。

save_artifact 的相对路径必须在工具预检阶段按冻结 artifact_root 解析，再经过既有 workspace.write 策略；handler 使用同一个解析结果。执行绑定的 workspace 根与当前全局根均须允许目标；绑定工具名单、当前身份与全局许可取交集。执行器重建上下文不得丢 scope/execution_binding/root_run_id。文件工具拒绝后台修改其它执行的产物目录；本执行已结算后也禁止写。下载读取先验证索引归属与原始字节 hash，返回数据及登记元信息，由阶段6固定 attachment 响应，不直接暴露任意服务器路径。

### 阶段 6 页面查询投影补充

GET jobs 的列表 items 在 BackgroundJob 原有平铺字段上追加 latest_execution（可空 ExecutionSummary：id/state/outcome/created_at），由仓储只读聚合，不要求前端逐任务额外查询。领域 BackgroundJob 不保存第二份执行状态。执行详情追加可空 raw_final_text，从 Runtime 最终消息只读读取，供非法结果格式时查看；不复制到 SQLite 错误正文。运行状态、取消状态、审批和子运行引用同样只读投影，查询不得启动或补偿运行。前后端精确对接字段以该含义落实到 background_schemas.py。

后台通知延期投递：浏览器沿原5秒通知轮询另读 GET /api/v1/notifications/background-pending?limit=100，返回 {items: NotificationResponse[]}，不依赖新增通知ID游标。候选只包含未读、未失效、已到 deliver_after 的 background 且没有既有投递记录；原生已启用时返回空。查询不认领，原 claim 事务再次检查当前窗口；changes 仍更新站内列表，但 background 系统投递只走 pending 候选，旧提醒/跟进不变。原生实际发送前若发现窗口已推迟，以精确 claim_id 与 attempted 状态撤销尚未发送的本次认领并推迟 deliver_after，留待下轮；不重发 accepted，不把延期标为永久 skipped/failed。
