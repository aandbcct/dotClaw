# 后台任务使用指南

后台任务适合需要稍后执行或持续执行的工作。工作台和个人助理都可以登记任务；后台运行使用独立、受限的身份，不依赖前台聊天持续打开。

## 创建、查看与接管

两个入口都支持立即运行、指定时刻运行和周期安排。任务可以独立存在，也可以选择关联一条个人事务；关联只是业务链接，不改变运行归属。Web 工作区的“后台任务”页面可查看任务安排、最近执行状态和产物。

停止安排只阻止未来触发。需要中止当前工作时，在对应执行上选择“停止本次执行”。停止请求受理后，等待执行状态确认是否已经停止。

在后台通知中点击“在助理中处理”，或让助理查找上次工作。定位到唯一执行后，可以查看当前进展和需要处理的操作。后台详情也提供同样的控制。模型能查询或申请继续，没有替你批准的工具。

- 修改原稿前，先核对目标文件、原稿版本和拟写内容，再选择“批准本次”或“拒绝”。批准只对本次变更有效。原稿已变化时需要重新读取和审阅。输入“继续”、关闭页面或将通知标为已读都不会批准操作。
- 等待审批期间可以关闭网页，服务重启后可重新打开原操作。等待暂停系统执行计时，任务硬截止与单轮有效期仍会到期。
- 有安全检查点时，系统尝试继续原执行。暂时失败后可选择“继续执行”。如果无法确认之前的写入是否生效，系统会阻塞该安排并提示核实，不会自动重写。
- 已完成的报告需要修改时，可以告诉助理引用旧报告创建后续委托。旧执行和原有产物都会保留。

后台通知受应用配置的联系时段控制。默认时区为 `Asia/Shanghai`，默认联系时段为每天 09:00–20:00；静默通知仍可在站内查看。Windows 原生通知是可选投递方式，本文不代表系统弹窗已做动态验证。

## 在后台任务里追踪一件事

“全部工作”按来源、关注和委托分组。选“来源采集”“事务判断”“感知判断”或“后台委托”缩小范围，再按状态或关联对象筛选。展开一组看历次采集、判断或执行。没有关联的委托也能单独管理。

- 从主动通知选“查看关联工作”，核对当时的判断、依据、重试记录及关联执行。助理侧栏可查看当时原话和最新进展。若旧问题已被取代，先看更正，再决定如何回复。已读不会结束关注。
- 在事务详情展开“关联关注”。例如，出差结束后仍可单独等报销结果。“停止关注”只取消这一项等待、复查和约定汇报。事务进度跟进仍从原事务入口管理。普通提醒单独管理。
- “停止采集”会影响共用这个来源的所有关注，保留已有记录和关注，不再读取新内容。停止安排和停止本次执行仍分别控制后台委托。关联到整项委托或某一轮执行都不会启动、恢复或批准执行。

### 持续读取授权

默认 `awareness.read_grants: []`。仅使用原有事务和提醒无需接入 MCP。自动采集、到期复查、提醒和后台派发都依赖 `scheduler.enabled` 和运行中的宿主。`personal_tasks.followup_enabled` 仅控制事务进度判断。浏览器和 Windows 通知的开关不授予读取权。

升级已有配置时，按实际 `rbac.bindings` 找到角色，向对应 `rbac.roles.<角色>.tools` 列表按需追加下表中的**完整工具名**。保留其余工具和规则。默认角色示例见 [config.example.yaml](../config.example.yaml)。

| 默认角色 | 用途 | 追加的名称 |
| --- | --- | --- |
| assistant | 管理独立关注 | `builtin.awareness.attention.list`、`builtin.awareness.attention.get`、`builtin.awareness.attention.create`、`builtin.awareness.attention.update`、`builtin.awareness.attention.close` |
| assistant | 回查汇报及授权事件 | `builtin.awareness.reports.search`、`builtin.awareness.reports.get`、`builtin.awareness.events.list`、`builtin.awareness.events.get` |
| assistant | 试读和管理来源 | `builtin.awareness.sources.list`、`builtin.awareness.sources.preview`、`builtin.awareness.sources.create`、`builtin.awareness.sources.update`、`builtin.awareness.sources.stop` |
| assistant、workbench | 给指定执行追加关联 | `builtin.background.executions.link` |

