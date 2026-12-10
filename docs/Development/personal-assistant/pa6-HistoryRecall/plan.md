# PA6：统一助理入口与历史工作召回 — 开发计划

状态：2026-12-10 追加修复已完成，schema3/prompt v8的六个定向真实模型样本及M11补证通过，其余未受影响证据复用，当前约定收尾条件已满足。本轮起点为 `feat/assistant2` / `b7015cf`，追加修复基于8e74586并按用户要求补入该次提交；实际版本和结果见 [verification.md](verification.md)。

## 0. 2026-12-10 补充收尾执行计划

### 0.1 最新追加修复（已完成，替代上一轮只补测状态）

用户已授权修复、定向复测、补入上一次提交8e74586，必需验收全过后推送并创建PR。主代理负责下列契约，开发代理统一实现共享history模型，独立代理审查，保留所有此前失败。

1. M06：新增topic首屏可选raw_hints，最近至多2个已关联用户轮次，首尾原文及真实读取定位；完整概要和既有dirty说明优先，导航总预算<=768 token并为原文分页保留512 token，总读取上限不变。新请求把旧概要与只读资料放前、新sources放最后；旧已冻结模型请求不变。
2. M10：新FrozenBatchInput默认schema3，模型输出形状不变；schema>=2仍由系统补版本。新批次confirmed所有引用必须为真实user片段，包括不在本批页内的旧引用；违反时按既有验证失败原子拒绝。旧v1/v2恢复与重试按原规则。候选概要和prior_draft只在新输入副本中过滤不符合来源规则的confirmed，不改原库，不搬入proposals。执行结果仍查既有业务工具。
3. 确定性验收覆盖原文摘句与游标精确性、低预算/续页进展、输入顺序、来源角色拒绝及回滚、输入视图不写库、v1/v2/v3兼容恢复。独立审查后冻结源码，真实复测M06/M08/M10各2；M11和未受影响场景沿用已通过证据。如新增影响超出这三项，再按具体调用链补测。
4. 只在上述缺口关闭后amend上次提交并推送，PR默认draft，不自动合并。模型外部不可用不当作语义通过，不靠不断重跑抹掉真实失败。

### 0.2 前序收尾记录

范围以 discussion 的最新批准项为准：仅调整后台模型版本责任、修复验收暴露的必要正确性问题并完成交付。保留逐条来源引用、完整分类和既有恢复语义；两项向量优化、消息引用粒度、Session 合并与未来记忆系统设计不实施。

1. 主代理先同步三份基线文档；开发代理按 spec §8.2 的 v2 模型输出和 v1 持久批次兼容规则修改模型边界、提示词与解析，仓储仍使用系统补全后的严格建议。history_correct 前台工具的 expected_revision 不在本次删除范围。
2. 定向验证：模型不输出版本可成功提交；伪造版本/未知目标仍明确拒绝；话题并发版本变化整批 obsolete，标题版本变化只跳过旧标题；重建、同批补交/重试、旧 v1 已持久批次恢复保持。已有数据不得删除或自动重放业务。
3. 真实模型代理读取运行时当前路由配置，不沿用旧 Qwen 固定覆盖；冻结并记录实际 provider/model/参数/提示词/脚本版本。初轮M01–M12结果保留；按用户最新要求仅补M06/M08/M10各两次真实模型复测，M11以受控集成补输入证据，其余已通过且不受修改影响的项复用。以隔离数据根运行，外部业务发送不作为测试动作。
4. 证据核对代理梳理 A01–A27、前后端及浏览器已有证据，逐项标记可复用/受修改影响/缺口。仅对后两类补测；修复不按单个小失败拆零碎提交。主代理审核关键契约、差异与回归，必要时给出精确修复决定。
5. verification.md 统一记录历史失败、当前配置首次结果、修复/重试后结果和限制；不混合旧 Qwen 与新配置成绩，不把受控故障注入标成真实模型成功。更新最终文档后提交，不自动 push/PR。

