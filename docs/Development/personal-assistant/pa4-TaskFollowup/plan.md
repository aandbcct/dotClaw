# PA4 / #65 细粒度开发计划

日期：2026-11-27。按七个阶段实施并逐块提交，当前交付不创建 PR。最初按用户要求仅做静态检查；随后获得动态验收授权，已完成核心业务验证并修复实际阻断。各运行门槛及未覆盖项按实际证据分别记录，不能因局部通过而标记全部验收通过。实现与检查记录见 [verification.md](verification.md)。

产品基线：[scope.md](scope.md)。组件、字段、接口和行为唯一规格：[spec.md](spec.md)。本文件不另定义默认行为；实现发现冲突先修改对应规格条款，再更新任务。

## 1. 开发前约定与完成定义

- 当前规划工作区为 `feat/assistant`，本轮未改变分支。实施开始重新核对 git 状态、远端与 #64 基线，本期按用户要求继续在远端 `origin/feat/assistant` 对应的 `feat/assistant` 分支基线上开发，不合入 `master` 的合并提交。不得覆盖用户未提交修改。
- 修改范围只覆盖本计划列出的依赖；不借此重构整个 Runtime、通知平台或会话模型。
- 用户可见类名首次及独立表项中附中文解释，新增代码注释与文档使用中文。
- Windows 所有 Python/pytest/pip/项目脚本使用 `.venv\Scripts\python.exe`。每组测试前执行解释器核对；没有项目 venv 时明确报告环境缺失，不调用 PATH Python。
- 本期原生 Windows 部署；不编写独立宿主桥接进程，不修改 Docker 为 Windows 容器，不添加托盘或桌面壳。
- 完成以 spec §10 A01–A26 的可观察结果为准；规则测试、真实模型、真实系统通知分别记录，不能互相替代。

## 2. 文件所有权与新增清单

### 2.1 新增文件（职责固定）

| 文件 | 负责内容 |
| --- | --- |
| `src/dotclaw/personal_tasks/followup_models.py` | 来源、节点、安排、进展、检查及决定的不可变领域类型 |
| `src/dotclaw/personal_tasks/followup_rules.py` | 节点计算、窗口归一化、去重依据、确定性状态规则 |
| `src/dotclaw/personal_tasks/followup_repository.py` | v5 跟进表迁移/验证、借用连接、读写及原子检查应用 |
| `src/dotclaw/personal_tasks/followup_service.py` | 约定、反馈、停止、偏好、领取检查、结果提交 |
| `src/dotclaw/personal_tasks/native_notification_dispatcher.py` | 原生投递认领、状态回报、恢复窗口 |
| `src/dotclaw/assistant/followup_ports.py` | 唯一的检查运行端口与严格跨模块 DTO |
| `src/dotclaw/assistant/followup_runner.py` | 现有 Runtime 的受限运行适配 |
| `src/dotclaw/assistant/followup_coordinator.py` | 唤醒、领取、重试、重启 reconcile、停止生命周期 |
| `src/dotclaw/assistant/followup_prompt.py` | 仅后台判断的提示词与输出 JSON 契约 |
| `src/dotclaw/channel/windows_notifications.py` | Windows-Toasts 包适配、应用标识、URL 激活 |
| `src/dotclaw/channel/web/followup_routes.py` / `followup_schemas.py` | spec §7.4 路由及 HTTP 入参/响应 |
| `frontend/src/FollowupDetails.tsx` | 既有事务详情内的紧凑跟进区域 |
| `frontend/src/AssistantFollowupMessage.tsx` | 主动消息与引用回复条，不包含调度逻辑 |
| `tests/assistant/followup_testkit.py` | 可控时钟和运行端口 Fake，仅测试使用 |

不新增通用事件总线、连接器注册中心、人员管理、独立消息数据库、第二套运行引擎。

### 2.2 必须修改的现有边界

