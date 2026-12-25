# dotClaw 共享记忆开发计划

**目标**　在一个个人客户端谈过的事，换到助理、工作台、委派或后台能找到依据、继续工作、修正错误。重点验证跨会话接续、执行中补查和主动跟进能用到相关记忆。dotClaw 保留业务与运行证据，dotMem 独立管理个人档案。

按[共同基线](discussion.md)、[本仓规格](spec.md)和相邻 dotMem 仓 `docs/shared-memory/spec.md` §3 实施。基于 `feat/shared-memory` 的 PA8 代码 `84bdf91`。本计划已获批准。分段证据及真实模型限制见[验收记录](acceptance.md)。

## 1. 现状、取舍和范围

| 基线证据 | 改动和原因 |
|---|---|
| [宿主组装](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/bootstrap/application_host.py#L329)、[本地记忆](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/bootstrap/_host_components.py#L269)、[检索入口](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/context/provider.py#L106) | 原 memory 槽从 user_message 生成查询，尚无跨端来源和使用状态。自由输入改由对话模型按需查，已知任务由宿主取材 |
| [旧工具](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/tools/builtin/memory_tool.py#L30)、[旧测试](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/tests/tools/test_tools_builtin.py#L46) | 旧工具读写工作区文件，有路径和写入审批语义。新记忆使用明确命名的内置工具，不能用同名换后端继承旧授权 |
| [索引混用](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/memory/manager.py#L98)、[两个检索入口](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/context/ports.py#L36)、[运行组装](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/bootstrap/runtime_factory.py#L80) | 常规增量同步读静态知识，强制同步还读 MEMORY.md。先拆出独立知识路径，保留 PA6 实际复用的嵌入能力 |
| [助理终态](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/assistant/entry_service.py#L208)、[工作台投影](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/runtime/adapters/session_conversation_projector.py#L16)、[运行仓储](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/runtime/adapters/run_repository.py#L329) | 两种投影各有幂等边界。按实际来源选一个，借现有运行索引保留投递引用。工具和终态交接后只能有一个重投者 |
| [后台入口](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/background/runtime_adapter.py#L143)、[委派](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/orchestration/runtime_delegation_adapter.py#L51)、[跟进](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/assistant/followup_runner.py#L213) | 后台有单独绑定，子代理取权限交集，跟进是单轮系统输入且无工具。复用各自入口，不强制所有运行预查 |
| [恢复判定](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/runtime/application/tool_recovery.py#L441)、[调用上下文](https://github.com/aandbcct/dotClaw/blob/84bdf91f554c333263b8bb7f9822f435999cb2bc/src/dotclaw/runtime/adapters/tool_executor_adapter.py#L105) | 使用原账本、attempt 和幂等键。查询与写入复用 Hub 已有回执。保留原审批及业务校验 |

**边界。** 不在 dotClaw 实现档案整理、主题生成、关系引擎、经验积累、自学习或库迁移。既有任务、审批、提醒、个人助理历史、上下文压缩和运行证据仍由原模块负责。本轮不接真实资料、日常账号或正式服务。只在隔离环境使用合成内容。

## 2. 开发顺序与交接

一个分支分阶段验收。下列文件名默认相对 `src/dotclaw/`。每段先写能复现缺口的试验，再打通真实入口。新建 `tests/shared_memory/`，用 `conftest.py` 提供临时目录、两个独立客户端、可计数的 HTTP 传输和可记录入模内容的模型替身。生产与替身复用同一组输入、结果断言。不得把替身逻辑带进运行时。

**两仓不互等。** B–E 先用下表对应的契约样例、隔离传输或已就绪的阶段路由验证。阶段结果分别标出真实执行了哪些环节。dotMem E 独立完成服务验收并声明 `shared_memory`，无需等 dotClaw F。F 第一项工作是在全新独占卷用该成品和正式启动入口逐组复跑 B–E，包含身份、跨端交接、失效与恢复，不能注入能力或跳过握手。

| 顺序 | 独立输入与可并行部分 | 对应 dotMem 能力（阶段验证） |
|---|---|---|
| A 基础 | 空工作区、旧资料合成副本。知识切分与端口试验可并行，组装由一人合并 | 仅需 dotMem §3 样例 |
| B 跨端读改 | A 后先通本人工作台和助理。冻结请求及恢复逻辑与 C 共用，先合并 B | dotMem A 的身份、版本、更正、回执。完整用途需 C |
| C 自动积累 | 复用 B 的真实消息号与投递恢复。一次交整轮，再验证跨端乱序 | dotMem B 的同源复用、C 的使用限制与追溯 |
| D 任务与跟进 | C 的读取和使用限制。后台委派与主动判断可独立验证，共享请求编解码串行落地 | dotMem C 的对象和关系 |
| E 跨会话接续与文件取证 | B、C 的写入和追溯，D 的角色取材 | dotMem B、C 的来源与关联，D 的文件版本 |
| F 最终切换 | A 的知识回归及 B–E 成品联调通过后才允许移除旧功能。部署样例可提前准备 | dotMem E 的真实发布能力与同版镜像 |

### A. 独立知识与最小接入

1. **知识。** 在 `memory/manager.py` 划出只处理项目根 `skills/knowledge/*.md` 的搜索和增量同步，沿用 chunker、storage、embedding。通过 `context/ports.py` 的既有 knowledge_base 交给 `context/provider.py`。`config/settings.py` 新增 `knowledge` 段，沿用原切块、嵌入、结果数、阈值和融合权重字段及默认值，`db_path` 默认 `./data/knowledge/knowledge.db`。同步更新 `_host_components.py` 的知识装配和 `application_host.py` 给 PA6 的 embedding_dimensions。只从静态文件重建，不复制混合旧库。删除知识文件后不应再命中。保留 PA6 嵌入维度、路由和原聊天检索。接入试验启用时旧 memory、flush、dream 及文件工具均不装配。
2. **端口。** 新建 `shared_memory/{__init__,port,hub}.py`，按规格 §2 接入 httpx。新增配置和示例，测试连接时机、错实例、空分区、服务过旧、超时、错误码和不可见对象。只给宿主读令牌。按 dotMem §3 核对完整回执和三组非空记忆。用 dotMem 的 tests/fixtures/shared_memory.json 补全简写示例省略的队列字段，待处理结果为 null，失败回执含 retryable。单仓回归不依赖相邻检出。另测 malformed、缺少必要引用、时间未知和额外可选字段。
3. **装配。** 只在 `bootstrap/application_host.py`、`_host_components.py`、`runtime_factory.py` 连接配置、工具、知识和客户端。启动或关闭失败能从已有状态或日志定位到组件，禁止打印正文和密钥。安装有配置但离线时仍能使用历史和独立任务。

**验收**　新增 `test_hub.py`、`test_knowledge.py`。同一健康会话 5 次操作只握手一次，重连一次，错实例接收正文次数为 0。合成目录内放同名旧知识、旧私人条目和新知识，只有新知识可检索。回归 `tests/runtime_v2/test_context_plan_bootstrap.py`、`test_phase2_application_host.py` 及 `tests/assistant/history/`。此时仅能验证端口和知识，不能宣布助理已能跨端工作。

### B. 本人明确记住、取证和更正

1. **工具注册。** 新增 `tools/shared_memory.py`、`shared_memory/use.py`，按规格 §3 的参数、引用和权限实现。沿用 `tools/assistant_history_tools.py` 的参数校验和工具账本接法，不复制历史纠错规则。核对 `tools/executor.py`、`runtime/adapters/{agent_policy_resolver,tool_executor_adapter}.py`、`context/provider.py` 的注册、可见、绑定和实际执行。调整 `.dotclaw/agentConfig/{default,personal-assistant}.yaml`、`config.example.yaml` 和 `docker/config.example.yaml`，明确 PA6 与长期档案的职责区别。
2. **输入与展示。** 接入规格 §3.3–3.4 的参数、限制和可见引用。更新 `assistant/entry_service.py`、`assistant/history/context.py` 和 `bootstrap/session_interaction.py` 的相邻轮输入。按规格 §4.1 同步 `runtime/application/dto.py`、`engine.py` 的 memory_input 编解码、恢复和冻结校验。引用通过既有终态与运行记录关联，不靠会话摘要推测。模型读到实际固定版、来源和 use。工作台与助理互换角色写读，再用单独客户端并发更正。前台明确选择已知历史、停止提及、归档和恢复按 §3、§5 的状态矩阵处理。
3. **写入恢复。** 用 `tools/assistant_history_tools.py` 已有注册模式和 `tools/shared_memory.py` 对接 §5.2。在 `runtime/domain/facts.py` 和 `runtime/adapters/{run_repository,in_memory_run_repository}.py` 先接入 §5.2 运行摘要的原目标及回执引用，覆盖账本恢复时的运行编解码。新增 `shared_memory/delivery.py`，复用一条按原号查回执及按条件补交的路径，C 再接入运行结束后的调度。沿用原运行仓储、工具上下文及审批，不给 `engine.py` 或 `tool_recovery.py` 加记忆特判。真实宿主在首次 POST 前后分别中断，核对已开始调用恢复时沿用原号，已完成仅 GET、处理中不重发、原库无记录才同号补交，取消后只查，换库零请求。正常写一次，无前后查询。

**验收**　新增 `test_live_turn.py`、`test_change.py`。使用真实宿主的注册、权限和执行链，不直接调 handler 代替。覆盖基线“那就改到周六”、另一种非日期改写、隔轮、概述、多候选、翻译命令、纯假设、并发冲突、本人要求不查时仅据当前对话回答、换实例。只新增 lookup 和 change。核对审批数、实际提交内容、回答和第二端所见。回归 `tests/agent/test_rbac.py`、`tests/tools/test_tools_config_policy.py`、`tests/runtime_v2/test_tool_projection_recovery.py` 与 `test_cancellation_service.py`。

### C. 轮末自动积累、按需追溯与轻量补交

1. **整轮来源。** 在 `assistant/entry_service.py::reconcile` 和 `runtime/adapters/session_conversation_projector.py::project_success` 依实际入口取得本人输入、最终展示的回复和运行引用。沿用 B 的 `shared_memory/delivery.py`，只在落盘完成后组一份有序 messages。按规格 §5.1 为每条保留角色、原时间、消息号和实际引用。显式写与整轮共享用户来源。客户端不裁减已写片段，不替 Hub 判重、识别主体或建立关系。
2. **恢复。** 复用 `bootstrap/application_host.py` 启动恢复、tick 与 shutdown。运行锁内仅登记轮次与原始记录指针，异步在锁外投递。分别注入成功投影后未登记、已发送未收到回执、显式操作与整轮交错、离线期间实例变更和原会话被删除。补一例工作台明确写入后对话失败或取消，未有最终回复也能查回，取消后不重发、无整轮采集。明确写与自动投递有不同请求号，重试各用原号。断言两次提交中本人消息的来源键、at、角色、去除凭据后的原文完全相同。
3. **按需查证。** 在 `shared_memory/hub.py` 和 `use.py` 将主体、来源、版本作者、原始材料及用途区分呈现。由模型按需沿原话和版本引用检索。可用于相邻轮维护的引用只取本人实际看到的内容，维护确认避免复述。已停止主动提及的内容不能从重复回复、原话或派生摘要重新引入。PA6 继续负责本人对本地会话的独立查询。

**恢复反例**　模拟 pending、running 期间仅查询，原实例回执 404 时同号补交。模拟队列耗尽返回 failed 且可重试，普通 tick 不重排；下次重启或重连先查再同号重排一次。复查已成功则零次重排，连续失败显示待重试，永久失败停止。换实例时正文请求为零。

**验收**　新增 `test_capture.py`、`test_resume.py`、`test_evidence.py`。普通长度一轮一份 auto，两个来源，核对 Hub 共同提炼一次。明确先记周五、同轮另有采购进度，随后自动整轮或模拟反序，各只形成一项；另一端改周六后迟到原轮不覆盖。确认回复不成为独立证据，拒绝操作不重做。核对表情与重复句定位、技术词与合成凭据、同号重播、无新正文副本。回归 `tests/assistant/history/test_projection_recovery.py`、`tests/runtime_v2/test_e5_success_commit_recovery.py` 和 `test_prepare_recovery.py`。

### D. 任务取材、委派与主动判断

1. **任务。** 沿用 B 为相邻引用接入的 `runtime/application/dto.py` 请求与恢复编解码，补规格 §4 的任务字段，旧形状编码不变。在 `background/runtime_adapter.py`、`orchestration/runtime_delegation_adapter.py` 冻结必要目标、角色和限制，核对 `runtime/application/tool_permissions.py` 的委派资格。同步 `.dotclaw/agentConfig/background-default.yaml`、宿主回退身份和预装角色配置。只给已启用、具备实际任务能力的执行者查询，不能放开原来 disabled 或 inactive 的身份。
2. **注入。** 在 `context/{provider,defaults,slots,ports}.py` 和 `runtime/application/engine.py` 接 §4 的完整条目预算、调用快照、重放。复用 memory 槽，调整装配与请求属性，不再读取整个合成任务提示。测试同一任务执行报错后自主补查，以及压缩重建不会再次发起同一查询。
3. **主动判断。** 在 `assistant/followup_runner.py` 首次冻结请求时按 §6 加入必要材料，沿用 `assistant/followup_prompt.py`、`assistant/followup_coordinator.py` 的单轮无工具判断和现有业务快照。保留原任务状态、证据和授权规则。待发内容过时见 [dotClaw #82](https://github.com/aandbcct/dotClaw/issues/82)，本期不改通知服务、汇报查询和前端。

**验收**　新增 `test_task_context.py`、`test_followup_context.py`。同一目标分给两个真实启用的合成身份，分别核对首轮上下文、权限交集、新错误补查及重复错误请求数。PA4、PA8 各覆盖有约定时按需查一次、已完成或取消不重复提醒、无关材料保持沉默、服务离线和冻结请求恢复不重查。固定提醒和通知交付不请求档案。回归 `tests/background/test_host_e2e.py`、`test_host_identity_validation.py`、`tests/runtime_v2/test_delegation_lifecycle.py`、`test_context_budget.py`、`tests/assistant/test_followup_runtime.py`、`tests/awareness/` 和 `tests/personal_tasks/test_followup_sqlite.py`。

### E. 跨会话接续与文件取证

1. **接续。** 用 B–D 已有入口串联真实宿主场景。三个会话均有同一项目的明确线索，分别记录问题、尚未实施的建议和后续进度，在没有本地对话的另一端问“现在进展怎样，当时为什么这样选”。只依赖已入档材料，细节不足时按需追溯。另测多个项目均有部署事项、后续会话未指明项目，不得靠时间相邻猜归属。
2. **在任务中使用。** 让后台或委派执行者根据同一项目的当前决定继续工作，有新线索时可补查。观察实际输入和执行结果，不要求输出复盘或方法，不新增结论、工具回执和产物的独立投递。
3. 在 `shared_memory/hub.py` 和 lookup 接入已有 file_version 的页段读取，不在本仓导入原件、做 OCR、建目录索引、生成 Wiki 或发起多文件预取。跨仓验收由独立 Hub 客户端导入合成报告与证书，再由 dotClaw 沿实际引用取证。

**验收**　在 `test_live_turn.py` 与 `test_task_context.py` 验证接续。能说清当时的建议、后来已确认的变化和仍未知的部分。普通查询一次，后台和委派不额外写入；若结果出现在本人对话的最终回复中，随该轮正常采集。新增 `test_file_evidence.py`，用双页报告验证版本页段、助理归纳的主体是本人、推断不算本人确认。

### F. 联合部署、切换和物理删除旧组件

1. 新增根 `compose.memory.yml`、`docker/shared-memory.example.yaml` 和接入说明。沿用原 Compose 构建及配置挂载，按规格 §8 组合真实 Hub，说明外接、停服、恢复、切换目标和操作失败的现象。镜像按实际联调结果固定。在不含日常 `.env` 的临时源码副本中，仅配置合成 `.env`、隔离模型和测试身份。联合启动用 `docker compose -p pa9-pair -f compose.yml -f compose.memory.yml up -d --build`，外接隔离试验用 `docker compose -p pa9-client -f compose.yml -f compose.test-network.yml up -d --build`，分别指定 DOTCLAW_CONFIG 和未占用的 DOTCLAW_PORT。临时 `compose.test-network.yml` 只把客户端默认网络设为 external 并指向本次联合演练网络，只连接已有服务，确认实例一致、没有创建第二份 Hub 卷。每组演练换未用过的项目名、独立网络和空卷，不复用旧资料卷。
2. 验证一键联合启动、外接同一实例、分别连接 Windows 与 Linux 原生 Hub、重启、端口占用、错误身份、无配置、恢复未决。新旧知识比对和旧数据副本恢复通过后才删除下表旧实现。旧资料清单内所有原文件前后哈希一致，不向 Hub 提交。
3. 回归新安装和原配置。旧密钥、文件路径及旧工具权限不能变成新服务授权。尚在运行的旧文件工具调用先在原版本结束或取消，未完成禁止切换。切换演练失败时停新实例、恢复隔离副本和原版本，已在 Hub 提交的内容保留，禁止自动倒灌旧库。真实用户切换另获授权。

| 待退出 | 替代及删除条件 |
|---|---|
| `memory/manager.py` 中长期文件扫描和混合检索、旧 `MemorySearchPort`（本地检索接口）、宿主旧装配 | 新知识路径独立、任务槽只用新取材。保留被 PA6、静态知识复用的嵌入、切块及存储。禁止按目录整删 |
| `memory/{flush,dream}.py`、旧导出、`main.py` 的 /dream、`application_host.py` 旧属性 | 跨端积累、追溯、断线和知识验收通过。同步清理 CLI 帮助、`memory/__init__.py`、测试夹具和旧调度参数 |
| `tools/builtin/memory_tool.py`、注册发现、旧 read/write、别名和已知本地操作分支 | 新工具及普通文件工具权限、恢复、审批回归通过。替换旧文件专属断言，保留文件取消和目录边界测试 |
| `config/settings.py` 旧 memory 配置、示例、身份、`benchmark_runner.py` 中的旧开关 | PA6 和知识仍用的参数迁到独立配置。保留可执行的基准隔离方式。旧配置不装配旧实现，旧授权无效。更新有效部署文档 |

**搜索复核**　在本仓根运行下列命令，逐项说明剩余匹配。允许历史说明、迁移提示和负例。禁止旧生产调用。核对真实调用方、工具可见性、恢复及空配置启动后再收尾。

```powershell
git grep -n -E 'builtin\.memory\.(read|write)|memory_read|memory_write|memory_tool|long_term_file|MEMORY\.md|/dream|DeepDream|MemoryFlushManager|MemoryManager|memory_manager|config\.memory' -- src tests .dotclaw docker config.example.yaml
git grep -n -E 'EmbeddingCache|KnowledgeSearchPort|knowledge_base|memory_input|shared_memory' -- src tests
```

## 3. 运行验证和交付材料

在工作树根使用项目解释器。缺虚拟环境先按本仓说明准备隔离项目环境，不调用全局 Python。分段先跑新增用例和该段列出的已有路径，最后运行完整回归。所有动态试验使用独立临时工作目录、测试配置、测试身份及模型，不加载日常配置。

```powershell
.\.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
.\.venv\Scripts\python.exe -m pytest -q tests/shared_memory/test_hub.py tests/shared_memory/test_knowledge.py tests/runtime_v2/test_context_plan_bootstrap.py
.\.venv\Scripts\python.exe -m pytest -q tests/shared_memory
.\.venv\Scripts\python.exe -m pytest -q tests
npm --prefix frontend run build
```

每段交付一份可复现记录，标明两仓提交、隔离配置、实际端点和调用次数、入模文本、本人所见、最终状态、错误和未验证项。替身只验证确定性行为。未完整声明能力的阶段服务仅在其隔离夹具中模拟能力，禁止放松生产客户端核对。F 必须使用真正声明 shared_memory 的成品及全新空卷。

| 最终验收 | 通过标准 |
|---|---|
| 契约与集成 | 同一套用例替换传输替身、真实 HTTP 与实际客户端。核对 dotMem §3 的整轮、明确写入、同源重投、跨端更正、quiet、旧材料迟到。图库关闭时由 Hub 沿两跳返回依据，客户端仍只发一次召回；两份支持撤掉一份仍可查，最后一份撤掉不再沿用。dotMem 端撤销同一人的错误负责关系后，其参与关系仍可查。停 dotClaw 后 Hub 独立完成归档和查证 |
| 真实检索 | 记录实际向量模型和语料。项目描述和进度分开录入，不预置对象号。混入相似无关项目、两个同名、只有意向和错误关联。换措辞及换端验证。记录漏召、误认和耗时 |
| 真实对话 | 用获准的隔离生成模型跨会话问“我的个人助理项目进度”“为什么改期”“那另一项呢”，覆盖更正、末尾线索、否定、翻译、本人要求本轮不查和跨会话接续任务。保持同一模型和工具预算，开关记忆交错各三轮。另加未参与调试的自由表述。逐轮记录是否调用、原句定位、工具结果、入模材料、实际答复与等义复核。区分模型选择失误和系统错误，不用脚本成绩代替 |
| 精简与退出 | 健康连接普通取材一次、寒暄零次、无逐条详情或额外意图分类。每个环节写明删除会造成的可复现错误。没有独立投递库、业务真相副本或旧兜底。故障、切换和最终删除后全部重测关键路径 |

若真实模型、跨仓成品或旧资料恢复演练未就绪，可完成各自独立开发和替身测试，不得以此判定真实能力通过、批准删除旧路径或进入正式迁移。