收尾通过要求：产品正确性缺陷关闭，确定性链路有通过证据；真实模型业务链路得到有效成功样本。模型空输出、服务拒绝、超时等首次失败必须保留，并验证可见/可重试/原文与业务幂等。不得以增加重试次数刷掉失败；不能归因为外部的问题继续定位。有限复测后仍未解决的关键链路不得标完成。其余原计划标准保留，不因急于进入下一开发点降低正确性要求。

12-10 补充授权：首选 gpt-6.1-terra 连续502后，用户同意在新隔离数据根固定配置内 gpt-6-sol 完成 M01–M12×2 补充矩阵；保留供应商参数，显式记录模型选择覆盖。不改变产品配置，当前配置初次失败与补充矩阵单独计数、单独报告。

实测缺陷集中修复单元：M06长文本暴露新增约束仅进标题、重复来源堆积超限及前台不续读；M08暴露read未提供correct所需真实话题修订号及无回执声称已更正。按spec §7读取契约/§8.2修复read的topic_revision、通用阅读/更正说明及v7概要提示；保留引用/分类/预算/分页算法。补话题revision与summary_version不同的read→correct确定性测试；原v6完整样本收尾后再改代码，冻结v7及脚本，重新执行最终补充矩阵并保留v6失败。脚本记录脱敏后的实际模型输入用于确认通知冻结资料，不回填旧样本未采集的快照。

M10补充：接续创建核心通过但出现“计划启用说成执行启动”和内部产物ID送网页搜索的尝试；统一在identity说明真实执行状态、元数据边界和既有input_refs接续路径，不扩工具或增加关键词拦截。最终M10同时核对核心对象/产物关系与这两项行为，不将核心成功冒充整例无缺陷。

12-10 执行结果：v7相关回归173项及真实Runtime工具路由1项通过，独立审查通过。最终固定gpt-6-sol的24例中5例人工通过、5例受连续403阻断、14例未启动；此前一轮取证脚本参数错误产生的3例另记无效样本，不能计入产品成绩。M06/M08/M10修复和M11输入证据仍缺真实模型复验，供应商恢复后按verification记录补齐，不以既有v6样本代替。当前停止额外模型调用，产品配置未修改，不宣称完整验收完成。

12-10 最新执行修订：前述24例为已经执行过的批次记录，不再作为必须全部重新执行的门槛。只补M06/M08/M10各2次真实样本和M11实际模型端口冻结输入受控证据。M01/M02及M03基础跨段路径已有v7成功样本；M04/M05/M07/M09/M12沿用v6人工通过与对应确定性检查，本次未改变其对象消歧、话题关联、当前状态读取和回联算法。不能因共用提示词就无差别重跑全部；若补验发现涉及其他场景的新问题，再按实际影响扩展。供应商仍不可用则保留该次真实缺口尝试并停止，不能计为语义通过。

M08前置修正：定向首例只输入泛称“报告预算”后没有形成规格要求的已整理A，旧脚本未校验前置就继续更正。该例保留为invalid_fixture及原始组织结果，不算更正链成功或失败。按spec固定两轮明确季度报告的持续讨论与预算，再校验真实已整理A；不修改生产、不放宽更正断言、不重跑无关场景。

12-10 定向补验实际结果：M06两例中一例通过、一例重复概要漏交期且未续读原文；M10两例均正确接续且未虚构运行/搜索内部ID，但第二例概要confirmed业务数字仅引用助理转述，真实业务正确不等于直接来源合规。M08固定前置两例均在首轮被403阻断（每例既有三次尝试），没有进入更正步骤。M11新增真实Runtime模型端口受控输入验证及相关13项通过，与先前真实业务证据组合闭合。停止额外真实调用；本轮未改生产，不将结构修复建议直接当成已批准实现，也不将补验已执行等同于验收全通过。