- 业务：`personal_tasks/service.py`、`repository.py`、`sqlite_repository.py`、`notification_models.py`、`notification_service.py`。
- 助理：`assistant/models.py`、`schemas.py`、`service.py`、`sqlite_repository.py`、`context.py`、`tools/assistant_tools.py`、`.dotclaw/agentConfig/personal-assistant.yaml`。
- Runtime：`runtime/domain/facts.py`、`domain/tool_recovery.py`、`application/dto.py`、`application/request_factory.py`、`application/engine.py`、`application/session_run_coordinator.py`、`adapters/agent_policy_resolver.py`、`adapters/run_repository.py`、`adapters/checkpoint_repository.py`、`adapters/session_conversation_projector.py`、`context/provider.py`。只修改 SYSTEM 触发来源、工具收缩、投影和恢复的必要接入。
- 装配：`bootstrap/application_host.py`、`bootstrap/session_interaction.py`、`scheduler/reminder_scheduler.py`、`config/settings.py`、配置示例和 `pyproject.toml`。
- Web：`channel/web/app.py`、`schemas.py`、`assistant_routes.py`、`notification_routes.py`、`notification_schemas.py`。
- 前端：`api.ts`、`types.ts`、`App.tsx`、`AssistantWorkspace.tsx`、`PersonalTasks.tsx`、现有消息提交调用方、`useNotifications.ts`、`NotificationCenter.tsx`。新增字段先完成类型，再修改调用方。

## 3. 阶段一：固定契约与原生技术验证

前置：产品基线已确定；尚不迁移用户真实数据库、不启动真实跟进。

### P1.1 定义最小契约

- 在 followup_models.py 定义 spec §3 的严格数据类型、枚举及约束；不先实现 UI 或数据库。
- 在 followup_ports.py 定义 `FollowupRunPort（检查运行端口）` 的 run/inspect/abandon_interrupted；结果 busy 不携带其他会话的运行。
- 定义 `NativeNotificationPort（原生通知投递端口）`：同步 `deliver(notification_id:int,title:str,body:str,url:str)->None`、`close()->None`。调用完成仅表示包接受；异常向派发器传播。一个真实 Windows 实现与一个测试 Fake，抽象只隔离实际平台依赖。
- 写契约测试：准备参数完整、Busy 不绑定请求且不消耗尝试、同 ID 可观察结果、已完成结果可重读、原生异常可见、URL 不由模型提供。业务 pending 检查允许预先落盘，不能把 Busy 错误理解成完全没有业务记录。
- 先固定 spec §4.4、§5.3、§6.5 的输入输出样例，Fake 与真实适配器运行相同契约测试。不得在实现阶段自行恢复单一联系依据、整批消费或部分请求重建。

### P1.2 Windows 包验证

- 在项目解释器安装 spec 固定版本，导入不进入通用模块；编写 `scripts/verify_windows_notifications.py`，参数为服务端 origin 和一个人工测试通知 ID。
- 使用独立验证 AUMID `dotClaw.PersonalAssistant.Verification` 注册当前用户标识，发一条明确标记“开发验证”的通知；验证结束提供脚本参数清理这个验证标识，不删除正式标识。
- 验证单线程执行器内初始化与显示；记录是否需要额外 apartment 初始化，并把可运行方式回写 spec §7.1，不能凭文档猜线程契约。
- 关闭网页、保留脚本/后端，点击弹窗及通知中心项，应打开固定 localhost URL；不得使用独立桥接或默认命令提示符身份绕过。
- Windows 包导入、注册、显示、点击任一失败，停止该阶段，修正适配方案并同步 spec；其余纯业务开发可继续，但最终不能跳过原生验收。

### P1.3 Runtime 接入定位

- 搜索全部 RunRequest/AgentRun 构造、USER_INPUT 校验、成功投影及 checkpoint 反序列化路径，记录到验证文档的影响清单。
- 实现前确认 SYSTEM role 可经当前模型驱动发送；用 Fake 驱动证明不需要伪造用户输入。真实 provider 最小调用安排在阶段七，不消耗用户环境做无关压力测试。

完成门槛：跨模块契约测试通过；Windows 原生路径有真实证据或明确失败，不写“理论可用”作为通过。

## 4. 阶段二：数据结构、迁移与确定性业务

依赖：P1 数据契约。可使用 Fake，不依赖真实模型。

### P2.1 v5 迁移

