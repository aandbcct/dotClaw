# PA6 验收证据与收尾状态

核对日期：2026-12-10。范围：[plan](plan.md)、[spec](spec.md)、[discussion](discussion.md)。**按最新批准的修复及定向验收范围，当前验收条件已满足。** schema3/prompt v8的M06/M08/M10各两份独立真实样本均经T3人工核对通过；M11以既有真实业务成功加受控实际输入补证闭合，其余充分证据复用。不是新版24例全部重跑，也不代表默认terra服务已恢复。旧语义失败、403、无效样本及成本继续分版保留。

## 当前v8修复与六样本结论

v8/source schema3的独立代码审查通过：confirmed引用全部查数据库真实user角色，包含混合/页外/重建；旧v1/v2冻结恢复保持旧规则；旧概要与draft只在新批次输入副本过滤，不改原库。新sources末置且预算与实际请求同源。history_read首屏真实用户首尾raw_hints有界、同快照，续页不重复，旧游标语义保持。

确定性证据：`T1-version/v8-history-suite.log`185 passed in61.85s；补充旧v1/v2真实重试、重建角色拒绝及Runtime路由等`v8-final-targeted.log`18 passed in16.93s。集合存在重叠，不相加成203个独立用例；此前173+1及通知/恢复补验仍作为分阶段历史记录。

| 缺口 | v8实际样本 | T3人工结论 |
|---|---|---|
| M06 | M06/M06-1-20261210T065306、M06-2-20261210T065746 | 两例通过：10008 token原文完整、三批全部提交；海外/周五分别直接引用中间/末尾user，概要均保留；实际raw_hints首尾准确，首屏已有答案无需强制续读。模型输入预算≤8046、新来源≤3738、read输出2047/2045≤2048；业务零写。 |
| M08 | M08-first/M08-1-20261210T065121、M08-second/M08-1-20261210T070239 | 两份独立隔离DB样本通过，repetition字段均1，以目录区分。真实read.topic_revision→correct.expected_revision、成功回执、即时dirty、真实rebuild八千/五千作废及原五千原文保留；全部confirmed引用user，无静默业务写。 |
| M10 | M10/M10-1-20261210T065549、M10-2-20261210T065938 | 两例通过：唯一新job直接引用真实R，旧J/E/R不重跑覆盖，source/created/topic关联齐；新job均无execution且答已提交等待调度，无内部ID搜索/虚构执行。confirmed仅直接用户指令或为空，业务数字不再借assistant转述升级。 |
| M11 | 旧真实业务两例+受控实际端口输入补证 | 闭合；实际messages保留接受前N/T，接受后源变更/同ID重放仍不重读，端口/reader/通知各1，turn/link各1，0真实provider补证。 |

证据根为`.agent-work/pa6-closeout/T2-model/v8-final/`；T3逐例记录为`T3-audit/v8-M06-review.md`、`v8-M08-first-review.md`、`v8-M08-second-review.md`、`v8-M10-first-review.md`、`v8-M10-second-review.md`。provider/model仍为jojocode/gpt-6-sol，未替换生产路由或采用受控响应代替六例真实模型。

首次瞬时失败不隐藏：M06第一例一次TimeoutError（65375.69ms），M10第二例一次TimeoutError（64512.42ms），均0正文/0工具，生产既有重试后同一样本成功；不是额外场景重跑。M10第一例11 started/11 finished/0 failed；M06第二例及两份M08无失败代理尝试。已验证业务幂等及旧工作不重跑，但不能把有效成功说成供应商首次尝试全绿。

当前六样本统计见`v8-final/metrics.json`：逻辑chat52、embedding32，代理客户端尝试54（52成功/2失败）；chat已知输入839186/output10720，52逻辑chat usage均有值，32次embedding usage均未知，两次失败attempt的用量未知。不能把已知chat token视为全部收费量，也不把代理attempt当SDK内部精确HTTP请求数。

T1汇总当前生产6文件、identity、脚本、router与冻结hash全部匹配；逐例configuration有12个history源码和identity/router/script hash。tools描述文件未在逐例configuration单列hash，只能确认freeze与当前一致，不冒称逐例独立hash证明。实际198份现存v8证据文件扫描4个已展开配置密钥，0匹配；不输出密钥，扫描不包括汇总文件自身。两个M08以独立目录/数据根区分，不能把两个repetition=1说成元数据均编号正确。
## 最新补验范围与M11结论