不要把这些管理权限给后台执行身份。常驻工具列表只影响工具展示。升级时也要核对本机的[助理角色卡](../.dotclaw/agentConfig/personal-assistant.yaml)，保留自定义指令并合并持续关注与历史回查说明。

接入外部来源还需以下步骤。

1. 先核对 MCP 连接实际使用的账号、工具只读性质、固定过滤条件和返回字段。启用 `tools.mcp_enabled`，在 `tools.mcp_servers` 配置连接，把服务器名加入 `tools.policy.allowed_mcp_servers`，只向读取身份的角色加入对应注册名。例如服务器 `mail`、原名 `list_changes` 对应 `mcp.mail.list_changes`。该名称仅作示例，仓库不附带邮箱连接。
2. 按示例中注释的 `awareness.read_grants` 填写唯一授权 ID、身份、服务器、工具原名、账号绑定、固定参数、允许字段和最短间隔。按实际接口设置分页和增量参数，不能与固定参数重叠。`account_binding` 是运维标识，不能切换账号或校验上游登录。凭据只放在连接配置，不写入授权、提示或试读参数。
3. 保留普通调用的审批策略。精确授权只为宿主在指定范围内持续读取，不能绕过禁用、拒绝、角色额外审批或工具单独审批。重启后，请助理先查已有同范围来源。新来源要求完整试读，核对映射、脱敏示例和范围后再登记。例如“只看已授权收件箱的报销结果，周五 15 点前没收到再问我”。若希望有无结果都收到汇报，请明确说明。

### 如何判断覆盖是否完整

来源须返回结构化数据，每项有稳定标识、版本及标题或正文。支持完整快照或增量游标，单页、页码和分页令牌按工具定义映射。首次成功只建立基线。后续完整读取成功才提交新版本和同步位置。间隔受授权下限约束，不保证实时到达或捕获两次快照之间已消失的内容。

在来源详情核对最近成功、覆盖起点、缺口和失败原因。临时失败可在页面允许时重试。游标失效后需请助理重新同步，映射或读取范围变更须重新核对试读和基线。恢复后的覆盖起点无法证明中断期间没有新消息。没有授权、采集不全或证据冲突时，不能据此判定等待目标已经实现。

撤回读取授权应移除相应授权并重启，必要时同步撤回角色和上游连接权限。历史查询按当前可见范围返回，失权消息不能继续查看依据或回复。停止采集不会清除旧依据。旧库中已无检查引用的历史消息仍可询问原文，不能通过该引用修改事务或重新投递。

## 后台身份与写入授权

应用使用专用身份 `.dotclaw/agentConfig/background-default.yaml`。它的权限来自 `config.yaml` 中 `rbac.bindings.background-default` 指向的角色。角色卡只设置常驻工具。资料引用和“不要联网”等工作指令不会改变授权。要强制禁用某个工具，请从对应角色移除它或在全局禁用。

默认保留 `workspace.write: ask`。若要让后台自动交付新报告，在全局和对应角色的规则中都显式允许 `background.artifact.create`。以下示例假设该角色名为 `worker`，只展示需要合并的配置项。保留已有角色绑定、工具列表、其他规则和拒绝路径，确保该角色已获 `builtin.background.save_artifact` 权限。

```yaml
background:
  enabled: true
  model_id: ""
  max_concurrent: 2
  max_run_seconds: 1800
  workspace_root: "./data/background-workspace"

tools:
  policy:
    workspace_root: "." # 按实际文件位置收窄到最小合适父目录
    rules:
      workspace.write: ask
      background.artifact.create: allow

rbac:
  roles:
    worker:
      rules:
        background.artifact.create: allow
```

预授权仅允许在本次执行的产物目录内新建文件，同名文件不会被覆盖。路径禁令、写入拒绝和额外的显式审批要求仍然有效。后台用普通文件工具修改原稿至少需要一次审批。无需为此放开全局普通写入或修改无人值守档案。

后台自动扫描由 `scheduler.enabled` 控制，默认配置为启用；关闭它会停止提醒 Scheduler 的周期 tick，也就不会自动派发到期后台任务。

## 产物和安全边界

`builtin.background.save_artifact` 保存 UTF-8 文本（最多 10 MiB），适用于 Markdown、TXT、JSON、CSV 或 HTML 等内容。文件保存后可从对应任务执行详情下载。引用旧报告时使用登记的产物，保留原文件。