需求基线：[discussion.md](discussion.md)。实现契约：[spec.md](spec.md)。本目录只覆盖“统一入口、历史召回、话题切换和工作接续”，不是个人助理整体规划。

## 1. 交付目标与组织方式

完成后，用户在单一助理入口交谈：系统按空闲间隔保存原文段，模型按需取话题概要/原文并调用既有业务工具，后台有界整理历史；用户可独立浏览带标题的历史段和话题，换话题、跨天继续、通知回复及后台工作均不依赖固定会话文件。

这是一个完整交付，按以下 6 个可验证阶段实施，最终统一切换。中间提交用于定位回归，不分别向真实数据环境发布半套能力。当前六阶段源码已实施；实际静态证据和未执行验收见verification.md。开发者不得把 spec 中已决定的对象、状态、权限或恢复语义改成个人偏好的实现。

范围包括新历史能力与必要解绑。保留 #60–#66 的业务实体、跟进/通知/后台能力、侧栏和运行控制；#73 零散记忆、话题树、新规划器、新执行平台和普通工作台重写不进入本次。

主链路：

```text
接受输入并按需开段
→ 冻结近期原文、话题与业务资料
→ 现有 Runtime 运行
→ 模型按需搜索/展开并调用既有工具
→ 运行结果落盘后幂等补齐原文与工作引用
→ 后台分批归类、生成概要/标题并更新索引
→ 用户从当前段、历史段、话题及业务页面查看/继续
```

成功不以“页面能发消息”或“模型说已经完成”判定，必须通过 spec A01–A27 和 M01–M12 真实场景验收。文档复核修正及对应验收见 spec §11.3。

## 2. 最终文件和责任分布

| 范围 | 新增或改造文件 | 实施责任 |
|---|---|---|
| 历史模型/存储 | 新增 `src/dotclaw/assistant/history/{__init__,models,repository}.py`；修改 `personal_tasks/sqlite_repository.py` | schema v8→v9、原文/关联/概要/批次权威边界、原子提交 |
| 查询/上下文 | 新增 `assistant/history/{service,context,work_refs}.py` | 搜索与分页、精确来源、预算内历史、工作引用 |
| 后台整理 | 新增 `assistant/history/{organizer,prompts}.py` | 有界模型输入、严格结果、分批重建、恢复与索引更新 |
| 前台接入 | 改造 `assistant/entry_service.py`；修改 `assistant/{context,models,service,sqlite_repository}.py` | 独立入口、所有者语义、接入/结算与既有业务源校验 |
| 工具 | 新增 `tools/assistant_history_tools.py`；修改 `tools/assistant_tools.py`、必要注册/装配 | 四个历史工具，Agent权限统一，旧业务不依赖session |
| Runtime必要扩展 | `runtime/application/dto.py`、`request_factory.py`、`engine.py` 中输入快照复制点、`run_coordinator.py`；`runtime/domain/facts.py`；`context/{provider,ports}.py`；相应codec | 冻结助理资料可选字段、新origin、已准备运行输出端口转发；保证压缩/恢复不丢字段，不重写状态机 |
| 通知/来源 | `personal_tasks/{notification_models,notification_service,repository,sqlite_repository}.py`；跟进/后台的必要调用方 | 通知输入关联改assistant_id；保留可空旧来源字段；源运行ID查询 |
| 宿主/配置 | `bootstrap/{application_host,_host_components,runtime_factory,session_interaction}.py`；实际身份配置装配点 | 实例装配、工具列表、时钟/模型注入、恢复/关闭、独立tick |
| Web | `channel/web/{assistant_routes,app,schemas,sse}.py` | 新助理路由、accepted信息、控制结算、删除旧入口 |
| 前端 | 新增 `frontend/src/useAssistantWorkspace.ts`、`ConversationPanel.tsx`、`AssistantHistory.tsx`、`AssistantTopicDetail.tsx`；修改 `AssistantWorkspace.tsx`、`ChatWorkspace.tsx`、`api.ts`、`types.ts`、`App.tsx`、必要样式 | 分离会话容器和对话显示；当前段/历史/话题；侧栏和控制回归 |
| 验证 | 新增 `tests/assistant/history/`、对应前端测试及真实模型fixture | 精确契约、故障边界、实际链路验收 |

