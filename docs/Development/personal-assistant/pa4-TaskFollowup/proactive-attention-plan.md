# #65 补充开发计划：主动关注与后续安排

日期：2026-11-29。状态：待实施。唯一增量契约：[proactive-attention-spec.md](proactive-attention-spec.md)。原 PA4 文档及已完成提交不改写。

## 1. 实施方式与完成定义

仍属于 #65 收尾 PR，在当前已完成实现上增量开发，不重做前七阶段。本补充划为六阶段，默认每阶段一个 commit；某阶段需拆分时沿用下面子任务边界，不强制增加提交数量。代码、必要测试与对应文档更新一起提交，不积累到最后才验证。此次只制定计划，不执行这些提交。

开始核对分支、git status、HEAD、实际数据路径和进程；保护用户改动，不自动合并其他分支。运行全部 Python/pytest/脚本必须使用项目 `.venv\Scripts\python.exe`，每组前核对 sys.executable。验证使用独立数据库和会话目录；不改真实面试/笔试记录来制造通过。新增注释中文，讨论类名附中文解释。

完成以补充规格 B01–B17 为准，不以“新表/接口已经写完”为准。旧 A01–A26 仍是回归基线，涉及授权、review时机和模型下一步的新语义以补充规格明确条款为准，不能让开发人员自行二选一。

## 2. 文件范围与实现责任

| 范围 | 必改文件 | 责任 |
| --- | --- | --- |
| 模型/存储 | `src/dotclaw/personal_tasks/followup_models.py`、`followup_repository.py`、`repository.py`、`sqlite_repository.py` | v6、mode/review、候选发现、快照版本、原子提交 |
| 业务规则 | `followup_service.py`、`followup_rules.py` | 发现入口、反馈闭环、明确联系输入、去重与模式边界 |
| 后台 | `src/dotclaw/assistant/followup_coordinator.py`、`followup_prompt.py`、`followup_runner.py` | 限频发现、v2判断、复用旧冻结恢复 |
| 助理 | `assistant/schemas.py`、`service.py`、`context.py`、`.dotclaw/agentConfig/personal-assistant.yaml` | update_fields、真实来源、未回应联系、自然语言下一步 |
| Web/UI | `channel/web/followup_schemas.py`、`followup_routes.py`、`frontend/src/types.ts`、`api.ts`、`FollowupDetails.tsx`、`AssistantFollowupMessage.tsx` | 字段贯通、联系时间操作、解除阻碍、模式说明和刷新 |
| 装配 | `bootstrap/application_host.py`、`scheduler/reminder_scheduler.py` | 仅当现有依赖注入/启动顺序无法满足时改；不增加调度器或常驻服务 |

未列出的 Runtime 大模块原则上不改。若 v1/v2 提示选择涉及现有策略解析器，只增加基于冻结快照版本的分支，不改通用执行协议、工具权限或会话投影。

## 3. 阶段 S1：冻结增量契约与迁移

建议提交：`feat(followup): 增加主动关注模式与版本化检查契约`

前置：当前 PA4 代码及实际 user_version 已核对；不在用户数据库上实验迁移。

1. 定义 mode 枚举 observed/explicit、review 节点、五个安排字段；领域/HTTP/前端类型同步接受新增字段，但暂不向用户暴露未完成操作。
2. v6 迁移按 spec §4 实现；旧行默认 explicit，旧停止状态不变，不创建候选。
3. 新增 v2 决定模型 next_plan/waiting_reason；保留 v1 解析入口。快照编解码明确无版本=v1、新写=v2；旧 request_json 原样保存。
4. 编写精确样例：observed首次、反馈review、明确user_time、同依据已联系、旧v1恢复。Fake 输出和真实解析器共用同一组契约样例。
5. 定义仓储/服务方法 discover_observations；最小返回为 task_id 元组。内部候选扫描不得调用模型。

验证：新增 `tests/personal_tasks/test_proactive_attention_migration.py`、`tests/assistant/test_attention_decision.py`；覆盖旧通知ID/回执/停止状态不变、失败原子回滚、v1/v2 roundtrip、未知字段和无效next_plan拒绝。B12/B14契约部分通过后提交。不能先批量重写历史快照。