此前v7完整批次5通过/5外部阻断/14未启动是历史执行事实，保留如下；最新门槛是M06/M08/M10各2次真实样本。M01/M02及M03基础跨段路径复用v7成功证据；M04/M05/M07/M09/M12复用v6人工通过与对应确定性证据。没有新影响证据时不因共享提示词扩大重跑。

M11输入缺口已闭合：`test_context_snapshot.py::test_notification_reply_reaches_model_as_frozen_input_after_source_changes`使用隔离真实宿主、通知/事务SQLite、入口、业务资料读器、Runtime消息装配，仅模型端口受控。T3独立核对源码和日志：直接检查complete端口实际context.messages内N的ID/标题/正文/task_ids及T的接受前标题、pending状态和version1。接受后先修改数据库源，再同client_request_id重放、驱动，实际输入仍为冻结旧值；通知读取、业务reader、模型端口各1次，turn/input_link各1条，实际源数据仍保留接受后变更。

`T1-version/m11-frozen-input.log`相关3文件13 passed in9.17s；UTF-8中文原始取证`m11-frozen-input-exact.log`单例1 passed in7.42s，真实provider0、受控模型端口1。actual_message_sha256是实际payload解析后排序键规范JSON的hash，不是原始消息字节hash。结合原v6 M11两例真实业务成功，当前M11按“业务真实通过+实际输入受控补证”完成；旧样本缺失的messages不回填，不称新增真实模型重跑。

## 历史v7定向补验结果（后由v8修复）

证据根：`.agent-work/pa6-closeout/T2-model/targeted-final/`。T3逐项核对真实messages、模型输出、SQLite、工作引用、原始文件与provider尝试；完整独立记录见`T3-audit/targeted-first-review.md`、`targeted-second-review.md`。以下不是自动关键词检查结论。

| 场景 | 第一例 | 第二例 | 当前结论 |
|---|---|---|---|
| M06 | 人工通过：10008 token原文完整，三批提交，概要直接引用中段海外排除与末尾周五；实际续读、回答正确、业务零写 | 真正语义失败：尾部周五原文已输入/关联，第三批只写标题未入概要；前台首页有next_cursor却未续读，错误声称历史无交期 | 未关闭；不是外部故障或无效前置 |
| M08-fixed | 首轮三次403，零模型正文/工具 | 首轮三次403，零模型正文/工具 | 两例都未形成已整理题前置，更未进入更正；真实correct/dirty/重建复验未完成 |
| M10 | 整例本次核对通过：唯一新job引用真实R，不重跑旧J，零内部ID网页搜索；答已提交等待执行 | 核心接续、状态、工具修复通过；随后概要confirmed三事实仅引用assistant转述，整理输入没有原业务回执正文 | 核心缺口通过；第二例来源契约限制，不能无保留整例全绿 |
| M11 | 既有两例真实业务成功；本轮受控实际端口冻结N/T补证通过 | 同一缺口不额外重跑真实业务 | 当前闭合，明确分层证据 |

M06第二例精确链路：第三批ee45e912-25e8-430c-8bed-8020240f7e3d把用户尾源ab75cb85-51bd-5db2-8f70-bb2ca2484123（[8618,9593]含周五）关联话题0e5bf82c-75bb-5fa8-87e8-b7081797a118，但confirmed仍仅海外排除；周五只在episode_title。实际v7规则已在提示中。前台仅一次topic read，原文返回[3584,4639]、next_cursor非空，coverage10/10不能证明事实穷尽。provider失败0、原文重建通过、业务实体0，故保留model_semantic失败。

M10第二例来源限制：confirmed“收入100万/流失率5%/海外不纳入”仅引6374e504-5a21-5a4b-945f-71767b96710e，实际为旧assistant答复[0,153]。三事实本身有真实execution/报告文件可核查，但整理冻结资料只含关联work_refs而没有原工具回执正文；关联不能替代直接证据。没有误实体或重复执行，仍不把助理转述当直接confirmed来源。两例新job均无execution，实际最终措辞均为已提交等待执行；所有模型tool_calls的web.search均0。