上表中除标明 `src/dotclaw/`、`frontend/`、`tests/` 的路径外均相对 `src/dotclaw/`。不要把迁移逻辑散入启动路径或工具调用；不要为“以后扩展”预建额外服务。

主计划负责人负责跨模块契约和最终验收。实现者负责阶段内落地与证据；若实际代码与已核对事实有漂移，先报告具体接口/行为冲突，由负责人修正规格后继续，不能私自改变关键设计。

## 3. 阶段一：契约、数据模型与存储

**目标**：在独立测试数据库中建立原文/话题/批次和v8→v9迁移，验证唯一写入与事务边界。依赖：spec §2–4、§10；不切换生产入口。

实施任务：

1. 定义 spec 中严格数据对象、来源/工作引用、分页结构、概要和整理输出。新类首次出现必须附中文职责说明，代码注释使用中文。先完成格式、边界、引用与状态的契约测试。
2. 在既有 SQLite 迁移入口注册 v8 建表、外键、唯一约束及 FTS，再由 v9 增加可空 attempt_started_at；已有 v8 两种结构均可升级，保留存量数据和未知 NULL，失败回滚；编写同事务 `accept_turn/project_result/claim_batch/commit_batch/apply_correction` 仓储方法。历史focus/correct用独立history_operations回执，与变更同事务；不扩展既有业务结果枚举。
3. 完成终态原文片段生成、角色/字符偏移与FTS同步。原文先保存、切片失败单独记状态，不能因索引故障丢最终回答。引入实际 tokenizer 的窄测试依赖；完整文本在 turns，片段不成为第二份正文权威来源。
4. 为旧助理归属列改名准备迁移及新模型调用方改动；使用临时v7数据库验证限定清理，不在本地真实个人助理数据库运行迁移。
5. 用事务故障注入覆盖接受/提交各写点；源版本冲突与幂等在仓储层可确定性验证。

**新增测试**：`test_models.py`、`test_repository.py`、`test_migration_v8.py`、`test_migration_v9.py`、`test_fragments.py`、`test_atomic_commit.py`。

**门槛**：A02、A03存储部分、A08事务部分、A15迁移部分、A23回执部分通过；多话题来源不复制正文；事务失败没有半份概要/关联/进度；旧事务/通知/跟进/后台数据保持，v7失败升级仍是v7。此阶段没有模型准确率结论。

## 4. 阶段二：无固定会话的前台与既有能力解绑

**目标**：不创建固定session即可完成一次真实助理运行及其业务操作；持久原文和运行能在中断后对齐。依赖阶段一。

### 4.1 先锁定跨模块契约

| 边界 | 受控替身与必须通过的契约 |
|---|---|
| entry ↔ Runtime | 复用协调器Fake，支持prepare同ID、Created、Running、Suspended、Ended、成功提交待恢复；证明补历史不会再执行业务 |
| context ↔ Runtime | 冻结资料字段在新建、序列化、恢复、历史压缩重建、委派复制中保留；普通工作台缺省字段行为不变 |
| 业务工具 ↔ 来源 | 真实run/input与原文引用校验；有权限的另一Agent也能调用，不再依赖固定会话 |
| 入口 ↔ 通知 | 接受前显式读取通知快照，不查尚未存在的input_link；bind_input_link复用已有_connection_scope与外部连接，和turn同事务；相同client ID重试先去重，不重新校验已经接受过的引用 |

### 4.2 实施任务