- followup_repository.py 提供 `migrate_followup_schema(connection)` / `validate_followup_schema(connection)`，由原数据库 initialize 的 v4 分支调用。
- 按 spec §3、§9 创建新表，扩展通知；明确替换所有 `INSERT ... VALUES` 无列名写法为显式列名，避免新增字段导致位置错位。
- 原 v0→v4 路径保留，最终继续到 v5；已有 v5 仅验证。每次迁移同一事务，最终设置 user_version。
- 用临时 v4 数据库构造事务、各提醒类型、普通通知、恢复摘要、投递与助理回执；迁移前后核对 ID、行数、外键、下次提醒和回执读取。
- 在复制通知表中途注入错误，确认回滚仍为可读 v4；不是部分 v5。

### P2.2 仓储读写与幂等

- 实现 get_detail、append_progress、upsert_followup、list_due、claim_check、load_check、apply_check、fail_check、preferences 方法；严格遵守自有连接/借用连接边界。
- 同事务版本检查、节点消费、唯一键、通知创建、下一安排更新；不在仓储里调用模型。
- 创建检查时持久化冻结输入、attempt 和确定 run ID，状态 pending；仅 bind_request 成功后 running。Busy 保持 pending 和原 attempt；基线变化标 stale，不原地悄悄更新被冻结的输入。
- 删除、重开、停止、偏好变更按 spec 明确处理；非法 JSON 不返回空列表。

### P2.3 节点与状态规则

- 实现 spec §4 的纯函数，参数全部带 now/timezone，禁止函数内部直接读系统时间。
- 区分日期截止与时刻截止，验证当地日期边界、09:00/20:00 窗口、明确时间覆盖、跨日和 DST（使用一个含 DST 时区作为测试）。
- 不同目的同天允许；同节点多次扫描只有一个 check；无回复不生成重复询问节点；明确 not_done 的退避只影响 progress 节点。
- `contact_after` 约束所有联系；改变暂缓必须明确修改或清空该字段，user_time 只覆盖默认窗口，不隐式清空暂缓或频率。截止不能被它暗中修改。
- 按 spec §4.4 实现逐节点结果及 contact_keys_json；kind 是去重目的，purpose 是展示文案。检查资格使用全部历史，模型只读取有界历史。
- 按 spec §5.3 实现增量 set、删除指定节点和反馈联动；未提供字段与显式 null 分开。对同一组初始节点分别执行修改说明、频率、指定询问和截止，断言不相关节点 ID 不变。

### P2.4 事务联动

- 在原 replace_with_effects 提交前调用确定性联动；页面完成/取消、助理完成/取消效果相同。
- 增加进展写入与事务修改同提交的测试：提交失败不得留下新进展或旧时间的新安排。
- 停止只关闭 followup；普通提醒保留；完成/取消沿用原提醒停止逻辑并关闭 followup。

新增测试：`tests/personal_tasks/test_followup_rules.py`、`test_followup_repository.py`、`test_followup_service.py`、`test_followup_migration.py`。

完成门槛：A07–A11、A14、A19–A23、A25–A26 的确定性部分通过，原事务与提醒测试继续通过。测试必须查询实际数据库行和节点 ID，不能仅断言方法被调用。

## 5. 阶段三：前台助理工具与事实上下文

依赖：阶段二可用业务接口。

### P3.1 工具与操作回执

- 定义 followups.get/set/feedback/stop、preferences.get/update 严格输入；修改任务创建入参接受可选初始跟进。
- 在 AssistantService 的 `_execute_once` 内调用借用连接的跟进服务；扩展工具注册清单、身份白名单和两者一致性检查。
- 创建事务+跟进原子提交；参数相同的重试返回原回执，参数不同的同 key 报错。
- 来源字段从上下文读取，前台原文引用必须属于当前输入；不新增可让模型设置任意 user/session/run ID 的字段。

### P3.2 未结请求

- 扩展 assistant_requests.kind 的 CHECK 与对应枚举支持 followup；此变更并入 v5 迁移，测试已有所有请求类型不变。
- 无时间依据时保存可继续澄清的请求，得到明确安排后业务提交与请求 resolved 同事务。
- 不把一句泛泛兴趣落成正式任务或后台关注项。

### P3.3 上下文与交互提示

- 前台上下文保留原未结请求和结果集，增加当前明确关联事务的跟进摘要；不读取全量任务。
- 提示词补充责任区分、关键节点、未知进展、停止语义、明确时间与默认窗口，禁止从已读推断完成。
- followups.get 提供当前状态与最近十条联系；更多历史由分页接口读取，不把无限历史塞入上下文。