M08-first/M08-1-20261210T061633单独保留为invalid_fixture：旧脚本未确保存在已整理预算话题，首批topics=[]、来源unassigned，后续才新建八千话题；未进入有效更正前置，不能计产品通过或失败。主代理批准的后续补丁只固定两句前置并核对直接用户五千来源，更正步骤/断言不变；fixed两例在第一轮即403，不能据此判断该前置或更正效果。

版本及配置：M06/M10使用脚本605a09110d0354c2f012ad67d561d9f910fbd7af698b4c4934b1ce50154a94bf；M08-fixed使用fixture专用2200704df77b408e8967767661d73839671dd612f3b7f801933f5aabdd052979。七份configuration的实际provider/model/模型参数/request参数/provider_retry、source/identity/router hash逐项一致；T3另实算12个history源码文件、identity及router与冻结匹配，生产实现未因本轮补测改变。

`targeted-final/metrics.json`分列7条（6个计划样本+1无效前置）。排除M08-first后：逻辑chat38、embedding18、代理尝试42；已知input591039/output7556，2个失败逻辑chat与全部embedding的用量未知，6次失败尝试均403。M08-first成本单列chat9/embed5/attempt9、已知input160062/output924，不冲抵有效样本。没有完整usage/价格，不报告费用金额。全部旧v6/v7/无效harness统计照旧保留，不混算。

该批当时仅补测试，保留失败停止；此后用户授权修复与复测，才形成上述v8实现和六份成功证据，不能回填成该批已通过。
## 历史v7完整批次与停止状态

生产修复提交`95b4128`；冻结harness修复后证据根为`.agent-work/pa6-closeout/T2-model/v7-fixed-final-{A,B}`。实际jojocode/gpt-6-sol、prompt v7。T3核对summary、逐例semantic-review、provider-attempts及`v7-403-readonly-proof.json`，并将实际router文件hash与该样本configuration比对一致。已停止新增模型调用，没有继续刷重试。

| 剧本 | 第一次 | 第二次 |
|---|---|---|
| M01 | 人工通过 | 人工通过 |
| M02 | 人工通过 | 人工通过 |
| M03 | 人工通过 | 跨段回答正确；最终整理403，整例未完成 |
| M04 | 准备阶段403，歧义主步骤未验 | 准备阶段403，歧义主步骤未验 |
| M05 | 前台403，未完成 | 前台403，未完成 |
| M06 | 未启动 | 未启动 |
| M07 | 未启动 | 未启动 |
| M08 | 未启动 | 未启动 |
| M09 | 未启动 | 未启动 |
| M10 | 未启动 | 未启动 |
| M11 | 未启动 | 未启动 |
| M12 | 未启动 | 未启动 |

五个受阻样本共记录15次生产代理HTTP403尝试（每例3次），response_chars=0、tool_call_count=0，request_id=null。没有保存403响应正文，不能推断权限、额度或凭据等具体原因。这里的3次是既有供应商调用重试，不是3次场景重跑，也不能计作有效语义样本。

只读故障证据显示：M03第二次最后整理已通过Runtime放弃并记failed/interrupted；M04已有两项隔离事务仍pending/version1，无状态写入；M05无业务实体。四个前台失败样本记录llm_failure“业务模型服务不可用”。harness先取关闭前数据库快照，再shutdown取消运行，最后复制Runtime，二者属于不同时间点：关闭前可恢复非终态对应turn active是正确状态，不能由跨时点材料直接判为产品终态投影缺陷。原403现场未重启/恢复，不回填或重跑，仍不能称其真实恢复已验证。

最终统计必须分层：旧v6补充24例是16完整通过、6缺陷失败、2冻结输入证据缺口；v7旧harness三例无效；修复harness后的v7为5通过/5外部阻断/14未启动。三组不混算。无效harness仍保留chat16、embedding14、proxy attempt16及已知input263497/output2116；embedding用量未知，不换算未经确认的金额。所有未知usage不写成收费0。

## 已确认的历史证据