1. 改造 `AssistantEntryService`（助理接入服务）：分开accept/drive，每助理短锁、client_request_id去重、30分钟分段、接受持久化、稳定请求prepare和模型选择。首版context先用最近原文+现有业务资料，阶段三接入话题。协调器已准备运行的启动增加可选output_port转发，原有后台调用默认不变。
2. 增加 `InputSnapshot`（冻结输入快照）的可选助理资料字段；旧编码缺省保持。修改所有显式重建快照的地方，尤其引擎历史压缩辅助函数，不能只改构造入口。
3. provider读取冻结资料，移除无会话投影时报错的助理专用条件。现有业务资料读取器使用assistant_id和实际input/run，不重新跑一个分类模型。
4. 助理请求、回执、结果集和通知关联统一assistant_id；来源用find_run及input校验。更新 `_arguments_hash`、批量审批、`_resolve_source_refs`、`_followup_source`、`get_run_results`、`get_proposal`、`reconcile_controls` 的真实调用方；不能只改 `_assert_context`。
5. 移除工具固定身份/session门槛，验证现有Agent工具筛选和运行时未绑定拒绝。后台工具原有禁止递归委托等业务约束不因本次权限调整删除。
6. 接入结果投影、启动恢复与15秒接入补偿扫描；Created首次可启动、已开始运行由现有恢复控制接续、结果已落盘只补SQL。按spec §4.3解析成功业务回执/后台source形成工作引用，失败运行已经产生的真实回执也保留。prepare存储故障明确显示接入错误，以相同冻结请求和client ID显式重试；扫描不无限重试已知错误，不用新run_id绕过。结束时间取运行事实ended_at，不能取补投影时间。
7. 改造 Web控制后的结算判断：审批、恢复、委派回灌、停止、放弃按run_id对应turn，不按旧projection会话；保留普通工作台路径。

**新增测试**：`test_entry_protocol.py`、`test_time_segments.py`、`test_projection_recovery.py`、`test_business_source_links.py`、`test_context_snapshot.py`。

**门槛**：A01、A03运行部分、A04–A06、A13–A14后端部分、A22、A24接入部分、A27工作引用部分通过；真实仓储+受控模型纵向跑通“发送→业务工具→回执→原文”；旧会话文件完全不存在仍可用。回归 `tests/assistant/test_service.py`、`test_plans.py`、`test_batch.py`、`test_runtime_integration.py` 和来源相关跟进测试。

此阶段新增能力先通过受控入口/测试调用；页面统一切换在阶段五，不支持半迁移版本对真实数据服务。

## 5. 阶段三：按需召回与前台上下文

**目标**：模型能找候选、展开来源、调整当前焦点并读取真实工作引用；尚未整理的原文也可召回。依赖阶段一、二；话题数据先用fixture。

实施任务：

1. 实现 search/read/focus/correct 的服务与四个工具，参数和返回严格按spec §7；关键词中文trigram/短查询LIKE与时间/工作过滤可独立验证。只读与写入工具分别声明恢复能力，focus/correct走历史专用回执。
2. 接入既有LLM嵌入接口，仅对概要建向量；固定实际model_key/维度，版本比较后写入。search按指定RRF排序返回有界候选和truncated，不做搜索分页；read用明确目标/游标分页展开，覆盖计数区分已知话题来源和全局未归类记录；无配置和失败区分。
3. 按spec §5.2实现近期原文+话题资料装配。焦点按设置轮次所属交谈段生效，明确清空不立即自动恢复；长轮放不下时预留可展开的原文入口。新段只带旧线索；检索结果不自动切焦点；focus不修改归属；后台来源不得伪装本轮用户命令。
4. 将四个工具加入实际Agent工具配置与宿主精确集合校验；更新助理提示词：自然交谈优先近期上下文，信息缺失才检索，明确歧义再问，不把概要当任务状态。
5. 完成纠正事务及dirty读取；分批重建由阶段四接管。接通真实业务get/list，工作引用不需要模型在数据库里补任务关系。

**新增测试**：`test_search.py`、`test_history_tools.py`、`test_context_selection.py`、`test_corrections.py`、`test_work_refs.py`。