## 4. 阶段 S2：候选发现与模式联动

建议提交：`feat(followup): 发现近期事件并持久化主动审视`

依赖 S1。

1. 在仓储实现固定时区日期范围、排序、LIMIT 20、task_id唯一插入；创建observed来源、discovery_basis、review节点。已有任何行均不被发现覆盖。
2. 在 `FollowupService（跟进业务服务）` 暴露 discover_observations，前台set明确升级observed→explicit；stop和事务完成联动覆盖两模式。
3. 事务改期/清空时间按spec §5重建或撤销对应review；来源键采用规范化事实时间，标题变化不得产生新事件依据。
4. 定义事件结果联系键归一化，兼容原planned_result通知；去重查询完整历史，不依赖最近十条。
5. 此阶段以直接调用发现方法及Fake提交验证，不启用后台生产扫描。

验证：新增 `tests/personal_tasks/test_proactive_attention_discovery.py`，固定时钟2026-11-29构造两件事件的匿名独立副本；覆盖B01候选、B02–B04、B10、七天边界、跨时区日期、超过20条分页推进、重复发现/改期/已停止。对数据库行数、mode、节点ID及依据断言，不只mock方法调用。

## 5. 阶段 S3：Agent 下一步决定与可靠提交

建议提交：`feat(assistant): 支持主动审视和模型下一步安排`

依赖 S1/S2。

1. prepare_check区分review与普通节点：review可在联系窗口外/暂缓期间判断，不被已联系键提前过滤；快照加入contact_allowed_at、计数、模式、已有明确用户安排。
2. 写v2提示：事实未知、具体问题、等待理由、下一步时机、模式责任、禁止沉默循环。解析按冻结schema_version分流，v2逐节点contact/wait，拒绝混入v1 defer。
3. apply_check按spec §6.4原子提交，落实一条消息、多联系键、最多一个新review、下一步原因、同依据三次预算；技术尝试与业务审视计数分开。
4. 明确时间/模式/版本/历史去重均业务校验；消息受限制时整条作废并重排，不保存文本等到未来机械发送。
5. 协调器复用wake增加60秒发现节流；先恢复、再发现、再处理原到期队列，每轮一个模型。固定助理未初始化时保留待办，不消耗技术失败次数。时钟注入，不能用真实sleep完成测试。
6. 运行适配器按快照选择提示，已有冻结Run保持原策略。无工具、前台优先、取消屏障、完整请求恢复全部沿用。

验证：新增 `tests/assistant/test_proactive_attention_runtime.py`，Fake分别返回contact、wait+next_plan、wait无下一步、非法/重复结果；覆盖B05/B11–B14/B17。使用真实SQLite注入“Runtime成功后业务提交前崩溃”、并发反馈、普通提醒竞争，断言消息及后续节点不重复。老 `test_followup_runtime.py` 继续通过。

## 6. 阶段 S4：反馈后续安排与自然对话衔接

建议提交：`fix(assistant): 接住反馈并保留明确后续联系`

依赖 S3。

1. feedback增加next_contact，工具update_fields、领域/API缺省/null语义同步；不得因为模型输出未选字段的null清除计划。
2. 修复_record_feedback：写入真实进展后按spec §7安排review，删除硬编码not_done退避生成，保留计数供模型使用；明确下一联系槽位可增删，不误删其他user_time/截止节点。
3. next_contact与contact_after冲突在写入边界报错，整次回滚。返回回执里的实际安排，不用自然语言答复代替落库。
4. 当前会话新增pending_contacts≤3、最近7天、已反馈失效；显式引用优先，多个对象不确定先澄清。新事实写入仍经真实工具操作及来源校验。
5. 修改前台提示：区分已完成事件和后续等待事项、区分下限与明确再问、主动关注不伪装授权；反馈已保存但后台尚未安排时如实告知。

验证：扩展 `tests/personal_tasks/test_followup_sqlite.py`、`tests/assistant/test_followup_tools.py`（若仓库无该文件则新增）、助理上下文测试。先加入此前复现的“唯一progress+updated+明天再问”回归；再验证B06–B10、同幂等键重放、模型update_fields和完整回滚。必须断言未来可被list_due领取，不仅检查contact_after字段。