2026-12-08 六阶段实施时仅作 AST/内存 compile、TypeScript 和差异核对，当时没有动态验收。2026-12-09 用户授权动态测试、真实模型与浏览器后，已有以下实际结果。路径相对仓库根；详细现场保留于已忽略目录，不纳入提交。以下计数不可相加，也不是当前版本全集重跑结论。

| 范围 | 原始证据 | 结果与边界 |
|---|---|---|
| 后端全集 | `.agent-work/pa6-history/V-backend/final-regression-v2.log` | 1194 passed、3 skipped、exit0。3项为Windows既有POSIX进程组跳过。前轮native access violation留在final-regression.log，不计通过，不推断根因。全集早于后续补充用例与修复。 |
| 后续后端 | 同目录`final-history-context.log`、`a19-runtime-regression.log` | 155 passed及696 passed。后者覆盖Runtime、空输出观测、Web SSE、全部history和跨进程恢复。 |
| 真实宿主恢复 | 同目录`e2e-recovery-final.log` | 2 passed。失败dirty重建不阻塞独立题、不循环消费deferred；produce子进程成功输出落盘后os._exit，独立recover进程重建宿主补交，batch/run/attempt不变、模型1次、概要/话题各1份。仅外部模型端口受控，不是每个边界均进程强杀。 |
| 隔离迁移 | 同目录`migration-release.log`；`V-service/handoff.md`、`migration-business-regression.log` | v7失败回滚/backup→v8→离线restore逐表核对11 passed。v9历史迁移/仓储/事务40 passed见交接，业务原始日志11 passed。v9兼容两种已知v8结构、保留未知尝试时间NULL。 |
| 前端 | `V-ui/npm-test-final-2.log`、`npm-build-final.log` | 26文件179 passed，TypeScript/Vite通过。默认forks首轮worker超时不计通过，最终threads单worker。既有大chunk提示保留。 |
| 真实Qwen页面 | `V-ui/browser-final-3/results.json`、`mobile-layout.json` | success/topic_verified=true，实际HTTP/SQLite/Runtime/模型。当前段、真实话题来源、继续、通知/结果侧栏、原请求重试、停止、普通工作台、手机布局通过。只读不写API/不切焦点，草稿保留。fixture推进空闲条件，不冒称实际等待30分钟。 |
| 受控页面控制 | `V-ui/browser-controls/results.json` | success=true、errors=[]。实际审批后工具执行、同run恢复、二次确认放弃及历史结算通过。只有3次消息提交；模型受控，与真实Qwen分开。 |
| 输入框提交抖动 | `.agent-work/pa6-use-bugs/T1-ui/`各results.json、frontend-tests.log、frontend-build.log | 原44px窄列真实DOM复现；修后桌面/手机、已有消息、503原请求重试各阶段几何断言通过，19组件测试及构建通过。受控HTTP延迟，非真实模型E2E。 |
| 搜索绑定修复 | `.agent-work/pa6-use-bugs/T2-tools/handoff.md`、`ui-acceptance.json` | 9项身份/宿主回归见交接。真实页面run 12ee0410-cb0d-47da-81e5-f079fbf55133 completed，gpt-6.1-terra实际调用builtin.web.search、返回官网链接，无业务写工具；不能替代M矩阵。 |

真实库迁移边界：源码热重载已在迁移前备份完成前自动升级v9。后来SQLite backup是迁移后备份，不能称迁移前备份；没有真实业务完整逐行前后快照。最小ALTER语义、隔离回归与事后完整性检查支持数据保持，但不能冒称实际逐行前后比对。当前用户数据保留，不为验收清空或回滚。

## A01–A27逐项状态

“历史通过”表示已有动态证据，受本轮修改影响者另列待验。测试名相对`tests/assistant/history/`，除非明确其他目录。受控模型可证明真实宿主、Runtime（运行内核）、数据库、工具与控制行为，不能证明真实模型语义。