**门槛**：A06–A08查询部分、A11即时失效部分、A12、A17受控工具部分、A18、A20–A21、A23工具部分通过；未整理记录能找到；旧向量晚到被拒；同名候选不触发系统自动修改；无需任何强制前台分类调用。

## 6. 阶段四：后台整理、标题与有界重建

**目标**：自动形成可召回话题与标题，具有确定的失败/恢复/纠正行为。依赖阶段一、三；复用阶段二运行接入契约。

实施任务：

1. 实现15秒轻量tick、60秒空闲/4096token触发、单整理并发以及有界冻结输入；来源按片段进度，不用最大轮次水位越过未处理项。除前两轮衔接外，按spec §8.1生成确定性查询探针，回选有界backfill；不额外调模型生成检索词。
2. 为Runtime新增 `assistant_history` origin及观察标签；使用已有助理身份、独立scope、单轮、空工具binding；不要新建分类Agent或用户后台任务。
3. 先以受控模型输出实现严格结果校验与commit，再调用实际运行协调器。新增topic ID由batch派生；非法引用、漏处理项、越界工作引用整批拒绝。
4. 同事务更新关联/概要版本/FTS/标题/进度；标题revision过期只跳过标题；topic/source冲突整批obsolete。概要提交后批量生成嵌入，网络不占写锁；启动/tick接续pending向量，failed索引显式重试，不重跑整理。
5. 实现spec §8.4恢复及显式重试。按prepare/model/validation/commit区分失败：补prepare和补提交复用原尝试，只有模型失败/输出非法才新建尝试；已开始中断尝试先收口；失败不自动无限重跑，不堵住其他新记录。
6. 实现dirty话题的固定来源集合、携带更正说明的滚动草稿、重建cursor与最终一次发布；新更正废弃旧重建，当前更正轮次终态后才开始依赖其原文的重建。最终事务删除重建控制行、释放满足条件的deferred；不偷推进独立增量分类进度。
7. 将标题生成纳入同批严格输出，恰好覆盖输入episodes；占位标题和原文历史立即可见，不因模型慢阻塞输入。

**新增测试**：`test_organizer_contract.py`、`test_batch_recovery.py`、`test_rebuild.py`、`test_organizer_scheduling.py`、`test_index_versions.py`。

**门槛**：A07–A11、A19后台部分、A25–A27整理部分通过；fake时钟推动无需真实sleep；持续前台运行不启动新整理；两类scope可独立工作；无积压零模型调用；每处退出后记录状态与重试行为明确。

## 7. 阶段五：Web与前端统一切换

**目标**：新助理入口、当前交谈段、历史/话题页面及原侧栏完整可用。依赖前四阶段；完成后才能停止新旧入口并存的开发状态。

实施任务：

1. 按spec §9实现state/messages/settings/episodes/topics/search/read/批次状态与重试接口。SSE accepted在不伪造session的前提下带episode/turn；返回响应前登记producer，ASGI生命周期结束始终disconnect适配器；重复提交接回既有运行。前端网络失败/503保留原client ID，不能换ID重复发送。
2. 助理取消/放弃接口调用协调器，审批和恢复复用通用接口并正确结算turn。改造SSE提交完成检查，使无session的运行也检查提交状态，不能跳过committing错误。
3. 从ChatWorkspace抽取无会话依赖的 `ConversationPanel`（对话展示与输入组件）；普通会话和助理有两个实际容器，共用消息、控制与侧栏显示。保持普通工作台创建/模型切换逻辑。
4. 新hook直接持有episode/turn/run；主页面只当前段；旧段列表标题+时间，点击只读，显式继续才在新输入带引用。话题页概要→相关原文→实际工作跳转。
5. 保留跟进侧栏、结果侧栏、通知跳转/引用、草稿和运行观察。刷新从state与数据库恢复，不能从localStorage虚构当前会话。
6. 接通整理/原文索引失败的简短状态和重试操作，区分重新索引、重新整理与重新执行用户工作，不创建复杂监控页面。