新增测试：`tests/assistant/test_followup_tools.py`、`test_followup_context.py`；扩展 test_service/test_migrations/test_tools。

完成门槛：真实状态与工具输出一致，幂等与版本冲突验证通过；暂不把 Fake 模型工具调用视作自然语言准确性验收。

## 6. 阶段四：后台检查 Runtime 与协调器

依赖：P1 契约、阶段二快照与检查提交。先以 Fake 检查协调器，再接真实 Runtime。

### P4.1 origin 与 SYSTEM 输入

- 在 request/run 新增受信 origin；普通入口不接受此字段，旧记录读取保持 user。
- 增加 SYSTEM_INPUT；修改 engine 所有输入创建、恢复、finalization 校验、上下文重建分支。
- 更新 checkpoint 严格 keys：只允许旧完整键集或新增完整键集，不接受任意附加字段；读旧请求补 origin=user 后再构造严格对象。
- tool_recovery 及 run_repository 所有重建路径保留 origin。新增 roundtrip 测试，覆盖取消/恢复/成功提交意图。

### P4.2 无工具检查策略与成功投影

- 在策略解析中对后台冻结空工具列表和专用提示词；验证 executor 不能执行模型伪造的任何工具调用。
- 后台上下文通过冻结快照提供，跳过普通助理上下文强制检查以及会话压缩；前台路径不变。
- 成功与恢复成功都跳过会话和 standalone conversation 投影，仍提交运行终态；UI 不出现伪用户消息和后台 JSON。
- 检查输出只接受单个 JSON 对象，拒绝 Markdown 代码围栏、额外文本、未知字段；格式错误进入可见有界重试，不能自动“修好”后当事实。

### P4.3 串行与优先级

- 实现 try_submit_background：不排队、锁内确认无 active run、同租约构造并执行；使用已有 driver 生命周期。
- 前台等待计数在 cancellation/异常时也释放；测试后台不得插到已等待前台前面。
- 已运行后台超时发起现有取消并等收尾；不释放租约后另开并行用户运行。

### P4.4 协调器与恢复

- `start()`：reconcile 持久 pending/running/failed 检查，再接受唤醒；`wake()`：有活动 driver 时直接返回，空闲则创建一个受跟踪任务；`stop()`：停止领取并等待/取消驱动。
- 领取、模型运行、应用结果分三段，SQLite 事务不得跨 await 模型调用。
- 实现 60s/300s 技术重试、三次上限、显式重试接口；Busy 不增加计数。
- 对“业务检查已保存但 Runtime 未创建”“Runtime 已完成但业务未提交”“业务提交后退出”逐个注入中断，验证恢复结果。
- 按 spec §6.5 持久化完整 request_json，并在同一会话锁内调用 bind_request；复用严格请求编解码。恢复测试改变当前会话版本和所选模型，断言原请求所有字段仍相同；模型不存在则失败，不换模型。已存在 Run 使用其冻结策略，伪造工具调用仍不得执行。
- 把异常与 check/run ID 记录到现有日志，业务错误持久可查；不新增日志平台。

新增测试：`tests/assistant/test_followup_coordinator.py`、`test_followup_runner.py`、`tests/runtime_v2/test_system_origin.py`、`test_background_submission.py`。扩展 test_repositories/test_recovery_boundary/test_phase6_finalization/test_assistant_context_regression。

完成门槛：A11–A15、A24、A26 确定性通过；后台不会污染会话，不具备写工具，正常助理 Runtime 回归通过。

## 7. 阶段五：主动消息、回复与现有页面

依赖：阶段三工具、阶段四通知提交。开发阶段可由固定检查决定生成测试通知。

### P5.1 Web API 与来源绑定

- 实现 spec §7.4 全部路由，统一错误映射，前端写操作带稳定 request_id。
- 普通消息提交增加 reply_to_notification_id；在提交入口校验通知存在及属于当前助理事务，保存 input link。不能把数值直接拼进用户原文冒充用户输入。
- 若通知已删除，返回明确 404，前端允许清除引用后重新发送；不自动绑定最后一条通知。
- 固定助理 API 返回主动消息分页，after/before 互斥；稳定排序，分页交界不重不漏。

### P5.2 助理页面