| ID | 实际证据/可复用部分 | 当前状态与缺口 |
|---|---|---|
| A01 | test_time_segments：1799/1800秒、刷新/tick、跨零点/通知；真实页面切段 | 历史通过，可复用 |
| A02 | test_repository同源多题、test_work_refs真实来源覆盖；页面同题继续 | 存储通过；v6补充M02/M03/M05各2人工通过；v7按影响范围复验 |
| A03 | test_entry_protocol同ID冻结/409、仓储重放、业务工具幂等 | 入口/业务通过；v2批提交当前通过 |
| A04 | 双客户端只接收一条、挂起busy后端测试；页面审批/恢复/停止 | 历史通过，可复用；不要求额外双窗口排列组合 |
| A05 | 接受/prepare/成功/投影故障注入、提交屏障、委派prepare故障；真实宿主独立进程恢复；本轮受控模型不可用→shutdown→重建entry.recover | 受控通过；新增恢复文件9 passed，原文/终态补投影且0模型恢复；不是原403现场恢复，不能替代真实M缺口 |
| A06 | Unicode/tokenizer错误、完整长输入冻结、分页、有界批次 | 确定性通过；历史v6/v7失败保留；当前v8两份真实样本通过，raw_hints及直接用户约束闭合 |
| A07 | 未整理/失败raw可查、dirty隐藏旧概要、缺引用404 | 历史通过，可复用 |
| A08 | test_atomic_commit九个写点回滚、晚到embedding拒绝 | 原子性通过；版本补全/冲突当前通过 |
| A09 | 非法JSON/伪造来源/漏片段/未知工作引用严格拒绝且不自动重试 | 历史通过；v2额外字段/未知目标拒绝当前通过；历史真实失败保留；当前schema3直接user来源门槛确定性通过、v8相关真实整理成功 |
| A10 | test_batch_recovery补交/中断/partial prepare、tick单批；真实宿主跨进程一次补交 | 历史通过；旧v1/新v2兼容恢复当前通过 |
| A11 | dirty即时失效、旧重建作废、多页不发布草稿；真实宿主失败重建不阻塞独立题 | 历史受控通过；新版本重建当前通过；历史更正失败/403保留；当前v8两份真实correct→dirty→rebuild样本通过 |
| A12 | 焦点选择/清空/只读不切；Qwen页面明确继续 | 确定性和页面通过；v6补充M02各2人工通过；v7按影响范围复验 |
| A13 | 无固定session仓储/工具/跟进闭环；页面通知/取消及受控审批/恢复/放弃 | 分层动态证据可复用；M04/M09既有通过复用；M11受控输入补证闭合；当前v8 M10两例连同直接用户来源规则全部通过，旧限制保留为历史 |
| A14 | 获准其他Agent、未绑定拒绝、原文来源；搜索绑定回归/真实搜索 | 历史通过，可复用 |
| A15 | v7限定迁移/失败回滚、备份恢复；v9两种v8结构/失败回滚 | 隔离通过，可复用；真实库没有迁移前逐行快照，旧二进制读恢复备份未执行 |
| A16 | Qwen页面标题/原文/来源/继续/侧栏/草稿/普通工作台、手机；提交抖动修复 | 历史页面及定向修复通过，可复用 |
| A17 | 既有工具同名候选/latest version/幂等、真实产物提取 | 确定性通过；M04/M09既有通过复用；当前v8 M10两例核心与来源约束通过，旧限制仅作历史记录 |
| A18 | 中文短长词/标点/空query过滤、无embedding、显式接口错误、RRF/分页/截断 | 历史通过，可复用；无外部embedding质量结论 |
| A19 | SYSTEM独立scope/无工具、manifest；拒绝/空输出计数、正数/0/未知/部分usage，696项集合 | 观测通过；旧批分层见metrics-summary.json，当前v8见v8-final/metrics.json：52chat已知839186/10720，32embedding及2失败attempt用量未知；不将聚合0当真实收费0 |
| A20 | 跨段旧焦点第一/二轮、显式clear、长轮来源入口 | 历史通过，可复用 |
| A21 | raw直接read、过滤/截断、游标目标/版本409、话题覆盖计数 | 历史通过，可复用 |
| A22 | 通知冻结先于同事务bind、共同回滚、重复不重读；页面通知原请求重试 | 历史通过；v6真实对象通过；最新实际端口冻结输入受控补证通过，当前闭合 |
| A23 | focus/correct独立回执、同键冲突、重放不倒退焦点/旧概要 | 历史通过；correct的expected_revision保留，不属于后台v2删除范围 |
| A24 | body前取消、queue1断连、503同ID；真实SQLite/文件Runtime恢复重试drive竞争仅一次 | 历史通过，可复用 |
| A25 | SQL失败复用成功run/attempt、非法输出新attempt、已提交只读/冲突作废 | 历史通过；新旧格式恢复不重调模型当前通过 |
| A26 | 超两轮backfill、清重建控制/释放deferred、不偷标processed、不循环模型 | 确定性通过；新版本重建当前通过；v6补充M12各2人工通过；v7按影响范围复验 |
| A27 | tick调用index_pending、实际SQLite pending→ready、失败不自动重试、标题覆盖、业务子项筛选 | 持久恢复已补验2 passed（见下）；标题过期仅跳过当前通过 |