**新增/改造测试**：`tests/assistant/history/test_web.py`；`frontend/src/useAssistantWorkspace.test.tsx`、`AssistantHistory.test.tsx`、`AssistantTopicDetail.test.tsx`、`ConversationPanel.test.tsx`；改造既有AssistantWorkspace/ChatWorkspace/App测试。

**门槛**：A13、A16、A19页面部分、A24流式生命周期部分通过；新段切换时旧段不混入主页面，历史仍可打开；查看旧段不改focus；通知不另开段；停止/审批/恢复/结果侧栏正确；普通工作台回归。

## 8. 阶段六：切换收尾、全链路验收与文档

**目标**：同一代码版本完成旧依赖退出与确定性/真实体验验收。依赖前五阶段全部门槛。

1. 在迁移fixture与临时完整数据目录做发布演练，执行spec §10预检/备份/事务升级，验证旧活动前台运行阻止不安全切换。
2. 删除下面清单中的旧入口和已无调用的代码；更新依赖旧语义的测试，保留可验证的业务断言。只允许既有legacy解码读取旧固定会话字段。
3. 执行A01–A27，记录每项命令、样本、结果与证据位置；未运行项保持未完成。
4. 按spec §11.2固定M01–M12输入与期望，执行12剧本×2次真实模型验收；再人工或浏览器验证主页面/历史/话题/通知/侧栏。模型不可用不能以受控测试替代。
5. 汇总实际延迟/token/调用次数；检查前台无强制分类调用、后台无全库扫描模型调用、无旧索引伪装最新资料。
6. 更新相关用户说明/API文档及本目录verification.md（实施后新建）；正式spec反映最终实现，discussion保留本开发点决定来源，不移动回个人助理父目录。

**门槛**：全部验收通过，迁移限定范围正确，旧运行记录和业务数据保留，普通工作台/跟进/后台执行回归通过，无未说明关键缺口。不得仅以单元测试或前端build宣称整体完成。

## 9. 旧路径退出与删除条件

| 原路径/依赖 | 唯一替代 | 最终处置及删除条件 |
|---|---|---|
| `AssistantEntryService.ensure_session`及会话缺失/损坏专用错误 | entry.accept/drive/reconcile/recover及新state查询 | 新入口+缺旧会话验收通过，调用归零后删除 |
| `/api/v1/assistant/session`与`assistant_session_detail` | state、episode turns、run观察 | 前端新hook切换后删除，旧端点不保留长期兼容层 |
| 助理中的ASSISTANT_SESSION_ID身份/权限/归属判断 | Agent工具集合、assistant_id、实际run/input | 清除生产新路径；只读legacy跟进解码允许限定保留 |
| `_assistant_chat_scope(session_id)`来源查询 | find_run(run_id)+受信输入核对 | 所有来源、提案、结果、审批对账改完后删除 |
| 四张助理投影表中的session_id | assistant_id | v8迁移与模型/SQL调用方一并完成，不新增双写列 |
| frontend助理useSessionWorkspace/固定会话偏好 | useAssistantWorkspace与独立草稿键 | 主界面、通知和侧栏测试通过后移除助理分支；普通会话hook保留 |
| 原固定会话文件 | 无；旧实验原文不迁移 | 默认不自动删除；不再读取/写入/展示为当前入口 |
| 共享Runtime、事务/提醒/通知/跟进/后台数据 | 原模块继续负责 | 不删除；只改本期必须的调用关系 |

最终搜索（在PowerShell按条执行，结果逐项解释，不能要求所有session字符串归零）：