- types.ts 新增主动消息联合类型；普通聊天消息形态不改写。
- 在 AssistantWorkspace 合并已加载对话与主动消息，按时间和稳定 ID 排序；内部检查不展示。
- 点击“回复”或深链接设置引用条，提交时携带 notification ID；成功后清除该次引用，失败保留。
- 刷新页面通过 URL/服务端重新加载目标消息；目标不在最近页时 GET 详情加入定位项。
- 复用通知变化轮询刷新主动消息，不新增常驻 WebSocket 服务。

### P5.3 事务详情与偏好

- 新增紧凑跟进区域，读真实数据；提供停止/恢复设置、进展、下一节点、错误与重试。
- 联系窗口在助理设置中编辑；修改以版本更新，冲突显示刷新提示。
- 不增加每日汇总、独立跟进看板、执行人员列表。

新增测试：`tests/assistant/test_followup_web.py`、`frontend/src/AssistantFollowupMessage.test.tsx`、`FollowupDetails.test.tsx`；扩展 AssistantWorkspace/App/API 提交相关测试。

完成门槛：A06–A10、A17 的界面链路通过；原事务、助理对话、提醒页面回归通过。

## 8. 阶段六：Windows 通知与 Host 装配

依赖：阶段一原生路径验证、阶段五深链接。此处不再让开发者另选第三方库。

### P6.1 正式适配器

- 将阶段一验证成功的同进程调用方式实现到 windows_notifications.py，使用正式 AUMID。
- 单线程发送、可信 URL、中文标题内容；不提供外部操作按钮，不从模型输出执行命令。
- 添加平台条件可选依赖，补原生启动文档；Linux 未启用原生通知时无额外导入。

### P6.2 派发与能力接口

- dispatcher 通过内部 NotificationService 领取 windows 渠道，沿用版本/claim ID 结果核对。
- 实现五分钟启动恢复窗口、未读/作废检查、attempted 未知状态、failed 人工重试。
- capabilities 接口告知前端停止 browser 系统弹窗；站内列表和未读计数继续工作。
- 普通 reminders/recovery_summary 也使用选定系统渠道，避免同时运行两套系统通知路径。

### P6.3 生命周期

- Host 初始化顺序：数据库与迁移→事务/跟进服务→助理/Runtime→受限 runner→跟进 coordinator→通知适配器/dispatcher→调度 jobs。
- 启动失败不伪装成功；开启 native 但包缺失或平台错误，明确说明需安装原生可选依赖/改配置。
- 停止顺序：暂停调度→停止后台检查与派发→Runtime 收尾→关闭 Windows executor。遵守现有 Host 总关闭屏障。
- scheduler.enabled=false：不执行主动扫描；跟进数据可读写，UI 明确调度关闭。native disabled 保留站内消息，不宣称系统投递已启用。

新增测试：`tests/personal_tasks/test_native_dispatcher.py`、`tests/channel/test_windows_notifications.py`（Fake 包）、扩展 Host 生命周期与通知路由测试。

完成门槛：A16–A18 真实 Windows 验收通过；Docker/Linux 无原生依赖也能正常启动既有功能。

## 9. 阶段七：整体验收、回归与文档

### P7.1 真实使用场景

使用独立测试数据目录与专用配置，不直接改用户现有事务。完成 spec A01–A26，每个场景记录输入、实际保存结果、消息/通知证据、结论。

自然语言必测：

1. “周五交申请材料，帮我跟进”→首次安排；“周四去拿证明”→计划与检查调整；检查时报告缺证明→阻碍保存；最终“交好了”→停止。
2. “明天再问”与“截止改明天”在同一事务上分别测试，核对字段不同。
3. 当天短任务事前提醒、事后询问，两次目的不同；不回复不无限重复。
4. 仅说兴趣不创建跟进；有期限的日常提及先询问意愿；无时间依据先澄清。
5. 关闭网页→Windows 弹窗→点击→准确引用原事务→回复完成→下一检查不联系。

模拟未来时间用于纯规则与集成测试；真实 OS 通知使用近期可等待的时间，不修改系统时钟。

### P7.2 必要测试命令

每一组 Python 测试之前执行：

```powershell
.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
```

完成相关阶段后运行其新增测试及相邻回归；最终运行：

```powershell
.venv\Scripts\python.exe -m pytest tests/personal_tasks tests/assistant tests/channel tests/runtime_v2 tests/session
```