文件访问的哈希校验和短时路径锁用于协调本应用内的受控操作，不约束外部编辑器或其他进程。若文件已落盘、但结果尚未写入工具账本，系统无法确认这次副作用是否完成，因此不会自动重写该文件。若成功回执已入账而产物索引尚未登记，则核验文件哈希后只补索引，不重写文件。

## 个人助理数据库升级和回退

本版在宿主初始化时自动升级到 SQLite `user_version=12`，关闭调度也会升级。下节 Runtime 迁移命令不负责此次升级。请先在隔离副本上核对，以下是操作步骤，未在实际部署环境执行。

1. 停止所有使用这套数据的宿主、容器和写入进程，暂停自动重启。记录当前代码版本或镜像、配置、挂载路径和账号绑定。在同一个离线时间点备份整个数据目录、配置、角色卡及所有外置数据库、会话、Runtime 和后台产物目录。默认库为 `data/personal-assistant.sqlite3`，若仍有同名 `-wal`、`-shm` 或 `-journal` 伴随文件也一起复制，妥善保护凭据。
2. 在独立目录恢复副本，核对路径不指向原库或原工作区，关闭调度和外部投递，隔离真实连接。用新版本首次启动该副本，检查版本、旧跟进和到期节点、已读和投递记录、引用、后台审批及执行历史。核对完成后再安排正式停机升级，保留最新一致备份。
3. 早期库先走旧升级链到 v10。v10 到 v11 在一个事务内将旧事务跟进转为事务进度关注，保留历史判断和通知引用。v11 到 v12 在独立事务内新增本地可排窗口，初始为空，沿用应用时区。保留旧事务 ID、安排原值、提醒发生记录和助理回执，不为旧记录补时长。升级失败时核对实际库版本，已提交的前序升级可能停在 v10 或 v11。发现悬挂或错配、外键或完整性问题应记录错误和相关主键，停机核对副本。不要手填版本号、删除引用或补造历史。再次打开 v12 时仍会校验结构和外键。
4. 如需回退，先停掉新版本，另存升级后的整套数据用于对账，再将升级前备份完整恢复到空目录，切回配套旧代码、配置和路径。核对旧库和运行记录后再恢复调度。不要混用不同时间点的库、日志与产物，也不要直接让旧程序打开 v12。升级后的新增记录不会自动带回。已经发出的通知、写入外部文件等操作无法随恢复撤销，重启前逐项核对，防止重复执行。

## 旧运行数据迁移

旧版 Session 内的 `agent_runs` 目录是迁移来源。新 Runtime 使用 `runtime.directory`（默认 `./data/runtime`），将运行事实放在 `runs/{run_id}`，审批放在 `approvals/`。Session 元数据默认仍在 `./data/sessions`。个人事务、提醒和后台任务数据库默认是 `./data/personal-assistant.sqlite3`。升级前请一起备份数据库、运行目录及配置，并完成[权限配置迁移](../src/dotclaw/config/RBAC迁移.md)。旧审批缺少原稿版本时不能直接批准覆盖。

先停掉正在运行的 dotClaw，再从仓库根目录检查迁移计划：

```powershell
.venv\Scripts\python.exe -m dotclaw.runtime.migrate_storage --config config.yaml --check
```

检查输出无误后执行：

```powershell
.venv\Scripts\python.exe -m dotclaw.runtime.migrate_storage --config config.yaml --apply
```

`--check` 只扫描并校验；`--apply` 自动在 Runtime 目录旁创建带唯一后缀的备份，并在数据库位于旧 Session 根目录之外时通过 SQLite backup API 另备份数据库。迁移先写入 staging 目录，再发布带完成状态的 `migration_manifest.json`。旧来源目录不会删除。若发现旧 `agent_runs`，应用启动要求目标 Runtime 有与当前来源、目标路径匹配的完成清单；不要让新旧版本同时使用这些数据目录。CLI 没有手工指定备份路径的参数。

2026-12-08 已完成隔离动态回归、真实模型报告链路及本地 Docker 数据迁移验证；具体范围见 [开发计划 §14](Development/personal-assistant/pa5-BackgroundExecution/plan.md)。迁移操作仍需针对部署环境检查路径并保留备份。