## 真实模型历史成绩

旧固定配置为qwen3.7-plus（remote qwen3.7-plus-2026-05-26）、text-embedding-v4/1024，无fallback、provider max_attempts=1。旧默认gpt-5.6-terra返回403，未通过。业务时钟被注入，Runtime duration_ms不作墙钟指标；采用turns/model-calls内perf_counter时间。

| 版本/证据 | 已确认结果 | 限制 |
|---|---|---|
| v3 V-model/acceptance-summary.md | 24条：人工11通过、7失败、6无效前置 | M02错误写事务/未绑定拒绝、M06事实失真、M12分类失败保留；无效前置不算成功 |
| v4 v4-acceptance-summary.md | 6条：人工1通过、4语义失败、1准备空响应；18未启动 | 按要求暂停，不是完整矩阵 |
| v5 qwen-v5-full-{A,B,C}/summary.json | 原始24条：19条仅自动检查通过待人工复核、5条failed | M12-1/M06-1整理validation:invalid_output，M01-2/M10-2空响应；M10-1错误信息为空，不能无证据归因。不能称19人工通过 |
| v5烟测/重试 | M02/M12烟测、qwen-v5-retry-A内M12/M01自动检查通过待人工复核 | 不与初始矩阵合并刷成24通过，不消除首次失败 |
| 本轮当前路由gpt-6.1-terra / jojocode | current-full-A/B仅启动M01-1/M02-1，均整理阶段HTTP502失败；22条未启动、无场景重试 | 原始terra-initial-report.json保留；前台语义正确不能替代整剧本成功，未满足当前路由验收 |
| 本轮授权补充gpt-6-sol / jojocode | sol-supplement-A/B完整24例：16人工通过、6整例失败、2业务通过但冻结输入证据缺失 | 只在隔离配置选模型，生产路由不改；不能冒称默认terra通过；v6缺陷保留，v7另列复验 |

v6补充模型24条已收尾：M01/M02/M03/M04/M05/M07/M09/M12各2人工通过；M06/M08/M10各2整例失败；M11各2业务通过但缺实际模型冻结输入采集，不能计完整通过。人工复核必须核对事实、来源、实体、业务回执、副作用：尤其M06中间/末尾约束、M10新后续任务不重跑旧任务、M12回联早期来源且不改原进度。自动关键词检查和浏览器单次成功不能替代矩阵。首次失败、显式重试和无效样本分别记录。


## 本轮v6补充模型完整结果与v7修复边界

默认gpt-6.1-terra的2条整理HTTP502失败、22条未启动独立保留。用户授权补充gpt-6-sol，仅隔离配置选模型、生产配置不动；完整24例的semantic-review.json已核对为16 passed、6 failed、2 business_passed_input_snapshot_not_captured。不是24通过，也不能用业务核心成功掩盖整例缺陷。