```powershell
rg -n 'ASSISTANT_SESSION_ID|ensure_assistant_session|ensure_session|_assistant_chat_scope' src/dotclaw/assistant src/dotclaw/tools src/dotclaw/bootstrap src/dotclaw/channel/web
rg -n 'ensureAssistantSession|ASSISTANT_SESSION_ID|last-assistant-session' frontend/src
rg -n 'projection_session_id.*ASSISTANT|session_id.*ASSISTANT' src/dotclaw
rg -n 'assistant_(requests|operations|result_sets|input_links).*session_id' src tests
rg -n 'personal-assistant/discussion.md' docs
```

迁移fixture、普通工作台和明确legacy读取中的匹配可以保留；新助理输入/工具/来源/展示路径中的匹配必须消除或有新的准确语义，不能简单换一个常量名字伪装解绑。

## 10. 测试执行与证据

开发前记录当前相关测试结果，失败先区分既有问题与本期回归。所有Python命令使用项目解释器；每次测试执行前核对：

```powershell
.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
```

阶段内运行对应新增测试和受影响回归。最终后端回归集合：

```powershell
.venv\Scripts\python.exe -m pytest tests/assistant tests/personal_tasks tests/background tests/channel/web tests/runtime_v2 tests/context tests/tools
```

前端在 `frontend` 目录：

```powershell
npm test
npm run build
```

重点保留现有测试的业务含义：

- `tests/runtime_v2/test_history_compression_session_loop.py`、`test_context_budget.py`、`test_assistant_context_regression.py`、`test_e5_success_commit_recovery.py`、`test_recovery_boundary.py`：快照扩展/无会话运行不能破坏预算和恢复。
- `tests/assistant/test_batch.py`、`test_plans.py`、`test_followup_runtime.py`、`test_proactive_attention_runtime.py`：解绑后批量审批、计划和跟进仍工作。
- `tests/background/test_execution_contract.py`、`test_host_e2e.py`、`test_host_identity_validation.py`：新历史工具与整理origin不改变后台执行、权限与模型身份约束。
- `tests/channel/web/test_sse_contract.py`、`test_run_watch.py`、`test_abandon_contract.py` 及前端相关测试：接收、断流、重连、控制和侧栏语义保持。

故障注入明确设置在：接受SQL提交前后、Runtime prepare前后、模型结果持久化后、SQL原文投影前后、概要事务各写点、嵌入请求前后、纠正/重建发布竞争。测试用固定时钟和受控模型，不以长sleep或真实服务随机失败证明协议正确。

实施后verification.md逐项列 A编号、证据、状态；真实模型记录provider/model/参数/提示词版本、原输入、来源ID、运行ID、回执、token与时延。不得覆盖初始失败记录，不把模拟结果标成真实验收。所有必要验证通过后停止扩大测试，除非代码修改或新失败提供理由。

## 11. 推荐提交与发布检查

推荐提交顺序：契约与schema → 前台接受/恢复和业务解绑 → 搜索/上下文/工具 → 后台整理/重建 → Web/UI统一切换 → 删除旧路径与验收文档。每步附对应测试；这是一条完整开发线，不要求拆出六个独立发布版本。

发布前逐项检查：

- [ ] schema、DTO、索引和调用签名与spec一致，输入字段没有交给模型自由发挥。
- [ ] 新前台/整理scope与既有跟进/后台隔离，projection_session_id没有被episode_id替代。
- [ ] 原文、运行证据、概要、搜索索引各有唯一职责；没有长期双写历史。
- [ ] 接受/运行/结算/整理的中断链路全部有确定性证据。
- [ ] 所有真实业务动作继续走原工具服务和授权，通知回复/审批/侧栏不再依赖固定会话。
- [ ] A01–A27与M01–M12各两次真实剧本有证据，未通过项未伪装完成。
- [ ] 迁移仅清理授权范围的实验投影，业务数据与所需运行记录保留；代码与数据库回退方案已演练。
- [ ] discussion、spec、plan均位于本开发点目录，无父目录竞争基线，文档反映最终实现。

原版实现已完成；补充收尾按 §0 执行，当前未据此宣称整期验收通过。最终逐项证据与限制以 verification.md 为准。