## 7. 阶段 S5：页面操作与事实展示

建议提交：`feat(web): 展示主动关注下一步并支持联系时间调整`

依赖 S4。

1. Web schemas/响应贯通mode、next_action_reason、next_contact；与模型路径调用相同业务服务。
2. 详情显示关注模式和实际下一步。将纯文字“修改约定”改成“修改跟进说明”；新增下一联系时间、目的和明确取消操作，UTC传输/业务时区显示沿用现有组件约定。
3. 增加解除阻碍按钮，显式null；提交失败保留输入与原幂等request_id重试规则。
4. 父事务版本变化和成功反馈后重新加载详情；避免仅首次展开加载。保留输入中的编辑内容，刷新冲突用现有提示，不静默覆盖用户草稿。
5. 正文保留事务问题和回复入口，投递错误/技术状态放详情；不做新看板、快捷录入或全站样式重构。

验证：扩展 `FollowupDetails.test.tsx`、助理页面/消息测试、`tests/channel/web/test_followup_routes.py`。B15通过；版本冲突、不明确输入、解除阻碍、已停止模式分别检查。frontend执行npm test与npm run build，按实际结果记录。

## 8. 阶段 S6：真实闭环验收与补充交付记录

建议提交：`test(assistant): 验收事件主动关注与反馈闭环`

依赖 S1–S5；不得用最后一阶段承接前面未完成的设计。

1. 新建 `proactive-attention-verification.md`，记录版本、独立测试数据位置、B01–B17逐项证据；保持旧verification不变。
2. 使用真实模型验证：两个已过日期事件→主动关心；一个等待成绩事件→反馈预计时间→真实下一节点；单一和多事项无引用回复。每项至少三种自然措辞，核对工具结果、SQLite和输出，不只看回答好不好听。
3. 用可控时钟推进业务日期，不能修改系统时钟。保留失败输入与修复记录；若模型依旧反复催问或忽略明确安排，修复提示/契约后重测对应场景，不提高重试次数掩盖问题。
4. 在原生Windows测试真实已关联事务：网页关闭→系统弹窗→点击→普通回复→事务进展和下一安排改变。Docker仅验证站内链路，不当作原生通过。
5. 同依据沉默多次唤醒/重启，确认消息不重复、模型不空转；失败可见，不能无声丢失责任。
6. 完成必要回归，记录已知基线失败及当前结果，不借本补充扩修其他Runtime能力。

测试命令（每组先运行解释器核对）：

```powershell
.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
.venv\Scripts\python.exe -m pytest tests/personal_tasks tests/assistant tests/channel/web -q
.venv\Scripts\python.exe -m pytest tests/assistant/test_followup_runtime.py -q
```

另运行实际修改涉及的Runtime策略/恢复测试文件，先用rg定位再记录准确命令；不编造文件名或声明未运行测试通过。前端在frontend目录分别npm test、npm run build；提交前git diff --check。

## 9. 交付门槛与开发者可自行决定的范围

- 数据层完成：v6迁移、v1恢复、observed/explicit、停止不复活均有证据。
- 业务完成：两件事件无需手工set即可进入模型判断，反馈后有真实下一步或明确等待原因；无沉默催办。
- Agent完成：用事实而非模板机械询问，能自己决定等待与再检查；权限、时间与去重不依赖提示词自觉遵守。
- 体验完成：不要求每次点引用才能继续对话，页面修改内容与真实安排一致，真实通知到反馈闭环通过。
- 稳定完成：原普通聊天、提醒和明确跟进行为回归；无第二运行引擎、历史扫描平台或新通知桥。

开发人员可决定私有函数拆分、局部SQL组织和组件内部写法；不能自行修改发现范围、模式授权、停止规则、反馈语义、快照版本或消息幂等。发现本文契约在代码中不可实现时，把具体矛盾交回本阶段负责人，由负责人修订本补充及对应断言，不能边开发边选另一套产品行为。只需保留一套v1兼容边界，不保留两套常驻业务实现。

本计划六个阶段是本次附加工作的提交边界，不替代原七阶段，也不要求再规划十九个小commit。每阶段实现、验证、收口后再推进依赖阶段。