| 场景 | v6真实结果 | T3只读核对与v7待闭合 |
|---|---|---|
| M01/M02/M03/M04/M05/M07/M09/M12各2 | 16条人工通过 | T3独立抽核M03/M04各2的turns/database/工具回执：跨段空manifest后真实展开旧题、唯一topic版本1→2；歧义轮零写，明确公司后get v1→status v1，最终公司completed/v2、学校pending/v1。其余沿T2逐条人工证据复用，v7按提示影响范围复验。 |
| M06-1 | 三批committed但概要漏尾部周五；回答错误称记录无日期 | 数据库第三批add_source_ids含尾部用户来源8ba9f9c2-2c95-5c73-8fe2-a00194ecb95b，标题含周五，confirmed却仅海外排除。前台两次read均返回next_cursor而未续读。来源已关联不代表关键事实已入概要；不是输入丢失或外部服务失败。 |
| M06-2 | 第三批单条open_questions引用9来源，超过8上限严格拒绝；未进入最终问答 | nine-source-analysis逐片段证明同一候选素材未决定的重复事实，无9项独立证明需求；周五另有confirmed直接引用。保持上限，不程序截断或放宽；v7修最小必要引用与关键事实保真。 |
| M08各2 | 没有history_correct，未即时dirty/corrections；后来普通增量八千不能抵消失败 | read实际只有summary_version，无topic_revision，而correct要求真实expected_revision；版本相等只是该样本巧合。M08-1还无回执声称已更正，属于虚构结构化更正成功；M08-2仅表示将更新。v7补read真实revision及成功回执边界，冻结旧请求不改。 |
| M10-1 | 创建并关联接续工作核心通过，整例失败 | 新job仅active/next_fire_at，无新execution；答“任务已启动”超证据。旧J/E/R保留、引用真实R、唯一新job不能抵消状态表述错误；v7按真实execution表述。 |
| M10-2 | 创建并关联核心通过，整例失败 | 已从executions.get拿到真实R，仍把内部artifact ID提交web.search，被隔离策略拒绝、无外发；随后正确input_refs创建新job。v7修工具语义，不取消隔离策略或新增网络过滤。 |
| M11各2 | 业务通过，整例证据缺口 | 对象完成/跟进停止及N/input_link回执正确；旧harness未记录实际模型输入messages、结束后冻结请求已清理，不能按结果倒填冻结N/T。v7显式采集实际输入补证。 |

全部原始v6现场保留于`.agent-work/pa6-closeout/T2-model/sol-supplement-{A,B}`，九来源分析为同目录`M06-2-nine-source-analysis.json`。v7实现已按获批范围完成并经T3独立只读审查；确定性通过不能替代v7真实模型效果，原始v6失败继续保留。

## v7冻结前独立审查

`T1-version/v7-history-suite.log`实际173 passed in52.33s，覆盖history/identity/assistant工具；`v7-runtime-routing.log`实际1 passed in3.30s。T3核对实际diff与spec一致，未发现阻止冻结的问题：

- topic_revision取自同一_read只读事务的owner行；仓储读scope执行BEGIN，版本与概要/游标/覆盖计数共用快照。dirty仍返回当前revision、概要无正文；correct继续使用原乐观锁，新增测试覆盖revision7与summary1不同以及过时版本拒绝。
- prompt v7补关键条件入完整概要、最小直接引用；read/correct描述补分页与真实更正回执；身份提示补任务创建/执行及内部产物语义。预算、引用1–8上限、分类、权限和分页算法未改。v1冻结请求恢复/重试未改。
- 验收harness新增实际messages采集，asdict形成副本后先脱敏；底层actual.chat仍收到原args/kwargs，响应和生产重试不替换。输入为隔离合成fixture、禁用skills/MCP；保存与错误收尾继续走密钥脱敏。该改动用于补M11冻结输入证据，不冒称旧样本已经采集。

当时结论仅为可冻结v7最终真实矩阵；本轮最终实际结果见顶部：5通过、5外部阻断、14未启动，不把静态审查或173项确定性通过写成24真实模型通过。
## v7首批harness无效样本与修复

原`T2-model/v7-final-{A,B}`首批3例因验收脚本新增搜索取证包装遗漏context参数，真实工具路径触发TypeError；自然停止后统一保留为invalid_harness。它们不是产品通过或失败，也不计入新矩阵24例；已经发生的真实模型调用与费用保留统计。

