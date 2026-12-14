# PA7 开发计划

2026-12-14，基于 PA6 收尾版本 `097450a` 分三个阶段开发。行为契约以 [spec.md](spec.md) 为准。三阶段代码分别见 `16f0fa4`、`8dc5f43`、`e1fb280`。下文保留设计与实施步骤，实际动态验收及后续修复见[第 8 节](#8-动态验收记录)。

## 1. 目标和交付边界

用户从统一助理入口委托工作，授权内自动交付，特殊操作可介入，重启后能在原工作上继续。改动一建立 RBAC（基于角色的访问控制）和角色卡常驻工具的独立配置，改动二交付 #67，改动三接入前后台通用工具发现。先按旧有效集合迁移常驻配置，待发现入口可用再精简常驻工具，避免过渡期间丢失能力。

**交付范围**　三个改动都属于本期，使用原有个人事务数据库、运行存储、工具注册表和调度器。最终用 A 至 J 验收。测试在隔离数据上完成，不拿用户原稿做覆盖实验。

**先不做**　自然语言生成权限、每份委托新增授权字段和资料确认页、角色继承与多角色合并、权限管理页面、语义检索、专项性能评测、外部副作用调查。以下细节是首版实现选型。

## 2. 开发前先锁定行为

- 从实际开发基线复核 `git status`、数据库版本、默认与 Docker 配置、注册表和控制路由。记录旧身份有效工具集合与资源规则，作为迁移对照。
- 用隔离宿主和受控模型复现保存产物触发普通写审批、关闭服务丢失等待、父运行等待子审批。按下面契约在对应改动中补测试，复用现有夹具、SQLite 与临时文件。

| 调用方与能力 | 输入和输出 | 约束 |
| --- | --- | --- |
| 宿主解析 Agent 权限 | 受信 agent_id → 唯一权限角色 → 工具和资源规则 → 有效授权 | 角色卡只提供常驻偏好，多个 Agent 可共用角色 |
| 后台服务登记委托 | 沿用目标、constraints、input_refs → 已有委托快照 | 指令交给执行者，资料引用按现有接口校验，均不产生权限 |
| 后台协调器观察运行树 | 执行 ID → 可选控制、真实待批调用、恢复依据及阻碍 | 只读，不消费审批。按持久父子关系定位，无法证明归属时拒绝 |
| 后台控制交给运行协调器 | 原运行 ID 或审批 ID、决定 → 持久决定与后续运行事实 | 同一调用只裁定一次。已执行的写入不重放，已取消不复活 |
| 前后台模型动态发现和加载 | 用途查询 → 已授权的非常驻候选 → 按名称加载 → 下一轮可见定义 | 只改变本次可见集合，不能修改 RBAC、常驻配置或审批要求 |

## 3. 改动一 · 身份权限与新产物预授权

**目标**　允许一次配置后自动生成报告，原稿写入仍需本人决定。后端模块路径相对 `src/dotclaw/`，配置、测试和前端路径相对仓库根目录。

- `config/settings.py`、`config.example.yaml` 增加 `rbac.bindings: dict[str, str]` 与 `rbac.roles`。每个角色只有 `tools: list[str]`、`rules`（资源策略名映射到 `allow / ask / deny`）。示例绑定 `personal-assistant → assistant` 和 `background-default → worker`。先按 §6 迁移旧有效权限。未知工具名不激活，报告配置问题。缺少运行身份的唯一绑定、引用不存在的角色或非法规则时启动报错。
- `bootstrap/application_host.py`、`bootstrap/_host_components.py` 在注册完成后统一解析并注入权限，删除按身份另读策略和失败回退。`agent/identity.py`、`.dotclaw/agentConfig/` 只用 `default_tools` 表示常驻。替换助理、后台原始 YAML 和内置默认身份的旧白名单检查。保留工具注册完整性校验。未获授权的常驻项给出诊断并排除，空列表不展开。
- `runtime/adapters/agent_policy_resolver.py` 在 `policy_data.tools` 保留冻结授权定义，另存 `default_tool_names` 与执行时适用的全局和角色资源策略快照。`tools/policy.py`、`tools/executor.py` 预检与实际执行共用规格 §4.1，批准不覆盖拒绝。`context/provider.py` 只给模型传入已授权常驻项。未启用工具槽的受限运行清空可调用集合。
- `background/runtime_adapter.py` 的 `build_request` 复用现有工作根、产物根与工具绑定。`orchestration/runtime_delegation_adapter.py` 和 `context/provider.py` 以父授权上限与子角色的业务工具交集决定可委派对象，不能拿父常驻项代替。无目标时隐藏委派。普通助理登记委托走宿主后台身份，不套用子委派交集。
- `background/schemas.py`、`prompt.py` 和助理工具描述注明 `constraints` 只作指令、`input_refs` 是资料引用。沿用 `service.py` 的工作区与登记校验，读取旧产物核实摘要。保留原登记、更新、快照和请求摘要格式，不解析“不要联网”等表述，不增加任务权限表。
- `tools/decorator.py`、`capability.py`、`policy.py`、`executor.py`、`background_artifact_tool.py` 实现规格 §4.2。把专用新建映射至实际产物目录下的文件写资源，不能落入无资源放行。全局和角色双开才可豁免全局普通写 ask。保留显式审批命令、路径禁令和拒绝优先。`_write_receipt` 排他创建，重名冲突不得覆盖。`tools/builtin/file_tool.py` 禁止后台普通写工具触碰托管产物目录，其他普通写至少 ask。
- 在 `tests/tools/`、`tests/runtime_v2/test_tool_executor_adapter_policy.py`、`tests/background/` 验证单角色共享、错误绑定、全局拒绝、单边开启、两边开启、禁用、子委派、撤权后恢复、升级不追授、同名竞争、越界链接和旧产物只读。

**过关条件**　相同权限角色可配置不同常驻列表，不改变有效授权。常驻配置不能让未授权调用通过。显式开启受限预授权、普通写仍为 ask 时，指定材料生成两份不同新报告零审批。原稿写入仍挂起，未授权路径被拒绝。旧配置迁移前后权限等价。此时用户处理挂起由改动二交付。

## 4. 改动二 · 后台接管与恢复

**目标**　等待审批不丢失，安全中断能继续，需要用户处理的操作可从助理完成。建立下列接口后再接页面。

| 拟改接口 | 主要字段与返回 |
| --- | --- |
| `background/service.py` 的 `get_execution(execution_id)` 和已有 GET 详情 | 追加 `controls[]` 与不可操作原因。每项返回 `action, run_id, target_version, summary, expires_at`。审批附 `approval_id, call_id` 及用户可见的目标与变更预览。完整预览仅用户详情接口可取，通知和模型查询只给摘要 |
| `POST /api/v1/background/executions/{id}/approvals/{approval_id}` | 仅界面传 `request_id, approved, target_version`。由服务端从原运行树核对实际审批、调用和版本 |
| `POST /api/v1/background/executions/{id}/resume` | 传 `request_id, target_version`。新工具 `builtin.background.executions.resume` 使用同一服务，请求 ID 取运行与工具调用的稳定幂等键。仅允许继续可安全恢复的原运行 |
| 已有 cancel、查询和 jobs.create | 停止沿用原入口。已完成后想修改时通过 `input_refs` 关联旧产物，新建委托，不重开旧执行。不提供效果未知调用的重试入口 |

受理返回 202 和 `request_id, execution_id, status, reason`，详情可查最新处理结果。相同请求返回原回执，目标不存在返回 404。相反决定、过期卡片、状态或内容变化返回 409 并刷新。受理后发生变化则记为失效，不能把“已受理”显示成“已执行”。

- 把 `coordinator.py` 的 `_inspect_tree` 移到 `background/runtime_adapter.py`，用现有 `inspect`、`children` 只读汇总父子、审批、工具账本、检查点和驱动。宿主将同一只读入口交给详情查询和协调器。构造 `target_version` 时审批取执行、运行、调用、审批和操作键摘要，继续取执行、运行、`checkpoint_id`、`checkpoint_sequence` 与 `tool_ledger_revision` 的摘要。查询、受理、领取均重算，禁止客户端指定运行归属。
- `background/repository.py`、`sqlite_repository.py` 按 §6 持久化请求。安排短锁内校验和原子领取，登记驱动后释放锁，模型执行不占数据库事务。先查相同请求，再校验最新目标。崩溃后查实际决定、账本与驱动，已裁定补回执并按原检查点接续，未裁定重新校验，不能覆盖原决定。
- `coordinator.py` 的 `_reconcile` 严按规格 §5 顺序处理，根与子共用并发配额。通过 `runtime/application/run_coordinator.py` 驱动。仅协调器通过 `recover_commits` 补提交后重读运行树，GET 不驱动也不补提交。仅当检查点与原运行、上下文和账本一致，且下一步是调用模型或内核明确允许继续的工具步骤，才展示继续。新决定只调 `resolve_approval`，其内部已继续运行。其他可安全续跑的中断（含已裁定但未驱动）调 `resume_run`。子运行结束只调 `resume_delegation(child_run_id)` 接回。父级 `WAITING_CHILD` 先查子事实，不直接当成不确定写入。每次只派发一个驱动。
- `tools/executor.py` 在后台普通写的 `approval_operation_keys` 中加入规范目标、`file_access_guard.py` 保存的原读取摘要（新文件用不存在标记）和拟写字节摘要。沿用 `runtime/application/tool_recovery.py` 的 `wait_approval` 存入调用账本。后台详情从冻结调用生成预览，`engine.py` 在批准后预检和实际执行时，将账本原键通过调用参数传给执行适配器。`tools/builtin/file_tool.py` 持路径锁比对原键、实际文件和拟写内容后落盘。重启不得用新读取版本替代原键。扫描发现无依据、撤权或内容变化时，复用工具账本提交路径使该次待批失效并落 `NOT_STARTED` 结果，不能冒充用户拒绝或改写已有批准。新调用须重新审阅。
- `background/coordinator.py`、`scheduler/reminder_scheduler.py` 与宿主关停共用安全停驻名单，分别在 `stop` 和 `runtime/application/run_coordinator.py` 的 `shutdown` 跳过这批后台运行与父链。停止领取后先识别实际驱动、未决写和清理，不能把它们当安全停驻。等待以实际待批时刻起算，退出时同一事务顺延 `timeout_at` 并清空等待起点，重启按原记录计算。硬截止或单轮 TTL 不顺延。
- 协调器通过 `background/sqlite_repository.py` 列出有 `blocked_execution_id` 的安排并复核运行树。仅当旧执行的未决效果已由本地账本核清、无驱动和待清理项，才在事务内匹配原阻塞 ID 清空该字段，不改旧结算。缺检查点但无未决效果只结算中断。仍未知时显示人工核实，不提供强制解锁。
- `channel/web/background_routes.py`、`background_schemas.py` 和 `tools/background_tools.py` 接入查询与控制。保留通用路由拒绝后台控制。`assistant/history/work_refs.py` 识别真实查询和继续回执，助理响应复用该提取逻辑，对话响应仅在唯一定位时附 `background_execution_id`。列表有多个对象先澄清，禁止把模型正文中的 ID 直接当控制目标。
- `frontend/src/` 的 `api.ts`、`BackgroundTaskDetail.tsx`、`AssistantWorkspace.tsx`、`NotificationCenter.tsx` 共用 `BackgroundExecutionControls.tsx`（后台执行控制卡）。后台通知保留详情入口，增加“在助理中处理”，按 `background_execution_id` 打开卡片并重新 GET，不创建跟进回复或伪造用户消息。支持预览、批准本次、拒绝、继续、停止和冲突刷新。按审批 ID 或终态更新同一执行的站内提示，新事件才重置未读，保留原渠道投递记录。
- 删除原“后台审批仅可停止”的界面说明和把所有无驱动执行直接结算的分支。保留不可恢复、取消、过期及旧终态的真实原因。检索 `driver_missing`、`delegation_unfinished`、`HOST_SHUTDOWN`、`后台运行本期仅支持停止` 核对各调用点，通用路由提示改为指向后台专用入口。

**过关条件**　通过第 7 节 A 至 F。测试扩展 `tests/background/`、`tests/channel/web/test_background_routes.py`、`tests/runtime_v2/` 及对应前端用例。用真实宿主与浏览器验证批准后关闭页面仍完成。

## 5. 改动三 · 前后台通用工具发现与按需加载

**目标**　前后台 Agent 都能在原运行中补充最初没有预见的工具。共用改动一的授权上限和工具注册表，按运行维护模型可见集合。具体行为见 [规格 §4.3](spec.md#43-通用工具发现与按需加载)。

- `tools/discovery.py` 实现规格 §4.3 两个入口。`builtin.tools.discover(query)` 返回非常驻候选。`builtin.tools.load(names)` 按名称逐项复核并返回三组结果。两者均不执行目标、不改变权限、不写独立加载表。
- `bootstrap/_host_components.py` 注册，`bootstrap/application_host.py` 装配。两个入口对个人助理和后台均授权并常驻。前台先常驻历史搜索、读取、事务查询、后台登记和执行详情，后台先常驻文本读取和保存产物。其他业务工具按需加载。同步两端提示词，说明如何发现和加载。零工具任务保持为空，委派目标不能只共享这两个入口。
- `runtime/application/engine.py` 在构建上下文前从当前运行工具账本读取已完成加载回执，按 `run_id + call_id` 去重，只合并 `loaded`，通过 `runtime/application/execution.py` 的只读视图传入 `loaded_tool_names`。`context/provider.py` 在普通构建和 `replay_active_context` 两条路径都重算工具槽。重放仅刷新工具槽，保留其余冻结内容。变更时记录新的上下文版本及哈希，不覆盖原版本。按运行和可见集合隔离缓存，按实际定义核算预算。
- `runtime/adapters/tool_executor_adapter.py` 将本轮实际绑定名称与发现所需的授权上限分开传递。`runtime/application/engine.py` 按产生该响应的工具定义检查未绑定调用，不能因同一响应先加载就放行。`tools/executor.py` 继续检查资源和审批。`assistant/entry_service.py` 和 `assistant/history/context.py` 按首轮常驻定义预留预算，`context/ports.py` 移除角色卡旧授权字段。
- 扩展 `tests/tools/`、`tests/runtime_v2/`、`tests/assistant/`、`tests/background/`。观察实际模型请求和调用账本，验证首轮精简、无匹配、按名加载、混合批次、重复加载、同轮抢用、跨运行隔离、父子交集、压缩与重启撤权。无需成本基准或搜索调优。

**过关条件**　通过第 7 节 G 至 J，并复验 A、B、E、F。两端都能发现并加载 RBAC 已授权且未列入角色卡常驻列表的工具。无权工具即使列为常驻也无法使用。

## 6. 持久化与升级

- 配置迁移先按旧身份的真实有效工具集生成等价 RBAC 授权，将 `policy_rules` 的原有限制迁入相应角色。旧 `allowed_tools: []` 按原筛选规则展开当时有效的工具，保留原排除项，不生成永久通配授权。新 `default_tools: []` 始终表示无常驻工具。对比迁移前后的权限差异，新增继续、发现和加载入口按改动分批显式授权并单列核对。旧字段与新配置不得合并授权。
- 核对宿主、普通工作台、前后台、子委派、上下文和测试中的 `allowed_tools`、`policy_rules` 引用。切换后旧字段仅供迁移读取，运行时以 RBAC 为唯一角色授权来源。备份角色卡与授权配置，按同一版本切换或回滚。
- 改动一不改业务表。改动二在 `personal_tasks/sqlite_repository.py` 复用事务迁移，当前版本 9，未占用则升至 10。执行表增加可空 `approval_wait_started_at`、`auto_resume_version`，通知表增加可空 `background_event_key`。自动继续前先记录恢复位置，仅在模型或工具取得新进展后才允许下一次自动继续。站内提示键用 `approval:<id>` 或 `settled:<outcome>`，旧事件重复扫描不重置未读。
- 新表 `background_control_requests` 记录 `request_id` 主键、`execution_id` 外键、`run_id, action, approval_id, target_version, approved, payload_hash, status, reason, created_at, updated_at`。状态为 `pending → claimed → applied / stale / failed`。控制请求按执行和目标版本领取。继续已接收后若模型暂时失败，按运行事实重新展示继续，不回滚原回执。同一事务内校验请求 ID 和载荷，不同载荷冲突。对相同审批 ID 和决定返回原回执，反向决定冲突。相同恢复位置仅允许一个在途请求，暂时失败后允许用户以新请求重试。`applied` 表示运行内核已接收，不代表整件工作完成。原业务操作仍用旧操作表。
- 不改变委托快照格式。旧运行把冻结 `policy_data.tools` 同时当原上限与原常驻，再取当前权限交集，缺专用规则不得获得新免审。旧待批写入缺版本证据时禁止覆盖并说明原因。已结算中断不复活。
- 用隔离的旧库、运行目录和配置副本验证升级、重复启动、迁移中断与恢复。升级前一致备份，出现新写入后不得直接降级覆盖。数据库与运行文件分别提交，按执行 ID、运行 ID 和审批 ID 补齐，不能假设跨存储原子提交。

## 7. 最终验收

| 场景 | 必须观察到的结果 |
| --- | --- |
| A 日常交付 | 开启新产物预授权，指定资料生成报告，关网页后零审批交付，原稿不变。关闭专用授权恢复普通写策略。口头指令不改变已配置工具权限 |
| B 真正需要介入 | 两个同名安排经通知打开正确执行，先后两次审批与终态分别更新站内未读。批准一次写一次，拒绝零写。普通“继续”、已读、旧卡和无关消息均不能批准 |
| C 等待与重启 | 等待超过系统执行时限后仍可批准，正常关停和异常退出分别验证。硬截止和单轮 TTL 到期后旧批准无效。子运行审批后父运行只接回一次，等待不占其他安排的槽 |
| D 故障与竞争 | 同意与拒绝并发、取消与恢复并发、重复点击、原件变化、撤权、请求入库后断电、裁定后断电、写完未落账。无重复写，旧审批失效可解释，未知效果阻塞，本地证据齐全后只解除原阻塞 |
| E 运行恢复 | 同一安全位置自动继续一次，暂时失败可手动继续，终态仅补交付，缺检查点且无未决效果显示中断。无循环消耗模型，执行历史可查 |
| F 完成后修改 | 跨话题找回报告，唯一新委托引用旧产物并实际交付第二份，旧文件和旧执行保持可查。验证用户无需找会话或记 ID |
| G 前台发现 | 从历史追问转到设置提醒，首轮无提醒写工具，查找、加载后下一轮可用，只创建一次提醒 |
| H 后台发现 | 委托未预列目录工具，读资料后才需查看已授权附件目录。原运行动态加载并完成报告，无需重新登记或扩大授权 |
| I 权限与恢复 | 越权工具不可发现、加载或调用，加载后越界仍拒绝，需批仍挂起。混合请求只加载有权限部分，同轮抢用失败。压缩和重启后保留有效加载、剔除撤权项，其他运行和下个周期不继承 |
| J 常驻与授权独立 | 同一工具有权且常驻时直接可用，移出常驻列表后仍可发现和加载。撤销 RBAC 权限后，即使列为常驻，也不得出现在模型请求或发现结果中，按名加载及直接调用均失败 |

执行测试前先运行 `.venv\Scripts\python.exe -c "import sys; print(sys.executable)"`。后端用该解释器运行 pytest，前端按项目脚本跑受影响测试与构建。区分受控故障注入、真实模型语义和浏览器交互证据。涉及全局工具或运行恢复的改动完成后跑全量回归。提交顺序建议为权限及迁移、后台控制及恢复、通用工具发现与加载。每个改动带对应测试和配置说明，收尾记录实际通过项与未验证项。

## 8. 动态验收记录

2026-12-14，在 Windows 上分层验证。下表按证据来源记录通过的路径。受控模型用固定回复驱动真实工具和宿主。真实模型使用隔离角色、合成资料和专用预授权。浏览器使用构建后的页面和受控接口。三组证据分别采集。

| 场景 | 结果与边界 |
| --- | --- |
| A、B 日常交付与介入 | 真实宿主断开 Web 后生成报告，原稿未变。关闭专用预授权后恢复审批。同名任务在单并发槽下独立推进，连续两次审批与最终结算分别更新未读。旧卡、反向决定和原稿变化受阻。见 `tests/background/test_pa7_takeover_e2e.py`。 |
| C 等待与重启 | 超出软时限仍可接管，硬截止与单轮 TTL 到期后旧卡返回 409、任务按过期结算。正常关停和等待审批时隔离进程异常退出后均接回原审批。子运行接回使用受控运行树验证。发现并修复审批预检跨截止点导致误记中断的问题。 |
| D 故障与竞争 | 相反审批并发只有一次受理。取消先于恢复派发时不驱动执行。审批受理后、实际派发前异常退出，重启后原稿写一次。文件已替换、账本未更新时异常退出，重启后不重发，任务阻塞等待核实。修复了 SQLite 回滚日志导致启动预检失败的问题。裁定已持久化和解除阻塞的边界用受控账本验证。 |
| E 恢复 | 同一位置只自动继续一次，手动重试、恢复失败和终态处理见 `tests/background/test_controls.py` 与 `tests/background/test_execution_contract.py`。 |
| F 修改既有成果 | 受控模型跨话题找回旧报告，只引用旧产物创建新委托，核对两次执行和两个下载结果。真实模型另有一次明确提供执行编号的续办成功，未据此认定无编号跨话题语义已实测。 |
| G、H 前后台发现 | 受控模型完成从历史追问转为设置提醒和后台按需加载目录工具。真实模型初测出现多关键词无匹配、误把站内通知当作未完成工作。分别修复关键词匹配和通知职责说明后，`gpt-6.1-terra` 用原始无引导委托复验一次，后台 7 次工具调用成功，读取两份附件共 26 + 37 = 63 件，无审批，执行完成，下载与落盘字节相同，站内有 1 条关联通知。 |
| I、J 权限与常驻 | 授权、常驻、加载和实际执行分别检查。同轮抢用受阻，加载后仍受资源边界及审批约束，重启剔除撤权项。见 `tests/tools/test_runtime_tool_discovery.py`、`tests/runtime_v2/test_tool_loading.py`、`tests/background/test_host_identity_validation.py`。 |

**本机迁移**　先备份，再在副本验证，随后迁移 9 个身份与 v9 数据库。升级至 v10 后原有 45 张表行数一致，完整性和外键检查通过。保留普通写入审批，未给实际用户开启新产物免审。已有部署仍需单独配置权限。

**界面**　前端 186 项测试通过，生产构建成功，主包仍有体积提示。真实 Chrome 在桌面及窄屏下通过通知定位、过期刷新、审批、拒绝、继续与产物下载验证。修复子任务审批时执行历史与详情状态不一致。未串联真实浏览器、实际模型与真实用户数据，未验系统推送及外部发送。

**后端回归**　最终代码 `9ebae7c` 上使用项目解释器执行 `-m pytest -q -rs --tb=short --disable-warnings`，2160 项通过，4 项跳过，21 条警告。Windows 跳过 3 项 POSIX 信号测试，另 1 项因缺少符号链接权限跳过。另用本机真实目录联接将产物路径指向授权目录外，预检拒绝且目标无文件。此前出现过 HTTP 流取消等待超时和历史整理并发领取时 SQLite 锁等待失败，分别单测及最终全量未复现，未据此改动这两处逻辑。