前端在 `frontend` 工作目录分别执行：

```powershell
npm test
npm run build
```

文档与代码差异检查：`git diff --check`。以上命令是计划，不代表本轮已经运行。只在新代码变化、失败或证据缺口时扩大/重复测试。

### P7.3 验证记录与交付

- 新建本目录 `verification.md`，逐项标明实现状态、模拟测试、真实模型、真实 Windows 结果；未运行明确写未运行。
- 同步 README/现有模块文档中的跟进、原生运行、配置、重试和停止说明；不要把成品安装器、自启或关机送达写成已支持。
- 对照 scope 删除过时的“每天一次”“容器桥接”等描述，仅清理本次新引入的旧文案。
- 不自动关闭父 issue 的所有里程碑；PR 描述明确本期收缩范围及后续委派、连接器、长期记忆能力。

## 10. 必须搜索核对的兼容点

开发者执行以下定向搜索并检查每个命中，不机械全局替换：

```powershell
rg -n 'RunRequest\(|AgentRun\(|USER_INPUT|MessageRole.USER' src/dotclaw/runtime
rg -n 'prepared_request|project_success|standalone_conversation' src/dotclaw/runtime
rg -n 'assistant_requests|kind IN|user_version' src/dotclaw/assistant src/dotclaw/personal_tasks
rg -n 'INSERT INTO notifications|INSERT INTO notification_deliveries|recovery_summary' src/dotclaw frontend/src
rg -n 'submitMessage|reply_to_notification|claimNotificationDelivery' frontend/src src/dotclaw/channel
```

旧普通提醒、旧聊天数据、原浏览器渠道（native 关闭时）仍有调用方，不删除。删除范围仅包括实施过程中本次产生的临时重复代码；验证脚本保留为人工验收入口。

## 11. 推荐提交顺序

进入各阶段前必须通过其前置契约；不得以“下游集成时再确定”为由让不同模块各自解释字段。阶段可以拆成小提交，但以下证据缺失时不得标记该能力完成：

| 固定规格 | 实施责任 | 必须提交的验证证据 |
| --- | --- | --- |
| spec §4.4 多节点与去重 | P2 业务规则、P4 模型解析 | A21/A22/A26：两个目的合并、部分覆盖、混合 defer、错误输出；保存的联系键与消费节点逐项核对 |
| spec §5.3 增量修改 | P2 服务、P3 工具、P5 HTTP | A23/A25：同一输入经工具和 HTTP 得到相同业务状态；缺省/null/删除 ID/版本冲突分别测试 |
| spec §5.2 原子提交 | P2 仓储 | 在进展、通知、节点和回执写入之间注入故障，断言无部分提交；重复提交返回相同 ID |
| spec §6.5 完整请求恢复 | P4 runner 与 Runtime | A24：使用真实持久仓储、Fake 模型驱动，在三个提交边界中断；逐字段比较请求，而非只比较 run ID |
| spec §7.1 原生通知 | P1 技术验证、P6 正式适配 | 包版本、Windows 环境、线程调用方式、实际弹窗及点击结果；Fake 不能代替 |
| scope 的四条链路 | P7 整体验收 | A01–A26 映射到测试名称或人工步骤、结果和证据位置；未执行明确记未执行 |

工程实现可自行决定私有函数拆分、局部变量与符合契约的 SQL 写法；不可自行更换通知进程形态、数据所有权、去重语义、授权范围或恢复策略。若真实平台验证推翻技术前提，由本阶段负责人先修订 spec 的对应条款及断言，再继续依赖该前提的开发；不要求开发人员另做一份架构方案，也不能用静默降级绕过失败。只涉及工程实现的修订由负责人完成，改变已确认产品行为时才回到用户讨论。

1. `定义事务跟进契约并验证 Windows 原生通知`
2. `实现跟进数据迁移与关键节点业务规则`
3. `接入助理跟进工具与反馈来源`
4. `支持受限后台检查与中断恢复`
5. `接入主动消息展示与引用回复`
6. `集成 Windows 原生投递与应用生命周期`
7. `完成事务跟进端到端验收与文档`

阶段提交可以拆小，但不得跳过前置门槛。最终合并必须同时满足：业务目标闭环、真实触达、回复联动、后台无越权写入、历史兼容和必要回归全部通过。