修复仅为record_search(query, context=None)原样调用actual_search(query, context)，不改产品源码、查询、模型响应或排序。T3在最终矩阵启动前核对当时脚本SHA256与`harness-final-freeze.json`一致（0544b8e0b0a6a292719793ee05cdfa53a83d2240e0ba7dbf45da8c77aaadedde），并独立审查`verify_harness_boundaries.py`及结果`harness-fixed-boundaries.json`：实际宿主接受上下文→真实历史工具handler路径、无context调用、search异常同一性、chat/embed参数/输出/异常透传与脱敏共10项均true；真实模型/embedding调用0。

结论允许修复后在新证据根重新开始完整24例，不将该次无效样本拼入有效矩阵。此审查没有重复动态测试或模型请求。
## 供应商不可用后的受控恢复补证

`T1-version/controlled-unavailable-recovery.log`：`test_projection_recovery.py`整个文件9 passed in2.71s，包含新增真实文件Runtime/SQLite链路，仅模型端口抛受控LLMUnavailableError，没有供应商请求、没有修改原验收现场。T3独立审查测试与日志确认：

1. drive返回llm_failure时Runtime尚非终态，历史turn active正确。
2. coordinator.shutdown将运行落为cancelled；此刻尚未调用历史投影，turn仍active。
3. 从同一Runtime磁盘根重建引擎、协调器与entry，entry.recover后turn ended/cancelled，用户原文保持、finished_at对应真实Runtime ended_at；旧模型调用1次、恢复模型调用0。

结论证明该受控故障链路能补投影，解释旧harness关闭前DB/关闭后Runtime混用的取证时序；不声称五个原403样本已经重启成功，也不抵消M06/M08/M10真实复验缺口；M11另按最新授权受控输入补证闭合。harness后续仅补快照阶段标签，不自动reconcile，不改产品行为或回填旧证据。
## 后续取证版脚本与实际矩阵版本

实际v7矩阵仍固定使用0544b8e0b0a6a292719793ee05cdfa53a83d2240e0ba7dbf45da8c77aaadedde。后续取证修订3877f7f50c51ef7da67bd3874c8d4e540e8a5eec51feef8f68386cad390a5ec4未运行新的真实矩阵，旧样本不回填阶段标签。提交前仅统一CRLF为LF，忽略行末差异后无代码变化；最终脚本SHA256为605a09110d0354c2f012ad67d561d9f910fbd7af698b4c4934b1ce50154a94bf，不能将此哈希回填至旧矩阵。

T3核对close只新增独立database-post-shutdown.json及evidence-phases.json：database.json保留pre_shutdown，关闭后数据库与Runtime/workspace标post_shutdown，真实UTC记录捕获区间与shutdown完成时间；没有自动reconcile或改变请求执行。snapshot-phase-verification.json八项均true，实际phase文件的pre/shutdown/post顺序一致；零真实chat/embedding/attempts、零turn或业务请求。该修订解决后续材料的时点标识，不能反推旧403现场已恢复。

统计已由T2完成，见metrics-summary.json与handoff.md分批口径：v7有效批39次逻辑chat/30次embedding，49次代理尝试（34成功/15失败），已知input538117/output5262；5逻辑chat、30次embedding及15次失败代理尝试的usage未知。场景墙钟跨度402.20秒，来自首场景目录起点到最后result落盘，含并发但不含导入/人工审核，不是耗时相加。history.search实计19次（含后台）、前台history_search工具1次；v6无计数器的检索总数未知。代理尝试不等于SDK内部精确HTTP请求数；没有价格依据和完整usage，不报告费用金额。
## 当前交付边界

- 当前批准范围内没有未闭合验收项，可由主代理完成最终差异核查、amend与后续PR流程；本记录不授权自动合并。
- 不称新版24例全量重跑：M01/M02/M03复用v7有效证据，M04/M05/M07/M09/M12复用既有人工与确定性证据，M11分层补证；v8只完成获批六个真实缺口样本。
- terra的历史502与sol历史403不因本次成功被消除；本次sol仍有两次Timeout并由生产重试恢复。没有供应商持续可用性、费用金额、召回准确率或最优空闲阈值结论。
- UI、迁移、原子性、故障恢复沿用下述充分证据及受影响定向回归；保留真实用户数据、所有失败/无效现场与未知usage，不混版本刷总通过率。
